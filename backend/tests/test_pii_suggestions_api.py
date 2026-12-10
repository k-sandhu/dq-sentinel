"""PII suggestions end-to-end (#245): profile → suggest → human accept → redaction."""

import json

from app import models
from app.db import session_factory
from app.llm.client import redact_rows
from app.llm.privacy import pii_for_connection

QH = "/api/v1"


def _setup(client, h, source_db, unique_name):
    r = client.post(f"{QH}/connections", json={"name": unique_name("pii-src"), "dsn": source_db},
                    headers=h)
    assert r.status_code == 201, r.text
    conn = r.json()
    r = client.post(
        f"{QH}/datasets/register",
        json={"connection_id": conn["id"], "tables": [{"table_name": "people"}]},
        headers=h,
    )
    assert r.status_code == 201, r.text
    return conn, r.json()[0]


def _profile(client, h, ds_id):
    r = client.post(f"{QH}/datasets/{ds_id}/profile", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _knowledge(client, h, ds_id):
    r = client.get(f"{QH}/datasets/{ds_id}/knowledge", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def _mk_user(client, h, email, role="editor"):
    r = client.post(f"{QH}/auth/users",
                    json={"email": email, "name": email, "password": "password1", "role": role},
                    headers=h)
    assert r.status_code == 201, r.text
    tok = client.post(f"{QH}/auth/login", json={"email": email, "password": "password1"}).json()
    return r.json(), {"Authorization": f"Bearer {tok['access_token']}"}


def test_profile_populates_suggestions_without_raw_values(client, admin_headers, source_db,
                                                          unique_name):
    h = admin_headers
    _, ds = _setup(client, h, source_db, unique_name)
    prof = _profile(client, h, ds["id"])
    k = _knowledge(client, h, ds["id"])
    by_col = {s["column"]: s for s in k["pii_suggestions"]}
    assert set(by_col) == {"email"}  # id/age/status/score/created_at are not PII
    email = by_col["email"]
    assert email["status"] == "suggested" and email["category"] == "email"
    assert email["score"] == 1.0
    assert any("sampled values match email" in r for r in email["reasons"])
    assert k["pii_columns"] == []  # suggestions never enforce

    # Raw sampled values are never persisted in the suggestion (only counts).
    email_prof = next(c for c in prof["columns"] if c["name"] == "email")
    raw = [str(v) for v in email_prof["sample_values"]] + [
        str(t["value"]) for t in email_prof["top_values"]
    ]
    assert raw
    blob = json.dumps(k["pii_suggestions"])
    assert not any(v in blob for v in raw)


def test_detector_exception_never_fails_profiling(client, admin_headers, source_db, unique_name,
                                                  monkeypatch):
    from app.core import pii_detect

    def boom(_col):
        raise RuntimeError("detector bug")

    monkeypatch.setattr(pii_detect, "classify_column", boom)
    _, ds = _setup(client, admin_headers, source_db, unique_name)
    _profile(client, admin_headers, ds["id"])
    assert _knowledge(client, admin_headers, ds["id"])["pii_suggestions"] == []


def test_knowledge_put_without_suggestions_does_not_clobber(client, admin_headers, source_db,
                                                            unique_name):
    h = admin_headers
    _, ds = _setup(client, h, source_db, unique_name)
    _profile(client, h, ds["id"])
    r = client.put(f"{QH}/datasets/{ds['id']}/knowledge",
                   json={"business_context": "people", "pii_columns": []}, headers=h)
    assert r.status_code == 200, r.text
    assert [s["column"] for s in r.json()["pii_suggestions"]] == ["email"]


def test_accept_moves_column_into_pii_columns_and_redaction(client, admin_headers, source_db,
                                                           unique_name):
    h = admin_headers
    conn, ds = _setup(client, h, source_db, unique_name)
    _profile(client, h, ds["id"])
    url = f"{QH}/datasets/{ds['id']}/knowledge/pii-suggestions"

    r = client.post(f"{url}/accept", json={"column": "email"}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["pii_columns"] == ["email"]
    assert body["pii_suggestions"][0]["status"] == "accepted"

    # The EXISTING redaction path now protects the column.
    with session_factory()() as db:
        pii = pii_for_connection(db, conn["id"])
        assert pii == ["email"]
        assert redact_rows(["id", "email"], [[1, "user1@example.com"]], pii) != [
            [1, "user1@example.com"]
        ]
        entry = (
            db.query(models.AuditEntry)
            .filter(models.AuditEntry.action == "knowledge.pii_accept",
                    models.AuditEntry.entity_id == ds["id"])
            .one()
        )
        assert entry.detail["column"] == "email"
        assert entry.detail["pii_columns_count"] == 1
        assert "example.com" not in json.dumps(entry.detail)

    # Re-profiling keeps the decision and does not re-suggest the enforced column.
    _profile(client, h, ds["id"])
    k = _knowledge(client, h, ds["id"])
    assert [(s["column"], s["status"]) for s in k["pii_suggestions"]] == [("email", "accepted")]
    assert k["pii_columns"] == ["email"]


def test_dismiss_is_sticky_and_unknown_column_404(client, admin_headers, source_db, unique_name):
    h = admin_headers
    _, ds = _setup(client, h, source_db, unique_name)
    _profile(client, h, ds["id"])
    url = f"{QH}/datasets/{ds['id']}/knowledge/pii-suggestions"
    r = client.post(f"{url}/dismiss", json={"column": "email"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["pii_columns"] == []
    assert client.post(f"{url}/dismiss", json={"column": "email"}, headers=h).status_code == 409
    assert client.post(f"{url}/accept", json={"column": "nope"}, headers=h).status_code == 404

    # Monitor-pack reconcile refreshes suggestions too; dismissal survives it.
    r = client.post(f"{QH}/datasets/{ds['id']}/monitor-pack/reconcile", headers=h)
    assert r.status_code == 200, r.text
    k = _knowledge(client, h, ds["id"])
    assert [(s["column"], s["status"]) for s in k["pii_suggestions"]] == [("email", "dismissed")]


def test_decisions_are_scoped_and_role_gated(client, admin_headers, source_db, unique_name):
    h = admin_headers
    conn_a, ds_a = _setup(client, h, source_db, unique_name)
    conn_b, _ = _setup(client, h, source_db, unique_name)
    _profile(client, h, ds_a["id"])
    url = f"{QH}/datasets/{ds_a['id']}/knowledge"

    # Editor granted only on connection B: dataset A is invisible -> 404 (not 403).
    alice, ha = _mk_user(client, h, f"{unique_name('pii-alice')}@x.com")
    r = client.post(f"{QH}/auth/users/{alice['id']}/grants",
                    json={"connection_id": conn_b["id"], "role": "editor"}, headers=h)
    assert r.status_code == 201, r.text
    assert client.get(url, headers=ha).status_code == 404
    assert client.post(f"{url}/pii-suggestions/accept", json={"column": "email"},
                       headers=ha).status_code == 404
    assert client.put(url, json={"pii_columns": []}, headers=ha).status_code == 404

    # Viewer grant on A: can read, cannot decide.
    carol, hc = _mk_user(client, h, f"{unique_name('pii-carol')}@x.com")
    r = client.post(f"{QH}/auth/users/{carol['id']}/grants",
                    json={"connection_id": conn_a["id"], "role": "viewer"}, headers=h)
    assert r.status_code == 201, r.text
    assert client.get(url, headers=hc).status_code == 200
    assert client.post(f"{url}/pii-suggestions/accept", json={"column": "email"},
                       headers=hc).status_code == 403

    # Global viewer: 403 before anything else.
    _, hv = _mk_user(client, h, f"{unique_name('pii-viewer')}@x.com", role="viewer")
    assert client.post(f"{url}/pii-suggestions/dismiss", json={"column": "email"},
                       headers=hv).status_code == 403
    assert _knowledge(client, h, ds_a["id"])["pii_columns"] == []

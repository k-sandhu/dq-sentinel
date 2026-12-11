"""Bulk-triage undo (#212): the triage response carries each row's prior status so the
UI can revert through the SAME endpoint. The revert is a real server-side change that
lands in the per-row ExceptionEvent history, and rows changed since are not clobbered.
"""

import uuid


def _three_exceptions(client, h, source_db) -> list[dict]:
    conn = client.post(
        "/api/v1/connections",
        json={"name": f"triage-undo-{uuid.uuid4().hex}", "dsn": source_db},
        headers=h,
    ).json()
    ds = client.post(
        "/api/v1/datasets/register",
        json={"connection_id": conn["id"], "tables": [{"table_name": "people"}]},
        headers=h,
    ).json()[0]
    c = client.post(
        "/api/v1/checks",
        json={
            "dataset_id": ds["id"], "check_type": "not_null", "column_name": "email",
            "severity": "error", "name": "triage-undo not null",
        },
        headers=h,
    ).json()
    client.post(f"/api/v1/checks/{c['id']}/run", headers=h)
    items = client.get(f"/api/v1/exceptions?check_id={c['id']}&limit=3", headers=h).json()["items"]
    assert len(items) >= 2, "need at least two exceptions"
    return items


def test_triage_returns_previous_status_and_undo_reverts_with_history(
    client, admin_headers, source_db
):
    h = admin_headers
    items = _three_exceptions(client, h, source_db)
    a, b = items[0]["id"], items[1]["id"]
    # Give the rows DIFFERENT prior states so undo must group by previous status.
    assert client.post(
        "/api/v1/exceptions/triage", json={"ids": [a], "status": "acknowledged"}, headers=h
    ).status_code == 200

    bulk = client.post("/api/v1/exceptions/triage", json={"ids": [a, b], "status": "muted"}, headers=h)
    assert bulk.status_code == 200, bulk.text
    rows = {r["id"]: r for r in bulk.json()}
    assert rows[a]["previous_status"] == "acknowledged"
    assert rows[b]["previous_status"] == "open"
    assert rows[a]["status"] == rows[b]["status"] == "muted"

    # Undo = one triage call per distinct previous status, guarded by the versions the
    # bulk response returned (so a row someone touched since is never clobbered).
    for prev, rid in (("acknowledged", a), ("open", b)):
        undo = client.post(
            "/api/v1/exceptions/triage",
            json={"ids": [rid], "status": prev, "expected_versions": {str(rid): rows[rid]["version"]}},
            headers=h,
        )
        assert undo.status_code == 200, undo.text
        assert undo.json()[0]["status"] == prev
        assert undo.json()[0]["previous_status"] == "muted"

    # The slip AND the correction are both in the append-only history.
    events = client.get(f"/api/v1/exceptions/{a}/events", headers=h).json()
    transitions = [(e["from_status"], e["to_status"]) for e in events if e["kind"] == "status"]
    assert ("acknowledged", "muted") in transitions
    assert ("muted", "acknowledged") in transitions


def test_undo_skips_rows_changed_since(client, admin_headers, source_db):
    h = admin_headers
    items = _three_exceptions(client, h, source_db)
    a, b = items[0]["id"], items[1]["id"]
    bulk = client.post("/api/v1/exceptions/triage", json={"ids": [a, b], "status": "resolved"}, headers=h)
    versions = {r["id"]: r["version"] for r in bulk.json()}

    # A teammate re-triages `a` after the bulk action.
    client.post("/api/v1/exceptions/triage", json={"ids": [a], "status": "expected"}, headers=h)

    undo = client.post(
        "/api/v1/exceptions/triage",
        json={"ids": [a, b], "status": "open", "expected_versions": {str(k): v for k, v in versions.items()}},
        headers=h,
    )
    assert undo.status_code == 409
    assert undo.json()["detail"]["conflict_ids"] == [a]
    # Nothing applied; the teammate's newer decision stands.
    page = {
        r["id"]: r["status"]
        for r in client.get(f"/api/v1/exceptions?check_id={items[0]['check_id']}&status=expected&status=resolved", headers=h).json()["items"]
    }
    assert page[a] == "expected" and page[b] == "resolved"

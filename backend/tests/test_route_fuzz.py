"""Route fuzz: every API route, hostile inputs, two principals.

Walks ``app.routes`` (so a NEW route is fuzzed automatically) and calls each one
as a global admin and as a global viewer whose only grant is connection A, with:

  * path ids that are nonexistent, negative, non-numeric, beyond SQLite's INTEGER
    range, and — for the viewer — ids of rows living on connection B (ungranted);
  * parent/child id mixes (A's dataset with B's contract) — a classic IDOR shape;
  * hostile query strings: negative/huge/non-numeric limit & offset, ``q=%`` /
    ``q=_`` / a very long q, malformed dates, unknown enum values;
  * empty / wrong-typed JSON bodies for POST/PATCH/PUT.

Invariants: never a 5xx; the viewer never receives anything from connection B
(oracle: B's uuid-suffixed connection and check names never appear in a 2xx
body, and by-id reads of B rows are 403/404 — never 200).
"""

from uuid import uuid4

import pytest
from fastapi.routing import APIRoute

QH = "/api/v1"
NOPE = 999_999_999
HUGE = 10**30  # beyond SQLite INTEGER — must be a 4xx, never an OverflowError 500

HOSTILE_QUERY = [
    {"limit": -1, "offset": -5},
    {"limit": HUGE, "offset": HUGE},
    {"limit": "abc", "offset": "xyz"},
    {"q": "%"},
    {"q": "_"},
    {"q": "x" * 5000},
    {"since": "not-a-date", "day": "2026-13-45"},
    {"since": "2026-01-01T00:00:00+05:00", "day": "2026-02-30"},
    {"status": "bogus", "severity": "bogus", "sort": "bogus", "interval": "bogus"},
    {"granularity": "bogus", "format": "bogus", "dimension": "bogus", "grain": "bogus"},
    {"days": -1, "depth": -1},
    {"days": HUGE, "depth": HUGE},
    {"dataset_id": HUGE, "check_id": "abc", "run_id": -1, "connection_id": HUGE},
    {"check_ids": ["abc", HUGE]},
]

BAD_BODIES = [[], "x", {"name": 123, "dataset_id": "abc", "connection_id": HUGE}]

# Routes whose by-id param is not connection-scoped (admin-only or user-owned).
UNSCOPED_PARAMS = {"user_id", "token_id", "session_id", "dashboard_id", "rule_id", "server_id", "key", "slug"}


def _mk_user(client, admin_headers, email, role):
    r = client.post(
        f"{QH}/auth/users",
        json={"email": email, "name": email, "password": "password1", "role": role},
        headers=admin_headers,
    )
    assert r.status_code == 201, r.text
    return r.json()


def _login(client, email):
    tok = client.post(f"{QH}/auth/login", json={"email": email, "password": "password1"}).json()
    return {"Authorization": f"Bearer {tok['access_token']}"}


@pytest.fixture(scope="module")
def world(client, admin_headers, source_db):
    """Connections A (granted) and B (ungranted) with one row of every scoped kind on B."""
    from app.db import session_factory
    from app.models import ExceptionRecord, Incident

    h = admin_headers
    sfx = uuid4().hex[:10]
    names = {}
    conns = {}
    for side in ("A", "B"):
        names[side] = f"fuzz-{side}-{sfx}"
        r = client.post(f"{QH}/connections", json={"name": names[side], "dsn": source_db}, headers=h)
        assert r.status_code == 201, r.text
        conns[side] = r.json()["id"]
    ds = {}
    for side in ("A", "B"):
        r = client.post(
            f"{QH}/datasets/register",
            json={"connection_id": conns[side], "tables": [{"table_name": "people"}]},
            headers=h,
        )
        assert r.status_code == 201, r.text
        ds[side] = r.json()[0]["id"]

    ids: dict[str, dict[str, int]] = {"A": {}, "B": {}}
    for side in ("A", "B"):
        i = ids[side]
        i["connection_id"] = conns[side]
        i["dataset_id"] = ds[side]
        chk = client.post(
            f"{QH}/checks",
            json={"dataset_id": ds[side], "check_type": "not_null", "column_name": "email",
                  "name": f"fuzz-check-{side}-{sfx}"},
            headers=h,
        )
        assert chk.status_code == 201, chk.text
        i["check_id"] = chk.json()["id"]
        run = client.post(f"{QH}/checks/{i['check_id']}/run", headers=h)
        assert run.status_code in (200, 201), run.text
        i["run_id"] = run.json()["id"]
        c = client.post(
            f"{QH}/datasets/{ds[side]}/contract",
            json={"name": f"fuzz-contract-{side}-{sfx}", "version": "1.0.0",
                  "spec": {"schema": {"columns": [{"name": "id", "dtype": "INTEGER", "required": True}],
                                      "allow_extra_columns": True}}},
            headers=h,
        )
        assert c.status_code == 201, c.text
        i["contract_id"] = c.json()["id"]
        sla = client.post(
            f"{QH}/sla",
            json={"name": f"fuzz-sla-{side}-{sfx}", "scope": "dataset", "scope_id": ds[side],
                  "target_type": "check_success", "objective": 0.95, "window": "rolling_7d"},
            headers=h,
        )
        assert sla.status_code == 201, sla.text
        i["sla_id"] = sla.json()["id"]
        q = client.post(
            f"{QH}/queries",
            json={"connection_id": conns[side], "name": f"fuzz-query-{side}-{sfx}", "sql": "SELECT 1 AS n"},
            headers=h,
        )
        assert q.status_code == 201, q.text
        i["query_id"] = q.json()["id"]
        with session_factory()() as db:
            exc = db.query(ExceptionRecord.id).filter(ExceptionRecord.run_id == i["run_id"]).first()
            assert exc is not None
            i["exc_id"] = exc[0]
            inc = db.query(Incident).filter(Incident.check_id == i["check_id"]).first()
            if inc is None:
                inc = Incident(
                    dataset_id=ds[side], check_id=i["check_id"], current_run_id=i["run_id"],
                    dedupe_key=f"fuzz-{side}-{sfx}", title=f"fuzz-incident-{side}-{sfx}",
                )
                db.add(inc)
                db.commit()
            i["incident_id"] = inc.id
        i["from_version_id"] = NOPE

    email = f"fuzz-viewer-{sfx}@x.com"
    viewer = _mk_user(client, h, email, "viewer")
    r = client.post(
        f"{QH}/auth/users/{viewer['id']}/grants",
        json={"connection_id": conns["A"], "role": "viewer"},
        headers=h,
    )
    assert r.status_code == 201, r.text
    vh = _login(client, email)
    secrets = [names["B"], f"fuzz-check-B-{sfx}", f"fuzz-contract-B-{sfx}", f"fuzz-query-B-{sfx}",
               f"fuzz-sla-B-{sfx}"]
    yield {"ids": ids, "viewer": vh, "admin": h, "secrets": secrets}
    for side in ("A", "B"):
        client.delete(f"{QH}/connections/{conns[side]}", headers=h)


def _routes():
    from app.main import app

    out = []
    for r in app.routes:
        if not isinstance(r, APIRoute) or not r.path.startswith(QH):
            continue
        for m in sorted(r.methods):
            if m in ("DELETE",):
                continue
            out.append((m, r.path, [p.name for p in r.dependant.path_params]))
    return out


ROUTES = _routes()


def _fill(path: str, params: list[str], values: dict[str, object]) -> str:
    for p in params:
        path = path.replace("{" + p + "}", str(values.get(p, NOPE)))
    return path


def _call(client, method, url, headers, *, params=None, body=None):
    if method == "GET":
        return client.get(url, headers=headers, params=params)
    return client.request(method, url, headers=headers, json=body)


def _no_5xx(resp, label):
    assert resp.status_code < 500, f"{label} -> {resp.status_code}: {resp.text[:300]}"


def _no_leak(resp, secrets, label):
    if 200 <= resp.status_code < 300:
        for s in secrets:
            assert s not in resp.text, f"{label} leaked {s!r} from an ungranted connection"


@pytest.mark.parametrize(("method", "path", "params"), ROUTES, ids=[f"{m} {p}" for m, p, _ in ROUTES])
def test_route_fuzz(client, world, method, path, params):
    ids, admin, viewer, secrets = world["ids"], world["admin"], world["viewer"], world["secrets"]

    if params:
        # Hostile scalar ids — both principals. Mutating routes only with bogus ids.
        for bad in (NOPE, -1, 0, "abc", HUGE, "1.5"):
            url = _fill(path, params, dict.fromkeys(params, bad))
            for who, hd in (("admin", admin), ("viewer", viewer)):
                resp = _call(client, method, url, hd, params={}, body={})
                _no_5xx(resp, f"{who} {method} {url}")
                if method == "GET" and bad == NOPE and who == "admin":
                    assert resp.status_code in (400, 404, 422), f"{url} -> {resp.status_code}"

        scoped = [p for p in params if p not in UNSCOPED_PARAMS]
        if scoped:
            # The viewer, every id on ungranted connection B: never 2xx, never content.
            url_b = _fill(path, params, ids["B"])
            for body in ([{}] if method == "GET" else [{}, *BAD_BODIES]):
                resp = _call(client, method, url_b, viewer, params={}, body=body)
                _no_5xx(resp, f"viewer {method} {url_b}")
                assert resp.status_code in (403, 404, 422), (
                    f"viewer {method} {url_b} -> {resp.status_code}: {resp.text[:300]}"
                )
                _no_leak(resp, secrets, f"viewer {method} {url_b}")
            # Parent from A, children from B (IDOR via a mismatched parent).
            if len(scoped) > 1 and method == "GET":
                mixed = {**ids["B"], scoped[0]: ids["A"][scoped[0]]} if scoped[0] in ids["A"] else ids["B"]
                url_m = _fill(path, params, mixed)
                for who, hd in (("admin", admin), ("viewer", viewer)):
                    resp = _call(client, method, url_m, hd)
                    _no_5xx(resp, f"{who} GET {url_m}")
                    assert resp.status_code in (400, 404, 422), f"{who} GET {url_m} -> {resp.status_code}"
            if method == "GET":
                for qp in HOSTILE_QUERY:
                    resp = _call(client, "GET", _fill(path, params, ids["A"]), admin, params=qp)
                    _no_5xx(resp, f"admin GET {path} {qp}")
        return

    if method == "GET":
        for qp in [{}, *HOSTILE_QUERY,
                   {"dataset_id": ids["B"]["dataset_id"], "connection_id": ids["B"]["connection_id"],
                    "check_id": ids["B"]["check_id"], "run_id": ids["B"]["run_id"]}]:
            for who, hd in (("admin", admin), ("viewer", viewer)):
                resp = _call(client, "GET", path, hd, params=qp)
                _no_5xx(resp, f"{who} GET {path} {qp}")
                if who == "viewer":
                    _no_leak(resp, secrets, f"viewer GET {path} {qp}")
    else:
        for body in BAD_BODIES:
            for who, hd in (("admin", admin), ("viewer", viewer)):
                resp = _call(client, method, path, hd, body=body)
                _no_5xx(resp, f"{who} {method} {path} {body!r}")
                if who == "viewer":
                    _no_leak(resp, secrets, f"viewer {method} {path}")


def test_sla_and_knowledge_writes_scoped_to_grants(client, world):
    """A global EDITOR granted only connection A must not read or rewrite B's SLA
    or table knowledge — the fuzz viewer is stopped by the global role first, so
    the per-connection gate needs its own principal (#72/#159)."""
    admin, b = world["admin"], world["ids"]["B"]
    sfx = uuid4().hex[:10]
    email = f"fuzz-editor-{sfx}@x.com"
    ed = _mk_user(client, admin, email, "editor")
    r = client.post(
        f"{QH}/auth/users/{ed['id']}/grants",
        json={"connection_id": world["ids"]["A"]["connection_id"], "role": "editor"},
        headers=admin,
    )
    assert r.status_code == 201, r.text
    eh = _login(client, email)

    sla = f"{QH}/sla/{b['sla_id']}"
    missing = client.get(f"{QH}/sla/{NOPE}", headers=eh)
    assert client.get(sla, headers=eh).status_code == 404
    assert client.get(sla, headers=eh).json() == missing.json()
    assert client.patch(sla, json={"objective": 0.5}, headers=eh).status_code == 404
    assert client.post(f"{sla}/evaluate", headers=eh).status_code == 404
    assert client.delete(sla, headers=eh).status_code == 404
    created = client.post(
        f"{QH}/sla",
        json={"name": "x", "scope": "dataset", "scope_id": b["dataset_id"],
              "target_type": "check_success", "objective": 0.9, "window": "rolling_7d"},
        headers=eh,
    )
    assert created.status_code == 404, created.text
    assert client.get(sla, headers=admin).json()["objective"] == 0.95  # untouched

    kn = f"{QH}/datasets/{b['dataset_id']}/knowledge"
    assert client.get(kn, headers=eh).status_code == 404
    assert client.put(kn, json={"business_context": "hijacked"}, headers=eh).status_code == 404
    assert client.get(kn, headers=admin).json()["business_context"] != "hijacked"
    # Granted side still works.
    a_kn = f"{QH}/datasets/{world['ids']['A']['dataset_id']}/knowledge"
    assert client.put(a_kn, json={"business_context": "ok"}, headers=eh).status_code == 200
    assert client.get(f"{QH}/sla/{world['ids']['A']['sla_id']}", headers=eh).status_code == 200

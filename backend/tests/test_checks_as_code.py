"""Checks-as-code bundles + plan/apply (#238)."""

import copy
import uuid

import pytest
import yaml

from app import models
from app.core import checks_as_code as cac
from app.db import session_factory

API = "/api/v1/checks-as-code"


def _uid() -> str:
    return uuid.uuid4().hex[:8]


def _conn_ds(client, headers, source_db, *, profile: bool = True) -> tuple[dict, dict]:
    conn = client.post(
        "/api/v1/connections", json={"name": f"cac-{_uid()}", "dsn": source_db}, headers=headers
    ).json()
    ds = client.post(
        "/api/v1/datasets/register",
        json={"connection_id": conn["id"], "tables": [{"table_name": "people"}]},
        headers=headers,
    ).json()[0]
    if profile:  # records the column list used for unknown-column detection
        r = client.post(f"/api/v1/datasets/{ds['id']}/profile", headers=headers)
        assert r.status_code == 200, r.text
    return conn, ds


def _check(client, headers, ds_id, **over) -> dict:
    body = {"dataset_id": ds_id, "check_type": "range", "column_name": "age",
            "params": {"min": 0, "max": 120}, "severity": "warn", "status": "active"}
    body.update(over)
    r = client.post("/api/v1/checks", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


def _export(client, headers, ds_id) -> dict:
    r = client.get(f"{API}/export", params={"dataset_id": ds_id, "format": "json"}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def _plan(client, headers, bundle, prune=False, status=200) -> dict:
    r = client.post(f"{API}/plan", json={"bundle": bundle, "prune": prune}, headers=headers)
    assert r.status_code == status, r.text
    return r.json()


def _apply(client, headers, bundle, plan_hash, prune=False):
    return client.post(
        f"{API}/apply", json={"bundle": bundle, "plan_hash": plan_hash, "prune": prune}, headers=headers
    )


def _ds_checks(ds_id) -> list[models.Check]:
    with session_factory()() as db:
        # Monitor-pack ("system") checks appear after profiling; bundles never manage them.
        rows = db.query(models.Check).filter(
            models.Check.dataset_id == ds_id, models.Check.origin.notin_(cac.MANAGED_ELSEWHERE)
        ).all()
        db.expunge_all()
        return rows


def _versions(ds_id) -> int:
    with session_factory()() as db:
        return (
            db.query(models.CheckVersion)
            .join(models.Check, models.Check.id == models.CheckVersion.check_id)
            .filter(models.Check.dataset_id == ds_id)
            .count()
        )


def _editor(client, admin_headers, conn_id, grant_role, global_role="editor") -> dict:
    email = f"cac-{_uid()}@example.com"
    uid = client.post("/api/v1/auth/users",
                      json={"email": email, "password": "longenough1", "role": global_role},
                      headers=admin_headers).json()["id"]
    if grant_role:
        g = client.post(f"/api/v1/auth/users/{uid}/grants",
                        json={"connection_id": conn_id, "role": grant_role}, headers=admin_headers)
        assert g.status_code == 201, g.text
    tok = client.post("/api/v1/auth/login", json={"email": email, "password": "longenough1"})
    return {"Authorization": f"Bearer {tok.json()['access_token']}"}


def test_export_round_trip_is_empty_plan_yaml_and_json(client, admin_headers, source_db):
    h = admin_headers
    conn, ds = _conn_ds(client, h, source_db)
    _check(client, h, ds["id"])
    _check(client, h, ds["id"], check_type="not_null", column_name="email", params={},
           rationale="emails are required", schedule_kind="cron", schedule_expr="0 * * * *")
    _check(client, h, ds["id"], check_type="custom_sql", column_name=None, name="no future rows",
           params={"sql": "SELECT * FROM people WHERE created_at > '2100-01-01'"})
    bundle = _export(client, h, ds["id"])
    assert bundle["version"] == 1 and len(bundle["datasets"]) == 1
    entry = bundle["datasets"][0]
    assert entry["connection"] == conn["name"] and entry["table"] == "people"
    assert [c["name"] for c in entry["checks"]] == sorted(c["name"] for c in entry["checks"])

    # Deterministic: exporting twice yields byte-identical YAML.
    y1 = client.get(f"{API}/export", params={"dataset_id": ds["id"]}, headers=h)
    y2 = client.get(f"{API}/export", params={"dataset_id": ds["id"]}, headers=h)
    assert y1.status_code == 200 and y1.text == y2.text
    assert y1.headers["content-type"].startswith("application/yaml")
    assert 'sql: "SELECT * FROM people WHERE created_at > \'2100-01-01\'"' in y1.text
    assert yaml.safe_load(y1.text) == bundle  # YAML and JSON are the same bundle

    for b in (bundle, y1.text):
        plan = _plan(client, h, b)
        assert plan["summary"] == {"creates": 0, "updates": 0, "deletes": 0}, plan
        assert plan["errors"] == []
    # Egress: no DSN, no source row values.
    assert source_db not in y1.text and "@example.com" not in y1.text


def test_param_drift_update_create_and_apply(client, admin_headers, source_db):
    h = admin_headers
    _, ds = _conn_ds(client, h, source_db)
    live = _check(client, h, ds["id"])
    bundle = _export(client, h, ds["id"])
    checks = bundle["datasets"][0]["checks"]
    checks[0]["params"]["max"] = 150
    checks[0]["severity"] = "error"
    checks.append({"name": "email present", "type": "not_null", "column": "email"})
    plan = _plan(client, h, bundle)
    assert plan["errors"] == []
    assert plan["summary"] == {"creates": 1, "updates": 1, "deletes": 0}
    upd = plan["updates"][0]
    assert upd["check_id"] == live["id"] and upd["rename"] is False
    assert upd["changes"]["params.max"] == {"before": 120, "after": 150}
    assert upd["changes"]["severity"] == {"before": "warn", "after": "error"}
    v_before = _versions(ds["id"])

    r = _apply(client, h, bundle, plan["plan_hash"])
    assert r.status_code == 200, r.text
    assert r.json()["applied"] == {"creates": 1, "updates": 1, "deletes": 0}
    rows = {c.name: c for c in _ds_checks(ds["id"])}
    assert rows[live["name"]].params["max"] == 150 and rows[live["name"]].severity == "error"
    created = rows["email present"]
    assert created.origin == "code" and created.status == "active"
    assert _versions(ds["id"]) == v_before + 2  # v2 of the edit + v1 of the create
    with session_factory()() as db:
        actions = {a for (a,) in db.query(models.AuditEntry.action).filter(
            models.AuditEntry.action.in_(["check.update", "check.create", "checks_as_code.apply"]),
            models.AuditEntry.entity_id.in_([live["id"], created.id]) | models.AuditEntry.entity_id.is_(None),
        ).all()}
        assert {"check.update", "check.create", "checks_as_code.apply"} <= actions
    # Now converged: re-plan is empty.
    assert _plan(client, h, bundle)["summary"] == {"creates": 0, "updates": 0, "deletes": 0}


def test_errors_are_path_qualified_and_apply_writes_nothing(client, admin_headers, source_db):
    h = admin_headers
    conn, ds = _conn_ds(client, h, source_db)
    _check(client, h, ds["id"])
    bundle = _export(client, h, ds["id"])
    good = {"name": "fine", "type": "not_null", "column": "email"}
    bundle["datasets"][0]["checks"] += [
        good,
        {"name": "t", "type": "no_such_type"},
        {"name": "c", "type": "not_null", "column": "nope"},
        {"name": "p", "type": "regex_match", "column": "email", "params": {"pattern": "("}},
    ]
    bundle["datasets"].append({"connection": f"missing-{_uid()}", "table": "people", "checks": []})
    bundle["datasets"].append({"connection": conn["name"], "table": "nope", "checks": []})
    plan = _plan(client, h, bundle)
    paths = {e["path"] for e in plan["errors"]}
    assert {
        "datasets[0].checks[2].type", "datasets[0].checks[3].column",
        "datasets[0].checks[4].params", "datasets[1].connection", "datasets[2].table",
    } <= paths, plan["errors"]
    count = len(_ds_checks(ds["id"]))
    r = _apply(client, h, bundle, plan["plan_hash"])
    assert r.status_code == 422 and r.json()["detail"]["errors"]
    assert len(_ds_checks(ds["id"])) == count  # the valid entry was NOT applied either

    # Shape errors are 422 with paths, before any planning.
    bad = copy.deepcopy(bundle)
    bad["datasets"][0]["checks"][0]["severity"] = "fatal"
    bad["extra"] = 1
    r = client.post(f"{API}/plan", json={"bundle": bad}, headers=h)
    assert r.status_code == 422
    assert {"datasets[0].checks[0].severity", "extra"} <= {e["path"] for e in r.json()["detail"]["errors"]}
    r = client.post(f"{API}/plan", json={"bundle": "version: 2\ndatasets: []"}, headers=h)
    assert r.status_code == 422
    r = client.post(f"{API}/plan", json={"bundle": "a: &x [1]\nb: *x"}, headers=h)
    assert r.status_code == 422  # YAML aliases refused


def test_apply_rolls_back_on_mid_apply_failure(client, admin_headers, source_db, monkeypatch):
    h = admin_headers
    conn, ds = _conn_ds(client, h, source_db)
    bundle = {"version": 1, "datasets": [{"connection": conn["name"], "table": "people",
                                          "checks": [{"name": "a", "type": "not_null", "column": "email"},
                                                     {"name": "b", "type": "not_null", "column": "age"}]}]}
    plan = _plan(client, h, bundle)
    assert plan["summary"]["creates"] == 2 and not plan["errors"]
    real = cac.check_authoring.create_check
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("boom")
        return real(*a, **kw)

    monkeypatch.setattr(cac.check_authoring, "create_check", flaky)
    r = _apply(client, h, bundle, plan["plan_hash"])
    assert r.status_code == 422, r.text
    assert calls["n"] == 2
    assert _ds_checks(ds["id"]) == []  # first create rolled back too


def test_rename_detection_and_prune(client, admin_headers, source_db):
    h = admin_headers
    _, ds = _conn_ds(client, h, source_db)
    kept = _check(client, h, ds["id"])
    gone = _check(client, h, ds["id"], check_type="unique", column_name="id", params={})
    bundle = _export(client, h, ds["id"])
    checks = bundle["datasets"][0]["checks"]
    checks[:] = [c for c in checks if c["name"] != gone["name"]]
    checks[0]["name"] = "age within human range"  # same (type, column) -> rename
    plan = _plan(client, h, bundle)
    assert plan["summary"] == {"creates": 0, "updates": 1, "deletes": 0}  # no prune: untouched
    upd = plan["updates"][0]
    assert upd["rename"] is True and upd["previous_name"] == kept["name"] and upd["check_id"] == kept["id"]

    pruned = _plan(client, h, bundle, prune=True)
    assert pruned["summary"] == {"creates": 0, "updates": 1, "deletes": 1}
    assert pruned["deletes"][0]["check_id"] == gone["id"]
    assert pruned["plan_hash"] != plan["plan_hash"]
    r = _apply(client, h, bundle, pruned["plan_hash"], prune=True)
    assert r.status_code == 200, r.text
    rows = {c.id: c for c in _ds_checks(ds["id"])}
    assert rows[gone["id"]].status == "archived"  # archived, row still present
    assert rows[kept["id"]].name == "age within human range"


def test_stale_plan_is_409_with_zero_writes(client, admin_headers, source_db):
    h = admin_headers
    _, ds = _conn_ds(client, h, source_db)
    live = _check(client, h, ds["id"])
    bundle = _export(client, h, ds["id"])
    bundle["datasets"][0]["checks"][0]["severity"] = "info"
    plan = _plan(client, h, bundle)
    assert plan["summary"]["updates"] == 1
    # Someone edits the check in the UI after the plan was reviewed.
    r = client.patch(f"/api/v1/checks/{live['id']}", json={"params": {"min": 1, "max": 120}}, headers=h)
    assert r.status_code == 200
    versions = _versions(ds["id"])
    r = _apply(client, h, bundle, plan["plan_hash"])
    assert r.status_code == 409, r.text
    row = _ds_checks(ds["id"])[0]
    assert row.severity == "warn" and _versions(ds["id"]) == versions
    # A bogus hash is equally refused.
    assert _apply(client, h, bundle, "0" * 64).status_code == 409


def test_roles_and_cross_connection_scoping(client, admin_headers, source_db):
    h = admin_headers
    conn_a, ds_a = _conn_ds(client, h, source_db, profile=False)
    conn_b, ds_b = _conn_ds(client, h, source_db, profile=False)
    _check(client, h, ds_a["id"])
    _check(client, h, ds_b["id"])
    bundle = {"version": 1, "datasets": [
        {"connection": conn_a["name"], "table": "people",
         "checks": [{"name": "x", "type": "not_null", "column": "email"}]},
    ]}
    # Viewer: forbidden outright.
    viewer = _editor(client, h, conn_a["id"], None, global_role="viewer")
    assert client.post(f"{API}/plan", json={"bundle": bundle}, headers=viewer).status_code == 403
    assert _apply(client, viewer, bundle, "0" * 64).status_code == 403

    # Editor granted only on A: B's checks are invisible in export, and a bundle
    # entry for B reads exactly like a nonexistent connection; apply refuses it.
    ed_a = _editor(client, h, conn_a["id"], "editor")
    exported = client.get(f"{API}/export", params={"format": "json"}, headers=ed_a).json()
    assert {d["connection"] for d in exported["datasets"]} == {conn_a["name"]}
    cross = copy.deepcopy(bundle)
    cross["datasets"].append({"connection": conn_b["name"], "table": "people",
                              "checks": [{"name": "y", "type": "not_null", "column": "email"}]})
    plan = _plan(client, ed_a, cross)
    errs = [e for e in plan["errors"] if e["path"] == "datasets[1].connection"]
    missing = _plan(client, ed_a, {"version": 1, "datasets": [
        {"connection": f"missing-{_uid()}", "table": "people", "checks": []}]})
    assert errs and errs[0]["message"].replace(conn_b["name"], "N") == \
        missing["errors"][0]["message"].replace(missing["errors"][0]["message"].split("'")[1], "N")
    before_b = len(_ds_checks(ds_b["id"]))
    assert _apply(client, ed_a, cross, plan["plan_hash"]).status_code == 422
    assert len(_ds_checks(ds_b["id"])) == before_b and len(_ds_checks(ds_a["id"])) == 1

    # Editor with only a VIEWER grant on A: may plan (read-only), may not apply.
    ed_view = _editor(client, h, conn_a["id"], "viewer")
    p = _plan(client, ed_view, bundle)
    assert p["errors"] == [] and p["summary"]["creates"] == 1
    assert _apply(client, ed_view, bundle, p["plan_hash"]).status_code == 403
    assert len(_ds_checks(ds_a["id"])) == 1


def test_scoped_service_token_can_plan_and_apply(client, admin_headers, source_db):
    h = admin_headers
    conn_a, ds_a = _conn_ds(client, h, source_db, profile=False)
    conn_b, _ = _conn_ds(client, h, source_db, profile=False)
    tok = client.post("/api/v1/tokens", headers=h, json={
        "name": f"ci-{_uid()}", "role": "editor", "connection_scope": [conn_a["id"]]})
    assert tok.status_code == 201, tok.text
    th = {"Authorization": f"Bearer {tok.json()['token']}"}
    bundle = {"version": 1, "datasets": [{"connection": conn_a["name"], "table": "people",
                                          "checks": [{"name": "ci", "type": "not_null", "column": "id"}]}]}
    plan = _plan(client, th, bundle)
    assert plan["summary"]["creates"] == 1
    r = _apply(client, th, bundle, plan["plan_hash"])
    assert r.status_code == 200, r.text
    assert [c.origin for c in _ds_checks(ds_a["id"])] == ["code"]
    out = client.get(f"{API}/export", params={"format": "json"}, headers=th).json()
    assert {d["connection"] for d in out["datasets"]} == {conn_a["name"]}
    other = {"version": 1, "datasets": [{"connection": conn_b["name"], "table": "people", "checks": []}]}
    assert _plan(client, th, other)["errors"][0]["path"] == "datasets[0].connection"


def test_pii_column_rationale_is_not_exported(client, admin_headers, source_db):
    h = admin_headers
    _, ds = _conn_ds(client, h, source_db, profile=False)
    _check(client, h, ds["id"], check_type="not_null", column_name="email", params={},
           rationale="saw user9@example.com twice")
    with session_factory()() as db:
        db.add(models.TableKnowledge(dataset_id=ds["id"], pii_columns=["email"]))
        db.commit()
    text = client.get(f"{API}/export", params={"dataset_id": ds["id"]}, headers=h).text
    assert "example.com" not in text and "rationale" not in text
    # Absent rationale is "unmanaged": still a zero-diff round trip.
    assert _plan(client, h, text)["summary"] == {"creates": 0, "updates": 0, "deletes": 0}


@pytest.mark.parametrize("text", ["- 1", "version: 1\ndatasets:\n  - {connection: c, table: t, oops: 1}"])
def test_parse_bundle_rejects_bad_shapes(text):
    with pytest.raises(cac.BundleError) as exc:
        cac.parse_bundle(text)
    assert exc.value.errors

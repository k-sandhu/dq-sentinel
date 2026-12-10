"""Configurable per-check thresholds: warn/fail band + ratio mode (#199)."""

import uuid
from types import SimpleNamespace

import pytest

from app.core.check_types import CHECK_TYPES, CheckResult, validate_check
from app.core.runner import _status_for, run_check
from app.core.thresholds import Thresholds, compute_status, resolve_thresholds
from app.db import init_db, session_factory
from app.models import Check, Connection, Dataset, DatasetMonitorPack
from tests.conftest import NULL_EMAILS, SOURCE_ROWS


def _legacy_status_for(check, result) -> str:
    """Verbatim copy of runner._status_for before #199 — the back-compat oracle."""
    tolerance = int(check.params.get("tolerance", 0) or 0)
    if result.violation_count <= tolerance:
        return "pass"
    return {"info": "warn", "warn": "warn", "error": "fail"}.get(check.severity, "fail")


def _res(violations: int, rows: int | None = 100) -> CheckResult:
    return CheckResult(violation_count=violations, rows_evaluated=rows)


# ---- back-compat --------------------------------------------------------------


@pytest.mark.parametrize("severity", ["info", "warn", "error", "bogus"])
@pytest.mark.parametrize(
    "params", [{}, {"tolerance": 0}, {"tolerance": 3}, {"tolerance": None}, {"tolerance": "2"}, {"min": 1}]
)
@pytest.mark.parametrize("violations", [0, 1, 2, 3, 4, 50])
@pytest.mark.parametrize("rows", [None, 0, 10, 1000])
def test_threshold_less_and_tolerance_only_checks_keep_identical_status(severity, params, violations, rows):
    check = SimpleNamespace(params=params, severity=severity)
    result = _res(violations, rows)
    assert _status_for(check, result) == _legacy_status_for(check, result)


# ---- count band ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("violations", "expected"),
    [(0, "pass"), (5, "pass"), (6, "warn"), (10, "warn"), (11, "fail"), (1000, "fail")],
)
def test_count_band_boundaries(violations, expected):
    t = Thresholds(mode="count", warn_at=5, fail_at=10)
    # warn_at is inclusive for pass, fail_at inclusive for warn.
    assert compute_status(_res(violations), t, "error") == expected


def test_above_fail_respects_severity_mapping():
    t = Thresholds(mode="count", warn_at=1, fail_at=2)
    assert compute_status(_res(3), t, "error") == "fail"
    assert compute_status(_res(3), t, "warn") == "warn"
    assert compute_status(_res(3), t, "info") == "warn"


def test_fail_at_without_warn_at_is_a_plain_tolerance():
    t = resolve_thresholds({"fail_at": 4})
    assert t.warn_at is None
    assert compute_status(_res(4), t, "error") == "pass"
    assert compute_status(_res(5), t, "error") == "fail"


# ---- ratio mode ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("violations", "expected"),
    [(0, "pass"), (1, "pass"), (2, "warn"), (5, "warn"), (6, "fail")],
)
def test_ratio_band_uses_violations_over_rows(violations, expected):
    t = resolve_thresholds({"threshold_mode": "ratio", "warn_at": 0.01, "fail_at": 0.05})
    assert compute_status(_res(violations, rows=100), t, "error") == expected


def test_ratio_zero_and_missing_rows_never_divide_by_zero():
    t = resolve_thresholds({"threshold_mode": "ratio", "fail_at": 0.5})
    assert t.basis(_res(0, rows=0)) == 0
    assert compute_status(_res(0, rows=0), t, "error") == "pass"
    # rows_evaluated unknown -> denominator 1 (conservative: basis == count).
    assert t.basis(_res(3, rows=None)) == 3
    assert compute_status(_res(3, rows=None), t, "error") == "fail"


def test_ratio_mode_ignores_count_tolerance():
    t = resolve_thresholds({"threshold_mode": "ratio", "tolerance": 50, "fail_at": 0.1})
    assert t.fail_at == 0.1
    assert compute_status(_res(20, rows=100), t, "error") == "fail"


# ---- precedence -----------------------------------------------------------------


def test_precedence_check_then_pack_then_settings():
    settings = SimpleNamespace(default_tolerance=7, default_fail_ratio=None, default_warn_ratio=None)
    pack = {"sensitivity": {"drift_threshold": 0.2, "threshold_mode": "ratio", "fail_at": 0.2}}

    t = resolve_thresholds({"fail_at": 3}, pack, settings)
    assert (t.source, t.mode, t.fail_at) == ("check", "count", 3)

    t = resolve_thresholds({"min": 1}, pack, settings)
    assert (t.source, t.mode, t.fail_at) == ("monitor_pack", "ratio", 0.2)

    # Monitor-only sensitivity keys (default pack config) don't count as thresholds.
    t = resolve_thresholds({}, {"sensitivity": {"drift_threshold": 0.2}}, settings)
    assert (t.source, t.mode, t.fail_at) == ("default", "count", 7)

    ratio_settings = SimpleNamespace(default_tolerance=0, default_fail_ratio=0.1, default_warn_ratio=0.02)
    t = resolve_thresholds({}, None, ratio_settings)
    assert (t.source, t.mode, t.warn_at, t.fail_at) == ("default", "ratio", 0.02, 0.1)


# ---- validation -------------------------------------------------------------------


def test_threshold_params_are_declared_on_every_check_type():
    from app.core.thresholds import SELF_JUDGED_TYPES

    for ct in CHECK_TYPES.values():
        names = [p["name"] for p in ct.params]
        if ct.key in SELF_JUDGED_TYPES:
            # Recon (#230) owns gap-based warn_at/fail_at/threshold_mode; the generic
            # band must not be appended on top (duplicate names, different meaning).
            assert len(names) == len(set(names)), ct.key
            continue
        assert {"tolerance", "threshold_mode", "warn_at", "fail_at"} <= set(names), ct.key


def test_self_judged_recon_types_get_the_neutral_band():
    """A recon gap above its own fail_at must stay a failure: the generic band is
    never resolved from recon's gap thresholds (integration bug #230 x #199)."""
    from types import SimpleNamespace

    from app.core.thresholds import SELF_JUDGED_TYPES, thresholds_for_check

    for key in SELF_JUDGED_TYPES:
        chk = SimpleNamespace(check_type=key, params={"warn_at": 5, "fail_at": 10}, dataset_id=-1)
        band = thresholds_for_check(None, chk)
        assert band.warn_at is None and band.fail_at == 0


def test_validate_check_keeps_and_normalizes_threshold_params():
    out = validate_check(
        "not_null", "email", {"threshold_mode": "RATIO", "warn_at": "0.01", "fail_at": 0.05, "junk": 1}
    )
    assert out == {"threshold_mode": "ratio", "warn_at": 0.01, "fail_at": 0.05}
    assert validate_check("not_null", "email", {"tolerance": 3}) == {"tolerance": 3}


@pytest.mark.parametrize(
    "params",
    [
        {"threshold_mode": "percent"},
        {"fail_at": "lots"},
        {"fail_at": True},
        {"fail_at": -1},
        {"warn_at": 5, "fail_at": 2},
        {"warn_at": 2},  # no fail threshold to sit under
        {"threshold_mode": "ratio", "fail_at": 1.5},
        {"threshold_mode": "ratio", "warn_at": 0.2, "fail_at": 0.1},
        {"tolerance": 3, "fail_at": 4},
    ],
)
def test_invalid_threshold_configs_rejected(params):
    with pytest.raises(ValueError):
        validate_check("not_null", "email", params)


def test_invalid_threshold_config_is_422_over_api(client, admin_headers, source_db):
    h = admin_headers
    conn = client.post(
        "/api/v1/connections", json={"name": f"thr-{uuid.uuid4().hex}", "dsn": source_db}, headers=h
    ).json()
    ds = client.post(
        "/api/v1/datasets/register",
        json={"connection_id": conn["id"], "tables": [{"table_name": "people"}]},
        headers=h,
    ).json()[0]
    body = {"dataset_id": ds["id"], "check_type": "not_null", "column_name": "email", "severity": "error"}
    resp = client.post("/api/v1/checks", json={**body, "params": {"warn_at": 9, "fail_at": 3}}, headers=h)
    assert resp.status_code == 422, resp.text

    resp = client.post(
        "/api/v1/checks",
        json={**body, "params": {"threshold_mode": "ratio", "warn_at": 0.01, "fail_at": 0.5}},
        headers=h,
    )
    assert resp.status_code == 201, resp.text
    check = resp.json()
    assert check["params"] == {"threshold_mode": "ratio", "warn_at": 0.01, "fail_at": 0.5}

    resp = client.patch(f"/api/v1/checks/{check['id']}", json={"params": {"threshold_mode": "x"}}, headers=h)
    assert resp.status_code == 422, resp.text

    # 5 NULL emails / 200 rows = 0.025 -> inside the warn band.
    run = client.post(f"/api/v1/checks/{check['id']}/run", headers=h).json()
    assert run["status"] == "warn"
    eff = run["metrics"]["effective_threshold"]
    assert eff == {
        "threshold_mode": "ratio",
        "warn_at": 0.01,
        "fail_at": 0.5,
        "threshold_source": "check",
        "basis": NULL_EMAILS / SOURCE_ROWS,
    }


# ---- run path ---------------------------------------------------------------------


def _check(db, source_db, params, severity="error"):
    conn = Connection(name=f"thr-{uuid.uuid4().hex}", kind="sqlite", dsn=source_db)
    db.add(conn)
    db.flush()
    ds = Dataset(connection_id=conn.id, table_name="people", display_name="people")
    db.add(ds)
    db.flush()
    check = Check(
        dataset_id=ds.id, name="thr", check_type="not_null", column_name="email",
        severity=severity, status="active", params=params,
    )
    db.add(check)
    db.commit()
    db.refresh(check)
    return check


def test_run_records_effective_threshold_and_uses_monitor_pack_default(source_db):
    init_db()
    with session_factory()() as db:
        legacy = _check(db, source_db, {})
        run = run_check(db, legacy)
        assert run.status == "fail"  # 5 NULLs, tolerance 0 — exactly today's verdict
        assert run.metrics["effective_threshold"] == {
            "threshold_mode": "count", "fail_at": 0, "warn_at": None,
            "threshold_source": "default", "basis": NULL_EMAILS,
        }

        packed = _check(db, source_db, {})
        db.add(
            DatasetMonitorPack(
                dataset_id=packed.dataset_id,
                config={"sensitivity": {"threshold_mode": "ratio", "warn_at": 0.01, "fail_at": 0.05}},
            )
        )
        db.commit()
        run = run_check(db, packed)
        assert run.status == "warn"
        assert run.metrics["effective_threshold"]["threshold_source"] == "monitor_pack"

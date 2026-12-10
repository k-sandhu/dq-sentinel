"""Reconciliation check family (#230): cross-connection row-count + aggregate compare.

Two separate SQLite source files per test (tmp_path), registered as two connections
through the API. Connection names are globally unique (shared session app DB).
"""

import sqlite3
from uuid import uuid4

import pytest

from app.connectors.sa import Connector, dispose_connection
from app.db import session_factory
from app.models import ExceptionRecord

API = "/api/v1"


def _seed(path, rows: list[tuple[int, float, float]]) -> str:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE positions (id INTEGER PRIMARY KEY, quantity REAL, price REAL)")
    con.executemany("INSERT INTO positions VALUES (?,?,?)", rows)
    con.commit()
    con.close()
    return f"sqlite:///{path.as_posix()}"


def _rows(n: int, qty: float = 10.0, price: float = 2.0) -> list[tuple[int, float, float]]:
    return [(i, qty, price) for i in range(1, n + 1)]


def _connection(client, h, dsn: str) -> dict:
    r = client.post(f"{API}/connections", json={"name": f"recon-{uuid4().hex[:8]}", "dsn": dsn}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def _dataset(client, h, conn_id: int) -> dict:
    r = client.post(
        f"{API}/datasets/register",
        json={"connection_id": conn_id, "tables": [{"table_name": "positions"}]},
        headers=h,
    )
    assert r.status_code == 201, r.text
    return r.json()[0]


@pytest.fixture
def pair(client, admin_headers, tmp_path):
    """factory(rows_a, rows_b) -> (dataset_a, connection_b, dsn_path_b)."""

    def make(rows_a, rows_b):
        tag = uuid4().hex[:8]
        pa, pb = tmp_path / f"a-{tag}.sqlite", tmp_path / f"b-{tag}.sqlite"
        ca = _connection(client, admin_headers, _seed(pa, rows_a))
        cb = _connection(client, admin_headers, _seed(pb, rows_b))
        return _dataset(client, admin_headers, ca["id"]), cb, pb

    return make


def _create(client, h, ds_id, check_type, params, expect=201):
    r = client.post(
        f"{API}/checks",
        json={"dataset_id": ds_id, "check_type": check_type, "params": params, "schedule_expr": None},
        headers=h,
    )
    assert r.status_code == expect, r.text
    return r.json()


def _run(client, h, check_id, expect=200):
    r = client.post(f"{API}/checks/{check_id}/run", headers=h)
    assert r.status_code == expect, r.text
    return r.json()


def _exceptions(check_id: int) -> list[ExceptionRecord]:
    with session_factory()() as db:
        return db.query(ExceptionRecord).filter(ExceptionRecord.check_id == check_id).all()


# ---------------------------------------------------------------- recon_row_count
def test_equal_counts_pass_with_two_sided_metrics(client, admin_headers, pair):
    ds, cb, _ = pair(_rows(50), _rows(50))
    chk = _create(client, admin_headers, ds["id"], "recon_row_count",
                  {"counterpart_connection_id": cb["id"], "counterpart_table": "positions", "fail_at": 0})
    run = _run(client, admin_headers, chk["id"])
    assert run["status"] == "pass", run
    m = run["metrics"]
    assert (m["count_a"], m["count_b"], m["delta"], m["band"]) == (50, 50, 0, "pass")
    assert "duration_a_ms" in m and "duration_b_ms" in m
    assert m["counterpart_connection_id"] == cb["id"]


def test_count_gap_at_fail_at_fails_with_one_synthetic_exception(client, admin_headers, pair):
    ds, cb, _ = pair(_rows(100), _rows(90))
    chk = _create(client, admin_headers, ds["id"], "recon_row_count",
                  {"counterpart_connection_id": cb["id"], "counterpart_table": "positions", "fail_at": 10})
    run = _run(client, admin_headers, chk["id"])
    assert run["status"] == "fail"
    assert run["violation_count"] == 1
    excs = _exceptions(chk["id"])
    assert len(excs) == 1
    assert excs[0].row_data == {"measure": "row_count", "a": 100, "b": 90, "delta": 10, "pct": 10}


def test_warn_band_passes_without_exceptions(client, admin_headers, pair):
    ds, cb, _ = pair(_rows(100), _rows(95))
    chk = _create(client, admin_headers, ds["id"], "recon_row_count",
                  {"counterpart_connection_id": cb["id"], "counterpart_table": "positions",
                   "warn_at": 3, "fail_at": 10})
    run = _run(client, admin_headers, chk["id"])
    assert run["status"] == "pass"
    assert run["violation_count"] == 0
    assert run["metrics"]["band"] == "warn"
    assert "Near miss" in run["metrics"]["detail"]
    assert _exceptions(chk["id"]) == []


def test_ratio_mode_math(client, admin_headers, pair):
    ds, cb, _ = pair(_rows(98), _rows(100))
    ok = _create(client, admin_headers, ds["id"], "recon_row_count",
                 {"counterpart_connection_id": cb["id"], "counterpart_table": "positions",
                  "threshold_mode": "ratio", "fail_at": 0.05})
    assert _run(client, admin_headers, ok["id"])["status"] == "pass"  # 2/98 ~ 2% < 5%

    ds2, cb2, _ = pair(_rows(90), _rows(100))
    bad = _create(client, admin_headers, ds2["id"], "recon_row_count",
                  {"counterpart_connection_id": cb2["id"], "counterpart_table": "positions",
                   "threshold_mode": "ratio", "fail_at": 0.05})
    run = _run(client, admin_headers, bad["id"])  # 10/90 ~ 11% >= 5%
    assert run["status"] == "fail" and run["metrics"]["band"] == "fail"


def test_counterpart_sql_source(client, admin_headers, pair):
    ds, cb, _ = pair(_rows(40), _rows(60))
    chk = _create(client, admin_headers, ds["id"], "recon_row_count",
                  {"counterpart_connection_id": cb["id"],
                   "counterpart_sql": "SELECT * FROM positions WHERE id <= 40", "fail_at": 0})
    run = _run(client, admin_headers, chk["id"])
    assert run["status"] == "pass", run
    assert run["metrics"]["count_b"] == 40


def test_row_count_never_fetches_rows(client, admin_headers, pair, monkeypatch):
    ds, cb, _ = pair(_rows(20), _rows(25))
    chk = _create(client, admin_headers, ds["id"], "recon_row_count",
                  {"counterpart_connection_id": cb["id"], "counterpart_table": "positions", "fail_at": 1})

    def boom(self, *a, **k):
        raise AssertionError("recon_row_count must only use scalar()")

    monkeypatch.setattr(Connector, "run_select", boom)
    monkeypatch.setattr(Connector, "fetch_df", boom)
    run = _run(client, admin_headers, chk["id"])
    assert run["status"] == "fail", run  # 20 vs 25, computed via scalar() only
    assert run["metrics"]["count_b"] == 25


# ---------------------------------------------------------------- recon_aggregate
def test_aggregate_within_tolerance_pct_passes(client, admin_headers, pair):
    # sum(quantity): 1000 vs 1000.5 -> 0.05% < 0.1%
    rows_b = _rows(100)
    rows_b[0] = (1, 10.5, 2.0)
    ds, cb, _ = pair(_rows(100), rows_b)
    chk = _create(client, admin_headers, ds["id"], "recon_aggregate",
                  {"counterpart_connection_id": cb["id"], "counterpart_table": "positions",
                   "aggregates": [{"column": "quantity", "agg": "sum", "tolerance_pct": 0.1}]})
    run = _run(client, admin_headers, chk["id"])
    assert run["status"] == "pass", run
    (measure,) = run["metrics"]["measures"]
    assert measure["a"] == 1000 and measure["b"] == 1000.5 and measure["ok"] is True


def test_aggregate_two_of_three_out(client, admin_headers, pair):
    rows_b = _rows(100, qty=11.0, price=2.0)  # sum(quantity) off by 100; max(price) equal
    rows_b.append((101, 11.0, 2.0))  # count_distinct(id) off by 1
    ds, cb, _ = pair(_rows(100), rows_b)
    chk = _create(client, admin_headers, ds["id"], "recon_aggregate",
                  {"counterpart_connection_id": cb["id"], "counterpart_table": "positions",
                   "aggregates": [
                       {"column": "quantity", "agg": "sum", "tolerance_abs": 5},
                       {"column": "price", "agg": "max", "tolerance_abs": 0},
                       {"column": "id", "agg": "count_distinct", "tolerance_pct": 0.5},
                   ]})
    run = _run(client, admin_headers, chk["id"])
    assert run["status"] == "fail"
    assert run["violation_count"] == 2
    excs = sorted(_exceptions(chk["id"]), key=lambda e: e.row_data["measure"])
    assert [e.row_data["measure"] for e in excs] == ["count_distinct(id)", "sum(quantity)"]
    by = {e.row_data["measure"]: e for e in excs}
    assert by["sum(quantity)"].row_data == {"measure": "sum(quantity)", "a": 1000, "b": 1111,
                                            "delta": 111, "pct": 11.1}
    assert "exceeds tolerance_abs 5" in by["sum(quantity)"].reason
    assert "exceeds tolerance_pct 0.5" in by["count_distinct(id)"].reason


# ---------------------------------------------------------------- authoring 422s
@pytest.mark.parametrize(
    "check_type,extra",
    [
        ("recon_row_count", {"fail_at": 1}),  # neither table nor sql
        ("recon_row_count", {"fail_at": 1, "counterpart_table": "positions",
                             "counterpart_sql": "SELECT 1"}),  # both
        ("recon_row_count", {"fail_at": 1, "counterpart_sql": "DELETE FROM positions"}),
        ("recon_row_count", {"fail_at": 5, "warn_at": 5, "counterpart_table": "positions"}),
        ("recon_row_count", {"fail_at": 5, "threshold_mode": "pct", "counterpart_table": "positions"}),
        ("recon_aggregate", {"counterpart_table": "positions", "aggregates": []}),
        ("recon_aggregate", {"counterpart_table": "positions",
                             "aggregates": [{"column": "quantity", "agg": "median", "tolerance_abs": 1}]}),
        ("recon_aggregate", {"counterpart_table": "positions",
                             "aggregates": [{"column": "quantity", "agg": "sum"}]}),  # no tolerance
    ],
)
def test_authoring_rejects_bad_definitions(client, admin_headers, pair, check_type, extra):
    ds, cb, _ = pair(_rows(3), _rows(3))
    _create(client, admin_headers, ds["id"], check_type,
            {"counterpart_connection_id": cb["id"], **extra}, expect=422)


# ---------------------------------------------------------------- grants
def _editor(client, admin_headers) -> dict:
    email = f"recon-{uuid4().hex[:8]}@x.com"
    u = client.post(f"{API}/auth/users",
                    json={"email": email, "name": "R", "password": "password1", "role": "editor"},
                    headers=admin_headers)
    assert u.status_code in (200, 201), u.text
    tok = client.post(f"{API}/auth/login", json={"email": email, "password": "password1"}).json()
    return {"id": u.json()["id"], "headers": {"Authorization": f"Bearer {tok['access_token']}"}}


def _grant(client, admin_headers, user_id, conn_id):
    r = client.post(f"{API}/auth/users/{user_id}/grants",
                    json={"connection_id": conn_id, "role": "editor"}, headers=admin_headers)
    assert r.status_code in (200, 201), r.text


def test_counterpart_grants_enforced_with_404(client, admin_headers, pair):
    ds, cb, _ = pair(_rows(5), _rows(5))
    params = {"counterpart_connection_id": cb["id"], "counterpart_table": "positions", "fail_at": 0}
    ed = _editor(client, admin_headers)
    _grant(client, admin_headers, ed["id"], ds["connection_id"])  # primary only
    # Author granted only on the primary -> counterpart reads as not found.
    _create(client, ed["headers"], ds["id"], "recon_row_count", params, expect=404)
    # Unknown counterpart id reads the same for the admin (no existence leak).
    _create(client, admin_headers, ds["id"], "recon_row_count",
            {**params, "counterpart_connection_id": 10_000_000}, expect=404)
    # Granted admin path succeeds; the ungranted editor can't run it.
    chk = _create(client, admin_headers, ds["id"], "recon_row_count", params)
    _run(client, ed["headers"], chk["id"], expect=404)
    _grant(client, admin_headers, ed["id"], cb["id"])
    assert _run(client, ed["headers"], chk["id"])["status"] == "pass"


# ---------------------------------------------------------------- failure honesty
def test_unreachable_counterpart_errors_not_fails(client, admin_headers, pair):
    ds, cb, pb = pair(_rows(5), _rows(7))
    chk = _create(client, admin_headers, ds["id"], "recon_row_count",
                  {"counterpart_connection_id": cb["id"], "counterpart_table": "positions", "fail_at": 1})
    dispose_connection(cb["id"])  # release any pooled handle so Windows can delete the file
    pb.unlink()
    run = _run(client, admin_headers, chk["id"])
    assert run["status"] == "error", run
    assert "unable to open database file" in run["error_message"], run["error_message"]
    assert _exceptions(chk["id"]) == []


def test_missing_counterpart_column_errors(client, admin_headers, pair):
    ds, cb, _ = pair(_rows(5), _rows(5))
    chk = _create(client, admin_headers, ds["id"], "recon_aggregate",
                  {"counterpart_connection_id": cb["id"], "counterpart_table": "positions",
                   "aggregates": [{"column": "quantity", "agg": "sum", "counterpart_column": "nope",
                                   "tolerance_abs": 0}]})
    run = _run(client, admin_headers, chk["id"])
    assert run["status"] == "error", run
    assert "nope" in run["error_message"], run["error_message"]
    assert _exceptions(chk["id"]) == []


def test_deleted_counterpart_connection_errors(client, admin_headers, pair):
    """ReconConfigError path: the counterpart row is gone at run time (deleted after
    authoring). Manual run-now reads it as 404 (missing == ungranted, #72); the
    scheduled (system) run finishes status='error' — never a false pass/fail."""
    from app.core.runner import run_check
    from app.models import Check

    ds, cb, _ = pair(_rows(5), _rows(9))
    chk = _create(client, admin_headers, ds["id"], "recon_row_count",
                  {"counterpart_connection_id": cb["id"], "counterpart_table": "positions", "fail_at": 1})
    assert client.delete(f"{API}/connections/{cb['id']}", headers=admin_headers).status_code in (200, 204)
    _run(client, admin_headers, chk["id"], expect=404)
    with session_factory()() as db:
        run = run_check(db, db.get(Check, chk["id"]), triggered_by="schedule")
        assert run.status == "error"
        assert f"Counterpart connection {cb['id']} not found" in run.error_message
    assert _exceptions(chk["id"]) == []

"""Query-count regression guards for the hot list endpoints (perf).

The /runs list used to issue one exceptions COUNT per row plus lazy check/
dataset loads — a 100-row page cost ~300 queries. These tests pin the per-page
query budget so an accidental N+1 reintroduction fails loudly. Budgets are
deliberately loose (auth + grant scoping add a few statements per request);
the point is the order of magnitude, not the exact number.
"""

from contextlib import contextmanager

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine

from app.db import session_factory
from app.models import ExceptionRecord, utcnow


@contextmanager
def count_statements():
    counter = {"n": 0}

    def _before(conn, cursor, statement, parameters, context, executemany):
        counter["n"] += 1

    event.listen(Engine, "before_cursor_execute", _before)
    try:
        yield counter
    finally:
        event.remove(Engine, "before_cursor_execute", _before)


@pytest.fixture(scope="module")
def perf_seeded(client, admin_headers, source_db, unique_name):
    """One dataset with a failing check run a dozen times — enough rows that an
    N+1 would blow well past the budgets below."""
    h = admin_headers
    conn = client.post(
        "/api/v1/connections",
        json={"name": unique_name("perfcount-src"), "dsn": source_db},
        headers=h,
    ).json()
    ds = client.post(
        "/api/v1/datasets/register",
        json={"connection_id": conn["id"], "tables": [{"table_name": "people"}]},
        headers=h,
    ).json()[0]
    check = client.post(
        "/api/v1/checks",
        json={
            "dataset_id": ds["id"], "check_type": "not_null", "column_name": "email",
            "severity": "error", "name": "perfcount email not null",
        },
        headers=h,
    ).json()
    for _ in range(12):
        r = client.post(f"/api/v1/checks/{check['id']}/run", headers=h)
        assert r.status_code == 200, r.text

    # Re-running the same check RECONCILES the same five NULL-email fingerprints
    # (occurrence_count bumps, no new rows) — codex review: a five-row page can't
    # distinguish the batched path from the old ~3+2/row N+1. Insert 25 distinct
    # synthetic exceptions so the exceptions budget genuinely bites.
    factory = session_factory()
    with factory() as db:
        template = db.query(ExceptionRecord).filter_by(check_id=check["id"]).first()
        assert template is not None
        run_id = template.run_id
        for i in range(25):
            db.add(
                ExceptionRecord(
                    dataset_id=ds["id"],
                    check_id=check["id"],
                    run_id=run_id,
                    fingerprint=f"qc-synth-{i}",
                    reason=f"synthetic row {i} for query-budget coverage",
                    row_data={"email": None, "i": i},
                    status="open",
                    first_seen_at=utcnow(),
                    last_seen_at=utcnow(),
                )
            )
        db.commit()
    return {"h": h, "dataset_id": ds["id"], "check_id": check["id"]}


def test_runs_list_query_budget(client, perf_seeded):
    h = perf_seeded["h"]
    with count_statements() as counter:
        resp = client.get("/api/v1/runs?limit=50", headers=h)
    assert resp.status_code == 200
    assert len(resp.json()) >= 12
    # Pre-batching this page cost ~3 queries per run row; the budget holds the
    # whole request (auth + grants + count + page + joined loads + one GROUP BY)
    # to a small constant.
    assert counter["n"] <= 10, f"/runs issued {counter['n']} queries for one page"


def test_datasets_list_query_budget(client, perf_seeded):
    h = perf_seeded["h"]
    with count_statements() as counter:
        resp = client.get("/api/v1/datasets", headers=h)
    assert resp.status_code == 200
    body = resp.json()
    assert any(d["id"] == perf_seeded["dataset_id"] for d in body)
    # selectinload fans out one statement per relationship (checks/knowledge/
    # connection) regardless of row count, plus one GROUP BY for open counts.
    assert counter["n"] <= 12, f"/datasets issued {counter['n']} queries for one page"


def test_exceptions_list_query_budget(client, perf_seeded):
    h = perf_seeded["h"]
    with count_statements() as counter:
        resp = client.get(
            f"/api/v1/exceptions?dataset_id={perf_seeded['dataset_id']}&limit=50", headers=h
        )
    assert resp.status_code == 200
    body = resp.json()
    # The page must actually be large enough that a per-row N+1 blows the
    # budget: 30 rows -> the old path issued ~2 lookups per row (60+).
    assert len(body["items"]) >= 30
    assert counter["n"] <= 18, f"/exceptions issued {counter['n']} queries for one page"


def test_check_detail_endpoint(client, perf_seeded):
    """The new single-check fetch the detail page uses instead of the full list."""
    h = perf_seeded["h"]
    one = client.get(f"/api/v1/checks/{perf_seeded['check_id']}", headers=h)
    assert one.status_code == 200
    assert one.json()["id"] == perf_seeded["check_id"]
    assert one.json()["dataset_name"]
    missing = client.get("/api/v1/checks/99999999", headers=h)
    assert missing.status_code == 404


# ---- perf pass 1: incidents / SLA / checks list / dashboard budgets ----------


@pytest.fixture(scope="module")
def fanout_seeded(client, perf_seeded, unique_name):
    """Many DISTINCT datasets/checks so identity-map dedupe can't hide an N+1:
    10 datasets x 1 check each, one incident per check, one check-scoped SLA per
    check with two evaluations (only the newest must surface as `latest`)."""
    from app.models import Check, CheckRun, Dataset, Incident, SLADefinition, SLAEvaluation

    token = unique_name("fanout").replace("-", "_")
    factory = session_factory()
    with factory() as db:
        conn_id = db.get(Dataset, perf_seeded["dataset_id"]).connection_id
        datasets = [
            Dataset(connection_id=conn_id, table_name=f"{token}_t{i}", display_name=f"{token} T{i}")
            for i in range(10)
        ]
        db.add_all(datasets)
        db.flush()
        checks = [
            Check(dataset_id=d.id, name=f"{token} check {i}", check_type="not_null",
                  column_name="email", status="active")
            for i, d in enumerate(datasets)
        ]
        db.add_all(checks)
        db.flush()
        db.add_all([
            Incident(dataset_id=c.dataset_id, check_id=c.id, dedupe_key=f"{token}-{c.id}",
                     title=f"{token} incident {c.id}", severity="error", status="open")
            for c in checks
        ])
        slas = [
            SLADefinition(name=f"{token} sla {c.id}", scope="check", scope_id=c.id)
            for c in checks
        ]
        db.add_all(slas)
        db.flush()
        for s in slas:
            db.add(SLAEvaluation(sla_id=s.id, attainment=0.5, breached=True))
            db.flush()  # distinct, increasing ids: the second row is the latest
            db.add(SLAEvaluation(sla_id=s.id, attainment=0.97, breached=False))
        # Open exceptions on 5 more datasets so the dashboard's five "worst
        # dataset" cards are all populated (each used to cost ~4 lazy queries).
        for i, c in enumerate(checks[:5]):
            run = CheckRun(check_id=c.id, dataset_id=c.dataset_id, status="fail")
            db.add(run)
            db.flush()
            db.add_all([
                ExceptionRecord(dataset_id=c.dataset_id, check_id=c.id, run_id=run.id,
                                fingerprint=f"{token}-{c.id}-{k}", reason="fanout", row_data={},
                                status="open", first_seen_at=utcnow(), last_seen_at=utcnow())
                for k in range(i + 1)
            ])
        db.commit()
        return {
            "token": token,
            "dataset_ids": [d.id for d in datasets],
            "check_names": {c.id: c.name for c in checks},
            "ds_names": {d.id: d.display_name for d in datasets},
            "sla_ids": [s.id for s in slas],
        }


def test_incidents_list_query_budget(client, perf_seeded, fanout_seeded):
    h = perf_seeded["h"]
    with count_statements() as counter:
        resp = client.get("/api/v1/incidents?limit=200", headers=h)
    assert resp.status_code == 200
    mine = [i for i in resp.json() if i["dataset_id"] in fanout_seeded["dataset_ids"]]
    assert len(mine) == 10
    # Batched names must equal what the per-row path produced.
    for inc in mine:
        assert inc["check_name"] == fanout_seeded["check_names"][inc["check_id"]]
        assert inc["dataset_name"] == fanout_seeded["ds_names"][inc["dataset_id"]]
    # Pre-batching: one dataset + one check fetch per distinct id (20+ here).
    assert counter["n"] <= 8, f"/incidents issued {counter['n']} queries for one page"


@pytest.mark.parametrize("path", ["/api/v1/sla", "/api/v1/sla/reliability"])
def test_sla_list_query_budget(client, perf_seeded, fanout_seeded, path):
    h = perf_seeded["h"]
    with count_statements() as counter:
        resp = client.get(path, headers=h)
    assert resp.status_code == 200
    body = resp.json()
    rows = body["slas"] if isinstance(body, dict) else body
    mine = {r["id"]: r for r in rows if r["id"] in fanout_seeded["sla_ids"]}
    assert len(mine) == 10
    for r in mine.values():
        assert r["scope_label"] == fanout_seeded["check_names"][r["scope_id"]]
        assert r["dataset_id"] in fanout_seeded["dataset_ids"]
        # latest = highest-id evaluation, not the first one written.
        assert r["latest"] is not None and r["latest"]["attainment"] == pytest.approx(0.97)
    # Pre-batching: a scope lookup + latest-evaluation query per SLA (20+ here).
    assert counter["n"] <= 8, f"{path} issued {counter['n']} queries"


def test_checks_list_query_budget(client, perf_seeded, fanout_seeded):
    h = perf_seeded["h"]
    with count_statements() as counter:
        resp = client.get(f"/api/v1/checks?q={fanout_seeded['token']}", headers=h)
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 10
    assert {c["dataset_name"] for c in body} == {f"{fanout_seeded['token']}_t{i}" for i in range(10)}
    # Pre-batching: one lazy dataset load per distinct dataset (10 here).
    assert counter["n"] <= 6, f"/checks issued {counter['n']} queries"


def test_dashboard_query_budget(client, perf_seeded, fanout_seeded):
    h = perf_seeded["h"]
    with count_statements() as counter:
        resp = client.get("/api/v1/dashboard", headers=h)
    assert resp.status_code == 200
    worst = resp.json()["worst_datasets"]
    assert len(worst) == 5, "six seeded datasets have open exceptions -> five cards"
    # The cards reuse the ranking aggregate as open_exceptions: still ranked, and
    # each equals a direct open count for that dataset.
    ranked = [w["open_exceptions"] for w in worst]
    assert ranked == sorted(ranked, reverse=True) and ranked[0] > 0
    with session_factory()() as db:
        for w in worst:
            direct = (
                db.query(ExceptionRecord)
                .filter(ExceptionRecord.dataset_id == w["id"], ExceptionRecord.status == "open")
                .count()
            )
            assert w["open_exceptions"] == direct
    # Pre-batching: ~4 lazy queries per worst-dataset card on top of the counts
    # (~35 total); batched it is the fixed counts + 3 selectin loads.
    assert counter["n"] <= 20, f"/dashboard issued {counter['n']} queries"


# ---- perf pass 2: exceptions facets / list count ------------------------------


@pytest.fixture(scope="module")
def facet_seeded(perf_seeded):
    """Mixed-status rows on the perf dataset so the facets have several buckets."""
    factory = session_factory()
    with factory() as db:
        template = db.query(ExceptionRecord).filter_by(check_id=perf_seeded["check_id"]).first()
        for i, status in enumerate(["acknowledged", "resolved", "expected", "acknowledged"]):
            db.add(
                ExceptionRecord(
                    dataset_id=perf_seeded["dataset_id"],
                    check_id=perf_seeded["check_id"],
                    run_id=template.run_id,
                    fingerprint=f"qc-facet-{i}",
                    reason=f"facet row {i}",
                    row_data={"i": i},
                    status=status,
                    first_seen_at=utcnow(),
                    last_seen_at=utcnow(),
                )
            )
        db.commit()
    return perf_seeded


@pytest.mark.parametrize(
    "extra",
    [
        "",
        "&status=open",
        "&status=open&status=acknowledged",
        "&severity=error",
        "&severity=warn",
        "&check_type=not_null",
        "&status=resolved&check_type=not_null",
        "&check_type=nope",
    ],
)
def test_exceptions_facets_match_list_totals(client, facet_seeded, extra):
    """Each facet bucket == the list total with that bucket applied in place of the
    facet's OWN dimension; facets.total == the list total for the same filters."""
    h = facet_seeded["h"]
    base = f"dataset_id={facet_seeded['dataset_id']}{extra}"
    facets = client.get(f"/api/v1/exceptions/facets?{base}", headers=h).json()

    def list_total(qs: str) -> int:
        r = client.get(f"/api/v1/exceptions?{qs}&limit=1", headers=h)
        assert r.status_code == 200, r.text
        return r.json()["total"]

    assert facets["total"] == list_total(base)
    for dim in ("status", "severity", "check_type"):
        others = "&".join(p for p in base.split("&") if not p.startswith(f"{dim}="))
        for key, n in facets[dim].items():
            assert n == list_total(f"{others}&{dim}={key}"), (dim, key, extra)
        assert sum(facets[dim].values()) == list_total(others)


def test_exceptions_facets_query_budget(client, facet_seeded):
    h = facet_seeded["h"]
    with count_statements() as counter:
        resp = client.get(
            f"/api/v1/exceptions/facets?dataset_id={facet_seeded['dataset_id']}&status=open",
            headers=h,
        )
    assert resp.status_code == 200
    assert resp.json()["status"].get("acknowledged") == 2
    # One (status, severity, check_type) cube + one datasets GROUP BY; the old
    # path ran three single-dimension GROUP BYs + a COUNT(*) subquery.
    assert counter["n"] <= 4, f"/exceptions/facets issued {counter['n']} queries"

"""Reproducible API read-path perf harness (no network, no source DBs).

Seeds a temp SQLite app DB at enterprise-ish volume with bulk Core inserts, then
times every analyst-facing GET hot path through FastAPI's TestClient (median of
N runs) and counts SQL statements per request with a ``before_cursor_execute``
listener. Prints a table: endpoint, role, median ms, #queries, status.

    cd backend
    PYTHONPATH=. python scripts/perf_api.py            # default volume
    PYTHONPATH=. python scripts/perf_api.py --scale 0.25 --repeat 3

Nothing here touches a real database: the app DB lives in a fresh temp dir and
DQ_DATABASE_URL is set BEFORE any ``app`` import (same as tests/conftest.py).
"""

from __future__ import annotations

import argparse
import logging
import os
import random
import statistics
import sys
import tempfile
import time
import warnings
from datetime import timedelta
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="dqsentinel-perf-"))
os.environ["DQ_DATABASE_URL"] = f"sqlite:///{(_TMP / 'app.db').as_posix()}"
os.environ.setdefault("DQ_SECRET_KEY", "perf-secret-0123456789abcdef0123456789abcdef")
os.environ["DQ_BOOTSTRAP_ADMIN_EMAIL"] = "admin@example.com"
os.environ["DQ_BOOTSTRAP_ADMIN_PASSWORD"] = "admin123"
for _k in ("ANTHROPIC_API_KEY", "DQ_LLM_API_KEY", "OPENROUTER_API_KEY", "DQ_LLM_MODEL"):
    os.environ[_k] = ""

from app.config import Settings  # noqa: E402
from app.main import app  # noqa: E402  (must precede app.core/app.db imports)

Settings.model_config = {**Settings.model_config, "env_file": None}

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import event, insert  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402

from app import models  # noqa: E402
from app.db import get_engine, init_db, reset_for_tests, session_factory  # noqa: E402
from app.security import create_access_token  # noqa: E402

STATUSES_EXC = ["open"] * 6 + ["acknowledged", "expected", "resolved", "resolved", "muted"]
RUN_STATUSES = ["pass"] * 6 + ["warn", "fail", "fail", "error"]
CHECK_TYPES = ["not_null", "unique", "accepted_values", "range", "regex", "row_count", "freshness"]
SEVERITIES = ["info", "warn", "error"]


def seed(scale: float) -> dict:
    rnd = random.Random(42)
    n_conn = max(2, int(20 * scale))
    n_ds = max(4, int(400 * scale))
    n_checks = max(8, int(4000 * scale))
    n_runs = max(16, int(40000 * scale))
    n_exc = max(32, int(150000 * scale))
    n_inc = max(4, int(1500 * scale))
    now = models.utcnow().replace(microsecond=0)
    engine = get_engine()
    t0 = time.perf_counter()
    with engine.begin() as cx:
        cx.execute(
            insert(models.User),
            [
                {"email": f"editor{i}@example.com", "name": f"Editor {i}", "password_hash": "x",
                 "role": "editor", "is_active": True, "created_at": now}
                for i in range(5)
            ]
            + [{"email": "viewer@example.com", "name": "Scoped Viewer", "password_hash": "x",
                "role": "viewer", "is_active": True, "created_at": now}],
        )
        users = dict(cx.exec_driver_sql("SELECT email, id FROM users").all())
        cx.execute(
            insert(models.Connection),
            [{"name": f"perf-conn-{i}", "kind": "sqlite", "dsn": f"sqlite:///nowhere-{i}.db",
              "created_at": now} for i in range(n_conn)],
        )
        conn_ids = [r[0] for r in cx.exec_driver_sql("SELECT id FROM connections ORDER BY id")]
        viewer_conns = conn_ids[: max(1, n_conn // 4)]
        cx.execute(
            insert(models.ConnectionGrant),
            [{"user_id": users["viewer@example.com"], "connection_id": c, "role": "viewer",
              "created_at": now} for c in viewer_conns],
        )
        cx.execute(
            insert(models.Dataset),
            [{"connection_id": conn_ids[i % n_conn], "schema_name": "main",
              "table_name": f"orders_{i:04d}", "display_name": f"Orders {i}",
              "row_count": rnd.randint(1_000, 5_000_000),
              "last_profiled_at": now - timedelta(hours=rnd.randint(1, 200)),
              "created_at": now - timedelta(days=60)} for i in range(n_ds)],
        )
        ds_rows = cx.exec_driver_sql("SELECT id, connection_id FROM datasets ORDER BY id").all()
        ds_ids = [r[0] for r in ds_rows]
        cx.execute(
            insert(models.Check),
            [{"dataset_id": ds_ids[i % n_ds], "name": f"check {i} on col_{i % 17}",
              "check_type": CHECK_TYPES[i % len(CHECK_TYPES)], "column_name": f"col_{i % 17}",
              "params": {}, "severity": SEVERITIES[i % 3],
              "status": "active" if i % 10 else "proposed", "origin": "heuristic",
              "rationale": "", "schedule_kind": "interval", "schedule_expr": "60",
              "next_run_at": now + timedelta(minutes=i % 60),
              "last_run_at": now - timedelta(minutes=i % 600),
              "last_status": RUN_STATUSES[i % len(RUN_STATUSES)], "created_at": now - timedelta(days=30)}
             for i in range(n_checks)],
        )
        checks = cx.exec_driver_sql("SELECT id, dataset_id FROM checks ORDER BY id").all()
        runs = []
        for i in range(n_runs):
            cid, did = checks[i % n_checks]
            st = RUN_STATUSES[rnd.randrange(len(RUN_STATUSES))]
            started = now - timedelta(minutes=(n_runs - i) * 2)
            runs.append({"check_id": cid, "dataset_id": did, "started_at": started,
                         "finished_at": started + timedelta(seconds=3), "status": st,
                         "violation_count": 0 if st == "pass" else rnd.randint(1, 500),
                         "rows_evaluated": 10_000, "metrics": {}, "error_message": "",
                         "triggered_by": "schedule"})
        cx.execute(insert(models.CheckRun), runs)
        run_rows = cx.exec_driver_sql("SELECT id, check_id, dataset_id FROM check_runs ORDER BY id").all()
        failing = [r for r, s in zip(run_rows, runs, strict=True) if s["status"] in ("fail", "warn")]
        user_ids = list(users.values())
        excs = []
        for i in range(n_exc):
            rid, cid, did = failing[i % len(failing)]
            st = STATUSES_EXC[rnd.randrange(len(STATUSES_EXC))]
            seen = now - timedelta(minutes=rnd.randint(0, 60 * 24 * 30))
            excs.append({
                "run_id": rid, "check_id": cid, "dataset_id": did, "last_run_id": rid,
                "row_data": {"id": i, "email": None if i % 3 else f"u{i}@x.io", "amount": i % 997},
                "reason": f"value violates rule #{i % 50} for customer {i}",
                "outlier_score": None, "status": st, "note": "checked" if st != "open" else "",
                "created_at": seen, "fingerprint": f"fp-{cid}-{i}", "first_seen_at": seen,
                "last_seen_at": seen, "occurrence_count": 1 + (i % 7 == 0) * rnd.randint(1, 9),
                "assigned_to_id": user_ids[i % len(user_ids)] if i % 4 == 0 else None, "version": 1,
            })
            if len(excs) >= 20_000:
                cx.execute(insert(models.ExceptionRecord), excs)
                excs = []
        if excs:
            cx.execute(insert(models.ExceptionRecord), excs)
        incs = []
        for i in range(n_inc):
            rid, cid, did = failing[(i * 7) % len(failing)]
            st = ["open", "open", "acknowledged", "resolved"][i % 4]
            incs.append({"dataset_id": did, "check_id": cid, "current_run_id": rid,
                         "dedupe_key": f"inc-{i}", "title": f"Check {cid} failing",
                         "severity": SEVERITIES[i % 3], "status": st, "failure_status": "fail",
                         "first_seen_at": now - timedelta(days=i % 20), "last_seen_at": now,
                         "resolved_at": now if st == "resolved" else None, "occurrence_count": 1 + i % 5,
                         "escalation_level": 0, "external_refs": {}, "created_at": now, "updated_at": now})
        cx.execute(insert(models.Incident), incs)
        cx.execute(
            insert(models.SLADefinition),
            [{"name": f"sla {i}", "scope": "dataset", "scope_id": ds_ids[i],
              "target_type": "check_success", "objective": 0.95, "window": "rolling_7d",
              "enabled": True, "created_at": now}
             for i in range(min(20, n_ds))],
        )
    seed_s = time.perf_counter() - t0
    viewer_ds = next(d for d, c in ds_rows if c in viewer_conns)
    return {
        "seed_s": seed_s, "counts": (n_conn, n_ds, n_checks, n_runs, n_exc, n_inc),
        "users": users, "dataset_id": ds_ids[len(ds_ids) // 2], "viewer_dataset_id": viewer_ds,
        "check_id": checks[len(checks) // 2][0], "run_id": failing[len(failing) // 2][0],
    }


ENDPOINTS = [
    ("dashboard", "/api/v1/dashboard"),
    ("dashboard console", "/api/v1/dashboard/console"),
    ("status", "/api/v1/status"),
    ("datasets list", "/api/v1/datasets"),
    ("dataset detail", "/api/v1/datasets/{dataset_id}"),
    ("catalog", "/api/v1/catalog"),
    ("checks list", "/api/v1/checks"),
    ("checks by dataset", "/api/v1/checks?dataset_id={dataset_id}"),
    ("check detail", "/api/v1/checks/{check_id}"),
    ("runs list", "/api/v1/runs?limit=100"),
    ("runs by dataset", "/api/v1/runs?dataset_id={dataset_id}&limit=100"),
    ("run exceptions", "/api/v1/runs/{run_id}/exceptions"),
    ("exceptions list", "/api/v1/exceptions?limit=50"),
    ("exceptions open", "/api/v1/exceptions?status=open&limit=50"),
    ("exceptions q=", "/api/v1/exceptions?q=customer%2012&limit=50"),
    ("exceptions sort sev", "/api/v1/exceptions?sort=severity&limit=50"),
    ("exceptions sort recur", "/api/v1/exceptions?sort=recurring&status=open&limit=50"),
    ("exceptions by ds", "/api/v1/exceptions?dataset_id={dataset_id}&limit=50"),
    ("exceptions page 50", "/api/v1/exceptions?limit=50&offset=2500"),
    ("exceptions facets", "/api/v1/exceptions/facets"),
    ("exceptions facets open", "/api/v1/exceptions/facets?status=open"),
    ("exception view-counts", "/api/v1/exceptions/view-counts"),
    ("incidents", "/api/v1/incidents"),
    ("incidents open", "/api/v1/incidents?status=open"),
    ("insights check-matrix", "/api/v1/insights/check-matrix"),
    ("insights exc-series", "/api/v1/insights/exception-series"),
    ("scorecards summary", "/api/v1/scorecards/summary"),
    ("scorecards datasets", "/api/v1/scorecards/datasets"),
    ("scorecards rollups", "/api/v1/scorecards/rollups"),
    ("sla list", "/api/v1/sla"),
    ("sla reliability", "/api/v1/sla/reliability"),
    ("search", "/api/v1/search?q=orders_01"),
    ("notifications rules", "/api/v1/notifications/rules"),
    ("assignees", "/api/v1/auth/assignees"),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--only", default="", help="substring filter on endpoint label")
    args = ap.parse_args()

    logging.disable(logging.WARNING)
    warnings.simplefilter("ignore", DeprecationWarning)
    reset_for_tests()
    init_db()
    ctx = seed(args.scale)
    print(f"# seeded conn/ds/checks/runs/exc/inc={ctx['counts']} in {ctx['seed_s']:.1f}s "
          f"(db {_TMP / 'app.db'})", file=sys.stderr)
    with session_factory()() as db:
        admin = db.query(models.User).filter_by(email="admin@example.com").one()
        viewer = db.query(models.User).filter_by(email="viewer@example.com").one()
        tokens = {"admin": create_access_token(admin), "viewer": create_access_token(viewer)}

    counter = {"n": 0}

    def _count(*_a, **_k):
        counter["n"] += 1

    event.listen(Engine, "before_cursor_execute", _count)
    rows = []
    print(f"{'endpoint':<26} {'role':<7} {'ms':>9} {'#q':>5} {'http':>5}", flush=True)
    with TestClient(app) as client:
        for role in ("admin", "viewer"):
            h = {"Authorization": f"Bearer {tokens[role]}"}
            fmt = dict(ctx)
            if role == "viewer":
                fmt["dataset_id"] = ctx["viewer_dataset_id"]
            for label, path in ENDPOINTS:
                if args.only and args.only not in label:
                    continue
                url = path.format(**fmt)
                client.get(url, headers=h)  # warm-up (imports, caches)
                times, nq, code = [], 0, 0
                for _ in range(args.repeat):
                    counter["n"] = 0
                    t = time.perf_counter()
                    r = client.get(url, headers=h)
                    times.append((time.perf_counter() - t) * 1000)
                    nq, code = counter["n"], r.status_code
                rows.append((label, role, statistics.median(times), nq, code))
                print(f"{label:<26} {role:<7} {rows[-1][2]:>9.1f} {nq:>5} {code:>5}", flush=True)
    event.remove(Engine, "before_cursor_execute", _count)
    print(f"{'TOTAL':<26} {'':<7} {sum(r[2] for r in rows):>9.1f} {sum(r[3] for r in rows):>5}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

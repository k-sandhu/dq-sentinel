"""Execution-engine performance harness (profiling + check runs + exception persistence).

Builds a sizeable DuckDB source table (default 1M rows x 20 columns, with NULLs,
duplicates and outliers), registers it through the app's own HTTP API against a
throw-away app DB, then times:

* profiling the dataset,
* running every check type once,
* a check that produces many violations, run twice (insert + re-sighting path),
  then flipped to passing (auto-resolve path),
* scorecard / incident reads.

For every step it prints wall time and the number of SOURCE queries issued
(counted at ``Connector._observe``, which every guarded query passes through).

Usage (from backend/, with the repo's venv)::

    PYTHONPATH=. python scripts/perf_engine.py [--rows 1000000] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="dq-perf-engine-"))
# Configure the app BEFORE importing it (same contract as tests/conftest.py).
os.environ["DQ_DATABASE_URL"] = f"sqlite:///{(_TMP / 'app.db').as_posix()}"
os.environ.setdefault("DQ_SECRET_KEY", "perf-secret-0123456789abcdef0123456789abcdef")
os.environ["DQ_BOOTSTRAP_ADMIN_EMAIL"] = "admin@example.com"
os.environ["DQ_BOOTSTRAP_ADMIN_PASSWORD"] = "admin123"
for _k in ("ANTHROPIC_API_KEY", "DQ_LLM_API_KEY", "OPENROUTER_API_KEY", "DQ_LLM_MODEL"):
    os.environ[_k] = ""


def build_source(path: Path, rows: int) -> None:
    """~20 columns with NULLs, duplicates, outliers and a mix of types."""
    import duckdb

    con = duckdb.connect(str(path))
    con.execute(f"""
        CREATE TABLE events AS
        SELECT
            i AS id,
            CASE WHEN i % 10 = 0 THEN NULL
                 WHEN i % 97 = 0 THEN 'dup@example.com'
                 ELSE 'user' || i || '@example.com' END AS email,
            CASE WHEN i % 5000 = 0 THEN 999 ELSE 18 + (i * 7) % 60 END AS age,
            CASE WHEN i % 1000 = 0 THEN 'x'
                 ELSE ['active', 'inactive', 'pending'][1 + i % 3] END AS status,
            CASE WHEN i % 50 = 0 THEN NULL ELSE ((i * 2654435761) % 100000) / 1000.0 END AS score,
            TIMESTAMP '2024-01-01' + INTERVAL (i % 525600) MINUTE AS created_at,
            CAST(((i * 31) % 1000000) / 100.0 AS DECIMAL(12, 2)) AS amount,
            ['US', 'CA', 'GB', 'DE', 'FR', 'IN', 'JP'][1 + i % 7] AS country,
            'city_' || (i % 500) AS city,
            'name ' || (i % 20000) AS full_name,
            (i % 2 = 0) AS flag,
            CASE WHEN i % 3 = 0 THEN NULL ELSE i % 100 END AS bucket,
            (i % 1000) * 1.5 AS metric_a,
            ((i * 13) % 1000) * 0.25 AS metric_b,
            CASE WHEN i % 20000 = 0 THEN 1e9 ELSE (i % 777) * 1.0 END AS metric_c,
            'SKU-' || lpad(CAST(i % 9999 AS VARCHAR), 4, '0') AS sku,
            DATE '2023-01-01' + CAST(i % 700 AS INTEGER) AS order_date,
            CAST(i % 4 AS VARCHAR) AS channel,
            CASE WHEN i % 7 = 0 THEN '' ELSE 'note ' || (i % 50) END AS note,
            i % 13 AS shard
        FROM range({rows}) t(i)
    """)
    con.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=1_000_000)
    ap.add_argument("--json", type=str, default="")
    args = ap.parse_args()

    src = _TMP / "source.duckdb"
    t0 = time.perf_counter()
    build_source(src, args.rows)
    print(f"built source: {args.rows} rows in {time.perf_counter() - t0:.1f}s ({src})")

    from fastapi.testclient import TestClient

    from app.connectors import sa
    from app.db import init_db
    from app.main import app

    counter = {"n": 0}
    _orig_observe = sa.Connector._observe

    def _counting_observe(self, start):  # noqa: ANN001
        counter["n"] += 1
        return _orig_observe(self, start)

    sa.Connector._observe = _counting_observe

    results: list[dict] = []

    def step(label: str, fn):  # noqa: ANN001
        counter["n"] = 0
        t = time.perf_counter()
        out = fn()
        dt = time.perf_counter() - t
        results.append({"step": label, "seconds": round(dt, 3), "source_queries": counter["n"]})
        print(f"{label:<44} {dt:8.3f}s  {counter['n']:5d} source queries", flush=True)
        return out

    init_db()
    with TestClient(app) as client:
        tok = client.post(
            "/api/v1/auth/login", json={"email": "admin@example.com", "password": "admin123"}
        ).json()["access_token"]
        h = {"Authorization": f"Bearer {tok}"}

        def ok(r):  # noqa: ANN001
            assert r.status_code < 300, r.text
            return r.json()

        conn = ok(client.post(
            "/api/v1/connections",
            json={"name": "perf-src", "dsn": f"duckdb:///{src.as_posix()}"}, headers=h,
        ))
        ds = step("register dataset", lambda: ok(client.post(
            "/api/v1/datasets/register",
            json={"connection_id": conn["id"], "tables": [{"table_name": "events"}]}, headers=h,
        ))[0])
        prof = step("profile dataset", lambda: ok(client.post(
            f"/api/v1/datasets/{ds['id']}/profile", headers=h)))

        def make(check_type: str, column: str | None, params: dict, name: str) -> dict:
            return ok(client.post("/api/v1/checks", json={
                "dataset_id": ds["id"], "check_type": check_type, "column_name": column,
                "params": params, "severity": "error", "name": name,
            }, headers=h))

        specs = [
            ("not_null", "email", {}),
            ("unique", "email", {}),
            ("accepted_values", "status", {"values": ["active", "inactive", "pending"]}),
            ("range", "age", {"min": 0, "max": 120}),
            ("string_length", "email", {"min_len": 3, "max_len": 40}),
            ("regex_match", "email", {"pattern": r"^[^@]+@[^@]+\.[a-z]+$"}),
            ("schema_contract", None, {}),
            ("freshness", "created_at", {"max_age_hours": 24}),
            ("row_count_min", None, {"min_rows": 1}),
            ("row_count_anomaly", None, {}),
            ("custom_sql", None, {"sql": "SELECT * FROM events WHERE age > 120"}),
            ("ml_outlier", None, {}),
            ("distribution_drift", "score", {}),
            ("schema_change", None, {}),
        ]
        summary: dict[str, dict] = {}
        for ctype, col, params in specs:
            try:
                chk = make(ctype, col, params, f"perf {ctype}")
            except AssertionError as exc:
                print(f"  (skip {ctype}: {exc})")
                continue
            run = step(f"run {ctype}", lambda c=chk: ok(client.post(
                f"/api/v1/checks/{c['id']}/run", headers=h)))
            summary[ctype] = {"status": run["status"], "violations": run["violation_count"]}

        # Many-violation check: insert path, re-sighting path, then auto-resolve.
        many = make("range", "metric_a", {"max": 10}, "perf many violations")
        r1 = step("many-violation run #1 (insert)", lambda: ok(client.post(
            f"/api/v1/checks/{many['id']}/run", headers=h)))
        step("many-violation run #2 (re-sight)", lambda: ok(client.post(
            f"/api/v1/checks/{many['id']}/run", headers=h)))
        ok(client.patch(f"/api/v1/checks/{many['id']}", json={
            "params": {"max": 10, "tolerance": 10_000_000}}, headers=h))
        r3 = step("many-violation run #3 (auto-resolve)", lambda: ok(client.post(
            f"/api/v1/checks/{many['id']}/run", headers=h)))
        summary["many_violation"] = {
            "violations": r1["violation_count"], "status_after_tolerance": r3["status"]}

        step("scorecards summary", lambda: ok(client.get("/api/v1/scorecards/summary", headers=h)))
        step("scorecards datasets", lambda: ok(client.get("/api/v1/scorecards/datasets", headers=h)))
        step("incidents list", lambda: ok(client.get("/api/v1/incidents", headers=h)))
        step("dashboard", lambda: ok(client.get("/api/v1/dashboard", headers=h)))

    total = sum(r["seconds"] for r in results)
    print(f"{'TOTAL':<44} {total:8.3f}s  {sum(r['source_queries'] for r in results):5d} source queries")
    print("profile columns:", len(prof["columns"]), "| results:", json.dumps(summary))
    if args.json:
        Path(args.json).write_text(json.dumps(
            {"rows": args.rows, "steps": results, "summary": summary,
             "profile": prof}, indent=1, default=str))
    shutil.rmtree(_TMP, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

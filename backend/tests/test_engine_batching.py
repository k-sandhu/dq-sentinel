"""Equivalence guards for the execution-engine query batching (perf pass 1).

Profiling now reads every column's exact COUNT / COUNT(DISTINCT) / MIN / MAX (plus
the row count) from ONE statement, and the WHERE-predicate checks read violation
count + table total from one scan. Both rewrites must return exactly what the
per-statement code returned, including NULL semantics and the fallback path.
"""

import sqlite3
import tempfile
from pathlib import Path

import pytest

from app.connectors import sa
from app.connectors.sa import Connector
from app.core import profiler
from app.core.check_types import CheckContext, run_check_type
from app.core.profiler import profile_dataset


@pytest.fixture(scope="module")
def mixed_source() -> str:
    """Nulls, duplicates, an all-NULL column, mixed types, and NULLs inside
    predicates (so UNKNOWN must not count as a violation)."""
    path = Path(tempfile.mkdtemp(prefix="dq-batching-")) / "mixed.sqlite"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE t (id INTEGER, email TEXT, age INTEGER, score REAL, "
        "status TEXT, always_null TEXT, created_at TEXT)"
    )
    rows = []
    for i in range(1, 401):
        rows.append((
            i,
            None if i % 9 == 0 else ("dup@example.com" if i % 13 == 0 else f"u{i}@example.com"),
            None if i % 7 == 0 else (150 if i % 50 == 0 else 18 + i % 60),
            None if i % 11 == 0 else (i * 37 % 1000) / 10.0,
            ["a", "b", "c", "zz"][i % 4],
            None,
            f"2024-01-{1 + i % 28:02d} 10:00:00",
        ))
    con.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()
    return f"sqlite:///{path.as_posix()}"


@pytest.fixture
def query_counter(monkeypatch):
    counter = {"n": 0}
    orig = sa.Connector._observe

    def _observe(self, start):
        counter["n"] += 1
        return orig(self, start)

    monkeypatch.setattr(sa.Connector, "_observe", _observe)
    return counter


def _legacy_profile(monkeypatch, connector: Connector) -> dict:
    with monkeypatch.context() as m:
        m.setattr(profiler, "_batched_column_aggregates", lambda *a, **k: None)
        return profile_dataset(connector, "t", None, sample_rows=10_000)


def test_batched_profile_matches_per_column_statements(mixed_source, monkeypatch, query_counter):
    connector = Connector(mixed_source)
    query_counter["n"] = 0
    legacy = _legacy_profile(monkeypatch, connector)
    legacy_queries = query_counter["n"]

    query_counter["n"] = 0
    batched = profile_dataset(connector, "t", None, sample_rows=10_000)
    batched_queries = query_counter["n"]

    assert batched == legacy
    cols = {c["name"]: c for c in batched["columns"]}
    assert cols["always_null"]["null_count"] == 400 and "min" not in cols["always_null"]
    assert cols["age"]["max"] == 150 and cols["age"]["min"] == 18
    # Row count + COUNT/DISTINCT per column + MIN/MAX per non-empty column (the
    # all-NULL column skips MIN/MAX) collapse into a single statement.
    per_column = 2 * len(batched["columns"]) + 2 * (len(batched["columns"]) - 1)
    assert legacy_queries - batched_queries == 1 + per_column - 1


def test_profile_falls_back_when_the_batched_statement_fails(mixed_source, monkeypatch):
    connector = Connector(mixed_source)
    legacy = _legacy_profile(monkeypatch, connector)

    orig = connector.run_select

    def reject_batch(sql, *a, **k):
        if "COUNT(DISTINCT" in sql:
            raise RuntimeError("engine cannot run combined aggregates")
        return orig(sql, *a, **k)

    monkeypatch.setattr(connector, "run_select", reject_batch)
    assert profile_dataset(connector, "t", None, sample_rows=10_000) == legacy


@pytest.mark.parametrize(
    ("check_type", "column", "params"),
    [
        ("not_null", "email", {}),
        ("range", "age", {"min": 0, "max": 120}),  # NULL ages are UNKNOWN, not violations
        ("range", "score", {"max": 50}),
        ("accepted_values", "status", {"values": ["a", "b", "c"]}),
        ("accepted_values", "status", {"values": ["A"], "case_sensitive": False}),
        ("string_length", "email", {"max_len": 15}),
    ],
)
def test_single_scan_count_matches_where_count(mixed_source, check_type, column, params):
    connector = Connector(mixed_source)
    ctx = CheckContext(connector=connector, table="t", schema=None, column=column, params=params)
    result = run_check_type(ctx, check_type)

    # Reference: the original two statements, captured from what the check sampled.
    captured: dict[str, object] = {}
    orig = connector.run_select

    def capture(sql, params=None, limit=None):
        if sql.startswith("SELECT * FROM"):
            captured["where"] = sql.split(" WHERE ", 1)[1]
            captured["params"] = params
        return orig(sql, params, limit)

    connector.run_select = capture
    try:
        run_check_type(ctx, check_type)
    finally:
        connector.run_select = orig

    total = connector.scalar('SELECT COUNT(*) FROM "t"')
    assert result.rows_evaluated == total == 400
    if "where" in captured:
        expected = connector.scalar(
            f'SELECT COUNT(*) FROM "t" WHERE {captured["where"]}', captured["params"]
        )
    else:
        expected = 0
    assert result.violation_count == expected
    assert len(result.sample_rows) == min(expected, 50)


def test_single_scan_count_treats_unknown_predicates_as_non_violations(mixed_source):
    """A predicate that is UNKNOWN on NULL (no IS NOT NULL guard) must count
    exactly the rows `WHERE p` keeps."""
    from app.core.check_types import _sample_where

    connector = Connector(mixed_source)
    ctx = CheckContext(connector=connector, table="t", schema=None, column="score", params={})
    where = '"score" > :cut'
    result = _sample_where(ctx, where, {"cut": 50})
    expected = connector.scalar(f'SELECT COUNT(*) FROM "t" WHERE {where}', {"cut": 50})
    nulls = connector.scalar('SELECT COUNT(*) FROM "t" WHERE "score" IS NULL')
    assert nulls > 0 and 0 < expected < 400
    assert result.violation_count == expected
    assert result.rows_evaluated == 400

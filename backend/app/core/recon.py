"""Cross-connection reconciliation checks (#230): ``recon_row_count`` + ``recon_aggregate``.

A recon check is an ordinary ``Check`` on the PRIMARY dataset; the counterpart lives
entirely in ``params`` (``counterpart_connection_id`` + exactly one of
``counterpart_table`` / ``counterpart_sql``). Nothing downstream (runs, exceptions,
incidents, scorecards) knows it is two-sided.

Invariants:

* The counterpart is opened through ``connector_for`` — the same cached, read-only,
  ``guard_sql``-enforced path as the primary side. Never a raw engine.
* Only aggregate scalars cross connections. ``recon_row_count`` uses
  ``Connector.scalar`` exclusively (never fetches rows); ``recon_aggregate`` fetches
  exactly one row of aggregates per side through ``run_select`` (guard_sql +
  enforce_limit).
* An operational problem (counterpart missing, unreachable, bad table/column) raises,
  so the runner records ``status="error"`` — never a false pass/fail.
* Grants: the counterpart must be visible to the author (authoring) and to the
  triggering user (manual run) — ``assert_counterpart_visible`` — with 404 semantics.

Shared comparator helpers (``counterpart_connector`` / ``counterpart_source`` /
``compare_measure``) are the building blocks the keyed row diff (#231) reuses.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from app.connectors.safety import guard_sql

if TYPE_CHECKING:  # pragma: no cover - import cycle guard (check_types imports us lazily)
    from sqlalchemy.orm import Session

    from app.connectors.sa import Connector
    from app.core.check_types import CheckContext, CheckResult
    from app.models import User

RECON_TYPES = ("recon_row_count", "recon_aggregate")
THRESHOLD_MODES = ("count", "ratio")
AGGS = ("sum", "min", "max", "avg", "count_distinct")


class ReconConfigError(ValueError):
    """Counterpart misconfigured/unreachable -> run finishes status='error', never 'fail'."""


# ---------------------------------------------------------------- shared helpers
def _counterpart_id(params: dict[str, Any]) -> int:
    raw = params.get("counterpart_connection_id")
    if isinstance(raw, bool) or raw in (None, ""):
        raise ReconConfigError("counterpart_connection_id is required")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise ReconConfigError("counterpart_connection_id must be an integer connection id") from None
    if not value.is_integer() or value < 1:
        raise ReconConfigError("counterpart_connection_id must be a positive integer connection id")
    return int(value)


def counterpart_connector(ctx: CheckContext) -> Connector:
    """Load the counterpart Connection by ``params['counterpart_connection_id']`` via
    ``ctx.db``; a missing row -> ReconConfigError. Returns ``connector_for(connection)``
    — the SAME cached, read-only, guard_sql-enforced path as the primary side."""
    from app.connectors.sa import connector_for
    from app.models import Connection

    if ctx.db is None:
        raise ReconConfigError("Reconciliation checks need an app DB session to load the counterpart")
    conn_id = _counterpart_id(ctx.params)
    connection = ctx.db.get(Connection, conn_id)
    if connection is None:
        raise ReconConfigError(f"Counterpart connection {conn_id} not found")
    return connector_for(connection)


def counterpart_source(params: dict[str, Any], connector: Connector) -> str:
    """FROM-clause source: the quoted counterpart table ref, or ``(<counterpart_sql>)``
    as a guarded subquery — guard_sql runs on it here AND at authoring."""
    table = params.get("counterpart_table")
    sql = params.get("counterpart_sql")
    if bool(table) == bool(sql):
        raise ReconConfigError("Set exactly one of counterpart_table / counterpart_sql")
    if table:
        return connector.table_ref(str(table), params.get("counterpart_schema") or None)
    return f"(\n{guard_sql(str(sql))}\n) AS _dq_counterpart"


def _num(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _band(measure: float, params: dict[str, Any]) -> str:
    """'fail' when measure >= fail_at, 'warn' when warn_at <= measure < fail_at.

    A zero measure is always 'pass': ``fail_at: 0`` means "any difference fails",
    not "an exact match fails"."""
    if measure <= 0:
        return "pass"
    fail_at = _num(params.get("fail_at"))
    warn_at = _num(params.get("warn_at"))
    if fail_at is not None and measure >= fail_at:
        return "fail"
    if warn_at is not None and measure >= warn_at:
        return "warn"
    return "pass"


def compare_measure(a: float, b: float, params: dict[str, Any]) -> dict[str, Any]:
    """Returns ``{a, b, delta, pct, band}``.

    ``delta`` = ``|a - b|``; ``pct`` = ``delta / max(|a|, 1) * 100`` (percent, for
    display + ``tolerance_pct``). ``band`` follows ``warn_at``/``fail_at`` under
    ``threshold_mode``: ``count`` compares ``delta``; ``ratio`` compares
    ``delta / max(|a|, 1)`` (a fraction, so ``fail_at: 0.05`` = 5%) — #199's vocabulary.
    """
    delta = abs(float(a) - float(b))
    ratio = delta / max(abs(float(a)), 1.0)
    mode = str(params.get("threshold_mode") or "count").lower()
    measure = ratio if mode == "ratio" else delta
    return {
        "a": a,
        "b": b,
        "delta": _round(delta),
        "pct": _round(ratio * 100.0),
        "band": _band(measure, params),
    }


def _round(x: float) -> float | int:
    if float(x).is_integer():
        return int(x)
    return round(float(x), 6)


def _fmt(x: Any) -> str:
    if isinstance(x, int | float) and not isinstance(x, bool):
        if float(x).is_integer():
            return f"{int(x):,}"
        return f"{x:,.6g}"
    return str(x)


def _timed_scalar(connector: Connector, sql: str) -> tuple[Any, float]:
    start = time.perf_counter()
    value = connector.scalar(sql)
    return value, round((time.perf_counter() - start) * 1000.0, 2)


def _timed_row(connector: Connector, sql: str) -> tuple[list[Any], float]:
    start = time.perf_counter()
    res = connector.run_select(sql, limit=1)  # guard_sql + enforce_limit
    row = list(res.rows[0]) if res.rows else []
    return row, round((time.perf_counter() - start) * 1000.0, 2)


# ---------------------------------------------------------------- recon_row_count
def run_recon_row_count(ctx: CheckContext) -> CheckResult:
    from app.core.check_types import CheckResult

    params = ctx.params
    cp = counterpart_connector(ctx)
    source_b = counterpart_source(params, cp)
    raw_a, ms_a = _timed_scalar(ctx.connector, f"SELECT COUNT(*) FROM {ctx.ref}")
    raw_b, ms_b = _timed_scalar(cp, f"SELECT COUNT(*) FROM {source_b}")
    count_a, count_b = int(raw_a or 0), int(raw_b or 0)
    cmp = compare_measure(count_a, count_b, params)
    mode = str(params.get("threshold_mode") or "count").lower()
    metrics: dict[str, Any] = {
        "count_a": count_a,
        "count_b": count_b,
        "delta": cmp["delta"],
        "pct": cmp["pct"],
        "band": cmp["band"],
        "threshold_mode": mode,
        "warn_at": params.get("warn_at"),
        "fail_at": params.get("fail_at"),
        "duration_a_ms": ms_a,
        "duration_b_ms": ms_b,
        "counterpart_connection_id": _counterpart_id(params),
    }
    summary = f"row count: {_fmt(count_a)} vs {_fmt(count_b)} (Δ {_fmt(cmp['delta'])}, {cmp['pct']:.4g}%)"
    limit_word = "fail_at" if cmp["band"] == "fail" else "warn_at"
    if cmp["band"] == "fail":
        reason = f"{summary} reaches {limit_word} {params.get('fail_at')} ({mode})"
        return CheckResult(
            violation_count=1,
            rows_evaluated=count_a,
            sample_rows=[{"measure": "row_count", "a": count_a, "b": count_b,
                          "delta": cmp["delta"], "pct": cmp["pct"]}],
            reasons=[reason],
            metrics=metrics,
            detail=reason,
        )
    if cmp["band"] == "warn":
        # A passing run must not mint exceptions: no sample rows, band in metrics only.
        return CheckResult(
            violation_count=0,
            rows_evaluated=count_a,
            metrics=metrics,
            detail=f"Near miss — {summary} reaches warn_at {params.get('warn_at')} "
                   f"but is below fail_at {params.get('fail_at')} ({mode})",
        )
    return CheckResult(violation_count=0, rows_evaluated=count_a, metrics=metrics,
                       detail=f"Reconciled — {summary}")


# ---------------------------------------------------------------- recon_aggregate
def _agg_sql(connector: Connector, agg: str, column: str) -> str:
    col = connector.quote(column)
    if agg == "count_distinct":
        return f"COUNT(DISTINCT {col})"
    return f"{agg.upper()}({col})"


def _measure_name(spec: dict[str, Any]) -> str:
    col = spec["column"]
    cp_col = spec.get("counterpart_column") or col
    inner = col if cp_col == col else f"{col}↔{cp_col}"
    return f"{spec['agg']}({inner})"


def _out_of_tolerance(cmp: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    """Which set tolerances the measure exceeds. Out of tolerance = exceeds ANY set
    tolerance (strict: an analyst who sets both wants both honoured)."""
    hits: list[str] = []
    tol_abs = _num(spec.get("tolerance_abs"))
    tol_pct = _num(spec.get("tolerance_pct"))
    if tol_abs is not None and cmp["delta"] > tol_abs:
        hits.append(f"tolerance_abs {_fmt(tol_abs)}")
    if tol_pct is not None and cmp["pct"] > tol_pct:
        hits.append(f"tolerance_pct {tol_pct:g}")
    return hits


def run_recon_aggregate(ctx: CheckContext) -> CheckResult:
    from app.core.check_types import CheckResult

    params = ctx.params
    specs = normalize_aggregates(params.get("aggregates"))
    cp = counterpart_connector(ctx)
    source_b = counterpart_source(params, cp)
    select_a = ", ".join(_agg_sql(ctx.connector, s["agg"], s["column"]) for s in specs)
    select_b = ", ".join(_agg_sql(cp, s["agg"], s.get("counterpart_column") or s["column"]) for s in specs)
    row_a, ms_a = _timed_row(ctx.connector, f"SELECT {select_a} FROM {ctx.ref}")
    row_b, ms_b = _timed_row(cp, f"SELECT {select_b} FROM {source_b}")
    if len(row_a) != len(specs) or len(row_b) != len(specs):
        raise ReconConfigError("Aggregate query returned an unexpected shape")

    measures: list[dict[str, Any]] = []
    samples: list[dict[str, Any]] = []
    reasons: list[str] = []
    for spec, raw_a, raw_b in zip(specs, row_a, row_b, strict=True):
        name = _measure_name(spec)
        a, b = _num(raw_a), _num(raw_b)
        if spec["agg"] in ("sum", "count_distinct"):
            # SUM over zero rows is NULL; an empty side genuinely totals 0.
            a = 0.0 if a is None and raw_a is None else a
            b = 0.0 if b is None and raw_b is None else b
        if a is not None and b is not None:
            cmp = compare_measure(_round(a), _round(b), {})
            hits = _out_of_tolerance(cmp, spec)
        else:
            # Non-numeric (e.g. min/max of a date) or one side NULL: compare exactly.
            same = (raw_a is None and raw_b is None) or (str(raw_a) == str(raw_b))
            cmp = {"a": raw_a if a is None else _round(a), "b": raw_b if b is None else _round(b),
                   "delta": None, "pct": None}
            hits = [] if same else ["exact match (non-numeric or NULL side)"]
        entry = {"measure": name, "a": cmp["a"], "b": cmp["b"], "delta": cmp["delta"],
                 "pct": cmp["pct"], "ok": not hits}
        measures.append(entry)
        if hits:
            samples.append({k: entry[k] for k in ("measure", "a", "b", "delta", "pct")})
            if cmp["delta"] is None:
                reasons.append(f"{name}: {_fmt(cmp['a'])} vs {_fmt(cmp['b'])} fails {hits[0]}")
            else:
                reasons.append(
                    f"{name}: {_fmt(cmp['a'])} vs {_fmt(cmp['b'])} "
                    f"(Δ {_fmt(cmp['delta'])}, {cmp['pct']:.4g}%) exceeds {' and '.join(hits)}"
                )
    metrics: dict[str, Any] = {
        "measures": measures,
        "out_of_tolerance": len(samples),
        "duration_a_ms": ms_a,
        "duration_b_ms": ms_b,
        "counterpart_connection_id": _counterpart_id(params),
    }
    detail = (
        "; ".join(reasons)
        if reasons
        else f"Reconciled — {len(measures)} measure(s) within tolerance"
    )
    return CheckResult(
        violation_count=len(samples),
        rows_evaluated=None,
        sample_rows=samples,
        reasons=reasons,
        metrics=metrics,
        detail=detail,
    )


# ---------------------------------------------------------------- authoring
def normalize_aggregates(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise ReconConfigError("recon_aggregate 'aggregates' must be a non-empty list")
    out: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ReconConfigError(f"aggregates[{i}] must be an object with 'column' and 'agg'")
        column = str(item.get("column") or "").strip()
        if not column:
            raise ReconConfigError(f"aggregates[{i}] requires 'column'")
        agg = str(item.get("agg") or "").lower().strip()
        if agg not in AGGS:
            raise ReconConfigError(f"aggregates[{i}].agg must be one of {list(AGGS)}, got {item.get('agg')!r}")
        spec: dict[str, Any] = {"column": column, "agg": agg}
        cp_col = str(item.get("counterpart_column") or "").strip()
        if cp_col:
            spec["counterpart_column"] = cp_col
        has_tol = False
        for key in ("tolerance_abs", "tolerance_pct"):
            if item.get(key) in (None, ""):
                continue
            value = _num(item.get(key))
            if value is None or value < 0:
                raise ReconConfigError(f"aggregates[{i}].{key} must be a non-negative number")
            spec[key] = value
            has_tol = True
        if not has_tol:
            raise ReconConfigError(f"aggregates[{i}] needs at least one of tolerance_abs / tolerance_pct")
        out.append(spec)
    return out


def validate_recon_params(check_type: str, normalized: dict[str, Any]) -> dict[str, Any]:
    """Shape validation (no DB): raises ValueError (-> 422) on a bad definition.
    Grant checks need a user and live in ``assert_counterpart_visible``."""
    normalized["counterpart_connection_id"] = _counterpart_id(normalized)
    table = normalized.get("counterpart_table")
    sql = normalized.get("counterpart_sql")
    if bool(table) == bool(sql):
        raise ReconConfigError(f"{check_type} needs exactly one of counterpart_table / counterpart_sql")
    if sql:
        guard_sql(str(sql))  # SqlNotAllowed is a ValueError -> 422 with the reason
    if check_type == "recon_row_count":
        mode = str(normalized.get("threshold_mode") or "count").lower()
        if mode not in THRESHOLD_MODES:
            raise ReconConfigError(f"threshold_mode must be one of {list(THRESHOLD_MODES)}")
        normalized["threshold_mode"] = mode
        fail_at = _num(normalized.get("fail_at"))
        if fail_at is None or fail_at < 0:
            raise ReconConfigError("fail_at must be a non-negative number")
        normalized["fail_at"] = fail_at
        if normalized.get("warn_at") not in (None, ""):
            warn_at = _num(normalized.get("warn_at"))
            if warn_at is None or warn_at < 0:
                raise ReconConfigError("warn_at must be a non-negative number")
            if warn_at >= fail_at:
                raise ReconConfigError("warn_at must be below fail_at")
            normalized["warn_at"] = warn_at
    else:
        normalized["aggregates"] = normalize_aggregates(normalized.get("aggregates"))
    return normalized


def assert_counterpart_visible(db: Session, user: User | None, check_type: str, params: dict[str, Any]) -> None:
    """404 unless ``user`` can see the counterpart connection (missing == ungranted,
    so existence isn't leaked — #72/#159). ``user=None`` is a system caller (the
    scheduler): the grant was proven at authoring time."""
    if check_type not in RECON_TYPES or user is None:
        return
    from app.security import assert_connection_visible

    try:
        conn_id = _counterpart_id(params or {})
    except ReconConfigError:
        return  # shape errors are validate_check's to report (422)
    assert_connection_visible(db, user, conn_id)

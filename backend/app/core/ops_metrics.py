"""Operations analytics (#248): how fast and how well the team *responds*.

Scorecards measure the data; these functions measure the response — MTTA/MTTR,
the exception noise funnel, data downtime, and check hygiene. Everything here is
deterministic SQL over the app DB (no LLM, no pandas) so every number is citable.

Conventions:
- All timestamps are naive UTC (``models.utcnow``); the window is the rolling
  ``[now - days, now]`` and is returned with the figures so a reader can quote it.
- ``scope`` is a selectable of dataset ids (see ``dataset_scope``) or ``None`` for
  unrestricted. Every query is filtered through it — grant scoping is not optional.
- Honest nulls: a mean/median/percentage with no population is ``None``, never 0.
- The ``*_DEFINITION`` strings are the formulas the UI quotes verbatim in tooltips;
  keep them in step with the code they describe.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import fmean, median

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app import models
from app.models import utcnow

MIN_DAYS, MAX_DAYS, DEFAULT_DAYS = 7, 90, 30
HYGIENE_LOOKBACK_DAYS = 90  # "never failed" looks back a fixed 90d, not the window
UNTRIAGED_MIN_EXCEPTIONS = 10
TOP_N = 10
HYGIENE_LIST_CAP = 50
DAY_SECONDS = 86_400

MTTA_DEFINITION = (
    "Mean/median time from an incident's first_seen_at to its first 'acknowledged' "
    "event, over incidents opened in the window. Incidents never acknowledged are "
    "excluded (never counted as 0)."
)
MTTR_DEFINITION = (
    "Mean/median of resolved_at - first_seen_at over incidents opened in the window "
    "that are currently resolved. Unresolved incidents are excluded."
)
ACTION_RATE_DEFINITION = (
    "Share of incidents opened in the window with at least one 'acknowledged' or "
    "'resolved' event by a human (user_id set); automatic recoveries do not count."
)
DOWNTIME_DEFINITION = (
    "Per dataset: overlapping [first_seen_at, resolved_at or now] incident intervals "
    "are merged, clipped to the window, bucketed per UTC day and capped at 1440 "
    "minutes per dataset-day; then summed across datasets."
)
FUNNEL_DEFINITION = (
    "Exceptions first seen in the window: triaged = marked_at set; suppressed = "
    "status expected or muted; resolved = status resolved; still open = status open "
    "or acknowledged. Percentages are of exceptions created."
)
NEVER_FAILED_DEFINITION = (
    "Active checks with at least one run and zero fail/error runs in the last "
    f"{HYGIENE_LOOKBACK_DAYS} days — candidates for review or demotion. Value = runs."
)
UNTRIAGED_DEFINITION = (
    f"Checks with at least {UNTRIAGED_MIN_EXCEPTIONS} exceptions first seen in the "
    "window, none of them triaged (marked_at unset) — alerts nobody reads. "
    "Value = exceptions."
)
NOISY_DEFINITION = (
    f"Top {TOP_N} checks by median violation_count over their runs in the window "
    "(median > 0 only). Value = median violations per run."
)


def clamp_days(days: int) -> int:
    return max(MIN_DAYS, min(MAX_DAYS, int(days)))


def _norm(value: str | None) -> str | None:
    value = (value or "").strip().lower()
    return value or None


def dataset_scope(visible_ds, domain: str | None = None, team: str | None = None):
    """Dataset-id selectable for the caller's grants narrowed by an optional
    domain/team (trimmed, case-insensitive exact match — same semantics as the
    scorecards filter). ``None`` means unrestricted."""
    domain, team = _norm(domain), _norm(team)
    if domain is None and team is None:
        return visible_ds
    tk = models.TableKnowledge
    q = select(tk.dataset_id)
    if domain is not None:
        q = q.where(func.lower(func.trim(tk.domain)) == domain)
    if team is not None:
        q = q.where(func.lower(func.trim(tk.team)) == team)
    if visible_ds is not None:
        q = q.where(tk.dataset_id.in_(visible_ds))
    return q


def _scoped(q, col, scope):
    return q.where(col.in_(scope)) if scope is not None else q


def _as_date(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])  # SQLite date() returns 'YYYY-MM-DD'


# ------------------------------------------------------------------ results --
@dataclass
class Timing:
    count: int  # incidents opened in the window
    measured: int  # incidents contributing (acked for MTTA, resolved for MTTR)
    mean_seconds: float | None
    median_seconds: float | None
    definition: str


@dataclass
class ActionRate:
    total: int
    actioned: int
    rate: float | None
    definition: str = ACTION_RATE_DEFINITION


@dataclass
class Funnel:
    created: int
    triaged: int
    suppressed: int
    resolved: int
    still_open: int
    triaged_pct: float | None
    suppressed_pct: float | None
    resolved_pct: float | None
    still_open_pct: float | None
    definition: str = FUNNEL_DEFINITION


@dataclass
class HygieneItem:
    check_id: int
    check_name: str
    dataset_id: int
    dataset_name: str
    value: float


@dataclass
class DailyPoint:
    day: date
    incidents_opened: int = 0
    incidents_resolved: int = 0
    exceptions_created: int = 0
    downtime_minutes: float = 0.0


@dataclass
class OpsSummary:
    days: int
    window_start: datetime
    window_end: datetime
    mtta: Timing
    mttr: Timing
    action_rate: ActionRate
    downtime_total_minutes: float
    downtime_top: list[dict]
    funnel: Funnel
    never_failed: list[HygieneItem]
    untriaged: list[HygieneItem]
    noisy: list[HygieneItem]
    daily: list[DailyPoint] = field(default_factory=list)
    definitions: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------- helpers ----
def _timing(seconds: list[float], count: int, definition: str) -> Timing:
    if not seconds:
        return Timing(count, 0, None, None, definition)
    return Timing(
        count, len(seconds), round(fmean(seconds), 1), round(float(median(seconds)), 1), definition
    )


def _pct(part: int, whole: int) -> float | None:
    return round(100.0 * part / whole, 1) if whole else None


def _split_by_day(start: datetime, end: datetime) -> list[tuple[date, float]]:
    """Seconds of [start, end) falling on each UTC day."""
    out: list[tuple[date, float]] = []
    cur = start
    while cur < end:
        next_midnight = datetime.combine(cur.date() + timedelta(days=1), datetime.min.time())
        seg_end = min(end, next_midnight)
        out.append((cur.date(), (seg_end - cur).total_seconds()))
        cur = seg_end
    return out


def merged_downtime_by_day(
    intervals: list[tuple[datetime, datetime]], window_start: datetime, window_end: datetime
) -> dict[date, float]:
    """Merge one dataset's incident intervals, clip to the window and return
    downtime seconds per UTC day, capped at a full day (1440 min)."""
    clipped = sorted(
        (max(s, window_start), min(e, window_end))
        for s, e in intervals
        if min(e, window_end) > max(s, window_start)
    )
    merged: list[list[datetime]] = []
    for s, e in clipped:
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    per_day: dict[date, float] = {}
    for s, e in merged:
        for d, secs in _split_by_day(s, e):
            per_day[d] = min(DAY_SECONDS, per_day.get(d, 0.0) + secs)
    return per_day


# ---------------------------------------------------------------- metrics ----
def compute_summary(db: Session, scope, days: int = DEFAULT_DAYS) -> OpsSummary:
    days = clamp_days(days)
    now = utcnow()
    cutoff = now - timedelta(days=days)
    inc = models.Incident
    ev = models.IncidentEvent
    exc = models.ExceptionRecord
    run = models.CheckRun

    daily: dict[date, DailyPoint] = {}
    d = cutoff.date()
    while d <= now.date():
        daily[d] = DailyPoint(day=d)
        d += timedelta(days=1)

    # ---- incidents: ONE query for everything overlapping the window ----------
    # Opened in the window, or still open, or resolved in the window. The
    # incidents table is small (one row per dedupe key), so the OR is fine.
    inc_rows = db.execute(
        _scoped(
            select(inc.id, inc.dataset_id, inc.first_seen_at, inc.resolved_at).where(
                inc.first_seen_at <= now,
                or_(
                    inc.first_seen_at >= cutoff,
                    inc.resolved_at.is_(None),
                    inc.resolved_at >= cutoff,
                ),
            ),
            inc.dataset_id,
            scope,
        ).order_by(inc.id)
    ).all()
    windowed = [r for r in inc_rows if r.first_seen_at >= cutoff]
    windowed_ids = {r.id for r in windowed}

    # ---- events for windowed incidents: ONE query via ix_incident_events_incident
    first_ack: dict[int, datetime] = {}
    human_actioned: set[int] = set()
    if windowed_ids:
        windowed_sub = _scoped(
            select(inc.id).where(inc.first_seen_at >= cutoff, inc.first_seen_at <= now),
            inc.dataset_id,
            scope,
        )
        for e in db.execute(
            select(ev.incident_id, ev.kind, ev.user_id, ev.created_at)
            .where(ev.incident_id.in_(windowed_sub), ev.kind.in_(("acknowledged", "resolved")))
            .order_by(ev.incident_id, ev.id)
        ):
            if e.kind == "acknowledged" and e.incident_id not in first_ack:
                first_ack[e.incident_id] = e.created_at
            if e.user_id is not None:
                human_actioned.add(e.incident_id)

    ack_secs = [
        max(0.0, (first_ack[r.id] - r.first_seen_at).total_seconds())
        for r in windowed
        if r.id in first_ack
    ]
    res_secs = [
        max(0.0, (r.resolved_at - r.first_seen_at).total_seconds())
        for r in windowed
        if r.resolved_at is not None
    ]
    mtta = _timing(ack_secs, len(windowed), MTTA_DEFINITION)
    mttr = _timing(res_secs, len(windowed), MTTR_DEFINITION)
    actioned = len(human_actioned & windowed_ids)
    action_rate = ActionRate(
        total=len(windowed),
        actioned=actioned,
        rate=round(actioned / len(windowed), 4) if windowed else None,
    )

    for r in windowed:
        daily[r.first_seen_at.date()].incidents_opened += 1
    for r in inc_rows:
        if r.resolved_at is not None and cutoff <= r.resolved_at <= now:
            daily[r.resolved_at.date()].incidents_resolved += 1

    # ---- data downtime ---------------------------------------------------------
    by_dataset: dict[int, list[tuple[datetime, datetime]]] = {}
    for r in inc_rows:
        by_dataset.setdefault(r.dataset_id, []).append((r.first_seen_at, r.resolved_at or now))
    ds_minutes: dict[int, float] = {}
    for ds_id, intervals in by_dataset.items():
        per_day = merged_downtime_by_day(intervals, cutoff, now)
        if not per_day:
            continue
        ds_minutes[ds_id] = sum(per_day.values()) / 60.0
        for day, secs in per_day.items():
            daily[day].downtime_minutes += secs / 60.0
    top_ids = sorted(ds_minutes, key=lambda k: (-ds_minutes[k], k))[:TOP_N]
    names = _dataset_names(db, top_ids)
    downtime_top = [
        {"dataset_id": i, "name": names.get(i, f"#{i}"), "minutes": round(ds_minutes[i], 1)}
        for i in top_ids
    ]
    downtime_total = round(sum(ds_minutes.values()), 1)
    for p in daily.values():
        p.downtime_minutes = round(p.downtime_minutes, 1)

    # ---- noise funnel: one grouped scan over ix_exc_first_seen -----------------
    exc_window = (exc.first_seen_at >= cutoff, exc.first_seen_at <= now)
    status_rows = db.execute(
        _scoped(
            select(
                exc.status,
                func.count(),
                func.sum(case((exc.marked_at.isnot(None), 1), else_=0)),
            ).where(*exc_window),
            exc.dataset_id,
            scope,
        ).group_by(exc.status)
    ).all()
    by_status = {s: int(n) for s, n, _ in status_rows}
    created = sum(by_status.values())
    triaged = sum(int(t or 0) for _, _, t in status_rows)
    suppressed = by_status.get("expected", 0) + by_status.get("muted", 0)
    resolved = by_status.get("resolved", 0)
    still_open = by_status.get("open", 0) + by_status.get("acknowledged", 0)
    funnel = Funnel(
        created=created,
        triaged=triaged,
        suppressed=suppressed,
        resolved=resolved,
        still_open=still_open,
        triaged_pct=_pct(triaged, created),
        suppressed_pct=_pct(suppressed, created),
        resolved_pct=_pct(resolved, created),
        still_open_pct=_pct(still_open, created),
    )

    exc_day = func.date(exc.first_seen_at)
    for day, n in db.execute(
        _scoped(select(exc_day, func.count()).where(*exc_window), exc.dataset_id, scope).group_by(
            exc_day
        )
    ):
        point = daily.get(_as_date(day))
        if point is not None:
            point.exceptions_created += int(n)

    # ---- check hygiene ------------------------------------------------------------
    chk = models.Check
    ds = models.Dataset
    failing = case((run.status.in_(("fail", "error")), 1), else_=0)
    nf_runs = func.count().label("runs")
    never_failed_rows = db.execute(
        _scoped(
            select(chk.id, chk.name, ds.id, ds.display_name, ds.table_name, nf_runs)
            .select_from(run)
            .join(chk, chk.id == run.check_id)
            .join(ds, ds.id == chk.dataset_id)
            .where(
                chk.status == "active",
                run.started_at >= now - timedelta(days=HYGIENE_LOOKBACK_DAYS),
            ),
            run.dataset_id,
            scope,
        )
        .group_by(chk.id, chk.name, ds.id, ds.display_name, ds.table_name)
        .having(func.sum(failing) == 0)
        .order_by(nf_runs.desc(), chk.id)
        .limit(HYGIENE_LIST_CAP)
    ).all()
    never_failed = [_item(r) for r in never_failed_rows]

    n_exc = func.count().label("n")
    untriaged_rows = db.execute(
        _scoped(
            select(chk.id, chk.name, ds.id, ds.display_name, ds.table_name, n_exc)
            .select_from(exc)
            .join(chk, chk.id == exc.check_id)
            .join(ds, ds.id == chk.dataset_id)
            .where(*exc_window),
            exc.dataset_id,
            scope,
        )
        .group_by(chk.id, chk.name, ds.id, ds.display_name, ds.table_name)
        .having(func.count() >= UNTRIAGED_MIN_EXCEPTIONS, func.count(exc.marked_at) == 0)
        .order_by(n_exc.desc(), chk.id)
        .limit(HYGIENE_LIST_CAP)
    ).all()
    untriaged = [_item(r) for r in untriaged_rows]

    # Portable SQL median: rank runs per check, keep the middle one/two, average.
    ranked = _scoped(
        select(
            run.check_id,
            run.violation_count,
            func.row_number()
            .over(partition_by=run.check_id, order_by=(run.violation_count, run.id))
            .label("rn"),
            func.count().over(partition_by=run.check_id).label("n"),
        ).where(run.started_at >= cutoff, run.started_at <= now),
        run.dataset_id,
        scope,
    ).subquery()
    med = func.avg(ranked.c.violation_count).label("median")
    medians = (
        select(ranked.c.check_id, med)
        .where(2 * ranked.c.rn >= ranked.c.n, 2 * ranked.c.rn <= ranked.c.n + 2)
        .group_by(ranked.c.check_id)
        .subquery()
    )
    noisy_rows = db.execute(
        select(chk.id, chk.name, ds.id, ds.display_name, ds.table_name, medians.c.median)
        .select_from(medians)
        .join(chk, chk.id == medians.c.check_id)
        .join(ds, ds.id == chk.dataset_id)
        .where(medians.c.median > 0)
        .order_by(medians.c.median.desc(), chk.id)
        .limit(TOP_N)
    ).all()
    noisy = [_item(r) for r in noisy_rows]

    return OpsSummary(
        days=days,
        window_start=cutoff,
        window_end=now,
        mtta=mtta,
        mttr=mttr,
        action_rate=action_rate,
        downtime_total_minutes=downtime_total,
        downtime_top=downtime_top,
        funnel=funnel,
        never_failed=never_failed,
        untriaged=untriaged,
        noisy=noisy,
        daily=[daily[k] for k in sorted(daily)],
        definitions={
            "mtta": MTTA_DEFINITION,
            "mttr": MTTR_DEFINITION,
            "action_rate": ACTION_RATE_DEFINITION,
            "downtime": DOWNTIME_DEFINITION,
            "funnel": FUNNEL_DEFINITION,
            "never_failed": NEVER_FAILED_DEFINITION,
            "untriaged": UNTRIAGED_DEFINITION,
            "noisy": NOISY_DEFINITION,
        },
    )


def _item(row) -> HygieneItem:
    check_id, check_name, ds_id, display, table, value = row
    return HygieneItem(
        check_id=check_id,
        check_name=check_name,
        dataset_id=ds_id,
        dataset_name=display or table,
        value=round(float(value), 2),
    )


def _dataset_names(db: Session, ids: list[int]) -> dict[int, str]:
    if not ids:
        return {}
    ds = models.Dataset
    return {
        i: (display or table)
        for i, display, table in db.execute(
            select(ds.id, ds.display_name, ds.table_name).where(ds.id.in_(ids))
        )
    }

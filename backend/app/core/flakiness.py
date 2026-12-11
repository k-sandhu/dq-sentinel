"""Flaky-check detection (#61), computed in SQL for a whole page of checks.

A check is *flaky* when its outcome flipped pass <-> not-pass at least
``min_flips`` times across its last ``window`` runs (and it has >= 4 runs).

Hysteresis, so the badge itself is not flaky: a check stays flagged while its
last ``window`` runs still contain any flip *and* the longer 2x``window`` history
met the threshold. It only clears once the last ``window`` runs are stable
(zero flips). This is a stateless approximation of "once flagged, require
``window`` consecutive stable runs to clear" — no stored flag to drift.

One window-function query (ROW_NUMBER + LAG, supported by SQLite >= 3.25 and
Postgres) per call regardless of the number of checks. #62 (auto-tuning) should
reuse ``flaky_check_ids`` rather than re-deriving flip counts.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import CheckRun

WINDOW = 10
MIN_FLIPS = 3
MIN_RUNS = 4


def flip_stats(db: Session, check_ids: Iterable[int], window: int = WINDOW) -> dict[int, tuple[int, int, int]]:
    """check_id -> (runs_in_window, flips_in_window, flips_in_2x_window)."""
    ids = list({int(i) for i in check_ids})
    if not ids:
        return {}
    ranked = (
        select(
            CheckRun.check_id.label("check_id"),
            CheckRun.status.label("status"),
            func.row_number()
            .over(partition_by=CheckRun.check_id, order_by=CheckRun.id.desc())
            .label("rn"),
        )
        .where(CheckRun.check_id.in_(ids))
        .subquery()
    )
    is_pass = case((ranked.c.status == "pass", 1), else_=0)
    prev = func.lag(is_pass).over(partition_by=ranked.c.check_id, order_by=ranked.c.rn)
    # flip on row rn = outcome differs from the next-newer run (rn - 1).
    flips = (
        select(
            ranked.c.check_id,
            ranked.c.rn,
            case((prev.is_(None), 0), (prev != is_pass, 1), else_=0).label("flip"),
        )
        .where(ranked.c.rn <= 2 * window)
        .subquery()
    )
    in_window = flips.c.rn <= window
    agg = select(
        flips.c.check_id,
        func.sum(case((in_window, 1), else_=0)),
        func.sum(case((in_window, flips.c.flip), else_=0)),
        func.sum(flips.c.flip),
    ).group_by(flips.c.check_id)
    return {int(cid): (int(n or 0), int(recent or 0), int(total or 0)) for cid, n, recent, total in db.execute(agg)}


def flaky_check_ids(
    db: Session, check_ids: Iterable[int], window: int = WINDOW, min_flips: int = MIN_FLIPS
) -> set[int]:
    out: set[int] = set()
    for cid, (n, recent, total) in flip_stats(db, check_ids, window).items():
        if n < MIN_RUNS:
            continue
        if recent >= min_flips or (recent >= 1 and total >= min_flips):
            out.add(cid)
    return out


def is_flaky(db: Session, check_id: int, window: int = WINDOW, min_flips: int = MIN_FLIPS) -> bool:
    return check_id in flaky_check_ids(db, [check_id], window, min_flips)

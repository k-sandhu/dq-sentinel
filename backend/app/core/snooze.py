"""Snooze-with-expiry for muted exceptions (#61).

A snooze is ``status="muted"`` plus ``snoozed_until``. Expiry is evaluated
wherever the state is *read or acted on* — the exceptions API (list/triage) and
the runner's reconcile of a re-sighted row — so an expired snooze lapses without
any worker sweep (API-only deployments stay truthful). ``snoozed_until`` NULL is
a plain mute without expiry (pre-#61 behaviour).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app import models
from app.core.events import record_event

MAX_SNOOZE_HOURS = 720  # 30 days: "snoozed forever" recreates the noise problem


def snooze_expired(exc: models.ExceptionRecord, now: datetime) -> bool:
    """True when ``exc`` is a muted record whose snooze has lapsed (boundary inclusive)."""
    return exc.status == "muted" and exc.snoozed_until is not None and exc.snoozed_until <= now


def lapse(db: Session, exc: models.ExceptionRecord) -> None:
    """Reopen one expired snooze and write the timeline event (caller commits)."""
    exc.status = "open"
    exc.snoozed_until = None
    exc.version = (exc.version or 1) + 1  # status change -> optimistic bump (#156)
    record_event(db, exc, "system", from_status="muted", to_status="open", comment="snooze expired")


def lapse_expired(db: Session, now: datetime, ids: list[int] | None = None) -> int:
    """Reopen every expired snooze (optionally limited to ``ids``). Returns the count.

    Selective (indexed on status) and usually empty, so cheap enough to run on
    each exceptions read. Does not commit.
    """
    q = db.query(models.ExceptionRecord).filter(
        models.ExceptionRecord.status == "muted",
        models.ExceptionRecord.snoozed_until.isnot(None),
        models.ExceptionRecord.snoozed_until <= now,
    )
    if ids is not None:
        q = q.filter(models.ExceptionRecord.id.in_(ids))
    expired = q.all()
    for exc in expired:
        lapse(db, exc)
    return len(expired)

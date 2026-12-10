"""Operations analytics endpoint (#248): MTTA/MTTR, noise funnel, data downtime and
check hygiene for the Reliability page's Operations tab (#249).

Aggregates only (no row data), so any authenticated user may read — but always
scoped to the datasets on connections the caller can see.
"""

from dataclasses import asdict

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import ops_metrics
from app.db import get_db
from app.security import get_current_user, visible_dataset_ids

router = APIRouter(prefix="/ops", tags=["ops"])


@router.get("/summary", response_model=schemas.OpsSummaryOut)
def summary(
    days: int = Query(ops_metrics.DEFAULT_DAYS, ge=1, le=3650),
    domain: str | None = Query(None, max_length=255),
    team: str | None = Query(None, max_length=255),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Response metrics over the rolling UTC window ``[now - days, now]``.

    ``days`` is clamped to 7..90 (the effective value is echoed back) so nobody
    requests a multi-year scan of exception_records. ``domain``/``team`` narrow to
    datasets whose table knowledge matches (trimmed, case-insensitive)."""
    scope = ops_metrics.dataset_scope(visible_dataset_ids(db, user), domain, team)
    s = ops_metrics.compute_summary(db, scope, days)
    return schemas.OpsSummaryOut(
        days=s.days,
        window_start=s.window_start,
        window_end=s.window_end,
        window_label=f"last {s.days}d (UTC)",
        domain=(domain or "").strip() or None,
        team=(team or "").strip() or None,
        mtta=schemas.OpsTimingOut(**asdict(s.mtta)),
        mttr=schemas.OpsTimingOut(**asdict(s.mttr)),
        action_rate=schemas.OpsActionRateOut(**asdict(s.action_rate)),
        downtime=schemas.OpsDowntimeOut(
            total_minutes=s.downtime_total_minutes,
            top=[schemas.OpsDowntimeDatasetOut(**d) for d in s.downtime_top],
            definition=ops_metrics.DOWNTIME_DEFINITION,
        ),
        funnel=schemas.OpsFunnelOut(**asdict(s.funnel)),
        hygiene=schemas.OpsHygieneOut(
            never_failed=[schemas.OpsHygieneItemOut(**asdict(i)) for i in s.never_failed],
            untriaged=[schemas.OpsHygieneItemOut(**asdict(i)) for i in s.untriaged],
            noisy=[schemas.OpsHygieneItemOut(**asdict(i)) for i in s.noisy],
            definitions={
                k: v
                for k, v in s.definitions.items()
                if k in ("never_failed", "untriaged", "noisy")
            },
        ),
        daily=[schemas.OpsDailyPointOut(**asdict(p)) for p in s.daily],
    )

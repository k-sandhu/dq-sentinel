"""SLA definitions + reliability rollups (issue #102)."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import sla as sla_core
from app.db import get_db
from app.security import (
    assert_connection_role,
    connection_role,
    get_current_user,
    require_role,
    visible_connection_ids,
)

router = APIRouter(prefix="/sla", tags=["sla"])


def _scope_label(db: Session, sla: models.SLADefinition) -> tuple[str, int | None]:
    if sla.scope == "check":
        chk = db.get(models.Check, sla.scope_id)
        if chk is None:
            return f"check {sla.scope_id} (deleted)", None
        return chk.name, chk.dataset_id
    ds = db.get(models.Dataset, sla.scope_id)
    if ds is None:
        return f"dataset {sla.scope_id} (deleted)", None
    return (ds.display_name or ds.table_name), ds.id


def _sla_out(
    db: Session,
    sla: models.SLADefinition,
    scope: tuple[str, int | None] | None = None,
    latest: models.SLAEvaluation | None = None,
    *,
    prefetched: bool = False,
) -> schemas.SLAOut:
    """Pass ``scope``/``latest`` with ``prefetched=True`` when serializing a list
    (see ``_sla_outs``) so a page costs a constant number of queries."""
    label, dataset_id = scope if scope is not None else _scope_label(db, sla)
    if not prefetched:
        latest = sla_core.latest_evaluation(db, sla.id)
    return schemas.SLAOut(
        id=sla.id,
        name=sla.name,
        scope=sla.scope,
        scope_id=sla.scope_id,
        target_type=sla.target_type,
        objective=sla.objective,
        window=sla.window,
        enabled=sla.enabled,
        created_at=sla.created_at,
        scope_label=label,
        dataset_id=dataset_id,
        latest=schemas.SLAEvaluationOut.model_validate(latest) if latest else None,
    )


def _scope_connection_id(db: Session, scope: str, scope_id: int) -> int | None:
    """Connection that owns an SLA's target, or None when the target is gone."""
    if scope == "check":
        chk = db.get(models.Check, scope_id)
        if chk is None:
            return None
        scope_id = chk.dataset_id
    ds = db.get(models.Dataset, scope_id)
    return ds.connection_id if ds is not None else None


def _visible(db: Session, sla: models.SLADefinition, vis: set[int] | None) -> bool:
    # An SLA reveals its target's name and reliability, so it is scoped exactly
    # like the dataset it measures (#72). Orphaned SLAs: unrestricted users only.
    return vis is None or _scope_connection_id(db, sla.scope, sla.scope_id) in vis


def _get_sla(db: Session, user: models.User, sla_id: int, min_role: str | None = None) -> models.SLADefinition:
    """404 for missing AND invisible (same body); 403 only when visible but under-privileged."""
    sla = db.get(models.SLADefinition, sla_id)
    if sla is None or not _visible(db, sla, visible_connection_ids(db, user)):
        raise HTTPException(404, "SLA not found")
    if min_role is not None:
        conn_id = _scope_connection_id(db, sla.scope, sla.scope_id)
        if conn_id is not None:
            assert_connection_role(db, user, conn_id, min_role)
    return sla


def _validate_scope(db: Session, user: models.User, scope: str, scope_id: int) -> None:
    conn_id = _scope_connection_id(db, scope, scope_id)
    if conn_id is None or connection_role(db, user, conn_id) is None:  # missing == invisible
        raise HTTPException(404, "Check not found" if scope == "check" else "Dataset not found")
    assert_connection_role(db, user, conn_id, "editor")


def _sla_outs(db: Session, slas: list[models.SLADefinition]) -> list[schemas.SLAOut]:
    """Batch twin of ``_sla_out``: scope labels and each SLA's latest evaluation
    come from three bounded queries instead of two lookups per SLA (perf)."""
    if not slas:
        return []
    check_ids = {s.scope_id for s in slas if s.scope == "check"}
    ds_ids = {s.scope_id for s in slas if s.scope != "check"}
    checks = {
        cid: (name, did)
        for cid, name, did in db.query(models.Check.id, models.Check.name, models.Check.dataset_id)
        .filter(models.Check.id.in_(check_ids))
    } if check_ids else {}
    datasets = {
        did: display or table
        for did, display, table in db.query(
            models.Dataset.id, models.Dataset.display_name, models.Dataset.table_name
        ).filter(models.Dataset.id.in_(ds_ids))
    } if ds_ids else {}
    # Latest evaluation per SLA = the highest id (same rule as latest_evaluation).
    latest_ids = (
        db.query(func.max(models.SLAEvaluation.id))
        .filter(models.SLAEvaluation.sla_id.in_([s.id for s in slas]))
        .group_by(models.SLAEvaluation.sla_id)
    )
    latest = {
        e.sla_id: e
        for e in db.query(models.SLAEvaluation).filter(models.SLAEvaluation.id.in_(latest_ids))
    }
    out = []
    for s in slas:
        if s.scope == "check":
            hit = checks.get(s.scope_id)
            scope = (hit[0], hit[1]) if hit else (f"check {s.scope_id} (deleted)", None)
        else:
            name = datasets.get(s.scope_id)
            scope = (name, s.scope_id) if name is not None else (f"dataset {s.scope_id} (deleted)", None)
        out.append(_sla_out(db, s, scope, latest.get(s.id), prefetched=True))
    return out


def _visible_slas(
    db: Session, slas: list[models.SLADefinition], vis: set[int] | None
) -> list[models.SLADefinition]:
    """Batched ``_visible`` for list endpoints: two bounded lookups instead of
    one or two ``db.get`` per SLA (perf), same rule as ``_visible``."""
    if vis is None:
        return slas
    check_ids = {s.scope_id for s in slas if s.scope == "check"}
    check_ds = dict(
        db.query(models.Check.id, models.Check.dataset_id).filter(models.Check.id.in_(check_ids))
    ) if check_ids else {}
    ds_ids = {s.scope_id for s in slas if s.scope != "check"} | set(check_ds.values())
    ds_conn = dict(
        db.query(models.Dataset.id, models.Dataset.connection_id).filter(models.Dataset.id.in_(ds_ids))
    ) if ds_ids else {}

    def conn_of(s: models.SLADefinition) -> int | None:
        did = check_ds.get(s.scope_id) if s.scope == "check" else s.scope_id
        return ds_conn.get(did) if did is not None else None

    return [s for s in slas if conn_of(s) in vis]


@router.get("", response_model=list[schemas.SLAOut])
def list_slas(
    dataset_id: int | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    vis = visible_connection_ids(db, user)
    slas = _visible_slas(db, db.query(models.SLADefinition).order_by(models.SLADefinition.id).all(), vis)
    out = _sla_outs(db, slas)
    if dataset_id is not None:
        out = [o for o in out if o.dataset_id == dataset_id]
    return out


@router.post("", response_model=schemas.SLAOut, status_code=201)
def create_sla(
    body: schemas.SLAIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    _validate_scope(db, user, body.scope, body.scope_id)
    sla = sla_core.create_sla_definition(
        db, user,
        name=body.name,
        scope=body.scope,
        scope_id=body.scope_id,
        target_type=body.target_type,
        objective=body.objective,
        window=body.window,
        enabled=body.enabled,
    )
    db.commit()
    db.refresh(sla)
    return _sla_out(db, sla)


# NOTE: declared before /{sla_id} so "reliability" isn't matched as an id.
@router.get("/reliability", response_model=schemas.ReliabilityOut)
def reliability(db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    vis = visible_connection_ids(db, user)
    rows = _sla_outs(
        db, _visible_slas(db, db.query(models.SLADefinition).order_by(models.SLADefinition.id).all(), vis)
    )
    breached = sum(1 for r in rows if r.latest and r.latest.breached)
    # worst first: breached SLAs, then by error budget consumed
    rows.sort(key=lambda r: (not (r.latest and r.latest.breached), -(r.latest.budget_consumed if r.latest else 0.0)))
    return schemas.ReliabilityOut(total=len(rows), breached=breached, slas=rows)


@router.get("/{sla_id}", response_model=schemas.SLADetailOut)
def get_sla(sla_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)):
    sla = _get_sla(db, user, sla_id)
    base = _sla_out(db, sla)
    evals = (
        db.query(models.SLAEvaluation)
        .filter(models.SLAEvaluation.sla_id == sla_id)
        .order_by(models.SLAEvaluation.id.desc())
        .limit(60)
        .all()
    )
    evals.reverse()  # oldest -> newest for the burn-down chart
    return schemas.SLADetailOut(
        **base.model_dump(),
        evaluations=[schemas.SLAEvaluationOut.model_validate(e) for e in evals],
    )


@router.patch("/{sla_id}", response_model=schemas.SLAOut)
def update_sla(
    sla_id: int,
    body: schemas.SLAUpdate,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    sla = _get_sla(db, user, sla_id, "editor")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(sla, field, value)
    db.flush()
    sla_core.evaluate_sla(db, sla)
    db.commit()
    db.refresh(sla)
    return _sla_out(db, sla)


@router.post("/{sla_id}/evaluate", response_model=schemas.SLAOut)
def evaluate_now(
    sla_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    sla = _get_sla(db, user, sla_id, "editor")
    sla_core.evaluate_sla(db, sla)
    db.commit()
    return _sla_out(db, sla)


@router.delete("/{sla_id}", status_code=204)
def delete_sla(
    sla_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    sla = _get_sla(db, user, sla_id, "editor")
    db.delete(sla)  # cascade deletes evaluations
    db.commit()

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import sla as sla_core
from app.core.audit import audit
from app.db import get_db
from app.security import (
    assert_connection_role,
    assert_dataset_visible,
    get_current_user,
    require_role,
)

router = APIRouter(prefix="/datasets/{dataset_id}/knowledge", tags=["knowledge"])


@router.get("", response_model=schemas.KnowledgeOut)
def get_knowledge(
    dataset_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)
):
    ds = assert_dataset_visible(db, user, dataset_id)  # visible-or-404 (#159)
    k = ds.knowledge
    if k is None:
        return schemas.KnowledgeOut(dataset_id=dataset_id)
    return schemas.KnowledgeOut.model_validate(k)


def _editable_dataset(db: Session, user: models.User, dataset_id: int) -> models.Dataset:
    ds = assert_dataset_visible(db, user, dataset_id)
    # Knowledge drives redaction (pii_columns) for the dataset's connection (#159).
    assert_connection_role(db, user, ds.connection_id, "editor")
    return ds


@router.put("", response_model=schemas.KnowledgeOut)
def put_knowledge(
    dataset_id: int,
    body: schemas.KnowledgeIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    # Knowledge carries maintenance windows that suppress notifications (#61):
    # _editable_dataset requires editor on THIS connection, not just a global role.
    ds = _editable_dataset(db, user, dataset_id)
    k = ds.knowledge
    if k is None:
        k = models.TableKnowledge(dataset_id=dataset_id)
        db.add(k)
    old_windows = list(k.maintenance_windows or [])
    data = body.model_dump()
    # Omitted suggestions mean "leave them": a stale knowledge form must not wipe
    # the suggestions a fresh profile computed (#245).
    if data.get("pii_suggestions") is None:
        data.pop("pii_suggestions", None)
    for field, value in data.items():
        setattr(k, field, value)
    k.updated_by_id = user.id
    audit(
        db,
        user,
        "knowledge.update",
        "dataset",
        dataset_id,
        importance=k.importance,
        pii_columns_count=len(k.pii_columns or []),
    )
    if old_windows != (k.maintenance_windows or []):
        # Suppression must be auditable: "why didn't we get paged on the 14th?"
        audit(
            db, user, "knowledge.maintenance_windows", "dataset", dataset_id,
            before=old_windows, after=k.maintenance_windows,
        )
    # Turn a freshness SLA target into a tracked SLA (#102): the metadata was inert before.
    if k.freshness_sla_hours:
        sla_core.ensure_freshness_sla(db, dataset_id, user.id)
    db.commit()
    db.refresh(k)
    return schemas.KnowledgeOut.model_validate(k)


def _decide(
    db: Session, user: models.User, dataset_id: int, column: str, decision: str
) -> schemas.KnowledgeOut:
    """Human confirmation of a PII suggestion (#245). Accept is the ONLY path from a
    suggestion to enforcement: it appends the column to ``pii_columns`` — the list
    every redaction path already reads — and is audited with the list's new size."""
    ds = _editable_dataset(db, user, dataset_id)
    k = ds.knowledge
    suggestions = list(k.pii_suggestions or []) if k is not None else []
    idx = next((i for i, s in enumerate(suggestions) if s.get("column") == column), None)
    if k is None or idx is None:
        raise HTTPException(404, "No PII suggestion for that column")
    current = suggestions[idx]
    if decision == "dismissed" and current.get("status") != "suggested":
        raise HTTPException(409, f"Suggestion is already {current.get('status')}")
    # Reassign new lists (never mutate in place): plain JSON columns don't track mutation.
    suggestions[idx] = {**current, "status": decision}
    k.pii_suggestions = suggestions
    if decision == "accepted":
        pii = list(k.pii_columns or [])
        if column.lower() not in {str(c).lower() for c in pii}:
            pii.append(column)
        k.pii_columns = pii
    k.updated_by_id = user.id
    audit(
        db,
        user,
        "knowledge.pii_accept" if decision == "accepted" else "knowledge.pii_dismiss",
        "dataset",
        dataset_id,
        column=column,
        category=current.get("category"),
        score=current.get("score"),
        pii_columns_count=len(k.pii_columns or []),
    )
    db.commit()
    db.refresh(k)
    return schemas.KnowledgeOut.model_validate(k)


@router.post("/pii-suggestions/accept", response_model=schemas.KnowledgeOut)
def accept_pii_suggestion(
    dataset_id: int,
    body: schemas.PiiDecisionIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    return _decide(db, user, dataset_id, body.column, "accepted")


@router.post("/pii-suggestions/dismiss", response_model=schemas.KnowledgeOut)
def dismiss_pii_suggestion(
    dataset_id: int,
    body: schemas.PiiDecisionIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    return _decide(db, user, dataset_id, body.column, "dismissed")

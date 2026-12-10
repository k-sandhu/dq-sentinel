from fastapi import APIRouter, Depends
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
    ds = assert_dataset_visible(db, user, dataset_id)  # 404 on invisible connections (#159)
    k = ds.knowledge
    if k is None:
        return schemas.KnowledgeOut(dataset_id=dataset_id)
    return schemas.KnowledgeOut.model_validate(k)


@router.put("", response_model=schemas.KnowledgeOut)
def put_knowledge(
    dataset_id: int,
    body: schemas.KnowledgeIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    ds = assert_dataset_visible(db, user, dataset_id)
    # Knowledge now carries maintenance windows that suppress notifications (#61):
    # require editor on THIS connection, not just a global editor role.
    assert_connection_role(db, user, ds.connection_id, "editor")
    k = ds.knowledge
    if k is None:
        k = models.TableKnowledge(dataset_id=dataset_id)
        db.add(k)
    old_windows = list(k.maintenance_windows or [])
    for field, value in body.model_dump().items():
        setattr(k, field, value)
    k.updated_by_id = user.id
    audit(db, user, "knowledge.update", "dataset", dataset_id, importance=k.importance)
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

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import sla as sla_core
from app.core.audit import audit
from app.db import get_db
from app.security import assert_connection_role, assert_dataset_visible, get_current_user, require_role

router = APIRouter(prefix="/datasets/{dataset_id}/knowledge", tags=["knowledge"])


@router.get("", response_model=schemas.KnowledgeOut)
def get_knowledge(
    dataset_id: int, db: Session = Depends(get_db), user: models.User = Depends(get_current_user)
):
    ds = assert_dataset_visible(db, user, dataset_id)  # 404 for missing AND ungranted (#72)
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
    assert_connection_role(db, user, ds.connection_id, "editor")  # editor ON this connection (#159)
    k = ds.knowledge
    if k is None:
        k = models.TableKnowledge(dataset_id=dataset_id)
        db.add(k)
    for field, value in body.model_dump().items():
        setattr(k, field, value)
    k.updated_by_id = user.id
    audit(db, user, "knowledge.update", "dataset", dataset_id, importance=k.importance)
    # Turn a freshness SLA target into a tracked SLA (#102): the metadata was inert before.
    if k.freshness_sla_hours:
        sla_core.ensure_freshness_sla(db, dataset_id, user.id)
    db.commit()
    db.refresh(k)
    return schemas.KnowledgeOut.model_validate(k)

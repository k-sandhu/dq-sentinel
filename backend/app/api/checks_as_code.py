"""Checks-as-code endpoints (#238): export, plan, apply.

API/CI-first (usable with a scoped service-account token, #229): export is a
read (any role, scoped to visible connections); plan is a read-only diff that
needs the editor role; apply needs editor globally AND on every connection the
bundle touches, and applies exactly the reviewed plan (``plan_hash``) or nothing.
Format spec: docs/checks-as-code-format.md.
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import checks_as_code as cac
from app.db import get_db
from app.security import get_current_user, require_role, visible_connection_ids

router = APIRouter(prefix="/checks-as-code", tags=["checks-as-code"])


def _parse(body: schemas.ChecksAsCodePlanIn) -> dict:
    try:
        return cac.parse_bundle(body.bundle)
    except cac.BundleError as exc:
        raise HTTPException(422, {"message": "Invalid bundle.", "errors": exc.errors}) from exc


@router.get("/export")
def export_bundle(
    dataset_id: list[int] | None = Query(default=None),
    connection: str | None = None,
    format: Literal["yaml", "json"] = "yaml",
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Canonical bundle of the caller's visible checks (optionally narrowed to
    datasets / one connection). Invisible ids are silently absent — exactly like
    nonexistent ones, so nothing leaks across grants (#72)."""
    q = (
        db.query(models.Check)
        .join(models.Dataset, models.Dataset.id == models.Check.dataset_id)
        .filter(
            models.Check.status != "archived",
            models.Check.origin.notin_(cac.MANAGED_ELSEWHERE),
        )
    )
    vis = visible_connection_ids(db, user)
    if vis is not None:
        q = q.filter(models.Dataset.connection_id.in_(vis))
    if dataset_id:
        q = q.filter(models.Check.dataset_id.in_(dataset_id))
    if connection is not None:
        q = q.join(models.Connection, models.Connection.id == models.Dataset.connection_id).filter(
            models.Connection.name == connection
        )
    bundle = cac.serialize_bundle(db, q.all())
    if format == "json":
        return bundle
    return Response(cac.bundle_to_yaml(bundle), media_type="application/yaml")


@router.post("/plan", response_model=schemas.PlanOut)
def plan(
    body: schemas.ChecksAsCodePlanIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    """Read-only terraform-style diff of a bundle against live checks."""
    bundle = _parse(body)
    out = cac.compute_plan(db, user, bundle, prune=body.prune)
    db.rollback()  # belt and braces: a plan never writes
    return out


@router.post("/apply", response_model=schemas.ApplyResultOut)
def apply(
    body: schemas.ChecksAsCodeApplyIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    """Apply exactly the reviewed plan: 422 if the bundle has errors, 404/403 if any
    referenced connection lacks an editor grant, 409 if live state changed since
    the plan (``plan_hash`` mismatch). Atomic — nothing is written on any refusal."""
    bundle = _parse(body)
    try:
        result = cac.apply_plan(db, user, bundle, body.plan_hash, prune=body.prune)
    except cac.PlanRejected as exc:
        db.rollback()
        raise HTTPException(exc.status_code, exc.detail) from exc
    db.commit()
    return result

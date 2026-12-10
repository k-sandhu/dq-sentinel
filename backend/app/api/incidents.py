"""Authenticated incident lifecycle APIs."""

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import String, cast, func, or_
from sqlalchemy.orm import Session

from app import models, schemas
from app.api._filters import LIKE_ESCAPE, contains_pattern
from app.core.incidents import acknowledge_incident, resolve_incident
from app.db import get_db
from app.security import (
    assert_connection_role,
    assert_dataset_visible,
    get_current_user,
    require_role,
    visible_dataset_ids,
)

router = APIRouter(prefix="/incidents", tags=["incidents"])


def _display_name(user: models.User | None) -> str | None:
    if user is None:
        return None
    return user.name or user.email


def _incident_out(db: Session, incident: models.Incident) -> schemas.IncidentOut:
    out = schemas.IncidentOut.model_validate(incident)
    ds = db.get(models.Dataset, incident.dataset_id)
    if ds is not None:
        out.dataset_name = ds.display_name or ds.table_name
    check = db.get(models.Check, incident.check_id)
    if check is not None:
        out.check_name = check.name
    return out


def _event_out(db: Session, ev: models.IncidentEvent) -> schemas.IncidentEventOut:
    out = schemas.IncidentEventOut.model_validate(ev)
    out.user = _display_name(db.get(models.User, ev.user_id)) if ev.user_id else None
    return out


def _visible_incident_or_404(
    db: Session, user: models.User, incident_id: int
) -> models.Incident:
    """Load an incident the caller may see, raising 404 with an IDENTICAL body for a
    missing id AND one on an invisible connection — distinct detail strings would let
    sequential id probing reveal which out-of-scope incidents exist (#72 review). The
    visibility rule stays in assert_dataset_visible; here we only normalize its detail."""
    incident = db.get(models.Incident, incident_id)
    if incident is None:
        raise HTTPException(404, "Incident not found")
    try:
        assert_dataset_visible(db, user, incident.dataset_id)
    except HTTPException:
        # Same body as the missing case: never reveal that this id exists elsewhere.
        raise HTTPException(404, "Incident not found") from None
    return incident


def _load_incident_for_mutation(
    db: Session, user: models.User, incident_id: int
) -> models.Incident:
    """Fetch an incident for a write (ack/resolve), enforcing grant scoping BEFORE the
    mutation (the core helpers commit). A global editor must not change an incident on a
    connection they can't see or only view (#72): 404 (indistinguishable from missing)
    for invisible, 403 for a visible connection the caller lacks editor on. Mirrors
    exceptions_api.py's editor-on-connection gate for triage/comments."""
    incident = _visible_incident_or_404(db, user, incident_id)
    ds = db.get(models.Dataset, incident.dataset_id)  # visibility-checked above; identity-mapped
    assert_connection_role(db, user, ds.connection_id, "editor")  # 403 for a view-only grant
    return incident


@router.get("", response_model=list[schemas.IncidentOut])
def list_incidents(
    response: Response,
    status: str | None = None,
    dataset_id: int | None = None,
    check_id: int | None = None,
    severity: str | None = None,
    q: str = Query("", max_length=200),
    limit: int = 50,
    offset: int = 0,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    query = db.query(models.Incident)
    visible_ds = visible_dataset_ids(db, user)
    if visible_ds is not None:  # restrict to incidents on granted connections (#159/#179)
        query = query.filter(models.Incident.dataset_id.in_(visible_ds))
    if status:
        query = query.filter(models.Incident.status == status)
    if dataset_id is not None:
        query = query.filter(models.Incident.dataset_id == dataset_id)
    if check_id is not None:
        query = query.filter(models.Incident.check_id == check_id)
    if severity:
        query = query.filter(models.Incident.severity == severity)
    needle_text = q.strip()
    if needle_text:
        # Server-side search (#210): the client used to filter only the fetched page of
        # 25, so an incident on page 2 read as "not found" and the pager counted the
        # unfiltered page. Applied as an extra AND over the grant-scoped query above, so
        # a search term narrows visibility and can never widen it. lower()+LIKE (not
        # ILIKE) keeps matching identical on SQLite and PostgreSQL; contains_pattern
        # escapes %/_ so a pasted dedup key matches literally.
        needle = contains_pattern(needle_text.lower())
        check_ids = db.query(models.Check.id).filter(
            func.lower(models.Check.name).like(needle, escape=LIKE_ESCAPE)
        )
        query = query.filter(
            or_(
                func.lower(models.Incident.title).like(needle, escape=LIKE_ESCAPE),
                func.lower(models.Incident.dedupe_key).like(needle, escape=LIKE_ESCAPE),
                func.lower(cast(models.Incident.external_refs, String)).like(
                    needle, escape=LIKE_ESCAPE
                ),
                models.Incident.check_id.in_(check_ids),
            )
        )
    response.headers["X-Total-Count"] = str(query.count())
    incidents = (
        query.order_by(models.Incident.last_seen_at.desc(), models.Incident.id.desc())
        .offset(max(offset, 0))
        .limit(min(max(limit, 1), 200))
        .all()
    )
    return _incident_outs(db, incidents)


def _incident_outs(db: Session, incidents: list[models.Incident]) -> list[schemas.IncidentOut]:
    """Serialize a page with two IN(...) name lookups instead of a dataset + check
    fetch per row (perf: a 50-row page cost ~100 extra queries). Same display
    fields as ``_incident_out``."""
    ds_ids = {i.dataset_id for i in incidents}
    check_ids = {i.check_id for i in incidents}
    ds_names = {
        did: display or table
        for did, display, table in db.query(
            models.Dataset.id, models.Dataset.display_name, models.Dataset.table_name
        ).filter(models.Dataset.id.in_(ds_ids))
    } if ds_ids else {}
    check_names = dict(
        db.query(models.Check.id, models.Check.name).filter(models.Check.id.in_(check_ids))
    ) if check_ids else {}
    outs = []
    for incident in incidents:
        out = schemas.IncidentOut.model_validate(incident)
        if incident.dataset_id in ds_names:
            out.dataset_name = ds_names[incident.dataset_id]
        if incident.check_id in check_names:
            out.check_name = check_names[incident.check_id]
        outs.append(out)
    return outs


@router.get("/{incident_id}", response_model=schemas.IncidentDetailOut)
def get_incident(
    incident_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    incident = _visible_incident_or_404(db, user, incident_id)
    out = schemas.IncidentDetailOut(**_incident_out(db, incident).model_dump())
    out.events = [_event_out(db, ev) for ev in incident.events]
    return out


@router.post("/{incident_id}/ack", response_model=schemas.IncidentDetailOut)
def ack_incident(
    incident_id: int,
    body: schemas.IncidentActionIn | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    incident = _load_incident_for_mutation(db, user, incident_id)
    acknowledge_incident(db, incident, user, body.note if body else "")
    return get_incident(incident_id, db, user)


@router.post("/{incident_id}/resolve", response_model=schemas.IncidentDetailOut)
def resolve_incident_endpoint(
    incident_id: int,
    body: schemas.IncidentActionIn | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    incident = _load_incident_for_mutation(db, user, incident_id)
    resolve_incident(db, incident, user, body.note if body else "")
    return get_incident(incident_id, db, user)

import csv
import io
import json
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, case, func
from sqlalchemy.orm import Query as SAQuery
from sqlalchemy.orm import Session

from app import models, schemas
from app.api._filters import LIKE_ESCAPE, contains_pattern
from app.api.serialize import ExceptionRefs, exception_event_out, exception_out
from app.core.attribution import build_attribution
from app.core.audit import audit
from app.core.events import record_event
from app.core.snooze import lapse_expired
from app.db import get_db
from app.models import utcnow
from app.security import (
    assert_connection_role,
    assert_dataset_visible,
    get_current_user,
    require_role,
    visible_dataset_ids,
)

router = APIRouter(prefix="/exceptions", tags=["exceptions"])

# Bulk-operation cap (#56): bounds transaction size + event-write amplification.
MAX_BULK_IDS = 1000
# Data-egress control (#57): exports are capped, not just for performance.
EXPORT_CAP = 10_000
SORT_OPTIONS = {"newest", "oldest", "occurrences", "severity"}
SEVERITY_ORDER = case(
    (models.Check.severity == "error", 0),
    (models.Check.severity == "warn", 1),
    else_=2,
)


_UNSET = object()


def _filtered(
    db: Session,
    *,
    dataset_id: int | None = None,
    check_id: int | None = None,
    run_id: int | None = None,
    status: list[str] | None = None,
    severity: list[str] | None = None,
    check_type: str | None = None,
    assignee: str | None = None,
    recurrence: str | None = None,
    seen_since: datetime | None = None,
    q: str | None = None,
    current_user: models.User | None = None,
    visible_ds=_UNSET,
) -> SAQuery:
    """Shared filter construction for list / facets / export (#57).

    Joins Check so severity/check_type/check-name filters work. Every common
    combination starts from an indexed column ((dataset_id, status),
    (status, last_seen_at), (check_id, fingerprint)).
    """
    query = db.query(models.ExceptionRecord).join(
        models.Check, models.Check.id == models.ExceptionRecord.check_id
    )
    if dataset_id is not None:
        query = query.filter(models.ExceptionRecord.dataset_id == dataset_id)
    if check_id is not None:
        query = query.filter(models.ExceptionRecord.check_id == check_id)
    if run_id is not None:
        query = query.filter(models.ExceptionRecord.run_id == run_id)
    if status:
        query = query.filter(models.ExceptionRecord.status.in_(status))
    if severity:
        query = query.filter(models.Check.severity.in_(severity))
    if check_type:
        query = query.filter(models.Check.check_type == check_type)
    if assignee:
        if assignee == "me" and current_user is not None:
            query = query.filter(models.ExceptionRecord.assigned_to_id == current_user.id)
        elif assignee == "none":
            query = query.filter(models.ExceptionRecord.assigned_to_id.is_(None))
        elif assignee.isdigit():
            query = query.filter(models.ExceptionRecord.assigned_to_id == int(assignee))
    if recurrence == "new":
        query = query.filter(
            models.ExceptionRecord.first_seen_at >= utcnow() - timedelta(hours=24)
        )
    elif recurrence == "recurring":
        query = query.filter(models.ExceptionRecord.occurrence_count >= 2)
    if seen_since is not None:
        query = query.filter(models.ExceptionRecord.last_seen_at >= seen_since)
    if q:
        # Escaped: a typed % or _ is literal text, not a wildcard — an unescaped
        # "%" in the triage search box otherwise matched every exception (#282/#273).
        needle = contains_pattern(q.lower())
        query = query.filter(
            func.lower(models.ExceptionRecord.reason).like(needle, escape=LIKE_ESCAPE)
            | func.lower(models.ExceptionRecord.note).like(needle, escape=LIKE_ESCAPE)
            | func.lower(models.Check.name).like(needle, escape=LIKE_ESCAPE)
        )
    # Connection-grant scoping (#159): restrict to exceptions on datasets whose
    # connection the caller may see. None -> unrestricted (admin / zero-grant).
    # ``visible_ds`` lets a caller issuing several filtered queries resolve the
    # grant subquery once (perf); omitted -> computed here.
    if current_user is not None:
        if visible_ds is _UNSET:
            visible_ds = visible_dataset_ids(db, current_user)
        if visible_ds is not None:
            query = query.filter(models.ExceptionRecord.dataset_id.in_(visible_ds))
    return query


def _apply_sort(query: SAQuery, sort: str) -> SAQuery:
    """Every sort appends `id desc` as a deterministic tie-breaker — unstable
    pagination that drops/dupes rows across pages destroys analyst trust (#57)."""
    exc = models.ExceptionRecord
    if sort == "oldest":
        return query.order_by(exc.id.asc())
    if sort == "occurrences":
        return query.order_by(exc.occurrence_count.desc(), exc.id.desc())
    if sort == "severity":
        return query.order_by(SEVERITY_ORDER, exc.id.desc())
    return query.order_by(exc.id.desc())  # newest (default)


# Repeatable query params are declared once here and reused across endpoints.
def _common_filters(
    dataset_id: int | None = None,
    check_id: int | None = None,
    run_id: int | None = None,
    status: list[str] | None = Query(default=None),
    severity: list[str] | None = Query(default=None),
    check_type: str | None = None,
    assignee: str | None = None,
    recurrence: str | None = None,
    seen_since: datetime | None = None,
    q: str | None = None,
) -> dict:
    return {
        "dataset_id": dataset_id,
        "check_id": check_id,
        "run_id": run_id,
        "status": status,
        "severity": severity,
        "check_type": check_type,
        "assignee": assignee,
        "recurrence": recurrence,
        "seen_since": seen_since,
        "q": q,
    }


@router.get("", response_model=schemas.ExceptionPage)
def list_exceptions(
    filters: dict = Depends(_common_filters),
    sort: str = "newest",
    limit: int = 50,
    # `limit` clamps but `offset` 422s (#274). They are not the same kind of
    # input: a too-large limit has an obvious server-side answer (cap it, and the
    # envelope echoes the applied value), while a negative page has none —
    # clamping -5 to 0 quietly answers a different question. Raw, it reached the
    # driver: Postgres errors ("OFFSET must not be negative") -> 500, SQLite
    # silently serves page 1.
    offset: int = Query(default=0, ge=0, le=schemas.MAX_OFFSET),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    # Expired snoozes lapse at read time (#61) so the list is truthful without a
    # worker sweep. Usually a no-op indexed probe; only commits when it changed rows.
    if lapse_expired(db, utcnow()):
        db.commit()
    query = _filtered(db, current_user=user, **filters)
    # Plain COUNT over the filtered join instead of Query.count()'s
    # SELECT count(*) FROM (SELECT <every column> ...) wrapper (perf pass 2).
    total = query.with_entities(func.count(models.ExceptionRecord.id)).scalar() or 0
    limit = min(max(limit, 1), 500)
    excs = _apply_sort(query, sort).offset(offset).limit(limit).all()
    refs = ExceptionRefs(db, excs)  # 3 batched lookups instead of up to 4 per row (perf)
    return schemas.ExceptionPage(
        items=[exception_out(db, e, refs) for e in excs], total=total, limit=limit, offset=offset
    )


@router.get("/facets", response_model=schemas.ExceptionFacets)
def exception_facets(
    filters: dict = Depends(_common_filters),
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Counts for the filter bar + saved-view badges. Each facet excludes its OWN
    dimension (standard faceted search) but comes from the SAME filter snapshot as
    the list total — mismatched chip/table counts erode daily-user trust (#57)."""

    # Grant visibility is resolved ONCE and reused by both queries below.
    visible = visible_dataset_ids(db, user)

    # status / severity / check_type facets + total from ONE grouped query (perf
    # pass 2: was four scans + a COUNT(*) subquery). The base filter drops all
    # three faceted dimensions; each facet then re-applies the OTHER two in
    # Python over the (status, severity, check_type) cube — a few hundred rows
    # at most — so every facet still excludes only its OWN dimension, and the
    # total (all three applied) is exactly the list endpoint's COUNT. Python
    # matching mirrors the SQL: IN/== on exact strings, NULL never matches.
    status_f, severity_f, type_f = filters["status"], filters["severity"], filters["check_type"]
    cube = (
        _filtered(
            db,
            current_user=user,
            visible_ds=visible,
            **{**filters, "status": None, "severity": None, "check_type": None},
        )
        .with_entities(
            models.ExceptionRecord.status,
            models.Check.severity,
            models.Check.check_type,
            func.count(models.ExceptionRecord.id),
        )
        .group_by(models.ExceptionRecord.status, models.Check.severity, models.Check.check_type)
        .all()
    )

    def keep(value, wanted, *, multi: bool) -> bool:
        if not wanted:  # same truthiness test as _filtered: empty == unfiltered
            return True
        return value is not None and (value in wanted if multi else value == wanted)

    status: dict[str, int] = {}
    severity: dict[str, int] = {}
    check_type: dict[str, int] = {}
    total = 0
    for st, sev, ctype, n in cube:
        n = int(n)
        st_ok = keep(st, status_f, multi=True)
        sev_ok = keep(sev, severity_f, multi=True)
        type_ok = keep(ctype, type_f, multi=False)
        if sev_ok and type_ok and st is not None:
            status[str(st)] = status.get(str(st), 0) + n
        if st_ok and type_ok and sev is not None:
            severity[str(sev)] = severity.get(str(sev), 0) + n
        if st_ok and sev_ok and ctype is not None:
            check_type[str(ctype)] = check_type.get(str(ctype), 0) + n
        if st_ok and sev_ok and type_ok:
            total += n

    # Datasets facet: count by dataset, top 20 by count. (No own-dimension to
    # drop here — dataset filtering is by id and rarely multi-select in v1.)
    ds_rows = (
        _filtered(db, current_user=user, visible_ds=visible, **filters)
        .with_entities(
            models.ExceptionRecord.dataset_id,
            models.Dataset.table_name,
            func.count(models.ExceptionRecord.id),
        )
        .join(models.Dataset, models.Dataset.id == models.ExceptionRecord.dataset_id)
        .group_by(models.ExceptionRecord.dataset_id, models.Dataset.table_name)
        .order_by(func.count(models.ExceptionRecord.id).desc())
        .limit(20)
        .all()
    )
    datasets = [
        schemas.FacetEntry(id=int(did), name=name or "", count=int(c)) for did, name, c in ds_rows
    ]
    return schemas.ExceptionFacets(
        status=status, severity=severity, check_type=check_type, datasets=datasets, total=total
    )


@router.get("/view-counts", response_model=schemas.ExceptionViewCounts)
def exception_view_counts(
    dataset_id: int | None = None,
    run_id: int | None = None,
    check_id: int | None = None,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    """Counts for the built-in saved-view chips. Unlike /facets (filter-relative,
    single-dimension), each of these is the absolute row count of the view's exact
    param set — a chip click replaces the filters, so its badge must equal the
    total the user will see after clicking (UX benchmark P1: the "New today" chip
    previously advertised the all-open facet count while its filters returned 0).

    The optional dataset/run/check params mirror a pinned workspace embedding
    (the dataset Exceptions tab pins its scope outside the URL filters) so the
    badges stay equal to what each chip shows there too (codex review). All six
    counts come from ONE conditional-aggregate query over the open+expected
    slice, with grant visibility computed once — not six serial COUNTs."""
    now_24h = utcnow() - timedelta(hours=24)
    exc = models.ExceptionRecord
    is_open = exc.status == "open"

    def tally(cond) -> object:
        return func.coalesce(func.sum(case((cond, 1), else_=0)), 0)

    q = (
        db.query(
            tally(and_(is_open, exc.assigned_to_id == user.id)).label("my_open"),
            tally(and_(is_open, exc.first_seen_at >= now_24h)).label("new_today"),
            tally(and_(is_open, models.Check.severity == "error")).label("high_severity"),
            tally(and_(is_open, exc.occurrence_count >= 2)).label("recurring"),
            tally(and_(is_open, exc.assigned_to_id.is_(None))).label("unassigned"),
            tally(exc.status == "expected").label("expected"),
        )
        .select_from(exc)
        .join(models.Check, models.Check.id == exc.check_id)
        # Every badge counts only open or expected rows — bound the scan to that
        # slice (prefix of the existing (status, ...) indexes).
        .filter(exc.status.in_(["open", "expected"]))
    )
    vis = visible_dataset_ids(db, user)
    if vis is not None:
        q = q.filter(exc.dataset_id.in_(vis))
    if dataset_id is not None:
        q = q.filter(exc.dataset_id == dataset_id)
    if run_id is not None:
        q = q.filter(exc.run_id == run_id)
    if check_id is not None:
        q = q.filter(exc.check_id == check_id)
    row = q.one()
    return schemas.ExceptionViewCounts(
        my_open=int(row.my_open),
        new_today=int(row.new_today),
        high_severity=int(row.high_severity),
        recurring=int(row.recurring),
        unassigned=int(row.unassigned),
        expected=int(row.expected),
    )


def _csv_safe(value) -> str:
    """Neutralize spreadsheet formula injection: prefix a leading '=','+','-','@',
    tab or CR with a single quote before Excel/Sheets can evaluate it (#57)."""
    s = "" if value is None else str(value)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _audit_safe_filters(filters: dict) -> dict:
    safe: dict = {}
    for key, value in filters.items():
        if value in (None, [], ""):
            continue
        if isinstance(value, datetime):
            safe[key] = value.isoformat()
        elif key == "q":
            safe[key] = {"present": True, "length": len(value)}
        else:
            safe[key] = value
    return safe


def _audit_safe_sort(sort: str) -> str:
    return sort if sort in SORT_OPTIONS else "newest"


@router.get("/export.csv")
def export_csv(
    filters: dict = Depends(_common_filters),
    sort: str = "newest",
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),
):
    base_query = _filtered(db, current_user=user, **filters)
    matching_count = base_query.count()
    query = _apply_sort(base_query, sort).limit(EXPORT_CAP)
    rows = query.all()
    # Resolve display fields without N+1 per row.
    ds_names = {d.id: d.table_name for d in db.query(models.Dataset).all()}
    user_names = {u.id: (u.name or u.email) for u in db.query(models.User).all()}
    checks = {
        c.id: c
        for c in db.query(models.Check.id, models.Check.name, models.Check.check_type, models.Check.severity)
    }
    audit(
        db,
        user,
        "exception.export",
        "exception",
        None,
        filters=_audit_safe_filters(filters),
        sort=_audit_safe_sort(sort),
        matching_count=matching_count,
        exported_count=len(rows),
        export_cap=EXPORT_CAP,
        truncated=matching_count > len(rows),
    )
    db.commit()
    columns = [
        "id", "dataset", "check", "check_type", "severity", "status", "reason",
        "occurrence_count", "first_seen_at", "last_seen_at", "assigned_to", "note", "row_data",
    ]

    def generate():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(columns)
        yield buf.getvalue()
        buf.seek(0)
        buf.truncate(0)
        for e in rows:
            check = checks.get(e.check_id)
            writer.writerow(
                [
                    e.id,
                    _csv_safe(ds_names.get(e.dataset_id, "")),
                    _csv_safe(check.name if check else ""),
                    _csv_safe(check.check_type if check else ""),
                    _csv_safe(check.severity if check else ""),
                    _csv_safe(e.status),
                    _csv_safe(e.reason),
                    e.occurrence_count,
                    e.first_seen_at.isoformat() if e.first_seen_at else "",
                    e.last_seen_at.isoformat() if e.last_seen_at else "",
                    _csv_safe(user_names.get(e.assigned_to_id, "")),
                    _csv_safe(e.note),
                    _csv_safe(json.dumps(e.row_data, default=str)),
                ]
            )
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)

    return StreamingResponse(
        generate(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=exceptions.csv"},
    )


def _assert_editor_on_exception_connections(db: Session, user: models.User, excs: list) -> None:
    """Require editor on the connection behind every exception being mutated (#159):
    global editor + visibility is not enough — a viewer-grant holder must not change
    triage state. Raises 403 (visible, under-role), consistent with the other
    mutation surfaces (``/query/run``, register, profile)."""
    ds_ids = {e.dataset_id for e in excs}
    conn_ids = {
        cid
        for (cid,) in db.query(models.Dataset.connection_id)
        .filter(models.Dataset.id.in_(ds_ids))
        .all()
    }
    for cid in conn_ids:
        assert_connection_role(db, user, cid, "editor")


@router.post("/triage", response_model=list[schemas.ExceptionOut])
def triage(
    body: schemas.TriageIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    if not body.ids:
        raise HTTPException(422, "No exception ids provided")
    if len(body.ids) > MAX_BULK_IDS:
        raise HTTPException(422, f"Too many ids (max {MAX_BULK_IDS})")
    # 422 if the body would do nothing.
    if body.status is None and not body.note and body.assigned_to_id is None and not body.clear_assignee:
        raise HTTPException(422, "Nothing to do: provide a status, note, or assignment change")
    if body.snooze_hours is not None and body.status != "muted":
        raise HTTPException(422, "snooze_hours requires status='muted'")
    # Validate a new assignee references an active user (deactivated users keep
    # existing assignments but cannot receive new ones).
    if body.assigned_to_id is not None:
        target = db.get(models.User, body.assigned_to_id)
        if target is None or not target.is_active:
            raise HTTPException(422, "Assignee must be an active user")

    # Lock the rows so the optimistic-concurrency check is atomic (#156). FOR
    # UPDATE is a no-op on SQLite (which serializes writers anyway); on Postgres
    # a concurrent triager blocks until we commit, then sees the bumped version.
    exc_q = db.query(models.ExceptionRecord).filter(models.ExceptionRecord.id.in_(body.ids))
    visible_ds = visible_dataset_ids(db, user)
    if visible_ds is not None:  # only triage exceptions on granted connections (#159)
        exc_q = exc_q.filter(models.ExceptionRecord.dataset_id.in_(visible_ds))
    excs = exc_q.with_for_update().all()
    if not excs:
        raise HTTPException(404, "No matching exceptions found")
    _assert_editor_on_exception_connections(db, user, excs)  # editor-on-connection (#159)

    # Optimistic concurrency: when the client sends the versions it last read,
    # reject the whole batch if any listed row changed underneath it (HTTP 409)
    # so a stale UI / concurrent triager can't silently clobber analyst state.
    if body.expected_versions:
        # Fail closed: once the client opts into version checking it must cover
        # every row it's mutating — a partial map would leave the omitted rows
        # unguarded. (Omitting expected_versions entirely stays backward-compatible.)
        missing = sorted(e.id for e in excs if e.id not in body.expected_versions)
        if missing:
            raise HTTPException(
                422,
                {
                    "message": "expected_versions must include every id being triaged",
                    "missing_ids": missing,
                },
            )
        conflicts = sorted(
            e.id for e in excs if body.expected_versions[e.id] != e.version
        )
        if conflicts:
            raise HTTPException(
                409,
                {
                    "message": "Some exceptions changed since you loaded them; refresh and retry",
                    "conflict_ids": conflicts,
                },
            )

    now = utcnow()
    # Prior state, read under the row lock, returned so the UI can offer a real Undo
    # that re-applies it through this same endpoint (#212) — every undo step is then
    # an ordinary audited status ExceptionEvent, nothing is rewritten.
    previous_status = {e.id: e.status for e in excs}
    # Lapse any expired snoozes in this batch first (#61) — keeps the API truthful
    # for worker-less deployments and gives the event trail its "snooze expired".
    lapse_expired(db, now, ids=[e.id for e in excs])
    snooze_until = now + timedelta(hours=body.snooze_hours) if body.snooze_hours else None
    for e in excs:
        touched = False
        note_recorded = False  # the note reaches the history exactly once (#272)
        # Status change (+ event) only when it actually differs.
        if body.status is not None and body.status != e.status:
            old = e.status
            e.status = body.status
            record_event(
                db, e, "status", user_id=user.id,
                from_status=old, to_status=body.status, comment=body.note,
            )
            touched = True
            note_recorded = bool(body.note)  # carried by the transition itself
        # Snooze bookkeeping (#61): any status write resets it; a muted+snooze_hours
        # write (re)sets the expiry, even when the row was already muted.
        if body.status is not None:
            new_until = snooze_until if body.status == "muted" else None
            if new_until != e.snoozed_until:
                e.snoozed_until = new_until
                if new_until is not None:
                    record_event(
                        db, e, "system", user_id=user.id,
                        comment=f"snoozed until {new_until:%Y-%m-%d %H:%M} UTC ({body.snooze_hours}h)",
                    )
                touched = True
        # Assignment change (+ event); assignee name goes in the comment.
        if body.assigned_to_id is not None:
            e.assigned_to_id = body.assigned_to_id
            name = _display_name_for(db, body.assigned_to_id)
            record_event(db, e, "assign", user_id=user.id, comment=f"assigned to {name}")
            touched = True
        elif body.clear_assignee:
            e.assigned_to_id = None
            record_event(db, e, "assign", user_id=user.id, comment="unassigned")
            touched = True
        # Any note the status event did not already carry becomes its own comment
        # event (#272). The condition used to be `not touched`, so a note sent with
        # an *assignment* was silently dropped from the append-only history: an
        # assign event's comment slot holds a machine-written label ("assigned to
        # X") that the UI renders as the event title and suppresses as a body, so
        # there is nowhere in it for analyst prose to live. Keying off
        # `note_recorded` instead of `touched` also keeps a status+note action to a
        # single copy of the note.
        if body.note and not note_recorded:
            record_event(db, e, "comment", user_id=user.id, comment=body.note)
        # Back-compat: `note` mirrors the latest note; marked_by/at semantics kept.
        if body.note:
            e.note = body.note
        if touched or body.note:
            e.marked_by_id = user.id
            e.marked_at = now
            e.version = (e.version or 1) + 1  # optimistic-concurrency bump (#156)
    # One audit row per batch (#30); ExceptionEvent has the per-row record (#56).
    audit(
        db, user, "exception.triage", "exception", None, count=len(excs), status=body.status,
        snooze_hours=body.snooze_hours,
    )
    db.commit()
    refs = ExceptionRefs(db, excs)  # bulk triage returns up to 1000 rows (perf)
    out = [exception_out(db, e, refs) for e in excs]
    for row in out:
        row.previous_status = previous_status[row.id]
    return out


def _display_name_for(db: Session, user_id: int) -> str:
    u = db.get(models.User, user_id)
    return (u.name or u.email) if u else "unknown"


@router.get("/{exc_id}/events", response_model=list[schemas.ExceptionEventOut])
def list_events(
    exc_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),  # any authenticated user (viewers included)
):
    exc = db.get(models.ExceptionRecord, exc_id)
    if exc is None:
        raise HTTPException(404, "Exception not found")
    assert_dataset_visible(db, user, exc.dataset_id)  # exception on a visible connection (#159)
    events = (
        db.query(models.ExceptionEvent)
        .filter(models.ExceptionEvent.exception_id == exc_id)
        .order_by(models.ExceptionEvent.id)
        .all()
    )
    return [exception_event_out(db, ev) for ev in events]


@router.get("/{exc_id}/attribution", response_model=schemas.ExceptionAttributionOut)
def get_attribution(
    exc_id: int,
    db: Session = Depends(get_db),
    user: models.User = Depends(get_current_user),  # viewer-readable (no triage)
):
    """Deterministic good-vs-bad sample + column attribution — "why it failed" (#176).
    Fetched only when the drawer opens, off the hot list path (like /events). PII is
    redacted and capped server-side; non-computable cases return an honest reason."""
    exc = db.get(models.ExceptionRecord, exc_id)
    if exc is None:
        raise HTTPException(404, "Exception not found")
    assert_dataset_visible(db, user, exc.dataset_id)  # 404 for an ungranted connection (#159)
    return build_attribution(db, exc)


@router.post("/{exc_id}/comments", response_model=schemas.ExceptionEventOut, status_code=201)
def add_comment(
    exc_id: int,
    body: schemas.CommentIn,
    db: Session = Depends(get_db),
    user: models.User = Depends(require_role("editor")),
):
    # Lock + optimistic concurrency: a standalone comment mutates `note` — the
    # same field triage edits — so it must bump `version` (and may check an
    # expected version) or a concurrent triager would clobber the latest note (#156).
    exc_q = db.query(models.ExceptionRecord).filter(models.ExceptionRecord.id == exc_id)
    visible_ds = visible_dataset_ids(db, user)
    if visible_ds is not None:  # 404 for an exception on a connection the user can't see (#159)
        exc_q = exc_q.filter(models.ExceptionRecord.dataset_id.in_(visible_ds))
    exc = exc_q.with_for_update().one_or_none()
    if exc is None:
        raise HTTPException(404, "Exception not found")
    # Editor on this exception's connection (a viewer-grant can read but not comment) (#159).
    assert_connection_role(db, user, db.get(models.Dataset, exc.dataset_id).connection_id, "editor")
    if body.expected_version is not None and body.expected_version != exc.version:
        raise HTTPException(
            409,
            {"message": "Exception changed since you loaded it; refresh and retry",
             "conflict_ids": [exc.id]},
        )
    ev = record_event(db, exc, "comment", user_id=user.id, comment=body.comment)
    exc.note = body.comment  # latest-note convenience
    exc.version = (exc.version or 1) + 1  # note changed -> optimistic-concurrency bump (#156)
    db.commit()
    db.refresh(ev)
    return exception_event_out(db, ev)

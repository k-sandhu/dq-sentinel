"""Checks-as-code (#238): the canonical bundle serializer, parser, planner and applier.

A *bundle* is the portable, secret-free description of a set of checks (format
spec: ``docs/checks-as-code-format.md``). Connections and datasets are referenced
by NAME, never id, and never defined — a bundle cannot carry a DSN.

* ``serialize_bundle`` — THE serializer (export endpoint and #177's pane share it).
  Deterministic: datasets, checks and param keys are emitted in a fixed order, so
  export -> plan of the same instance is always an empty plan.
* ``parse_bundle`` — YAML/dict -> validated bundle dict, path-qualified errors.
* ``compute_plan`` — read-only terraform-style diff against live state.
* ``apply_plan`` — re-plans, verifies the reviewed ``plan_hash``, then writes ONLY
  through ``core.check_authoring`` so validation, audit and ``CheckVersion`` history
  are inherited, not reimplemented. Never partial: any error -> nothing written.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any

import yaml
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app import models, schemas
from app.core import check_authoring, incidents
from app.core.audit import audit
from app.core.check_types import CHECK_TYPES, validate_check
from app.security import assert_connection_role, connection_role

BUNDLE_VERSION = 1
CODE_ORIGIN = "code"
# Checks reconciled by another owner — the dataset monitor pack ("system") and data
# contracts ("contract"). A bundle never exports, matches or prunes them: their
# owner would fight the bundle (or a prune would silently strip baseline coverage).
MANAGED_ELSEWHERE = ("system", "contract")
# Param keys holding source SQL: always emitted as double-quoted YAML literals so a
# reviewer sees the exact string and no YAML construct can alter it.
_QUOTED_PARAMS = ("sql", "where")
_MAX_BUNDLE_CHARS = 2_000_000
_NULLABLE = ("schedule_kind", "schedule_expr")


class BundleError(ValueError):
    """Shape/parse failure. ``errors`` is ``[{path, message}]``."""

    def __init__(self, errors: list[dict[str, str]]):
        self.errors = errors
        super().__init__("; ".join(f"{e['path'] or '<root>'}: {e['message']}" for e in errors))


class PlanRejected(Exception):
    """apply_plan refused before writing anything. ``status_code`` 422 (errors) / 409 (stale)."""

    def __init__(self, status_code: int, detail: Any):
        self.status_code = status_code
        self.detail = detail
        super().__init__(str(detail))


def _canonical(obj: Any) -> Any:
    """Deep copy with every mapping's keys sorted (stable diffs and hashes)."""
    return json.loads(json.dumps(obj, sort_keys=True, default=str))


def _hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _dataset_label(conn_name: str, schema_name: str | None, table: str) -> str:
    return f"{conn_name}/{schema_name + '.' if schema_name else ''}{table}"


# ---- serializer ---------------------------------------------------------------------


def _pii_columns(ds: models.Dataset) -> set[str]:
    k = ds.knowledge
    return {str(c).lower() for c in (k.pii_columns or [])} if k is not None else set()


def _check_entry(c: models.Check, pii: set[str]) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": c.name, "type": c.check_type}
    if c.column_name is not None:
        entry["column"] = c.column_name
    entry["params"] = _canonical(c.params or {})
    entry["severity"] = c.severity
    entry["schedule_kind"] = c.schedule_kind
    entry["schedule_expr"] = c.schedule_expr
    entry["status"] = c.status
    # Rationale is free text that LLM/heuristic generators may have written with
    # sample values in it: never export it for a PII column. Absent rationale means
    # "unmanaged" in a bundle, so the round-trip stays an empty plan.
    if c.rationale and not (c.column_name and c.column_name.lower() in pii):
        entry["rationale"] = c.rationale
    return entry


def serialize_bundle(db: Session, checks: list[models.Check]) -> dict[str, Any]:
    """Bundle dict for the given checks, grouped by dataset, names-not-ids.

    THE shared serializer (#177's export pane and the export endpoint both call
    it). Archived checks and checks owned by another manager are skipped. Key
    order is fixed and datasets/checks are sorted, so output is deterministic."""
    by_ds: dict[int, list[models.Check]] = {}
    for c in checks:
        if c.status == "archived" or c.origin in MANAGED_ELSEWHERE:
            continue
        by_ds.setdefault(c.dataset_id, []).append(c)
    datasets: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
    for ds_id, ds_checks in by_ds.items():
        ds = db.get(models.Dataset, ds_id)
        if ds is None:
            continue
        conn = ds.connection
        pii = _pii_columns(ds)
        entry: dict[str, Any] = {"connection": conn.name}
        if ds.schema_name:
            entry["schema"] = ds.schema_name
        entry["table"] = ds.table_name
        entry["checks"] = [
            _check_entry(c, pii) for c in sorted(ds_checks, key=lambda c: (c.name, c.id))
        ]
        datasets.append(((conn.name, ds.schema_name or "", ds.table_name), entry))
    datasets.sort(key=lambda t: t[0])
    return {"version": BUNDLE_VERSION, "datasets": [d for _, d in datasets]}


class _Quoted(str):
    pass


class _Dumper(yaml.SafeDumper):
    def ignore_aliases(self, data: Any) -> bool:  # never emit &anchors / *aliases
        return True


_Dumper.add_representer(
    _Quoted, lambda d, v: d.represent_scalar("tag:yaml.org,2002:str", str(v), style='"')
)


def bundle_to_yaml(bundle: dict[str, Any]) -> str:
    """Canonical YAML text. ``sql``/``where`` params are double-quoted literals."""
    doc = _canonical(bundle)
    # _canonical sorted keys; restore the canonical (spec) key order.
    ordered = {"version": doc["version"], "datasets": []}
    for ds in doc.get("datasets", []):
        out: dict[str, Any] = {"connection": ds["connection"]}
        if ds.get("schema"):
            out["schema"] = ds["schema"]
        out["table"] = ds["table"]
        out["checks"] = []
        for c in ds.get("checks", []):
            params = {
                k: _Quoted(v) if k in _QUOTED_PARAMS and isinstance(v, str) else v
                for k, v in (c.get("params") or {}).items()
            }
            entry = {k: c[k] for k in ("name", "type", "column") if k in c}
            entry["params"] = params
            entry.update({k: c[k] for k in ("severity", "schedule_kind", "schedule_expr", "status", "rationale") if k in c})
            out["checks"].append(entry)
        ordered["datasets"].append(out)
    return yaml.dump(ordered, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=1_000_000)


# ---- parser -------------------------------------------------------------------------


class _NoAliasLoader(yaml.SafeLoader):
    """safe_load minus YAML aliases (no billion-laughs expansion in a request)."""

    def compose_node(self, parent, index):  # type: ignore[override]
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()
            raise yaml.composer.ComposerError(
                None, None, "YAML aliases are not allowed in bundles", event.start_mark
            )
        return super().compose_node(parent, index)


def _loc(loc: tuple[Any, ...]) -> str:
    out = ""
    for part in loc:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += ("." if out else "") + str(part)
    return out


def parse_bundle(text_or_obj: str | dict[str, Any]) -> dict[str, Any]:
    """``yaml.safe_load`` (or pass-through dict) + shape validation via
    ``schemas.BundleIn``. Raises ``BundleError`` (a ValueError) with path-qualified
    messages, e.g. ``datasets[2].checks[0].severity``."""
    obj: Any = text_or_obj
    if isinstance(text_or_obj, str):
        if len(text_or_obj) > _MAX_BUNDLE_CHARS:
            raise BundleError([{"path": "", "message": f"bundle exceeds {_MAX_BUNDLE_CHARS} characters"}])
        try:
            obj = yaml.load(text_or_obj, Loader=_NoAliasLoader)  # noqa: S506 - SafeLoader subclass
        except yaml.YAMLError as exc:
            raise BundleError([{"path": "", "message": f"invalid YAML: {exc}"}]) from None
    if not isinstance(obj, dict):
        raise BundleError([{"path": "", "message": "bundle must be a mapping with 'version' and 'datasets'"}])
    try:
        model = schemas.BundleIn.model_validate(obj)
    except ValidationError as exc:
        raise BundleError(
            [{"path": _loc(tuple(e["loc"])), "message": e["msg"]} for e in exc.errors()]
        ) from None
    bundle = model.model_dump(by_alias=True)
    errors: list[dict[str, str]] = []
    seen_ds: dict[tuple, int] = {}
    for i, ds in enumerate(bundle["datasets"]):
        key = (ds["connection"], ds["schema"], ds["table"])
        if key in seen_ds:
            errors.append({"path": f"datasets[{i}]", "message": f"duplicate dataset (also datasets[{seen_ds[key]}])"})
        seen_ds.setdefault(key, i)
        names: dict[str, int] = {}
        for j, c in enumerate(ds["checks"]):
            if c["name"] in names:
                errors.append({
                    "path": f"datasets[{i}].checks[{j}].name",
                    "message": f"duplicate check name {c['name']!r} (also checks[{names[c['name']]}])",
                })
            names.setdefault(c["name"], j)
    if errors:
        raise BundleError(errors)
    return bundle


# ---- planner ------------------------------------------------------------------------


@dataclass
class _Ops:
    creates: list[tuple[models.Dataset, dict[str, Any]]] = field(default_factory=list)
    updates: list[tuple[models.Check, dict[str, Any]]] = field(default_factory=list)
    deletes: list[models.Check] = field(default_factory=list)
    connection_ids: set[int] = field(default_factory=set)


def _known_columns(db: Session, ds: models.Dataset) -> set[str] | None:
    """Lower-cased column names from the latest schema snapshot, else profile.
    ``None`` when the dataset was never introspected (column existence unverifiable)."""
    snap = (
        db.query(models.SchemaSnapshot)
        .filter(models.SchemaSnapshot.dataset_id == ds.id)
        .order_by(models.SchemaSnapshot.id.desc())
        .first()
    )
    cols = snap.columns if snap is not None else None
    if not cols:
        prof = (
            db.query(models.Profile)
            .filter(models.Profile.dataset_id == ds.id)
            .order_by(models.Profile.id.desc())
            .first()
        )
        cols = prof.columns if prof is not None else None
    if not cols:
        return None
    return {str(c.get("name", "")).lower() for c in cols if isinstance(c, dict)}


def _live_def(c: models.Check) -> dict[str, Any]:
    return {
        "name": c.name,
        "type": c.check_type,
        "column": c.column_name,
        "params": _canonical(c.params or {}),
        "severity": c.severity,
        "schedule_kind": c.schedule_kind,
        "schedule_expr": c.schedule_expr,
        "status": c.status,
        "rationale": c.rationale or "",
    }


def _desired(
    cb: dict[str, Any], columns: set[str] | None, path: str, errors: list[dict[str, str]]
) -> dict[str, Any] | None:
    """Normalize one incoming check exactly as the authoring path would, or record
    a path-qualified error and return None."""
    if cb["type"] not in CHECK_TYPES:
        errors.append({"path": f"{path}.type", "message": f"unknown check type {cb['type']!r}"})
        return None
    col = cb["column"]
    if col is not None and columns is not None and col.lower() not in columns:
        errors.append({"path": f"{path}.column", "message": f"unknown column {col!r} on this dataset"})
        return None
    try:
        params = validate_check(cb["type"], col, cb["params"])
    except Exception as exc:  # noqa: BLE001 - any validator failure is a bundle error
        where = ".column" if "requires a column" in str(exc) else ".params"
        errors.append({"path": f"{path}{where}", "message": str(exc)})
        return None
    try:
        check_authoring.validate_schedule(cb["schedule_kind"], cb["schedule_expr"])
    except ValueError as exc:
        errors.append({"path": f"{path}.schedule_expr", "message": str(exc)})
        return None
    return {**cb, "params": _canonical(params)}


_SCALAR_FIELDS = ("name", "column", "severity", "schedule_kind", "schedule_expr", "status", "rationale")


def _diff(live: dict[str, Any], want: dict[str, Any]) -> dict[str, dict[str, Any]]:
    changes: dict[str, dict[str, Any]] = {}
    for f in _SCALAR_FIELDS:
        if f == "rationale" and want.get("rationale") is None:
            continue  # absent rationale = unmanaged
        if live[f] != want[f]:
            changes[f] = {"before": live[f], "after": want[f]}
    lp, wp = live["params"], want["params"]
    for k in sorted(set(lp) | set(wp)):
        if k not in lp or k not in wp or lp[k] != wp[k]:
            changes[f"params.{k}"] = {"before": lp.get(k), "after": wp.get(k)}
    return changes


def _update_payload(want: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for f in changes:
        if f.startswith("params."):
            out["params"] = want["params"]
        elif f == "column":
            out["column_name"] = want["column"]
        else:
            out[f] = want[f]
    out["change_note"] = "checks-as-code apply"
    return out


def _action(label: str, name: str, check_type: str, column: str | None, **kw: Any) -> dict[str, Any]:
    return {"dataset": label, "name": name, "check_type": check_type, "column": column,
            "check_id": kw.get("check_id"), "rename": kw.get("rename", False),
            "previous_name": kw.get("previous_name"), "changes": kw.get("changes", {})}


def _plan(
    db: Session,
    user: Any,
    bundle: dict[str, Any],
    prune: bool,
    connection_remap: dict[str, str] | None,
) -> tuple[dict[str, Any], _Ops]:
    errors: list[dict[str, str]] = []
    creates: list[dict[str, Any]] = []
    updates: list[dict[str, Any]] = []
    deletes: list[dict[str, Any]] = []
    ops = _Ops()
    resolved: list[list[Any]] = []

    for i, dsb in enumerate(bundle["datasets"]):
        path = f"datasets[{i}]"
        cname = (connection_remap or {}).get(dsb["connection"], dsb["connection"])
        conn = db.query(models.Connection).filter(models.Connection.name == cname).first()
        # Invisible == missing, same message: a bundle can't probe other grants (#72).
        if conn is None or connection_role(db, user, conn.id) is None:
            errors.append({"path": f"{path}.connection", "message": f"connection {cname!r} not found"})
            continue
        q = db.query(models.Dataset).filter(
            models.Dataset.connection_id == conn.id, models.Dataset.table_name == dsb["table"]
        )
        q = q.filter(
            models.Dataset.schema_name.is_(None) if dsb["schema"] is None
            else models.Dataset.schema_name == dsb["schema"]
        )
        ds = q.first()
        label = _dataset_label(cname, dsb["schema"], dsb["table"])
        if ds is None:
            errors.append({"path": f"{path}.table",
                           "message": f"dataset {label!r} is not registered (register it first)"})
            continue
        ops.connection_ids.add(conn.id)
        live_checks = (
            db.query(models.Check)
            .filter(
                models.Check.dataset_id == ds.id,
                models.Check.status != "archived",
                models.Check.origin.notin_(MANAGED_ELSEWHERE),
            )
            .order_by(models.Check.id)
            .all()
        )
        resolved.append([i, ds.id, [[c.id, _live_def(c)] for c in live_checks]])
        live_by_name: dict[str, list[models.Check]] = {}
        for c in live_checks:
            live_by_name.setdefault(c.name, []).append(c)
        columns = _known_columns(db, ds)
        matched: set[int] = set()
        pending: list[dict[str, Any]] = []  # valid incoming checks with no name match

        for j, cb in enumerate(dsb["checks"]):
            cpath = f"{path}.checks[{j}]"
            same = live_by_name.get(cb["name"], [])
            for c in same:
                matched.add(c.id)  # claimed by name even if invalid: never also a delete
            if len(same) > 1:
                errors.append({"path": f"{cpath}.name", "message": (
                    f"{len(same)} live checks are named {cb['name']!r}; rename all but one first")})
                continue
            want = _desired(cb, columns, cpath, errors)
            if same:
                live = same[0]
                if want is None:
                    continue
                if live.check_type != want["type"]:
                    errors.append({"path": f"{cpath}.type", "message": (
                        f"check {cb['name']!r} exists with type {live.check_type!r}; a check's "
                        "type cannot change — give the new check a different name")})
                    continue
                changes = _diff(_live_def(live), want)
                if changes:
                    updates.append(_action(label, want["name"], want["type"], want["column"],
                                           check_id=live.id, changes=changes))
                    ops.updates.append((live, _update_payload(want, changes)))
            elif want is not None:
                pending.append(want)

        unmatched_live = [c for c in live_checks if c.id not in matched]
        for want in pending:
            key = (want["type"], want["column"])
            cands = [c for c in unmatched_live if (c.check_type, c.column_name) == key]
            twins = [w for w in pending if (w["type"], w["column"]) == key]
            if len(cands) == 1 and len(twins) == 1:
                live = cands[0]
                unmatched_live.remove(live)
                changes = _diff(_live_def(live), want)
                updates.append(_action(label, want["name"], want["type"], want["column"],
                                       check_id=live.id, rename=True, previous_name=live.name,
                                       changes=changes))
                ops.updates.append((live, _update_payload(want, changes)))
            else:
                creates.append(_action(label, want["name"], want["type"], want["column"]))
                ops.creates.append((ds, want))
        if prune:
            for c in unmatched_live:
                deletes.append(_action(label, c.name, c.check_type, c.column_name, check_id=c.id))
                ops.deletes.append(c)

    plan_hash = _hash({
        "version": BUNDLE_VERSION,
        "bundle": bundle,
        "prune": prune,
        "connection_remap": connection_remap or {},
        "resolved": resolved,  # dataset ids + the live definitions the diff was taken against
    })
    plan = {
        "plan_hash": plan_hash,
        "prune": prune,
        "creates": creates,
        "updates": updates,
        "deletes": deletes,
        "errors": errors,
        "summary": {"creates": len(creates), "updates": len(updates), "deletes": len(deletes)},
    }
    return plan, ops


def compute_plan(
    db: Session,
    user: Any,
    bundle: dict[str, Any],
    prune: bool = False,
    *,
    connection_remap: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only diff of ``bundle`` vs live checks (``schemas.PlanOut`` shape).

    Matching key: (dataset, check name). An unmatched incoming check whose
    (type, column) uniquely matches exactly ONE unmatched live check on the same
    dataset is an update flagged ``rename`` — never delete+create. ``deletes`` is
    populated only with ``prune``. Incoming params are normalized through
    ``validate_check`` before diffing, so cosmetic normalization is never drift.
    ``connection_remap`` (old name -> new name) is the #241 promotion seam.
    Never mutates."""
    plan, _ = _plan(db, user, bundle, prune, connection_remap)
    return plan


def apply_plan(
    db: Session,
    user: Any,
    bundle: dict[str, Any],
    plan_hash: str,
    prune: bool = False,
    *,
    connection_remap: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Recompute the plan and apply exactly it, or nothing.

    Order: any plan error -> ``PlanRejected(422)``; editor on EVERY referenced
    connection (``assert_connection_role``: 404/403 HTTPException) before any
    write; ``plan_hash`` mismatch -> ``PlanRejected(409)`` (live state moved since
    the reviewed plan). Writes go exclusively through ``check_authoring`` (deletes
    are archives). Stages everything incl. one summary audit row; caller commits.
    On any failure mid-way the session is rolled back — never a partial apply."""
    plan, ops = _plan(db, user, bundle, prune, connection_remap)
    if plan["errors"]:
        raise PlanRejected(422, {"message": "Bundle has errors; nothing was applied.",
                                 "errors": plan["errors"]})
    for cid in sorted(ops.connection_ids):
        assert_connection_role(db, user, cid, "editor")
    if not hmac.compare_digest(plan["plan_hash"], plan_hash):
        raise PlanRejected(409, {"message": (
            "Live checks changed since this plan was computed (or the bundle differs). "
            "Re-run plan, review it, and apply the new plan_hash. Nothing was applied.")})
    try:
        for ds, want in ops.creates:
            check_authoring.create_check(
                db, user, ds,
                name=want["name"], check_type=want["type"], column_name=want["column"],
                params=want["params"], severity=want["severity"],
                rationale=want.get("rationale") or "",
                schedule_kind=want["schedule_kind"], schedule_expr=want["schedule_expr"],
                status=want["status"], origin=CODE_ORIGIN, change_note="checks-as-code apply",
            )
        for check, payload in ops.updates:
            check_authoring.apply_update(db, user, check, payload, nullable=_NULLABLE)
            if check.status == "disabled":
                incidents.resolve_incident_for_retired_check(db, check, reason="check disabled")
        for check in ops.deletes:
            check.status = "archived"
            check.next_run_at = None
            incidents.resolve_incident_for_retired_check(db, check, reason="check archived")
            audit(db, user, "check.archive", "check", check.id,
                  check_type=check.check_type, via="checks_as_code")
        summary = plan["summary"]
        audit(db, user, "checks_as_code.apply", "dataset", None,
              creates=summary["creates"], updates=summary["updates"], deletes=summary["deletes"],
              plan_hash=plan["plan_hash"])
        db.flush()
    except ValueError as exc:
        db.rollback()
        raise PlanRejected(422, {"message": f"Apply failed; nothing was applied: {exc}",
                                 "errors": []}) from exc
    except Exception:
        db.rollback()
        raise
    return {"applied": dict(plan["summary"]), "plan_hash": plan["plan_hash"]}

"""Agentic root-cause analysis for failed check runs.

Runs in a background task: loads the failure context, lets the model investigate
with read-only SQL, and persists an evidence-backed markdown report + transcript.
"""

import json
import logging
from collections import defaultdict
from typing import Any

from sqlalchemy import func

from app.config import get_settings
from app.connectors.sa import connector_for
from app.core.lineage import build_lineage, node_id_for, upstream_of
from app.core.profiler import summarize_profile_for_llm
from app.db import session_factory
from app.llm import prompts
from app.llm.client import (
    GET_TABLE_CODE_TOOL,
    RUN_SQL_TOOL,
    format_rows,
    parse_json_text,
    redact_rows,
    run_agent_loop,
    safe_user_error,
)
from app.llm.privacy import guard_agent_sql, pii_for_connection
from app.models import Check, CheckRun, Dataset, ExceptionRecord, Profile, RcaSession, utcnow

log = logging.getLogger(__name__)

# Structured-report contract (#287). Field names/enums are the wire contract with
# frontend/src/api/types.ts (RcaReport/RcaHypothesis/RcaEvidence/RcaAction) — keep in
# sync. Every field is `required` so the native strict-tool path always yields the
# structured half (#60), but build_report_json() treats each new key as optional: the
# OpenAI-compat prompt-embedded-schema path is not enforced, and a model that ignores
# the structured half still submits a usable markdown report (report_json stays NULL).
REPORT_VERSION = 1
VERDICTS = ("supported", "refuted", "inconclusive")
# `upstream` (#32): the fix belongs to a table this one is derived/loaded from.
ACTION_KINDS = ("fix_data", "fix_pipeline", "adjust_check", "investigate", "upstream")
CONFIDENCES = ("low", "medium", "high")

# Upstream lineage context (#32). Bounded so a wide warehouse can't bloat the prompt
# or the stored report: at most UPSTREAM_CAP tables, UPSTREAM_DEPTH hops, and
# UPSTREAM_FAILURES_PER_TABLE recent failing checks per table.
UPSTREAM_CAP = 10
UPSTREAM_DEPTH = 2
UPSTREAM_FAILURES_PER_TABLE = 3

SUBMIT_REPORT_TOOL = {
    "name": "submit_report",
    "description": "Submit your final root-cause analysis report. Call exactly once, when done.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "root_cause_summary": {"type": "string", "description": "1-3 sentences, plain language"},
            "report_md": {"type": "string", "description": "Full markdown report with evidence"},
            "confidence": {"type": "string", "enum": list(CONFIDENCES)},
            "suggested_fixes": {"type": "array", "items": {"type": "string"}},
            "likely_cause": {
                "type": "string",
                "description": "One sentence naming the single most likely cause.",
            },
            "hypotheses": {
                "type": "array",
                "description": "Every hypothesis you tested, including the ones you ruled out.",
                "items": {
                    "type": "object",
                    "properties": {
                        "statement": {"type": "string", "description": "The hypothesis, one line"},
                        "verdict": {"type": "string", "enum": list(VERDICTS)},
                        "evidence": {
                            "type": "string",
                            "description": "The numbers that settled it, one line",
                        },
                    },
                    "required": ["statement", "verdict", "evidence"],
                    "additionalProperties": False,
                },
            },
            "evidence": {
                "type": "array",
                "description": "The key queries you actually ran, with what each showed.",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "What this query establishes"},
                        "sql": {
                            "type": "string",
                            "description": "The query verbatim as you ran it via run_sql",
                        },
                        "finding": {"type": "string", "description": "What the result showed"},
                    },
                    "required": ["title", "sql", "finding"],
                    "additionalProperties": False,
                },
            },
            "recommended_actions": {
                "type": "array",
                "description": "Concrete next steps, most important first.",
                "items": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "description": "One concrete step"},
                        "kind": {"type": "string", "enum": list(ACTION_KINDS)},
                    },
                    "required": ["action", "kind"],
                    "additionalProperties": False,
                },
            },
        },
        "required": [
            "root_cause_summary",
            "report_md",
            "confidence",
            "suggested_fixes",
            "likely_cause",
            "hypotheses",
            "evidence",
            "recommended_actions",
        ],
        "additionalProperties": False,
    },
}


def _text(value: Any) -> str:
    """Model fields arrive as strings; tolerate the odd number/None."""
    if value is None:
        return ""
    return value.strip() if isinstance(value, str) else str(value)


def _as_list(value: Any) -> list[Any]:
    """A list, or a (possibly markdown-fenced) JSON string holding one."""
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = parse_json_text(value)
        except Exception:  # noqa: BLE001 - malformed structure is not fatal
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = parse_json_text(value)
        except Exception:  # noqa: BLE001
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _enum(value: Any, allowed: tuple[str, ...], fallback: str | None) -> str | None:
    text = _text(value).lower()
    return text if text in allowed else fallback


def build_report_json(result: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize the agent's submit_report input into the stored/served structured
    report. Returns None when the model produced nothing structured — the markdown
    report then remains the whole story (graceful degradation)."""
    hypotheses = [
        {
            "statement": _text(item.get("statement")),
            # An unrecognized verdict is 'we could not settle it', never 'supported'.
            "verdict": _enum(item.get("verdict"), VERDICTS, "inconclusive"),
            "evidence": _text(item.get("evidence")),
        }
        for item in (_as_dict(raw) for raw in _as_list(result.get("hypotheses")))
        if _text(item.get("statement"))
    ]
    evidence = [
        {
            "title": _text(item.get("title")),
            "sql": _text(item.get("sql")),
            "finding": _text(item.get("finding")),
        }
        for item in (_as_dict(raw) for raw in _as_list(result.get("evidence")))
        if _text(item.get("title"))
    ]
    actions = [
        {
            "action": _text(item.get("action")),
            "kind": _enum(item.get("kind"), ACTION_KINDS, "investigate"),
        }
        for item in (_as_dict(raw) for raw in _as_list(result.get("recommended_actions")))
        if _text(item.get("action"))
    ]
    likely_cause = _text(result.get("likely_cause"))
    if not (hypotheses or evidence or actions or likely_cause):
        return None
    return {
        "version": REPORT_VERSION,
        "hypotheses": hypotheses,
        "evidence": evidence,
        "likely_cause": likely_cause,
        "recommended_actions": actions,
        "confidence": _enum(result.get("confidence"), CONFIDENCES, None),
    }


def _markdown_fallback(summary: str, report_json: dict[str, Any] | None) -> str:
    """report_md is the human/export fallback; if the model left it blank, rebuild a
    plain one from whatever else it submitted rather than serving an empty report."""
    lines = [summary] if summary else []
    if report_json:
        if report_json.get("likely_cause"):
            lines += ["", f"**Likely cause:** {report_json['likely_cause']}"]
        if report_json.get("hypotheses"):
            lines += ["", "## Hypotheses"]
            lines += [f"- [{h['verdict']}] {h['statement']} {h['evidence']}".rstrip() for h in report_json["hypotheses"]]
        if report_json.get("recommended_actions"):
            lines += ["", "## Recommended actions"]
            lines += [f"- ({a['kind']}) {a['action']}" for a in report_json["recommended_actions"]]
    return "\n".join(lines).strip() or "The agent submitted an empty report."


def _recent_failures(db, dataset_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Latest non-passing run per active check, newest first, for each dataset —
    what lets the report say "upstream X failed freshness at T". One bounded query."""
    if not dataset_ids:
        return {}
    latest = (
        db.query(CheckRun.check_id, func.max(CheckRun.id).label("last_id"))
        .filter(CheckRun.dataset_id.in_(dataset_ids))
        .group_by(CheckRun.check_id)
        .subquery()
    )
    rows = (
        db.query(CheckRun, Check)
        .join(latest, CheckRun.id == latest.c.last_id)
        .join(Check, Check.id == CheckRun.check_id)
        .filter(Check.status == "active", CheckRun.status.in_(("fail", "warn", "error")))
        .order_by(CheckRun.id.desc())
        .all()
    )
    out: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for run, check in rows:
        if len(out[run.dataset_id]) >= UPSTREAM_FAILURES_PER_TABLE:
            continue
        at = run.finished_at or run.started_at
        out[run.dataset_id].append(
            {
                "check": check.name,
                "check_type": check.check_type,
                "status": run.status,
                "run_id": run.id,
                "at": at.isoformat() if at else None,
            }
        )
    return out


def _upstream_entry(node: dict[str, Any], source: str) -> dict[str, Any]:
    return {
        "table": node["id"],
        "source": source,
        "dataset_id": node.get("dataset_id"),
        "health": node.get("health") or "unknown",
        "failing_checks": int(node.get("failing_checks") or 0),
        "open_exceptions": int(node.get("open_exceptions") or 0),
        "recent_failures": [],
    }


def upstream_context(db, dataset: Dataset, connector: Any) -> list[dict[str, Any]]:
    """Upstream tables of ``dataset`` with their check health (#32).

    Two sources, merged and deduped: view-definition lineage (ancestors in the
    connection's lineage graph, health from its overlay) and tables the owner
    declared in TableKnowledge.upstream_tables (physical tables loaded by external
    pipelines — the future OpenLineage ingestion target). Lineage is built per
    connection, so every entry lives on the connection the requester was already
    authorized for (RCA start asserts dataset visibility) — no cross-connection leak.
    Table NAMES and health only: upstream row data reaches the model solely through
    the redacted run_sql tool. Lineage must never break RCA, so failures degrade to
    declared-only.
    """
    ups: list[dict[str, Any]] = []
    graph: dict[str, Any] | None = None
    try:
        graph = build_lineage(db, dataset.connection, connector)
        node_id = node_id_for(dataset.schema_name, dataset.table_name)
        ups += [
            _upstream_entry(n, "view definition")
            for n in upstream_of(graph, node_id, depth=UPSTREAM_DEPTH, cap=UPSTREAM_CAP)
        ]
    except Exception:  # noqa: BLE001 - lineage must never break RCA
        log.warning("lineage unavailable for RCA context (dataset %s)", dataset.id, exc_info=True)

    knowledge = dataset.knowledge
    declared = [str(t).strip() for t in ((knowledge.upstream_tables or []) if knowledge else [])]
    nodes_by_id = {n["id"]: n for n in (graph or {}).get("nodes", [])}
    nodes_by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for n in nodes_by_id.values():
        nodes_by_name[str(n["table_name"]).lower()].append(n)
    seen = {u["table"] for u in ups}
    for name in declared:
        key = name.lower()
        if not key or key in seen:
            continue
        # Enrich from the lineage overlay when the declared name resolves to one table.
        node = nodes_by_id.get(key)
        if node is None and len(nodes_by_name.get(key, [])) == 1:
            node = nodes_by_name[key][0]
        if node is not None and node["id"] in seen:
            continue
        entry = (
            _upstream_entry(node, "declared by owner")
            if node is not None
            else {
                "table": key,
                "source": "declared by owner",
                "dataset_id": None,
                "health": "unknown",
                "failing_checks": 0,
                "open_exceptions": 0,
                "recent_failures": [],
            }
        )
        seen.add(entry["table"])
        ups.append(entry)
    ups = ups[:UPSTREAM_CAP]

    failures = _recent_failures(db, [u["dataset_id"] for u in ups if u["dataset_id"]])
    for u in ups:
        if u["dataset_id"]:
            u["recent_failures"] = failures.get(u["dataset_id"], [])
    return ups


def _build_context(db, session: RcaSession) -> dict[str, Any]:
    dataset: Dataset = db.get(Dataset, session.dataset_id)
    connector = connector_for(dataset.connection)
    ctx: dict[str, Any] = {
        "table_ref": connector.table_ref(dataset.table_name, dataset.schema_name),
        "dialect": connector.kind,
        "question": session.question,
        "check_name": "(ad-hoc investigation)",
        "check_type": "-",
        "column": None,
        "params": {},
        "run_status": "-",
        "violations": "-",
        "metrics": {},
    }

    knowledge = dataset.knowledge
    ctx["knowledge"] = (
        {
            "business_context": knowledge.business_context,
            "known_issues": knowledge.known_issues,
            "importance": knowledge.importance,
            "owner": knowledge.owner,
            "domain": knowledge.domain,
            "team": knowledge.team,
            "freshness_sla_hours": knowledge.freshness_sla_hours,
            "pii_columns": knowledge.pii_columns,
            "notes": knowledge.notes,
        }
        if knowledge
        else None
    )

    profile = (
        db.query(Profile).filter(Profile.dataset_id == dataset.id).order_by(Profile.id.desc()).first()
    )
    ctx["profile_summary"] = (
        summarize_profile_for_llm(
            {"row_count": profile.row_count, "sampled_rows": profile.sampled_rows,
             "columns": profile.columns, "table_facts": profile.table_facts},
            (ctx["knowledge"] or {}).get("pii_columns") if ctx["knowledge"] else None,
        )
        if profile
        else "(table has not been profiled yet)"
    )

    if session.check_run_id:
        run: CheckRun = db.get(CheckRun, session.check_run_id)
        check: Check = db.get(Check, run.check_id)
        ctx.update(
            check_name=check.name,
            check_type=check.check_type,
            column=check.column_name,
            params=check.params,
            run_status=run.status,
            violations=run.violation_count,
            metrics=run.metrics,
        )
        pii = {c.lower() for c in ((ctx["knowledge"] or {}).get("pii_columns") or [])}
        samples = (
            db.query(ExceptionRecord).filter(ExceptionRecord.run_id == run.id).limit(8).all()
        )
        ctx["exception_samples"] = [
            json.dumps(
                {k: ("[REDACTED]" if k.lower() in pii else v) for k, v in (e.row_data or {}).items()},
                default=str,
            )[:400]
            for e in samples
        ]

    try:
        ctx["other_tables"] = [t["table_name"] for t in connector.list_tables()][:40]
    except Exception:  # noqa: BLE001
        ctx["other_tables"] = []
    ctx["upstream"] = upstream_context(db, dataset, connector)
    return ctx


def run_rca_session(session_id: int) -> None:
    """Background task entrypoint. Creates its own DB session."""
    settings = get_settings()
    factory = session_factory()
    with factory() as db:
        session = db.get(RcaSession, session_id)
        if session is None:
            return
        try:
            dataset = db.get(Dataset, session.dataset_id)
            connector = connector_for(dataset.connection)
            ctx = _build_context(db, session)
            pii = pii_for_connection(db, dataset.connection_id)
            transcript: list[dict[str, Any]] = []

            def execute_sql(inp: dict[str, Any]) -> str:
                sql = guard_agent_sql(str(inp.get("sql", "")), pii, connector.kind)
                res = connector.run_select(
                    sql, limit=min(25, settings.agent_query_row_limit)
                )
                return format_rows(res.columns, redact_rows(res.columns, res.rows, pii))

            def get_code(inp: dict[str, Any]) -> str:
                ddl, source = connector.get_ddl(str(inp.get("table", "")))
                return f"-- definition source: {source}\n{ddl}"

            result = run_agent_loop(
                system=prompts.RCA_SYSTEM,
                user_prompt=prompts.rca_user_prompt(ctx),
                handlers={"run_sql": execute_sql, "get_table_code": get_code},
                tools=[RUN_SQL_TOOL, GET_TABLE_CODE_TOOL],
                final_tool=SUBMIT_REPORT_TOOL,
                max_turns=settings.llm_max_rca_turns,
                transcript=transcript,
            )

            session.transcript = transcript
            session.model = settings.llm_model
            if result:
                session.status = "complete"
                # A completed investigation is never thrown away over a malformed
                # field (#60): every legacy field is coerced, never trusted.
                session.root_cause_summary = _text(result.get("root_cause_summary"))
                fixes = [_text(f) for f in _as_list(result.get("suggested_fixes")) if _text(f)]
                if not fixes and isinstance(result.get("suggested_fixes"), str):
                    fixes = [_text(result["suggested_fixes"])] if _text(result["suggested_fixes"]) else []
                report = _text(result.get("report_md"))
                if fixes and "## Suggested fixes" not in report:
                    report += "\n\n## Suggested fixes\n" + "\n".join(f"- {f}" for f in fixes)
                report_json = build_report_json(result)
                if not report.strip():
                    report = _markdown_fallback(session.root_cause_summary, report_json)
                session.report_md = report
                # None when the model skipped the structured half; report_md stands alone.
                # The upstream section is context we assembled (not model output), so it
                # rides along even then — the UI renders it beside the markdown.
                if ctx.get("upstream"):
                    report_json = report_json or {"version": REPORT_VERSION}
                    report_json["upstream"] = ctx["upstream"]
                session.report_json = report_json
            else:
                session.status = "failed"
                session.report_md = "The agent did not produce a report within its turn limit."
        except Exception as exc:  # noqa: BLE001 - persist the failure for the UI
            log.exception("RCA session %s failed", session_id)
            session.status = "failed"
            session.report_md = f"The investigation could not finish: {safe_user_error(exc)}"
        session.finished_at = utcnow()
        db.commit()

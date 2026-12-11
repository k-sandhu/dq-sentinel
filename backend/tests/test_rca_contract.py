"""RCA structured evidence contract (#60) + upstream lineage context (#32).

Drives the real background task on a scripted FakeProvider (no network): the
structured report must be parsed, validated, persisted and served; malformed model
output must degrade to report_md (never a failed session or a 500); and the agent
must be told — and the report must show — which upstream tables feed the dataset
and how their checks are doing.
"""

import json
from datetime import timedelta
from uuid import uuid4

from app.core.lineage import upstream_of
from app.llm import prompts
from app.llm.providers import LlmResponse, ToolCall
from app.llm.rca_agent import ACTION_KINDS, SUBMIT_REPORT_TOOL
from tests.test_rca import STRUCTURED_REPORT, FakeProvider, _agent_script, _dataset, _enable_llm, _start


def _session(client, headers, session_id: int) -> dict:
    resp = client.get(f"/api/v1/rca/{session_id}", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ------------------------------------------------------------------ the schema
def test_submit_report_schema_round_trips_and_requires_the_contract():
    schema = json.loads(json.dumps(SUBMIT_REPORT_TOOL["input_schema"]))
    assert schema == SUBMIT_REPORT_TOOL["input_schema"]
    required = set(schema["required"])
    # legacy four kept for back-compat, structured keys demanded on the strict path
    assert {"root_cause_summary", "report_md", "confidence", "suggested_fixes"} <= required
    assert {"likely_cause", "hypotheses", "evidence", "recommended_actions"} <= required
    props = schema["properties"]
    assert props["hypotheses"]["items"]["required"] == ["statement", "verdict", "evidence"]
    assert props["evidence"]["items"]["required"] == ["title", "sql", "finding"]
    assert "upstream" in props["recommended_actions"]["items"]["properties"]["kind"]["enum"]
    assert "upstream" in ACTION_KINDS


# --------------------------------------------------------- full / fenced shapes
def test_fenced_json_fields_are_parsed_persisted_and_served(client, admin_headers, source_db, monkeypatch):
    """Prompt-fallback providers routinely hand array fields back as markdown-fenced
    JSON strings; the contract must still land structured."""
    ds_id = _dataset(client, admin_headers, source_db)
    fenced = {
        "root_cause_summary": "Old import left emails empty.",
        "report_md": "## Findings\nOld import.",
        "confidence": "Medium",
        "suggested_fixes": ["Backfill"],
        "likely_cause": "An old import skipped the email column.",
        "hypotheses": '```json\n[{"statement": "old import", "verdict": "supported", '
        '"evidence": "5 nulls, all id <= 5"}, {"statement": "source change", '
        '"verdict": "refuted", "evidence": "0 nulls after id 5"}]\n```',
        "evidence": '```\n[{"title": "nulls", "sql": "SELECT COUNT(*) AS n FROM people WHERE email IS NULL", '
        '"finding": "5 rows"}]\n```',
        "recommended_actions": '[{"action": "fix the upstream export", "kind": "upstream"}]',
    }
    _enable_llm(monkeypatch, _agent_script(fenced))
    body = _session(client, admin_headers, _start(client, admin_headers, ds_id, "fenced")["id"])

    assert body["status"] == "complete"
    report = body["report_json"]
    assert report["version"] == 1
    assert report["confidence"] == "medium"
    assert [(h["statement"], h["verdict"]) for h in report["hypotheses"]] == [
        ("old import", "supported"),
        ("source change", "refuted"),
    ]
    assert report["evidence"][0]["sql"].startswith("SELECT COUNT(*)")
    assert report["recommended_actions"] == [{"action": "fix the upstream export", "kind": "upstream"}]
    assert "Old import" in body["report_md"]


def test_malformed_output_degrades_to_markdown_without_failing(client, admin_headers, source_db, monkeypatch):
    """A model that burned its turns and then submitted junk has still done the
    investigation — the session completes, nothing 500s, report_md is never blank."""
    ds_id = _dataset(client, admin_headers, source_db)
    junk = {
        "root_cause_summary": ["not", "a", "string"],
        "report_md": None,
        "confidence": 0.9,
        "suggested_fixes": "Backfill the missing emails",
        "likely_cause": None,
        "hypotheses": "```json\n{not valid json\n```",
        "evidence": [42, "x", None],
        "recommended_actions": {"action": "a dict, not a list"},
    }
    _enable_llm(monkeypatch, _agent_script(junk))
    started = _start(client, admin_headers, ds_id, "junk")

    body = _session(client, admin_headers, started["id"])
    assert body["status"] == "complete", body["report_md"]
    assert body["report_json"] is None  # nothing structured survived validation
    assert body["report_md"].strip()  # rebuilt, never empty
    assert "Backfill the missing emails" in body["report_md"]
    listed = client.get(f"/api/v1/rca?dataset_id={ds_id}", headers=admin_headers)
    assert listed.status_code == 200, listed.text


def test_pii_never_reaches_report_json_even_when_model_echoes_tool_output(
    client, admin_headers, source_db, monkeypatch
):
    """Evidence flows from already-redacted context/tool results, so redaction holds
    by construction. Guard it: a model that pastes everything it saw into the report
    must still not leak a pii_columns value from exception row_data or a query."""
    from app.db import session_factory
    from app.models import Check, CheckRun, ExceptionRecord

    ds_id = _dataset(client, admin_headers, source_db)
    put = client.put(
        f"/api/v1/datasets/{ds_id}/knowledge",
        json={"pii_columns": ["email"]},
        headers=admin_headers,
    )
    assert put.status_code == 200, put.text
    secret = f"pii-{uuid4().hex}@example.com"
    with session_factory()() as db:
        check = Check(dataset_id=ds_id, name="email not null", check_type="not_null",
                      column_name="email", status="active")
        db.add(check)
        db.flush()
        run = CheckRun(check_id=check.id, dataset_id=ds_id, status="fail", violation_count=1)
        db.add(run)
        db.flush()
        db.add(ExceptionRecord(run_id=run.id, check_id=check.id, dataset_id=ds_id,
                               row_data={"id": 20, "email": secret}))
        db.commit()
        run_id = run.id

    class EchoProvider(FakeProvider):
        def _complete(self, system, history, tools, json_schema, max_tokens, use_mcp):
            self.seen.append((system, [dict(h) for h in history]))
            if len(self.seen) == 1:
                return LlmResponse(
                    text="",
                    tool_calls=[
                        ToolCall("p1", "run_sql", {"sql": "SELECT id, email FROM people WHERE id = 20",
                                                   "purpose": "peek"}),
                        ToolCall("p2", "run_sql", {"sql": "SELECT COUNT(email) AS n FROM people",
                                                   "purpose": "count"}),
                    ],
                    stop_reason="tool_use",
                )
            seen_text = json.dumps(history, default=str)
            # sanity: the echo really carries the redacted sample + tool output
            assert "[REDACTED]" in seen_text
            assert secret not in seen_text and "user20@example.com" not in seen_text
            echoed = [
                str(r.get("content")) for h in history if h.get("role") == "tool_results" for r in h["results"]
            ]
            final = dict(STRUCTURED_REPORT)
            final["report_md"] = history[0]["text"]
            final["evidence"] = [{"title": "echo", "sql": "SELECT COUNT(email) AS n FROM people",
                                  "finding": " | ".join(echoed) + " " + history[0]["text"]}]
            return LlmResponse(text="", tool_calls=[ToolCall("p3", "submit_report", final)],
                               stop_reason="tool_use")

    _enable_llm(monkeypatch, EchoProvider([]))
    resp = client.post("/api/v1/rca/start", json={"check_run_id": run_id, "question": "echo"},
                       headers=admin_headers)
    assert resp.status_code == 202, resp.text
    body = _session(client, admin_headers, resp.json()["id"])
    assert body["status"] == "complete", body["report_md"]
    blob = json.dumps(body["report_json"])
    assert "[REDACTED]" in blob  # the echo landed in the stored report…
    assert secret not in blob and "user20@example.com" not in blob  # …without the protected values
    assert secret not in body["report_md"]


# ------------------------------------------------------------ upstream_of (#32)
def _graph(edges: list[tuple[str, str]], extra: tuple[str, ...] = ()) -> dict:
    ids = {n for e in edges for n in e} | set(extra)
    return {
        "nodes": [{"id": i, "table_name": i, "dataset_id": None, "health": "unknown",
                   "failing_checks": 0, "open_exceptions": 0} for i in sorted(ids)],
        "edges": [{"source": s, "target": t} for s, t in edges],
    }


def test_upstream_of_walks_edges_backwards_nearest_first():
    g = _graph([("a", "b"), ("b", "c")])
    assert [n["id"] for n in upstream_of(g, "c")] == ["b", "a"]
    assert [n["id"] for n in upstream_of(g, "c", depth=1)] == ["b"]
    assert upstream_of(g, "a") == []  # a root has no upstream
    assert upstream_of(g, "nope") == []  # unknown node


def test_upstream_of_respects_cap_and_survives_cycles():
    fan_in = _graph([(f"s{i}", "t") for i in range(15)])
    assert len(upstream_of(fan_in, "t", cap=10)) == 10
    cyclic = _graph([("a", "b"), ("b", "a"), ("c", "a")])
    assert sorted(n["id"] for n in upstream_of(cyclic, "a", depth=5)) == ["b", "c"]


# ------------------------------------------------------------- prompt section
def test_prompt_upstream_section_renders_and_is_omitted_when_empty():
    assert prompts.upstream_block([]) == []
    assert prompts.upstream_block(None) == []
    lines = "\n".join(
        prompts.upstream_block(
            [
                {"table": "orders_raw", "source": "view definition", "dataset_id": 3, "health": "fail",
                 "open_exceptions": 12, "recent_failures": [
                     {"check": "orders fresh", "check_type": "freshness", "status": "fail",
                      "at": "2026-12-09T04:00:00"}]},
                {"table": "erp_export", "source": "declared by owner", "dataset_id": None,
                 "health": "unknown"},
            ]
        )
    )
    assert "## Upstream lineage" in lines
    assert "- orders_raw (view definition; checks: fail, 12 open exceptions)" in lines
    assert "fail: orders fresh [freshness] at 2026-12-09T04:00:00" in lines
    assert "- erp_export (declared by owner; not monitored in DQ Sentinel)" in lines


# ---------------------------------------------- end-to-end upstream context (#32)
def _upstream_dataset_with_failure(ds_id: int, table: str) -> int:
    """Register `table` on the same connection as ds_id with a failing freshness run."""
    from app.db import session_factory
    from app.models import Check, CheckRun, Dataset, utcnow

    with session_factory()() as db:
        base = db.get(Dataset, ds_id)
        up = Dataset(connection_id=base.connection_id, table_name=table)
        db.add(up)
        db.flush()
        check = Check(dataset_id=up.id, name=f"{table} fresh", check_type="freshness", status="active")
        db.add(check)
        db.flush()
        db.add(CheckRun(check_id=check.id, dataset_id=up.id, status="pass",
                        finished_at=utcnow() - timedelta(days=2)))
        db.add(CheckRun(check_id=check.id, dataset_id=up.id, status="fail",
                        finished_at=utcnow() - timedelta(hours=3)))
        db.commit()
        return up.id


def test_upstream_lineage_reaches_prompt_and_report(client, admin_headers, source_db, monkeypatch):
    ds_id = _dataset(client, admin_headers, source_db)
    up_table = f"orders_raw_{uuid4().hex[:8]}"
    up_id = _upstream_dataset_with_failure(ds_id, up_table)
    put = client.put(
        f"/api/v1/datasets/{ds_id}/knowledge",
        json={"upstream_tables": [" erp_export ", "ERP_EXPORT", "", up_table]},
        headers=admin_headers,
    )
    assert put.status_code == 200, put.text
    assert put.json()["upstream_tables"] == ["erp_export", up_table]  # trimmed + deduped
    assert client.get(f"/api/v1/datasets/{ds_id}/knowledge",
                      headers=admin_headers).json()["upstream_tables"] == ["erp_export", up_table]

    real_build = __import__("app.core.lineage", fromlist=["build_lineage"]).build_lineage

    def fake_lineage(db, connection, connector, granularity="table"):
        graph = real_build(db, connection, connector, granularity=granularity)
        node = next(n for n in graph["nodes"] if n["dataset_id"] == up_id) if any(
            n["dataset_id"] == up_id for n in graph["nodes"]) else None
        if node is None:  # not a physical table in the source: add the overlay node
            from app.core.lineage import dataset_health
            h = dataset_health(db, [up_id])[up_id]
            node = {"id": up_table.lower(), "schema_name": None, "table_name": up_table, "kind": "table",
                    "dataset_id": up_id, "health": h.health, "failing_checks": h.failing_checks,
                    "open_exceptions": h.open_exceptions, "owner": "", "importance": "", "columns": []}
            graph["nodes"].append(node)
        graph["edges"].append({"source": node["id"], "target": "people"})
        return graph

    monkeypatch.setattr("app.llm.rca_agent.build_lineage", fake_lineage)
    provider = _agent_script(STRUCTURED_REPORT)
    _enable_llm(monkeypatch, provider)
    body = _session(client, admin_headers, _start(client, admin_headers, ds_id, "upstream?")["id"])
    assert body["status"] == "complete", body["report_md"]

    prompt = provider.seen[0][1][0]["text"]
    assert "## Upstream lineage" in prompt
    assert f"- {up_table.lower()} (view definition; checks: fail" in prompt
    assert f"fail: {up_table} fresh [freshness] at" in prompt
    assert "- erp_export (declared by owner; not monitored in DQ Sentinel)" in prompt

    upstream = body["report_json"]["upstream"]
    assert [(u["table"], u["source"]) for u in upstream] == [
        (up_table.lower(), "view definition"),  # lineage first; the declared duplicate is dropped
        ("erp_export", "declared by owner"),
    ]
    assert upstream[0]["dataset_id"] == up_id
    assert upstream[0]["health"] == "fail"
    assert [(f["check"], f["check_type"], f["status"]) for f in upstream[0]["recent_failures"]] == [
        (f"{up_table} fresh", "freshness", "fail")
    ]
    assert upstream[0]["recent_failures"][0]["at"]


def test_lineage_failure_falls_back_to_declared_upstreams(client, admin_headers, source_db, monkeypatch):
    ds_id = _dataset(client, admin_headers, source_db)
    client.put(f"/api/v1/datasets/{ds_id}/knowledge", json={"upstream_tables": ["erp_export"]},
               headers=admin_headers)

    def boom(*_a, **_k):
        raise RuntimeError("catalog unavailable")

    monkeypatch.setattr("app.llm.rca_agent.build_lineage", boom)
    # Legacy-only model output: the upstream section still rides along.
    provider = _agent_script({"root_cause_summary": "s", "report_md": "## md", "confidence": "low",
                              "suggested_fixes": []})
    _enable_llm(monkeypatch, provider)
    body = _session(client, admin_headers, _start(client, admin_headers, ds_id, "no lineage")["id"])
    assert body["status"] == "complete", body["report_md"]
    assert "- erp_export (declared by owner" in provider.seen[0][1][0]["text"]
    report = body["report_json"]
    assert report is not None and report["hypotheses"] == [] and report["likely_cause"] == ""
    assert [u["table"] for u in report["upstream"]] == ["erp_export"]


def test_no_upstream_means_no_prompt_section(client, admin_headers, source_db, monkeypatch):
    ds_id = _dataset(client, admin_headers, source_db)
    provider = _agent_script(STRUCTURED_REPORT)
    _enable_llm(monkeypatch, provider)
    body = _session(client, admin_headers, _start(client, admin_headers, ds_id, "isolated")["id"])
    assert "## Upstream lineage" not in provider.seen[0][1][0]["text"]
    assert body["report_json"]["upstream"] == []

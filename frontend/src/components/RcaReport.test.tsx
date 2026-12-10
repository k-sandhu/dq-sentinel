import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import type { RcaReport as RcaReportShape, RcaSession } from "../api/types";
import { rcaToMarkdown } from "../lib/rcaExport";
import RcaReport from "./RcaReport";

const UPSTREAM: NonNullable<RcaReportShape["upstream"]> = [
  {
    table: "orders_raw",
    source: "view definition",
    dataset_id: 41,
    health: "fail",
    failing_checks: 1,
    open_exceptions: 12,
    recent_failures: [
      { check: "orders fresh", check_type: "freshness", status: "fail", run_id: 9, at: "2026-12-09T04:00:00" },
    ],
  },
  {
    table: "erp_export",
    source: "declared by owner",
    dataset_id: null,
    health: "unknown",
    failing_checks: 0,
    open_exceptions: 0,
    recent_failures: [],
  },
];

function session(report: RcaReportShape | null, overrides: Partial<RcaSession> = {}): RcaSession {
  return {
    id: 7,
    dataset_id: 3,
    dataset_name: "orders",
    check_run_id: null,
    question: "why?",
    status: "complete",
    report_md: "## Narrative\nThe load was late.",
    report_json: report,
    root_cause_summary: "The upstream load was late.",
    transcript: [],
    model: "fake-model",
    created_at: "2026-12-10T10:00:00",
    finished_at: "2026-12-10T10:05:00",
    ...overrides,
  };
}

function renderReport(s: RcaSession) {
  return render(
    <MemoryRouter>
      <RcaReport session={s} />
    </MemoryRouter>,
  );
}

describe("RCA report", () => {
  it("renders hypotheses, evidence, actions and the upstream section", () => {
    renderReport(
      session({
        version: 1,
        likely_cause: "orders_raw stopped loading",
        hypotheses: [{ statement: "Upstream load stalled", verdict: "supported", evidence: "0 rows since 04:00" }],
        evidence: [{ title: "Rows per hour", sql: "SELECT 1", finding: "0 rows since 04:00" }],
        recommended_actions: [{ action: "Re-run the orders_raw load", kind: "upstream" }],
        confidence: "high",
        upstream: UPSTREAM,
      }),
    );
    expect(screen.getByText("Upstream load stalled")).toBeInTheDocument();
    expect(screen.getByText(/Rows per hour/)).toBeInTheDocument();
    expect(screen.getByText("Re-run the orders_raw load")).toBeInTheDocument();

    const upstream = screen.getByRole("region", { name: "Upstream" });
    expect(within(upstream).getByRole("link", { name: "orders_raw" })).toHaveAttribute("href", "/datasets/41");
    expect(within(upstream).getByText("12 open exceptions", { exact: false })).toBeInTheDocument();
    expect(within(upstream).getByText("orders fresh", { exact: false })).toBeInTheDocument();
    expect(within(upstream).getByText("erp_export")).toBeInTheDocument();
    expect(within(upstream).getByText("not monitored")).toBeInTheDocument();
  });

  it("shows empty states when the structured report has no upstream or evidence", () => {
    renderReport(session({ version: 1, likely_cause: "a stale view", upstream: [] }));
    expect(screen.getByText("No hypotheses reported.")).toBeInTheDocument();
    expect(screen.getByText("No structured evidence reported.")).toBeInTheDocument();
    expect(screen.getByText("No recommended actions reported.")).toBeInTheDocument();
    const upstream = screen.getByRole("region", { name: "Upstream" });
    expect(within(upstream).getByText(/No upstream tables found/)).toBeInTheDocument();
    expect(within(upstream).getByRole("link", { name: "Knowledge tab" })).toHaveAttribute(
      "href",
      "/datasets/3/knowledge",
    );
  });

  it("falls back to the markdown narrative but keeps upstream context when the model skipped the structure", () => {
    renderReport(session({ version: 1, hypotheses: [], evidence: [], recommended_actions: [], likely_cause: "", upstream: UPSTREAM }));
    expect(screen.getByText("The load was late.")).toBeInTheDocument();
    expect(screen.queryByText("No hypotheses reported.")).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Upstream" })).toBeInTheDocument();
  });

  it("exports the upstream section to markdown in both shapes", () => {
    const structured = rcaToMarkdown(
      session({ version: 1, likely_cause: "late load", upstream: UPSTREAM, confidence: "medium" }),
    );
    expect(structured).toContain("## Upstream");
    expect(structured).toContain("| orders_raw | view definition | fail | fail: orders fresh at 2026-12-09 04:00:00 UTC |");
    expect(structured).toContain("| erp_export | declared by owner | not monitored | none |");

    const narrativeOnly = rcaToMarkdown(session({ version: 1, upstream: UPSTREAM }));
    expect(narrativeOnly.startsWith("## Narrative")).toBe(true);
    expect(narrativeOnly).toContain("## Upstream");
    expect(rcaToMarkdown(session(null))).toBe("## Narrative\nThe load was late.");
  });
});

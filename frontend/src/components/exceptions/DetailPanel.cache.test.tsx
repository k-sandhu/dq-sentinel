// The exception detail panel reads /checks?dataset_id=N for the failing check's
// params/rationale. It must share the Checks tab's cache entry for that endpoint
// (qk.checks.byDatasetObj) instead of fetching the same list under a second key
// (#214 pass 2: ["checks", 3] and ["checks", { datasetId: 3 }] were both live).
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { createRef } from "react";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";

import { qk } from "../../api/queryKeys";
import type { Check, ExceptionRecord } from "../../api/types";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("../../api/client", async () => {
  const actual = await vi.importActual<typeof import("../../api/client")>("../../api/client");
  return { ...actual, api: { ...actual.api, get: mocks.get, post: mocks.post } };
});
vi.mock("../../auth", async () => {
  const actual = await vi.importActual<typeof import("../../auth")>("../../auth");
  return { ...actual, useAuth: () => ({ user: { id: 7, role: "editor" } }) };
});
import DetailPanel from "./DetailPanel";

const EXC = {
  id: 11, run_id: 1, check_id: 5, check_name: "orders.total not null", check_type: "not_null", check_severity: "error",
  column_name: "total", dataset_id: 3, dataset_name: "orders", row_data: {}, reason: "row 11 violates not_null",
  outlier_score: null, status: "open", note: "", marked_by: null, marked_at: null, created_at: "2026-07-01T00:00:00Z",
  fingerprint: null, first_seen_at: "2026-07-01T00:00:00Z", last_seen_at: "2026-07-01T00:00:00Z", last_run_id: 1,
  occurrence_count: 1, version: 1, assigned_to_id: null, assigned_to: null,
} as ExceptionRecord;

describe("DetailPanel check context cache", () => {
  it("reuses the dataset's checks list cached by the Checks tab instead of refetching it", async () => {
    mocks.get.mockImplementation(() => new Promise(() => {})); // everything else stays pending
    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    client.setQueryData(qk.checks.byDatasetObj(3), [
      { id: 5, dataset_id: 3, name: "orders.total not null", rationale: "Totals are required for revenue", params: {} } as unknown as Check,
    ]);
    render(
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <DetailPanel exc={EXC} assignees={[]} onClose={() => {}} onTriage={() => {}} triaging={false} returnFocusRef={createRef()} />
        </QueryClientProvider>
      </MemoryRouter>,
    );
    await screen.findByText("row 11 violates not_null");
    expect(mocks.get.mock.calls.map(([path]) => path)).not.toContain("/checks?dataset_id=3");
  });
});

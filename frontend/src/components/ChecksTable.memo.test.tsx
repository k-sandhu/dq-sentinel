import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Check } from "../api/types";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), del: vi.fn() }));
vi.mock("../api/client", () => ({ api: mocks }));
vi.mock("../auth", () => ({ useAuth: () => ({ user: { role: "editor" } }), canEdit: () => true }));
import ChecksTable from "./ChecksTable";
import { ConfirmProvider } from "./confirm";

const RAN_AT = Date.parse("2026-12-01T12:00:00Z");
const CHECK: Check = {
  id: 1, dataset_id: 3, dataset_name: "orders", name: "Amount present", check_type: "not_null", column_name: "amount",
  params: {}, severity: "error", status: "active", origin: "heuristic", rationale: "required", schedule_kind: "interval",
  schedule_expr: "1440", next_run_at: null, last_run_at: "2026-12-01T12:00:00Z", last_status: "pass", created_at: "2026-11-01T00:00:00Z",
} as Check;

afterEach(() => vi.restoreAllMocks());

describe("ChecksTable memoized rows", () => {
  // Pass 1 memoized CheckRow on the check object. TanStack structural sharing
  // keeps that object identical across no-op refetches, so the row's relative
  // "x ago" froze at whatever it said on first paint (#214 pass 2).
  it("refreshes a row's relative last-run time when the table re-renders later", () => {
    const now = vi.spyOn(Date, "now").mockReturnValue(RAN_AT + 5 * 60_000);
    const checks = [CHECK];
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const ui = () => (
      <MemoryRouter>
        <QueryClientProvider client={client}>
          <ConfirmProvider>
            <ChecksTable checks={checks} showDataset={false} />
          </ConfirmProvider>
        </QueryClientProvider>
      </MemoryRouter>
    );
    const { rerender } = render(ui());
    expect(screen.getByText("5m ago")).toBeInTheDocument();

    now.mockReturnValue(RAN_AT + 3 * 3600_000);
    rerender(ui()); // same `checks` array and same check object, as after a no-op refetch
    expect(screen.getByText("3h ago")).toBeInTheDocument();
    expect(screen.queryByText("5m ago")).not.toBeInTheDocument();
  });
});

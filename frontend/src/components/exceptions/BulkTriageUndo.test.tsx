// Bulk-triage Undo + large-selection confirm (#212), exercised through the real
// workspace with a mocked API. CONFIRM_THRESHOLD is lowered to 2 so the 3-row
// fixture covers both sides of the threshold.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../../api/client";
import type { ExceptionPage, ExceptionRecord } from "../../api/types";
import { ConfirmProvider } from "../confirm";
import ExceptionsWorkspace from "./ExceptionsWorkspace";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("../../api/client", async () => {
  const actual = await vi.importActual<typeof import("../../api/client")>("../../api/client");
  return { ...actual, api: { ...actual.api, get: mocks.get, post: mocks.post } };
});

vi.mock("./shared", async () => {
  const actual = await vi.importActual<typeof import("./shared")>("./shared");
  return { ...actual, CONFIRM_THRESHOLD: 2 };
});

vi.mock("../../auth", async () => {
  const actual = await vi.importActual<typeof import("../../auth")>("../../auth");
  return {
    ...actual,
    useAuth: () => ({
      user: { id: 7, email: "ed@example.com", name: "Ed", role: "editor", is_active: true, created_at: "2026-01-01T00:00:00Z" },
      loading: false,
      login: vi.fn(),
      logout: vi.fn(),
    }),
  };
});

const row = (id: number, status = "open", extra: Partial<ExceptionRecord> = {}): ExceptionRecord =>
  ({
    id, run_id: 1, check_id: 1, check_name: "orders.total not null", check_type: "not_null",
    check_severity: "error", column_name: "total", dataset_id: 1, dataset_name: "orders",
    row_data: {}, reason: `row ${id} violates not_null`, outlier_score: null, status, note: "",
    marked_by: null, marked_at: null, created_at: "2026-07-01T00:00:00Z", fingerprint: null,
    first_seen_at: "2026-07-01T00:00:00Z", last_seen_at: "2026-07-01T00:00:00Z", last_run_id: 1,
    occurrence_count: 1, version: 1, assigned_to_id: null, assigned_to: null, ...extra,
  }) as ExceptionRecord;

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
});

beforeEach(() => {
  vi.clearAllMocks();
  const items = [row(1), row(2, "acknowledged"), row(3, "muted")];
  const page: ExceptionPage = { items, total: items.length, limit: 50, offset: 0 };
  mocks.get.mockImplementation(async (path: string) => {
    if (path.startsWith("/exceptions/facets")) return { status: {}, severity: {}, check_type: {}, datasets: [], total: 3 };
    if (path.startsWith("/exceptions/view-counts")) {
      return { my_open: 0, new_today: 0, high_severity: 0, recurring: 0, unassigned: 0, expected: 0 };
    }
    if (path.startsWith("/exceptions")) return page;
    if (path.startsWith("/auth/assignees")) return [];
    if (path.startsWith("/checks")) return [];
    throw new Error(`unexpected GET ${path}`);
  });
});

afterEach(() => {
  vi.useRealTimers();
});

async function renderWorkspace() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={["/exceptions"]}>
        <ConfirmProvider>
          <ExceptionsWorkspace />
        </ConfirmProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByText("row 1 violates not_null");
  await waitFor(() => expect(rowEl(1)).toHaveAttribute("aria-selected", "true"));
}

const rowEl = (id: number) => screen.getByText(`row ${id} violates not_null`).closest("tr") as HTMLElement;
const press = (key: string) => fireEvent.keyDown(document.activeElement ?? document.body, { key });

/** Select the first `n` rows via the keyboard (x = toggle, j = next). */
function selectFirst(n: number) {
  for (let i = 0; i < n; i++) {
    press("x");
    if (i < n - 1) press("j");
  }
}

const triageBodies = () => mocks.post.mock.calls.map((c) => c[1] as Record<string, unknown>);

describe("bulk triage undo (#212)", () => {
  it("shows 'N marked muted · Undo' and Undo restores each row's prior status, grouped", async () => {
    mocks.post.mockImplementationOnce(async () => [
      row(1, "muted", { previous_status: "open", version: 2 }),
      row(2, "muted", { previous_status: "acknowledged", version: 5 }),
    ]);
    await renderWorkspace();
    selectFirst(2);
    press("m");

    const toast = await screen.findByRole("status");
    expect(toast).toHaveTextContent("2 marked muted");
    expect(triageBodies()[0]).toMatchObject({ ids: [1, 2], status: "muted" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(); // <= threshold: no confirm

    mocks.post.mockImplementation(async (_p: string, body: { ids: number[]; status: string }) =>
      body.ids.map((id) => row(id, body.status, { previous_status: "muted" })),
    );
    fireEvent.click(within(toast).getByRole("button", { name: "Undo" }));

    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Restored 2"));
    const undoCalls = triageBodies().slice(1);
    expect(undoCalls).toHaveLength(2); // one call per distinct prior status
    expect(undoCalls).toEqual(
      expect.arrayContaining([
        { ids: [1], status: "open", expected_versions: { 1: 2 } },
        { ids: [2], status: "acknowledged", expected_versions: { 2: 5 } },
      ]),
    );
    // No undo-of-undo.
    expect(within(screen.getByRole("status")).queryByRole("button", { name: "Undo" })).not.toBeInTheDocument();
  });

  it("excludes rows the triage didn't change and reports rows changed since as left as-is", async () => {
    mocks.post.mockImplementationOnce(async () => [
      row(1, "resolved", { previous_status: "open", version: 2 }),
      row(2, "resolved", { previous_status: "open", version: 3 }),
      row(3, "resolved", { previous_status: "resolved", version: 1 }), // already resolved: not ours
    ]);
    await renderWorkspace();
    vi.spyOn(window, "confirm"); // must never be used
    selectFirst(2);
    press("r");
    const toast = await screen.findByRole("status");
    expect(toast).toHaveTextContent("2 marked resolved");

    // Row 1 was re-triaged by a teammate in between: the guarded undo 409s on it,
    // and the remaining row is retried alone.
    mocks.post
      .mockImplementationOnce(async () => {
        throw new ApiError(409, "Some exceptions changed", { message: "Some exceptions changed", conflict_ids: [1] });
      })
      .mockImplementationOnce(async (_p: string, body: { ids: number[] }) => body.ids.map((id) => row(id, "open")));
    fireEvent.click(within(toast).getByRole("button", { name: "Undo" }));

    await waitFor(() =>
      expect(screen.getByRole("status")).toHaveTextContent("Restored 1 · 1 changed since and was left as-is"),
    );
    const [first, retry] = triageBodies().slice(1);
    expect(first).toEqual({ ids: [1, 2], status: "open", expected_versions: { 1: 2, 2: 3 } });
    expect(retry).toEqual({ ids: [2], status: "open", expected_versions: { 2: 3 } });
    expect(window.confirm).not.toHaveBeenCalled();
  });

  it("asks before a status change above the threshold; cancel aborts with no mutation", async () => {
    mocks.post.mockImplementation(async (_p: string, body: { ids: number[] }) =>
      body.ids.map((id) => row(id, "muted", { previous_status: "open" })),
    );
    await renderWorkspace();
    selectFirst(3);
    press("m");
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Mute 3 exceptions?");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(mocks.post).not.toHaveBeenCalled();

    // The bulk bar takes the same path.
    const bulkBar = screen.getByRole("region", { name: "Bulk triage actions" });
    fireEvent.click(within(bulkBar).getByRole("button", { name: /^mute/i }));
    const again = await screen.findByRole("dialog");
    fireEvent.click(within(again).getByRole("button", { name: "Mute" }));
    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    expect(triageBodies()[0]).toMatchObject({ ids: [1, 2, 3], status: "muted" });
  });

  it("keeps the Undo toast while it has focus, then auto-dismisses after blur", async () => {
    mocks.post.mockImplementationOnce(async () => [row(1, "muted", { previous_status: "open", version: 2 })]);
    await renderWorkspace();
    press("m"); // focused row only
    const toast = await screen.findByRole("status");
    const undoBtn = within(toast).getByRole("button", { name: "Undo" });

    vi.useFakeTimers();
    act(() => undoBtn.focus());
    act(() => vi.advanceTimersByTime(20_000));
    expect(screen.getByRole("status")).toHaveTextContent("1 marked muted"); // paused on focus

    act(() => undoBtn.blur());
    act(() => vi.advanceTimersByTime(7_000));
    expect(screen.queryByRole("status")).toBeInTheDocument(); // action toasts last ~8s
    act(() => vi.advanceTimersByTime(1_500));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});

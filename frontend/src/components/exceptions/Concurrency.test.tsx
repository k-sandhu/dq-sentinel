// Optimistic concurrency in the triage workbench (#166, backend #156/#164).
//
// Two analysts on one queue is the normal case: the workspace must send the
// versions it last read so a teammate's change 409s instead of being silently
// overwritten, and a 409 must say what happened, refetch, and keep the
// analyst's typed note/comment.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "../../api/client";
import type { ExceptionPage, ExceptionRecord } from "../../api/types";
import ExceptionsWorkspace from "./ExceptionsWorkspace";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), download: vi.fn() }));

vi.mock("../../api/client", async () => {
  const actual = await vi.importActual<typeof import("../../api/client")>("../../api/client");
  return { ...actual, api: { ...actual.api, get: mocks.get, post: mocks.post, download: mocks.download } };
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

const row = (id: number, version: number, status = "open"): ExceptionRecord =>
  ({
    id, run_id: 1, check_id: 1, check_name: "orders.total not null", check_type: "not_null",
    check_severity: "error", column_name: "total", dataset_id: 1, dataset_name: "orders",
    row_data: {}, reason: `row ${id} violates not_null`, outlier_score: null, status, note: "",
    marked_by: null, marked_at: null, created_at: "2026-07-01T00:00:00Z", fingerprint: null,
    first_seen_at: "2026-07-01T00:00:00Z", last_seen_at: "2026-07-01T00:00:00Z", last_run_id: 1,
    occurrence_count: 1, version, assigned_to_id: null, assigned_to: null,
  }) as ExceptionRecord;

let currentPage: ExceptionPage;
const listGets = () => mocks.get.mock.calls.filter(([p]) => /^\/exceptions\?/.test(p)).length;

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
});

beforeEach(() => {
  vi.clearAllMocks();
  const items = [row(1, 3), row(2, 5), row(3, 1)];
  currentPage = { items, total: items.length, limit: 50, offset: 0 };
  mocks.get.mockImplementation(async (path: string) => {
    if (path.startsWith("/exceptions/facets")) return { status: {}, severity: {}, check_type: {}, datasets: [], total: 3 };
    if (path.startsWith("/exceptions/view-counts")) return {};
    if (path.includes("/events")) return [];
    if (path.includes("/attribution")) return { factors: [], rows: [] };
    if (path.startsWith("/exceptions")) return currentPage;
    if (path.startsWith("/auth/assignees")) return [];
    if (path.startsWith("/checks")) return [];
    throw new Error(`unexpected GET ${path}`);
  });
  mocks.post.mockImplementation(async (_p: string, body: { ids: number[] }) =>
    body.ids.map((id) => row(id, 9, "resolved")),
  );
});

async function renderWorkspace(search = "") {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 }, mutations: { retry: false } } });
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[`/exceptions?${search}`]}>
        <ExceptionsWorkspace />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await screen.findByText("row 1 violates not_null");
}

async function selectRows(...ids: number[]) {
  for (const id of ids) {
    const tr = screen.getByText(`row ${id} violates not_null`).closest("tr") as HTMLElement;
    fireEvent.click(within(tr).getByRole("checkbox"));
  }
  await screen.findByText(`${ids.length} selected`);
}

describe("bulk triage optimistic concurrency", () => {
  it("sends expected_versions for every selected id, captured at selection time", async () => {
    await renderWorkspace();
    await selectRows(1, 2);
    fireEvent.click(screen.getByRole("button", { name: "Resolve" }));
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    const [path, body] = mocks.post.mock.calls[0];
    expect(path).toBe("/exceptions/triage");
    expect(body).toMatchObject({ ids: [1, 2], status: "resolved", expected_versions: { 1: 3, 2: 5 } });
  });

  it("a 409 shows the conflict toast, refetches the list, and the retry carries fresh versions", async () => {
    await renderWorkspace();
    await selectRows(1, 2);
    const before = listGets();
    // A teammate bumped row 2 underneath us.
    currentPage = { ...currentPage, items: [row(1, 3), row(2, 6), row(3, 1)] };
    mocks.post.mockRejectedValueOnce(new ApiError(409, "Some exceptions changed since you loaded them"));

    fireEvent.click(screen.getByRole("button", { name: "Resolve" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/changed since you loaded — refreshed/i);
    expect(screen.getByRole("status")).not.toHaveTextContent(/already triaged/i);
    await waitFor(() => expect(listGets()).toBeGreaterThan(before));
    // Selection survives so the analyst can retry — now with the fresh version.
    expect(screen.getByText("2 selected")).toBeInTheDocument();

    await waitFor(() => expect(screen.getByRole("button", { name: "Resolve" })).not.toBeDisabled());
    fireEvent.click(screen.getByRole("button", { name: "Resolve" }));
    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(2));
    expect(mocks.post.mock.calls[1][1]).toMatchObject({ expected_versions: { 1: 3, 2: 6 } });
  });

  it("a 500 keeps the generic error toast and does not refetch", async () => {
    await renderWorkspace();
    await selectRows(1);
    const before = listGets();
    mocks.post.mockRejectedValueOnce(new ApiError(500, "boom"));
    fireEvent.click(screen.getByRole("button", { name: "Resolve" }));
    expect(await screen.findByRole("status")).toHaveTextContent("boom");
    expect(listGets()).toBe(before);
  });

  it("the partial-success toast is unchanged", async () => {
    await renderWorkspace();
    await selectRows(1, 2);
    mocks.post.mockImplementationOnce(async () => [row(1, 4, "resolved")]);
    fireEvent.click(screen.getByRole("button", { name: "Resolve" }));
    expect(await screen.findByRole("status")).toHaveTextContent(/1 already triaged by someone else/i);
  });
});

describe("detail panel", () => {
  it("a triage 409 keeps the analyst's typed note", async () => {
    await renderWorkspace("sel=2");
    const note = await screen.findByLabelText("Triage note");
    fireEvent.change(note, { target: { value: "vendor confirmed late feed" } });
    mocks.post.mockRejectedValueOnce(new ApiError(409, "stale"));
    const panel = screen.getByRole("complementary", { name: "Exception detail" });
    fireEvent.click(within(panel).getByRole("button", { name: /Resolve/ }));
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    expect(mocks.post.mock.calls[0][1]).toMatchObject({ ids: [2], expected_versions: { 2: 5 } });
    await screen.findByText(/changed since you loaded/i);
    expect(screen.getByLabelText("Triage note")).toHaveValue("vendor confirmed late feed");
  });

  it("comments send expected_version; a 409 keeps the comment and offers Refresh", async () => {
    await renderWorkspace("sel=2");
    const box = await screen.findByLabelText("Add a comment");
    fireEvent.change(box, { target: { value: "looping in data eng" } });
    mocks.post.mockRejectedValueOnce(new ApiError(409, "Exception changed since you loaded it"));
    const before = listGets();
    fireEvent.click(screen.getByRole("button", { name: "Comment" }));

    const alert = await screen.findByRole("alert");
    expect(mocks.post).toHaveBeenCalledWith("/exceptions/2/comments", {
      comment: "looping in data eng",
      expected_version: 5,
    });
    expect(alert).toHaveTextContent(/changed since you loaded — refreshed/i);
    expect(screen.getByLabelText("Add a comment")).toHaveValue("looping in data eng");
    await waitFor(() => expect(listGets()).toBeGreaterThan(before));
    expect(within(alert).getByRole("button", { name: "Refresh" })).toBeInTheDocument();
  });
});

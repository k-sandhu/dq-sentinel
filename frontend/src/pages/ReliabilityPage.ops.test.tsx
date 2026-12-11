import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({
  api: { get: vi.fn(), post: vi.fn(), patch: vi.fn(), del: vi.fn() },
  ApiError: class ApiError extends Error {
    status = 500;
  },
}));
vi.mock("../auth", () => ({
  useAuth: () => ({ user: { id: 1, email: "a@b.c", role: "viewer", is_active: true } }),
  canEdit: () => false,
  isAdmin: () => false,
}));
vi.mock("../components/confirm", () => ({ useConfirm: () => vi.fn(async () => false) }));

import { api } from "../api/client";
import type { OpsSummary, Reliability } from "../api/types";
import ReliabilityPage from "./ReliabilityPage";

const mockGet = vi.mocked(api.get);

const MTTA_DEF = "Mean/median time from an incident's first_seen_at to its first 'acknowledged' event.";

function summary(o: Partial<OpsSummary> = {}): OpsSummary {
  const daily = ["2026-12-08", "2026-12-09", "2026-12-10"].map((day, i) => ({
    day,
    incidents_opened: i + 1,
    incidents_resolved: i,
    exceptions_created: 10 * i,
    downtime_minutes: 60 * i,
  }));
  return {
    days: 30,
    window_start: "2026-11-10T12:00:00",
    window_end: "2026-12-10T12:00:00",
    window_label: "last 30d (UTC)",
    domain: null,
    team: null,
    mtta: { count: 14, measured: 9, mean_seconds: 700, median_seconds: 600, definition: MTTA_DEF },
    mttr: { count: 14, measured: 6, mean_seconds: 4000, median_seconds: 3600, definition: "MTTR def" },
    action_rate: { total: 14, actioned: 9, rate: 0.6429, definition: "rate def" },
    downtime: { total_minutes: 1500, top: [{ dataset_id: 3, name: "orders", minutes: 1500 }], definition: "dt def" },
    funnel: {
      created: 10, triaged: 8, suppressed: 3, resolved: 3, still_open: 4,
      triaged_pct: 80, suppressed_pct: 30, resolved_pct: 30, still_open_pct: 40, definition: "funnel def",
    },
    hygiene: {
      never_failed: [{ check_id: 11, check_name: "never fails", dataset_id: 3, dataset_name: "orders", value: 42 }],
      untriaged: [{ check_id: 12, check_name: "ignored alert", dataset_id: 4, dataset_name: "payments", value: 17 }],
      noisy: [],
      definitions: { never_failed: "nf def", untriaged: "ut def", noisy: "noisy def" },
    },
    daily,
    ...o,
  };
}

const reliability: Reliability = { total: 0, breached: 0, slas: [] };

function renderAt(entry: string, data: OpsSummary) {
  mockGet.mockImplementation(async (url: string) => {
    if (url.startsWith("/ops/summary")) return data;
    if (url === "/sla/reliability") return reliability;
    return [];
  });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let search = "";
  function Probe() {
    search = useLocation().search;
    return null;
  }
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[entry]}>
        <Routes>
          <Route path="/reliability" element={<><ReliabilityPage /><Probe /></>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { search: () => search };
}

afterEach(() => {
  mockGet.mockReset();
});

describe("Reliability — Operations tab (#249)", () => {
  it("deep-links to ?tab=ops and renders tiles with their n and formula", async () => {
    renderAt("/reliability?tab=ops", summary());
    expect(await screen.findByRole("heading", { name: "Incident response (MTTA / MTTR)" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Operations" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("ops-tile-MTTA (median)")).toHaveTextContent("10m");
    expect(screen.getByText("9 acknowledged across 14 incidents")).toBeInTheDocument();
    expect(screen.getByTestId("ops-tile-MTTR (median)")).toHaveTextContent("1.0h");
    expect(screen.getByTestId("ops-tile-Noise (suppressed)")).toHaveTextContent("30%");
    expect(screen.getByLabelText(`Definition: ${MTTA_DEF}`)).toBeInTheDocument();
    expect(screen.getByText(/Across your granted connections · last 30d \(UTC\)/)).toBeInTheDocument();
    expect(mockGet).toHaveBeenCalledWith("/ops/summary?days=30");
    // Values are printed beside every sparkline, never shape-only.
    expect(screen.getByText("6 in window")).toBeInTheDocument();
    expect(screen.getByRole("img", { name: "Incidents opened per UTC day" })).toBeInTheDocument();
  });

  it("renders a null MTTA as an em dash with an explainer, never 0", async () => {
    renderAt(
      "/reliability?tab=ops",
      summary({ mtta: { count: 3, measured: 0, mean_seconds: null, median_seconds: null, definition: MTTA_DEF } }),
    );
    const tile = await screen.findByTestId("ops-tile-MTTA (median)");
    expect(tile).toHaveTextContent("—");
    expect(tile).not.toHaveTextContent(/\b0s\b/);
    expect(screen.getByText("nothing acknowledged in this window")).toBeInTheDocument();
  });

  it("shows the honest empty state instead of zero tiles", async () => {
    const empty = summary({
      mtta: { count: 0, measured: 0, mean_seconds: null, median_seconds: null, definition: MTTA_DEF },
      mttr: { count: 0, measured: 0, mean_seconds: null, median_seconds: null, definition: "MTTR def" },
      funnel: {
        created: 0, triaged: 0, suppressed: 0, resolved: 0, still_open: 0,
        triaged_pct: null, suppressed_pct: null, resolved_pct: null, still_open_pct: null, definition: "funnel def",
      },
    });
    renderAt("/reliability?tab=ops", empty);
    expect(await screen.findByText("No incidents opened in the last 30 days.")).toBeInTheDocument();
    expect(screen.queryByTestId("ops-tile-MTTA (median)")).not.toBeInTheDocument();
    expect(screen.getByTestId("ops-tile-Noise (suppressed)")).toHaveTextContent("—");
    expect(screen.getByText("no exceptions created in this window")).toBeInTheDocument();
  });

  it("hygiene rows deep-link to the check view and the filtered exceptions", async () => {
    renderAt("/reliability?tab=ops", summary());
    const table = (await screen.findByRole("heading", { name: /Alerts nobody reads/ })).parentElement!;
    expect(within(table).getByRole("link", { name: "ignored alert" })).toHaveAttribute("href", "/datasets/4/checks");
    expect(within(table).getByRole("link", { name: "Open exceptions" })).toHaveAttribute(
      "href",
      "/exceptions?check_id=12&status=open",
    );
    expect(screen.getByRole("link", { name: "never fails" })).toHaveAttribute("href", "/datasets/3/checks");
  });

  it("tabs are keyboard operable and the SLA view stays intact", async () => {
    const user = userEvent.setup();
    const loc = renderAt("/reliability", summary());
    expect(await screen.findByText(/No SLAs yet/)).toBeInTheDocument();
    const slas = screen.getByRole("tab", { name: "SLAs" });
    expect(slas).toHaveAttribute("aria-selected", "true");
    slas.focus();
    await user.keyboard("{ArrowRight}");
    const ops = screen.getByRole("tab", { name: "Operations" });
    expect(ops).toHaveAttribute("aria-selected", "true");
    expect(ops).toHaveFocus();
    expect(loc.search()).toBe("?tab=ops");
    expect(await screen.findByRole("heading", { name: "Incident response (MTTA / MTTR)" })).toBeInTheDocument();
    await user.keyboard("{ArrowLeft}");
    expect(screen.getByRole("tab", { name: "SLAs" })).toHaveFocus();
    expect(loc.search()).toBe("");
    expect(await screen.findByText(/No SLAs yet/)).toBeInTheDocument();
  });
});

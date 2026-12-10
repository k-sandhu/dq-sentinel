import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { IncidentRecord } from "../api/types";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  getWithTotal: vi.fn(),
}));

vi.mock("../api/client", () => ({ api: mocks }));
vi.mock("../auth", () => ({ useAuth: () => ({ user: { role: "viewer" } }), canEdit: () => false }));
import { ConfirmProvider } from "../components/confirm";
import IncidentsPage from "./IncidentsPage";

function incident(id: number, overrides: Partial<IncidentRecord> = {}): IncidentRecord {
  return {
    id,
    dataset_id: 1,
    check_id: 1,
    current_run_id: null,
    dedupe_key: `key-${id}`,
    title: `Incident ${id}`,
    severity: "error",
    status: "open",
    failure_status: "fail",
    first_seen_at: "2026-12-01T00:00:00Z",
    last_seen_at: "2026-12-01T00:00:00Z",
    resolved_at: null,
    occurrence_count: 1,
    last_notified_at: null,
    next_escalation_at: null,
    escalation_level: 0,
    external_refs: {},
    created_at: "2026-12-01T00:00:00Z",
    updated_at: "2026-12-01T00:00:00Z",
    dataset_name: "orders",
    check_name: "not null",
    ...overrides,
  } as IncidentRecord;
}

function LocationProbe() {
  const loc = useLocation();
  return <output data-testid="search">{loc.search}</output>;
}

function mount(initial = "/incidents") {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })}>
      <MemoryRouter initialEntries={[initial]}>
        <ConfirmProvider>
          <IncidentsPage />
          <LocationProbe />
        </ConfirmProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function lastIncidentsUrl(): string {
  const calls = mocks.getWithTotal.mock.calls;
  return String(calls[calls.length - 1][0]);
}

beforeEach(() => {
  mocks.get.mockReset().mockResolvedValue([]);
  mocks.getWithTotal.mockReset();
});

describe("Incident search (#210)", () => {
  it("sends q to the server (debounced) and resets to page 1", async () => {
    mocks.getWithTotal.mockResolvedValue({
      data: Array.from({ length: 25 }, (_, i) => incident(i + 26)),
      total: 60,
    });
    mount("/incidents?offset=25");
    await screen.findByText("Incident 26");
    expect(lastIncidentsUrl()).toContain("offset=25");

    mocks.getWithTotal.mockResolvedValue({ data: [incident(99, { dedupe_key: "pd-abc" })], total: 1 });
    fireEvent.change(screen.getByLabelText("Search incidents"), { target: { value: "pd-abc" } });
    // Debounced: no request for the keystroke until the timer fires.
    expect(lastIncidentsUrl()).not.toContain("q=");
    await waitFor(() => expect(lastIncidentsUrl()).toContain("q=pd-abc"), { timeout: 2000 });
    expect(lastIncidentsUrl()).toContain("offset=0");
    expect(screen.getByTestId("search").textContent).not.toContain("offset");
    await screen.findByText("Incident 99");
  });

  it("derives the pager range and Next from the server's filtered total", async () => {
    mocks.getWithTotal.mockResolvedValue({
      data: Array.from({ length: 25 }, (_, i) => incident(i + 1)),
      total: 27,
    });
    mount("/incidents?q=late");
    await screen.findByText("Incident 1");
    expect(lastIncidentsUrl()).toContain("q=late");
    expect(screen.getByText(/1-25 of 27/)).toBeInTheDocument();
    const next = screen.getByRole("button", { name: "Next" });
    expect(next).toBeEnabled();

    mocks.getWithTotal.mockResolvedValue({ data: [incident(26), incident(27)], total: 27 });
    fireEvent.click(next);
    await screen.findByText("Incident 27");
    expect(screen.getByText(/26-27 of 27/)).toBeInTheDocument();
    // A full page is no longer a reason to offer Next: the total says we're done.
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
  });

  it("does not offer Next on an exactly-full last page", async () => {
    mocks.getWithTotal.mockResolvedValue({
      data: Array.from({ length: 25 }, (_, i) => incident(i + 1)),
      total: 25,
    });
    mount("/incidents?q=x");
    await screen.findByText("Incident 1");
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
  });

  it("shows 'no incidents match' only when the server returns nothing", async () => {
    mocks.getWithTotal.mockResolvedValue({ data: [], total: 0 });
    mount("/incidents?q=nothing-here");
    expect(await screen.findByText("No incidents match these filters")).toBeInTheDocument();
    expect(lastIncidentsUrl()).toContain("q=nothing-here");
  });

  it("renders server rows as-is (no client-side re-filter of the page)", async () => {
    // The server matched on a field the row doesn't display (e.g. an external ref);
    // the client must not second-guess it and hide the row.
    mocks.getWithTotal.mockResolvedValue({ data: [incident(5, { title: "Orders late" })], total: 1 });
    mount("/incidents?q=PDX123");
    expect(await screen.findByText("Orders late")).toBeInTheDocument();
  });
});

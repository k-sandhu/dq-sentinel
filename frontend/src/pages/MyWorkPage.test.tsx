import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../api/client", () => ({ api: { get: vi.fn() } }));

import { api } from "../api/client";
import { qk } from "../api/queryKeys";
import MyWorkPage from "./MyWorkPage";

const mockGet = vi.mocked(api.get);

afterEach(() => vi.clearAllMocks());

describe("MyWorkPage cache key (#214)", () => {
  it("refetches when a mutation invalidates the dashboard family", async () => {
    // The payload shape is irrelevant here — only whether the query is reached
    // by the invalidation every triage / run / incident mutation issues.
    mockGet.mockRejectedValue(new Error("offline"));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <MyWorkPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(1));
    expect(mockGet).toHaveBeenCalledWith("/dashboard/console");

    await qc.invalidateQueries({ queryKey: qk.dashboard.all });

    await waitFor(() => expect(mockGet).toHaveBeenCalledTimes(2));
    // HomePage and My work read the same payload through ONE cache entry.
    expect(qc.getQueryState(qk.dashboard.console())).toBeDefined();
  });
});

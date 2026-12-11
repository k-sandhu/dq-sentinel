import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { PiiSuggestion } from "../../api/types";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("../../api/client", () => ({ api: { post: mocks.post } }));
import PiiSuggestions from "./PiiSuggestions";

const email: PiiSuggestion = {
  column: "email",
  category: "email",
  score: 1,
  reasons: ["name contains 'email'", "12/15 sampled values match email"],
  status: "suggested",
};
const done: PiiSuggestion = { ...email, column: "ssn", category: "national_id", status: "dismissed" };

function show(props: { editable?: boolean; blocked?: boolean } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const spy = vi.spyOn(client, "invalidateQueries");
  render(
    <QueryClientProvider client={client}>
      <PiiSuggestions
        datasetId={7}
        suggestions={[email, done]}
        editable={props.editable ?? true}
        blocked={props.blocked ?? false}
      />
    </QueryClientProvider>,
  );
  return spy;
}

beforeEach(() => {
  mocks.post.mockReset().mockResolvedValue({ pii_columns: ["email"], pii_suggestions: [] });
});

describe("PII suggestions", () => {
  it("shows evidence and accepts via the audited endpoint, invalidating knowledge + dataset", async () => {
    const spy = show();
    expect(screen.getByText("12/15 sampled values match email")).toBeTruthy();
    expect(screen.getByText("confidence 100%")).toBeTruthy();
    expect(screen.getByText("Reviewed (1)")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Accept email as PII" }));
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith("/datasets/7/knowledge/pii-suggestions/accept", { column: "email" }),
    );
    await waitFor(() => expect(spy).toHaveBeenCalledWith({ queryKey: ["knowledge", 7] }));
    expect(spy).toHaveBeenCalledWith({ queryKey: ["datasets", 7] });
    expect(await screen.findByText(/email added to PII columns/)).toBeTruthy();
  });

  it("dismisses", async () => {
    show();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss PII suggestion for email" }));
    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith("/datasets/7/knowledge/pii-suggestions/dismiss", { column: "email" }),
    );
  });

  it("disables decisions while the knowledge form is dirty, hides them for viewers", () => {
    show({ blocked: true });
    expect((screen.getByRole("button", { name: "Accept email as PII" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/Save or discard your knowledge edits/)).toBeTruthy();
  });

  it("renders no decision buttons for read-only users", () => {
    show({ editable: false });
    expect(screen.queryByRole("button", { name: /Accept/ })).toBeNull();
  });
});

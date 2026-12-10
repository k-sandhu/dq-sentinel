import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { getPref, PREF_KEYS, setPref } from "../../lib/prefs";
import type { SavedView } from "../../lib/prefs";
import { ConfirmProvider } from "../confirm";
import SavedViews from "./SavedViews";

vi.mock("../../api/client", async () => {
  const actual = await vi.importActual<typeof import("../../api/client")>("../../api/client");
  return { ...actual, api: { ...actual.api, get: vi.fn().mockResolvedValue({ my_open: 1, new_today: 2, high_severity: 3, recurring: 4, unassigned: 5, expected: 6 }) } };
});

function Harness({ initial }: { initial: string }) {
  const [params, setParams] = useState(initial);
  return <><SavedViews currentParams={params} onApply={setParams} /><output data-testid="params">{params}</output>
    <button type="button" onClick={() => setParams((p) => `${p}&severity=error`)}>tweak</button></>;
}

function mount(views: SavedView[], initial = "") {
  setPref(PREF_KEYS.views, views);
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } })}>
    <MemoryRouter><ConfirmProvider><Harness initial={initial} /></ConfirmProvider></MemoryRouter>
  </QueryClientProvider>);
}

beforeEach(() => setPref(PREF_KEYS.views, []));

describe("Personal saved view identity", () => {
  it("matches and selects views with different ordering and grouping", async () => {
    const first = "status=open&sort=oldest&group=check";
    const second = "status=open&sort=severity&group=dataset";
    mount([{ name: "Oldest by check", params: first }, { name: "Severity by dataset", params: second }], second);
    const picker = screen.getByLabelText("Saved views");
    expect(picker).toHaveValue("saved:Severity by dataset");
    fireEvent.change(picker, { target: { value: "saved:Oldest by check" } });
    expect(screen.getByTestId("params")).toHaveTextContent(first);
    fireEvent.change(picker, { target: { value: "saved:Severity by dataset" } });
    expect(picker).toHaveValue("saved:Severity by dataset");
    expect(screen.getByTestId("params")).toHaveTextContent(second);
    fireEvent.click(screen.getByRole("button", { name: "Delete saved view Severity by dataset" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(getPref<SavedView[]>(PREF_KEYS.views, []).map((v) => v.name)).toEqual(["Oldest by check"]));
    expect(screen.queryByRole("option", { name: "Severity by dataset" })).not.toBeInTheDocument();
  });

  it("retains identical aliases by name and deletes the intended alias after indexes shift", async () => {
    const params = "status=open&group=check";
    mount([{ name: "First", params }, { name: "Second: alias", params }, { name: "Third", params }], params);
    const picker = screen.getByLabelText("Saved views");
    fireEvent.change(picker, { target: { value: "saved:Second: alias" } });
    expect(picker).toHaveValue("saved:Second: alias");
    fireEvent.click(screen.getByRole("button", { name: "Delete saved view Second: alias" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(getPref<SavedView[]>(PREF_KEYS.views, []).map((v) => v.name)).toEqual(["First", "Third"]));
    fireEvent.change(picker, { target: { value: "saved:Third" } });
    expect(picker).toHaveValue("saved:Third");
    fireEvent.click(screen.getByRole("button", { name: "Delete saved view Third" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(getPref<SavedView[]>(PREF_KEYS.views, []).map((v) => v.name)).toEqual(["First"]));
  });

  it("matches default presentation while ignoring paging and selected exception", () => {
    mount([{ name: "Default presentation", params: "status=open&sort=newest&group=none" }], "status=open&offset=50&sel=8");
    expect(screen.getByLabelText("Saved views")).toHaveValue("saved:Default presentation");
  });
});

const stored = () => getPref<SavedView[]>(PREF_KEYS.views, []);

describe("Saved view editor (#213)", () => {
  it("saves through the inline editor (no window.prompt); Enter persists the trimmed name", async () => {
    const promptSpy = vi.spyOn(window, "prompt");
    mount([], "status=muted");
    fireEvent.click(screen.getByRole("button", { name: "Save view" }));
    const input = screen.getByLabelText("View name");
    expect(input).toHaveFocus();
    expect(screen.getByText("Saved on this browser")).toBeInTheDocument();
    fireEvent.change(input, { target: { value: "  Muted queue  " } });
    fireEvent.submit(input.closest("form")!);
    await waitFor(() => expect(stored()).toEqual([{ name: "Muted queue", params: "status=muted" }]));
    expect(promptSpy).not.toHaveBeenCalled();
    // Whitespace-only names stay rejected.
    fireEvent.click(screen.getByRole("button", { name: "Save view" }));
    fireEvent.change(screen.getByLabelText("View name"), { target: { value: "   " } });
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
  });

  it("requires confirmation to save-as-new under an existing name; cancel keeps the original", async () => {
    mount([{ name: "Mine", params: "status=open" }], "status=resolved");
    fireEvent.click(screen.getByRole("button", { name: "Save view" }));
    fireEvent.change(screen.getByLabelText("View name"), { target: { value: "Mine" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Replace view 'Mine'?");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(stored()).toEqual([{ name: "Mine", params: "status=open" }]);
  });

  it("renames a view keeping its params, and blocks a clashing name", async () => {
    mount([{ name: "Old", params: "status=open" }, { name: "Other", params: "status=muted" }], "status=open");
    fireEvent.click(screen.getByRole("button", { name: "Rename saved view Old" }));
    const input = screen.getByLabelText("View name");
    expect(input).toHaveValue("Old");
    fireEvent.change(input, { target: { value: "Other" } });
    expect(screen.getByRole("button", { name: "Rename" })).toBeDisabled();
    expect(screen.getByText("A view named 'Other' already exists")).toBeInTheDocument();
    fireEvent.change(input, { target: { value: " New name " } });
    fireEvent.click(screen.getByRole("button", { name: "Rename" }));
    await waitFor(() => expect(stored()).toEqual([
      { name: "New name", params: "status=open" },
      { name: "Other", params: "status=muted" },
    ]));
    expect(screen.getByLabelText("Saved views")).toHaveValue("saved:New name");
  });

  it("'Update <name>' overwrites only the view you started from with the current filters", async () => {
    mount([{ name: "A", params: "status=open" }, { name: "B", params: "status=muted" }], "");
    fireEvent.change(screen.getByLabelText("Saved views"), { target: { value: "saved:A" } });
    expect(screen.getByTestId("params")).toHaveTextContent("status=open");
    // The analyst tweaks the filters away from A...
    fireEvent.click(screen.getByRole("button", { name: "tweak" }));
    fireEvent.click(screen.getByRole("button", { name: "Save view" }));
    expect(screen.getByRole("button", { name: "Save as new" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Update 'A'" }));
    await waitFor(() => expect(stored()).toEqual([
      { name: "A", params: "status=open&severity=error" },
      { name: "B", params: "status=muted" },
    ]));
    expect(screen.getByLabelText("Saved views")).toHaveValue("saved:A");
  });

  it("Esc closes the editor and returns focus to the trigger", () => {
    mount([], "status=open");
    const trigger = screen.getByRole("button", { name: "Save view" });
    fireEvent.click(trigger);
    const input = screen.getByLabelText("View name");
    fireEvent.change(input, { target: { value: "draft" } });
    fireEvent.keyDown(input, { key: "Escape" });
    expect(screen.queryByLabelText("View name")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
    expect(stored()).toEqual([]);
  });
});

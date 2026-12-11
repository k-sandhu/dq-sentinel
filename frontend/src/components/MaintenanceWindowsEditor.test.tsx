import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import type { MaintenanceWindow } from "../api/types";
import { ConfirmProvider } from "./confirm";
import MaintenanceWindowsEditor from "./MaintenanceWindowsEditor";

let latest: MaintenanceWindow[] = [];

function Harness({ initial }: { initial: MaintenanceWindow[] }) {
  const [value, setValue] = useState(initial);
  latest = value;
  return (
    <ConfirmProvider>
      <MaintenanceWindowsEditor value={value} onChange={setValue} />
    </ConfirmProvider>
  );
}

describe("MaintenanceWindowsEditor (#61)", () => {
  it("adds a window with a UTC default and toggles days by keyboard-operable checkboxes", async () => {
    render(<Harness initial={[]} />);
    expect(screen.getByText("No maintenance windows.")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Add window" }));
    expect(latest).toEqual([{ days: [0, 1, 2, 3, 4], start: "02:00", end: "04:00", tz: "UTC" }]);
    await userEvent.click(screen.getByRole("checkbox", { name: "Sunday" }));
    expect(latest[0].days).toEqual([0, 1, 2, 3, 4, 6]);
  });

  it("asks for confirmation before removing a window", async () => {
    const w: MaintenanceWindow = { days: [0], start: "23:00", end: "01:00", tz: "America/Chicago" };
    render(<Harness initial={[w]} />);
    await userEvent.click(screen.getByRole("button", { name: "Remove window 1" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Mon 23:00–01:00 (next day) America/Chicago");
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(latest).toHaveLength(1);
    await userEvent.click(screen.getByRole("button", { name: "Remove window 1" }));
    await userEvent.click(await screen.findByRole("button", { name: "Remove" }));
    expect(latest).toHaveLength(0);
  });
});

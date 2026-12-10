// Schedule editor UX (#211): inline validation before any save round-trip,
// preset chips that teach the syntax, and an honest UTC preview.

import { fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import ScheduleField from "./ScheduleField";

function Harness({ kind = "cron", expr = "0 6 * * *" }: { kind?: string; expr?: string }) {
  const [k, setK] = useState(kind);
  const [e, setE] = useState(expr);
  return (
    <ScheduleField kind={k} expr={e} onKindChange={setK} onExprChange={setE} now={new Date("2026-12-10T11:07:00Z")} />
  );
}

describe("ScheduleField", () => {
  it("flags a malformed cron inline, bound to the input via aria-describedby", () => {
    render(<Harness />);
    const input = screen.getByLabelText("Cron expression");
    fireEvent.change(input, { target: { value: "61 6 * * *" } });
    const err = screen.getByRole("alert");
    expect(err).toHaveTextContent("minutes: 61 is out of range");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input.getAttribute("aria-describedby")).toBe(err.id);
  });

  it("a preset chip fills the expression and updates the preview", () => {
    render(<Harness expr="*/15 * * * *" />);
    expect(screen.getByText(/Every 15 minutes/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Weekly Mon 06:00" }));
    expect(screen.getByLabelText("Cron expression")).toHaveValue("0 6 * * 1");
    const preview = screen.getByText(/At 06:00 UTC on Monday/);
    expect(preview).toHaveTextContent("next: Mon 14 Dec 2026 06:00 UTC");
    expect(screen.getByRole("button", { name: "Weekly Mon 06:00" })).toHaveAttribute("aria-pressed", "true");
  });

  it("switching to cron from an interval seeds a valid expression", () => {
    render(<Harness kind="interval" expr="1440" />);
    expect(screen.getByText("Runs daily")).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Schedule kind"), { target: { value: "cron" } });
    expect(screen.getByLabelText("Cron expression")).toHaveValue("0 6 * * *");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("valid-but-unmodelled syntax is accepted and deferred to the server", () => {
    render(<Harness expr="0 0 L * *" />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText(/cron 0 0 L \* \*.*computed by the server on save \(UTC\)/)).toBeInTheDocument();
  });
});

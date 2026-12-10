// Maintenance-window list editor for table knowledge (#61). Windows hold
// notifications while a dataset is mid-load; checks still run and every result
// is kept. Persisted through the knowledge PUT by the parent form.

import { useId } from "react";
import type { MaintenanceWindow } from "../api/types";
import { useConfirm } from "./confirm";

const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

// A short list of common zones plus whatever the browser knows (when supported).
function timezones(): string[] {
  const base = ["UTC", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
    "Europe/London", "Europe/Berlin", "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney"];
  const intl = Intl as unknown as { supportedValuesOf?: (k: string) => string[] };
  const all = typeof intl.supportedValuesOf === "function" ? intl.supportedValuesOf("timeZone") : [];
  return Array.from(new Set([...base, ...all]));
}
const TZS = timezones();

const NEW_WINDOW: MaintenanceWindow = { days: [0, 1, 2, 3, 4], start: "02:00", end: "04:00", tz: "UTC" };

function describeWindow(w: MaintenanceWindow): string {
  const days = w.days.length === 7 ? "Every day" : w.days.map((d) => DAYS[d]).join(", ");
  const wraps = w.end < w.start ? " (next day)" : "";
  return `${days} ${w.start}–${w.end}${wraps} ${w.tz}`;
}

export default function MaintenanceWindowsEditor({
  value,
  onChange,
  disabled,
}: {
  value: MaintenanceWindow[];
  onChange: (next: MaintenanceWindow[]) => void;
  disabled?: boolean;
}) {
  const uid = useId();
  const confirm = useConfirm();

  const update = (i: number, patch: Partial<MaintenanceWindow>) =>
    onChange(value.map((w, j) => (j === i ? { ...w, ...patch } : w)));

  const toggleDay = (i: number, d: number) => {
    const days = value[i].days.includes(d) ? value[i].days.filter((x) => x !== d) : [...value[i].days, d];
    update(i, { days: days.sort((a, b) => a - b) });
  };

  const remove = async (i: number) => {
    const ok = await confirm({
      title: "Remove maintenance window",
      danger: true,
      confirmLabel: "Remove",
      body: (
        <>
          Remove <strong>{describeWindow(value[i])}</strong>? Once saved, failures during that time will notify
          again.
        </>
      ),
    });
    if (ok) onChange(value.filter((_, j) => j !== i));
  };

  return (
    <div role="group" aria-labelledby={`${uid}-title`} className="field">
      <span id={`${uid}-title`}>Maintenance windows</span>
      <span style={{ fontSize: 12, color: "var(--text-light)" }} id={`${uid}-hint`}>
        Recurring load times. Checks still run and results are kept, but alerts are held while a window is open.
        Days are the day a window starts; an end earlier than the start runs past midnight.
      </span>
      {value.length === 0 && (
        <div style={{ fontSize: 12.5, color: "var(--text-light)", marginTop: 4 }}>No maintenance windows.</div>
      )}
      {value.map((w, i) => {
        const invalid = w.days.length === 0;
        return (
          <fieldset
            key={i}
            className="card-pad"
            style={{ border: "1px solid var(--border)", borderRadius: 6, marginTop: 6, padding: 8 }}
            aria-describedby={`${uid}-hint`}
          >
            <legend style={{ fontSize: 12 }}>Window {i + 1}</legend>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 6, alignItems: "center" }}>
              {DAYS.map((label, d) => (
                <label key={d} style={{ display: "inline-flex", gap: 3, alignItems: "center", fontSize: 12.5 }}>
                  <input
                    type="checkbox"
                    checked={w.days.includes(d)}
                    onChange={() => toggleDay(i, d)}
                    disabled={disabled}
                    aria-label={DAY_NAMES[d]}
                  />
                  {label}
                </label>
              ))}
            </div>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "end", marginTop: 6 }}>
              <label style={{ fontSize: 12.5 }}>
                Start
                <input type="time" value={w.start} required disabled={disabled}
                  onChange={(e) => update(i, { start: e.target.value })} />
              </label>
              <label style={{ fontSize: 12.5 }}>
                End
                <input type="time" value={w.end} required disabled={disabled}
                  onChange={(e) => update(i, { end: e.target.value })} />
              </label>
              <label style={{ fontSize: 12.5 }}>
                Time zone
                <select value={w.tz} disabled={disabled} onChange={(e) => update(i, { tz: e.target.value })}>
                  {(TZS.includes(w.tz) ? TZS : [w.tz, ...TZS]).map((tz) => (
                    <option key={tz} value={tz}>
                      {tz}
                    </option>
                  ))}
                </select>
              </label>
              {!disabled && (
                <button type="button" className="ghost small" onClick={() => remove(i)}
                  aria-label={`Remove window ${i + 1}`}>
                  Remove
                </button>
              )}
            </div>
            {invalid && (
              <span className="field-error" role="alert">
                Pick at least one day.
              </span>
            )}
          </fieldset>
        );
      })}
      {!disabled && (
        <div style={{ marginTop: 6 }}>
          <button type="button" className="small" onClick={() => onChange([...value, { ...NEW_WINDOW }])}>
            Add window
          </button>
        </div>
      )}
    </div>
  );
}

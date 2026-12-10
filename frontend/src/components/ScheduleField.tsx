// Schedule editor shared by the New-check and Edit-check modals (#211): kind
// select + expression, preset chips, inline validation bound via
// aria-describedby, and a plain-text preview (description + next runs, UTC —
// the worker evaluates cron in UTC, so the preview says so).

import { useId } from "react";
import { CRON_PRESETS, describeCron, fmtUtcRun, nextCronRuns, validateCron } from "../lib/cron";
import { describeSchedule } from "../lib/format";

/** Client-side check for the schedule; null when it may be saved. */
export function scheduleError(kind: string, expr: string): string | null {
  if (kind === "cron") return validateCron(expr);
  const t = expr.trim();
  if (!t) return "Enter an interval in minutes, e.g. 1440 (daily)";
  // Backend: float(expr) must parse. Mirror it (no stricter).
  if (!Number.isFinite(Number(t))) return `Interval must be a number of minutes, got "${t}"`;
  return null;
}

export default function ScheduleField({
  kind,
  expr,
  onKindChange,
  onExprChange,
  now,
}: {
  kind: string;
  expr: string;
  onKindChange: (kind: string) => void;
  onExprChange: (expr: string) => void;
  /** Injection point for tests; defaults to the current time. */
  now?: Date;
}) {
  const uid = useId();
  const groupId = `${uid}-schedule-group`;
  const errorId = `${uid}-schedule-error`;
  const previewId = `${uid}-schedule-preview`;
  const error = scheduleError(kind, expr);
  const runs = kind === "cron" && !error ? nextCronRuns(expr, 3, now ?? new Date()) : null;

  return (
    <div className="field-set" role="group" aria-labelledby={groupId}>
      {/* Two controls, one caption: group them and name each one (#260). */}
      <span className="field-caption" id={groupId}>
        Schedule
      </span>
      <div style={{ display: "flex", gap: 6 }}>
        <select
          aria-label="Schedule kind"
          value={kind}
          onChange={(e) => {
            const next = e.target.value;
            onKindChange(next);
            // Switching kind with an expression from the other dialect would
            // only produce an error — seed a sensible default instead.
            if (next === "cron" && scheduleError("cron", expr)) onExprChange("0 6 * * *");
            if (next === "interval" && scheduleError("interval", expr)) onExprChange("1440");
          }}
          style={{ width: 110 }}
        >
          <option value="interval">interval</option>
          <option value="cron">cron</option>
        </select>
        <input
          type="text"
          aria-label={kind === "interval" ? "Interval in minutes" : "Cron expression"}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? errorId : previewId}
          value={expr}
          onChange={(e) => onExprChange(e.target.value)}
          placeholder={kind === "interval" ? "minutes, e.g. 1440" : "0 6 * * *"}
          spellCheck={false}
        />
      </div>
      {kind === "cron" && (
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 6 }}>
          {CRON_PRESETS.map((p) => (
            <button
              key={p.expr}
              type="button"
              className="small ghost"
              aria-pressed={expr.trim() === p.expr}
              onClick={() => onExprChange(p.expr)}
            >
              {p.label}
            </button>
          ))}
        </div>
      )}
      {error ? (
        <div className="field-error" id={errorId} role="alert">
          {error}
        </div>
      ) : (
        <div className="field-hint" id={previewId}>
          {kind === "cron" ? describeCron(expr) : `Runs ${describeSchedule("interval", expr.trim())}`}
          {runs && runs.length > 0 && <> · next: {runs.map(fmtUtcRun).join(", ")}</>}
          {runs && runs.length === 0 && <> · never fires within 5 years — check the day/month</>}
          {kind === "cron" && runs === null && <> · next run is computed by the server on save (UTC)</>}
        </div>
      )}
    </div>
  );
}

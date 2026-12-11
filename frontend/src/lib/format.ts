import { describeCron } from "./cron";

export function fmtNum(n: number | null | undefined): string {
  if (n === null || n === undefined) return "—";
  return n.toLocaleString();
}

export function fmtPct(ratio: number | null | undefined, digits = 1): string {
  if (ratio === null || ratio === undefined) return "—";
  return `${(ratio * 100).toFixed(digits)}%`;
}

export function fmtValue(v: unknown): string {
  if (v === null || v === undefined) return "NULL";
  if (typeof v === "number") return Number.isInteger(v) ? v.toLocaleString() : v.toFixed(2);
  return String(v);
}

/** Parse an API timestamp as UTC. The backend stores naive-UTC and serializes
 *  without an offset, so an ISO string lacking `Z`/`+hh:mm` must be treated as
 *  UTC, not local. Single source of truth for all the relative/absolute helpers. */
function parseUtc(iso: string): Date {
  return new Date(iso.endsWith("Z") || iso.includes("+") ? iso : iso + "Z");
}

/**
 * Absolute timestamp, rendered in the viewer's local zone.
 *
 * Two honesty rules (#294):
 *  - **Always name the zone.** These stamps are read side-by-side with UTC
 *    warehouse/scheduler logs by distributed teams; an unlabelled "03:15" is
 *    silently mis-read by everyone whose offset isn't zero. `timeZoneName:
 *    "short"` appends the viewer's zone ("UTC", "EST", "GMT+5:30").
 *  - **Show the year when it isn't this one.** A bare "Jan 4" on a two-year-old
 *    audit row reads as this January.
 */
export function fmtDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = parseUtc(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleString(undefined, {
    year: d.getFullYear() === new Date().getFullYear() ? undefined : "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    timeZoneName: "short",
  });
}

/** Date-only stamp (no clock, so no zone cue needed). UTC-normalized like the
 *  rest — the backend serializes naive-UTC, so `new Date(iso)` would shift the
 *  displayed day by the viewer's offset. */
export function fmtDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = parseUtc(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

/** Compact duration for MTTD/MTTR-style seconds ("45s", "12m", "1.4h", "2.1d"). */
export function fmtDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  if (seconds < 86400) return `${(seconds / 3600).toFixed(1)}h`;
  return `${(seconds / 86400).toFixed(1)}d`;
}

export function timeAgo(iso: string | null | undefined): string {
  if (!iso) return "never";
  const d = parseUtc(iso);
  const secs = Math.max(0, (Date.now() - d.getTime()) / 1000);
  if (secs < 60) return "just now";
  if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
  if (secs < 86400) return `${Math.floor(secs / 3600)}h ago`;
  return `${Math.floor(secs / 86400)}d ago`;
}

/** Compact relative time for tables ("3h ago", "5m ago", "2d ago"). Used by the
 *  exceptions workspace "last seen" column (#63). UTC-normalized like the rest. */
export function fmtRelative(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = parseUtc(iso);
  const secs = Math.max(0, (Date.now() - d.getTime()) / 1000);
  if (secs < 45) return "now";
  if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
  if (secs < 86400) return `${Math.floor(secs / 3600)}h ago`;
  if (secs < 86400 * 30) return `${Math.floor(secs / 86400)}d ago`;
  return `${Math.floor(secs / (86400 * 30))}mo ago`;
}

/** True when an ISO timestamp is within the last 24h (the "new" tint, #63). */
export function isRecent(iso: string | null | undefined, hours = 24): boolean {
  if (!iso) return false;
  return Date.now() - parseUtc(iso).getTime() < hours * 3600 * 1000;
}

/** True when a scheduled timestamp is already in the past — a "next run" that
 *  never happened must read as overdue, not as a plain date (UX benchmark P2:
 *  "NEXT RUN Jul 5" shown 10 days later with no cue the scheduler was idle). */
export function isOverdue(iso: string | null | undefined): boolean {
  if (!iso) return false;
  return parseUtc(iso).getTime() < Date.now();
}

export function describeSchedule(kind: string | null, expr: string | null): string {
  if (!kind || !expr) return "manual";
  if (kind === "cron") return describeCron(expr);
  const mins = parseInt(expr, 10);
  if (Number.isNaN(mins)) return expr;
  if (mins % 1440 === 0) return mins === 1440 ? "daily" : `every ${mins / 1440}d`;
  if (mins % 60 === 0) return mins === 60 ? "hourly" : `every ${mins / 60}h`;
  return `every ${mins}m`;
}

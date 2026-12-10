// Zero-dependency cron helpers for the schedule editor (#211).
//
// Parity rule: the backend validates with `croniter.is_valid` and the worker
// evaluates `croniter(expr, utcnow)`. This client layer is a convenience, never
// the contract, so it must be NO STRICTER than croniter:
//   - the classic 5 fields are validated precisely (bounds, names, ranges,
//     lists, steps) — the cases analysts actually type;
//   - croniter extras we don't model (6th seconds / 7th year field, L, W, #,
//     `?`) are accepted as-is and left to the backend; they get no preview;
//   - reverse ranges ("5-1") and steps larger than the range ("*/61") are
//     valid in croniter, so they are valid here.
// When the client and the backend disagree, the backend's 422 wins.

interface FieldSpec {
  name: string;
  min: number;
  max: number;
  names?: Record<string, number>;
}

const MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
const DAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"];
const DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];

const FIELDS: FieldSpec[] = [
  { name: "minutes", min: 0, max: 59 },
  { name: "hours", min: 0, max: 23 },
  { name: "day of month", min: 1, max: 31 },
  { name: "month", min: 1, max: 12, names: Object.fromEntries(MONTHS.map((m, i) => [m, i + 1])) },
  { name: "day of week", min: 0, max: 7, names: Object.fromEntries(DAYS.map((d, i) => [d, i])) },
];

// croniter's @-aliases (verified against the backend's croniter).
const ALIASES: Record<string, string> = {
  "@yearly": "0 0 1 1 *",
  "@annually": "0 0 1 1 *",
  "@monthly": "0 0 1 * *",
  "@weekly": "0 0 * * 0",
  "@daily": "0 0 * * *",
  "@midnight": "0 0 * * *",
  "@hourly": "0 * * * *",
};

export const CRON_PRESETS: { label: string; expr: string }[] = [
  { label: "Hourly", expr: "0 * * * *" },
  { label: "Daily 06:00", expr: "0 6 * * *" },
  { label: "Weekly Mon 06:00", expr: "0 6 * * 1" },
];

/** Tokens using croniter extensions we don't model: accept, defer to backend. */
const ADVANCED = /[LW#?]/i;

function parseValue(raw: string, f: FieldSpec): number | string {
  const lower = raw.toLowerCase();
  if (f.names && lower in f.names) return f.names[lower];
  if (!/^\d+$/.test(raw)) return `${f.name}: "${raw}" is not a number${f.names ? " or name" : ""}`;
  const n = Number(raw);
  if (n < f.min || n > f.max) return `${f.name}: ${n} is out of range (${f.min}–${f.max})`;
  return n;
}

/** Expand one field to its allowed values, or an error message. `advanced` → null. */
function expandField(field: string, f: FieldSpec, preview = false): Set<number> | string | null {
  if (ADVANCED.test(field)) return null;
  const out = new Set<number>();
  for (const item of field.split(",")) {
    if (item === "") return `${f.name}: empty list item`;
    const [base, stepRaw, ...rest] = item.split("/");
    if (rest.length) return `${f.name}: "${item}" has more than one "/"`;
    let step = 1;
    if (stepRaw !== undefined) {
      if (!/^\d+$/.test(stepRaw)) return `${f.name}: step "${stepRaw}" is not a number`;
      step = Number(stepRaw);
      if (step === 0) return `${f.name}: step must be at least 1`;
    }
    let lo: number;
    let hi: number;
    if (base === "*") {
      lo = f.min;
      hi = f.max;
    } else {
      const parts = base.split("-");
      if (parts.length > 2 || parts.some((p) => p === "")) return `${f.name}: "${base}" is not a valid range`;
      const a = parseValue(parts[0], f);
      if (typeof a === "string") return a;
      const b = parts.length === 2 ? parseValue(parts[1], f) : stepRaw !== undefined ? f.max : a;
      if (typeof b === "string") return b;
      lo = a;
      hi = b;
    }
    if (lo <= hi) {
      for (let v = lo; v <= hi; v += step) out.add(v);
    } else {
      // croniter accepts reverse ranges; their semantics are not modelled here,
      // so they validate but get no preview.
      if (preview) return null;
      for (let v = lo; v <= f.max; v += step) out.add(v);
      for (let v = f.min; v <= hi; v += step) out.add(v);
    }
  }
  if (f.name === "day of week" && out.has(7)) {
    out.delete(7);
    out.add(0); // 7 is Sunday too
  }
  return out;
}

function splitExpr(expr: string): string[] {
  const t = expr.trim();
  const alias = ALIASES[t.toLowerCase()];
  return (alias ?? t).split(/\s+/).filter(Boolean);
}

/** null when the expression is (or may be — see the parity rule) valid. */
export function validateCron(expr: string): string | null {
  const t = expr.trim();
  if (!t) return "Enter a cron expression, e.g. 0 6 * * * (06:00 UTC daily)";
  if (t.startsWith("@") && !(t.toLowerCase() in ALIASES)) {
    return `Unknown shortcut "${t}" — use ${Object.keys(ALIASES).join(", ")}`;
  }
  const parts = splitExpr(t);
  if (parts.length < 5 || parts.length > 7) {
    return `Expected 5 fields (minute hour day-of-month month day-of-week), got ${parts.length}`;
  }
  for (let i = 0; i < 5; i++) {
    const r = expandField(parts[i], FIELDS[i]);
    if (typeof r === "string") return r;
  }
  return null;
}

interface Parsed {
  sets: Set<number>[];
  domStar: boolean;
  dowStar: boolean;
}

/** Fully modelled 5-field form only (no aliases beyond our table, no extras). */
function parse(expr: string): Parsed | null {
  if (validateCron(expr) !== null) return null;
  const parts = splitExpr(expr);
  if (parts.length !== 5) return null;
  const sets: Set<number>[] = [];
  for (let i = 0; i < 5; i++) {
    const r = expandField(parts[i], FIELDS[i], true);
    if (!(r instanceof Set)) return null;
    sets.push(r);
  }
  return { sets, domStar: parts[2] === "*", dowStar: parts[4] === "*" };
}

function dayMatches(p: Parsed, d: Date): boolean {
  const dom = p.sets[2].has(d.getUTCDate());
  const dow = p.sets[4].has(d.getUTCDay());
  // Vixie/croniter: when both day fields are restricted, either may match.
  if (!p.domStar && !p.dowStar) return dom || dow;
  return dom && dow;
}

/**
 * The next `n` run times in UTC after `from`, or null when the expression uses
 * syntax this preview doesn't model (the backend still computes `next_run_at`).
 */
export function nextCronRuns(expr: string, n: number, from: Date = new Date()): Date[] | null {
  const p = parse(expr);
  if (!p) return null;
  const out: Date[] = [];
  const t = new Date(from.getTime());
  t.setUTCSeconds(0, 0);
  t.setUTCMinutes(t.getUTCMinutes() + 1);
  const limit = from.getTime() + 5 * 366 * 86_400_000; // e.g. "0 0 30 2 *" never fires
  while (out.length < n && t.getTime() <= limit) {
    if (!p.sets[3].has(t.getUTCMonth() + 1) || !dayMatches(p, t)) {
      t.setUTCDate(t.getUTCDate() + 1);
      t.setUTCHours(0, 0, 0, 0);
      continue;
    }
    if (!p.sets[1].has(t.getUTCHours())) {
      t.setUTCHours(t.getUTCHours() + 1, 0, 0, 0);
      continue;
    }
    if (p.sets[0].has(t.getUTCMinutes())) out.push(new Date(t.getTime()));
    t.setUTCMinutes(t.getUTCMinutes() + 1);
  }
  return out;
}

const pad = (n: number) => String(n).padStart(2, "0");
const isNum = (s: string) => /^\d+$/.test(s);

function describeDow(field: string): string | null {
  const s = expandField(field, FIELDS[4]);
  if (!(s instanceof Set) || s.size === 0) return null;
  const days = [...s].sort((a, b) => a - b);
  if (days.length === 5 && days.join() === "1,2,3,4,5") return "on weekdays";
  if (days.length === 1) return `on ${DAY_NAMES[days[0]]}`;
  return `on ${days.map((d) => DAY_NAMES[d]).join(", ")}`;
}

/**
 * Human description for the common shapes; anything else falls back to the
 * verbatim `cron <expr>` — never a wrong description. Times are UTC because
 * the worker evaluates cron in UTC.
 */
export function describeCron(expr: string): string {
  const verbatim = `cron ${expr.trim()}`;
  if (!parse(expr)) return verbatim;
  const [mi, h, dom, mon, dow] = splitExpr(expr);
  if (mon !== "*") return verbatim;
  const allDays = dom === "*" && dow === "*";
  if (mi === "*" && h === "*" && allDays) return "Every minute";
  const everyMin = /^\*\/(\d+)$/.exec(mi);
  if (everyMin && h === "*" && allDays) {
    const k = Number(everyMin[1]);
    return k === 1 ? "Every minute" : 60 % k === 0 ? `Every ${k} minutes` : verbatim;
  }
  if (!isNum(mi)) return verbatim;
  if (h === "*" && allDays) return `Every hour at :${pad(Number(mi))}`;
  const everyHr = /^\*\/(\d+)$/.exec(h);
  if (everyHr && allDays) {
    const k = Number(everyHr[1]);
    return 24 % k === 0 ? `Every ${k} hours at :${pad(Number(mi))} UTC` : verbatim;
  }
  if (!isNum(h)) return verbatim;
  const at = `At ${pad(Number(h))}:${pad(Number(mi))} UTC`;
  if (allDays) return `${at} every day`;
  if (dom === "*") {
    const d = describeDow(dow);
    return d ? `${at} ${d}` : verbatim;
  }
  if (dow === "*" && isNum(dom)) return `${at} on day ${Number(dom)} of every month`;
  return verbatim;
}

/** "Thu 10 Dec 06:00 UTC" — explicit UTC, no local-time assumption. */
export function fmtUtcRun(d: Date): string {
  const wd = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][d.getUTCDay()];
  const mo = MONTHS[d.getUTCMonth()];
  return `${wd} ${d.getUTCDate()} ${mo[0].toUpperCase()}${mo.slice(1)} ${d.getUTCFullYear()} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} UTC`;
}

// Read/format the `effective_threshold` block the runner records on every run
// (#199): the observed value (basis) and the warn/fail band it was judged against.

import type { EffectiveThreshold } from "../api/types";

/** The run's effective threshold, or null for runs recorded before #199 / errored runs. */
export function effectiveThreshold(metrics: Record<string, unknown> | null | undefined): EffectiveThreshold | null {
  const raw = metrics?.effective_threshold;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const t = raw as Partial<EffectiveThreshold>;
  if (typeof t.basis !== "number" || typeof t.fail_at !== "number") return null;
  return {
    threshold_mode: t.threshold_mode === "ratio" ? "ratio" : "count",
    fail_at: t.fail_at,
    warn_at: typeof t.warn_at === "number" ? t.warn_at : null,
    threshold_source: t.threshold_source ?? "default",
    basis: t.basis,
  };
}

function fmt(mode: EffectiveThreshold["threshold_mode"], n: number): string {
  if (mode === "ratio") {
    const pct = n * 100;
    return `${Number(pct.toFixed(pct < 1 ? 3 : 2))}%`;
  }
  return n.toLocaleString();
}

const SOURCE_LABEL: Record<EffectiveThreshold["threshold_source"], string> = {
  check: "set on this check",
  monitor_pack: "dataset monitor-pack default",
  default: "global default",
};

/** Observed value vs band, e.g. "2.5% observed · warn above 1% · fail above 5%". */
export function describeThreshold(t: EffectiveThreshold): { observed: string; band: string; source: string } {
  const parts: string[] = [];
  if (t.warn_at !== null) parts.push(`warn above ${fmt(t.threshold_mode, t.warn_at)}`);
  parts.push(`fail above ${fmt(t.threshold_mode, t.fail_at)}`);
  return {
    observed: `${fmt(t.threshold_mode, t.basis)} ${t.threshold_mode === "ratio" ? "of rows violating" : "violations"}`,
    band: parts.join(" · "),
    source: `${t.threshold_mode} mode, ${SOURCE_LABEL[t.threshold_source] ?? t.threshold_source}`,
  };
}

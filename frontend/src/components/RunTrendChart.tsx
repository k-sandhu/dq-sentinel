import { Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

/**
 * The Overview's 14-day check-results bar chart, split out of HomePage so the
 * page can load it lazily: it is the only thing on Home that needs recharts,
 * and recharts (+ the d3/lodash utility chunk it imports) is ~490 kB raw —
 * more than the rest of the Home route combined. Keeping it behind
 * `lazy()` lets the KPI tiles, attention list and tables paint without waiting
 * for it.
 */

const TOOLTIP_STYLE = {
  fontSize: 12,
  borderRadius: 8,
  border: "1px solid var(--border)",
  background: "var(--card)",
  color: "var(--text-dark)",
};
const AXIS = { fontSize: 11, fill: "var(--text-light)" };

export type RunTrendPoint = {
  label: string;
  passed: number;
  warned: number;
  failed: number;
  errored: number;
};

export default function RunTrendChart({ trend }: { trend: RunTrendPoint[] }) {
  return (
    <ResponsiveContainer width="100%" height={210}>
      <BarChart data={trend} margin={{ top: 8, right: 8, left: -20, bottom: 0 }}>
        <XAxis dataKey="label" tick={AXIS} tickLine={false} axisLine={{ stroke: "var(--border)" }} />
        <YAxis tick={AXIS} tickLine={false} axisLine={false} allowDecimals={false} />
        <Tooltip cursor={{ fill: "var(--hover)" }} contentStyle={TOOLTIP_STYLE} />
        <Bar dataKey="passed" stackId="a" fill="var(--ok)" />
        <Bar dataKey="warned" stackId="a" fill="var(--yellow)" />
        <Bar dataKey="failed" stackId="a" fill="var(--danger)" />
        <Bar dataKey="errored" stackId="a" fill="var(--danger-deep)" radius={[2, 2, 0, 0]} />
      </BarChart>
    </ResponsiveContainer>
  );
}

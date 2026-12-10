// Dependency-free SVG sparkline (hand-rolled to match the app's chart style).
// Extracted from the Reliability page so the SLA trend and the Operations tab
// (#249) share one implementation. Trends are never colour/shape-only: callers
// print the current value beside it.

export function Sparkline({
  values,
  label,
  width = 280,
  height = 48,
  min = 0,
  max,
  reference,
}: {
  values: number[];
  /** Accessible name, e.g. "Attainment trend". */
  label: string;
  width?: number;
  height?: number;
  min?: number;
  /** Top of the scale; defaults to the series max (at least min + 1). */
  max?: number;
  /** Optional dashed reference line (e.g. an SLA objective). */
  reference?: number;
}) {
  if (values.length < 2) return <span className="sub">not enough history yet</span>;
  const hi = max ?? Math.max(min + 1, ...values);
  const span = hi - min || 1;
  const y = (v: number) => height - ((v - min) / span) * height;
  const pts = values
    .map((v, i) => `${((i / (values.length - 1)) * width).toFixed(1)},${y(v).toFixed(1)}`)
    .join(" ");
  return (
    <svg width={width} height={height} style={{ overflow: "visible" }} role="img" aria-label={label}>
      {reference != null && (
        <line
          x1={0}
          y1={y(reference)}
          x2={width}
          y2={y(reference)}
          stroke="var(--warn-strong, #c77)"
          strokeDasharray="3 3"
          strokeWidth={1}
        />
      )}
      <polyline points={pts} fill="none" stroke="var(--brand)" strokeWidth={2} />
    </svg>
  );
}

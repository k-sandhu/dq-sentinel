// Operations tab on the Reliability page (#249): is the *team* responsive?
// Consumes GET /ops/summary (#248). Honest nulls: a metric with nothing to
// measure renders "—" plus an explainer, never 0. Every tile carries its UTC
// window and n; tooltips quote the API's formula strings verbatim.
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { FormEvent } from "react";
import { Link } from "react-router";
import { api } from "../api/client";
import { qk } from "../api/queryKeys";
import type { OpsHygieneItem, OpsSummary, OpsTiming } from "../api/types";
import { Sparkline } from "../components/Sparkline";
import { ErrorBox, Spinner } from "../components/ui";

const WINDOWS = [30, 60, 90] as const;

function fmtDuration(seconds: number | null): string {
  if (seconds == null) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  if (seconds < 86400) return `${(seconds / 3600).toFixed(1)}h`;
  return `${(seconds / 86400).toFixed(1)}d`;
}

const fmtNum = (n: number) => n.toLocaleString(undefined, { maximumFractionDigits: 1 });
const utc = (iso: string) => `${iso.slice(0, 16).replace("T", " ")} UTC`;

function Definition({ text }: { text: string }) {
  return (
    <span className="sub" title={text} aria-label={`Definition: ${text}`} role="note" tabIndex={0} style={{ cursor: "help" }}>
      ⓘ
    </span>
  );
}

function Tile({ label, value, n, explainer, definition }: {
  label: string;
  value: string;
  n: string;
  explainer?: string;
  definition: string;
}) {
  return (
    <div className="card card-pad" style={{ flex: "1 1 180px", minWidth: 180 }}>
      <div className="sub" style={{ display: "flex", justifyContent: "space-between", gap: 6 }}>
        <span>{label}</span>
        <Definition text={definition} />
      </div>
      <div style={{ fontSize: 26, fontWeight: 800 }} data-testid={`ops-tile-${label}`}>{value}</div>
      {explainer && <div className="sub">{explainer}</div>}
      <div className="sub">{n}</div>
    </div>
  );
}

function timingTile(label: string, t: OpsTiming, verb: string) {
  return (
    <Tile
      label={label}
      value={fmtDuration(t.median_seconds)}
      explainer={t.median_seconds == null ? `nothing ${verb} in this window` : undefined}
      n={`${t.measured} ${verb} across ${t.count} incident${t.count === 1 ? "" : "s"}`}
      definition={t.definition}
    />
  );
}

function HygieneTable({ title, definition, items, valueLabel, exceptionsLink }: {
  title: string;
  definition: string | undefined;
  items: OpsHygieneItem[];
  valueLabel: string;
  exceptionsLink?: boolean;
}) {
  return (
    <div className="card card-pad" style={{ marginBottom: 12 }}>
      <h3 style={{ marginTop: 0, display: "flex", gap: 6, alignItems: "center" }}>
        {title} {definition && <Definition text={definition} />}
      </h3>
      {items.length === 0 ? (
        <div className="sub">None in this window.</div>
      ) : (
        <table className="data">
          <caption className="sr-only">{title}</caption>
          <thead>
            <tr>
              <th scope="col">Check</th>
              <th scope="col">Dataset</th>
              <th scope="col" style={{ textAlign: "right" }}>{valueLabel}</th>
              {exceptionsLink && <th scope="col">Action</th>}
            </tr>
          </thead>
          <tbody>
            {items.map((i) => (
              <tr key={i.check_id}>
                <td><Link to={`/datasets/${i.dataset_id}/checks`}>{i.check_name}</Link></td>
                <td><Link to={`/datasets/${i.dataset_id}`}>{i.dataset_name}</Link></td>
                <td style={{ textAlign: "right" }}>{fmtNum(i.value)}</td>
                {exceptionsLink && (
                  <td>
                    <Link to={`/exceptions?check_id=${i.check_id}&status=open`}>Open exceptions</Link>
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

function Trend({ label, values, current }: { label: string; values: number[]; current: string }) {
  return (
    <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
      <div style={{ minWidth: 150, fontWeight: 700, fontSize: 13 }}>{label}</div>
      <Sparkline values={values} label={`${label} per UTC day`} width={220} height={36} />
      <div className="sub">{current}</div>
    </div>
  );
}

export function OpsView({ data }: { data: OpsSummary }) {
  const { mtta, mttr, downtime, funnel, hygiene, daily } = data;
  const sum = (k: "incidents_opened" | "incidents_resolved" | "exceptions_created" | "downtime_minutes") =>
    daily.reduce((acc, p) => acc + p[k], 0);
  const series = (k: "incidents_opened" | "incidents_resolved" | "exceptions_created" | "downtime_minutes") =>
    daily.map((p) => p[k]);
  const dsCount = downtime.top.length;
  return (
    <>
      <div className="sub" style={{ marginBottom: 12 }}>
        Across your granted connections · {data.window_label}: {utc(data.window_start)} → {utc(data.window_end)}
      </div>

      <h2>Incident response (MTTA / MTTR)</h2>
      {mtta.count === 0 ? (
        <div className="card card-pad" role="status" style={{ marginBottom: 12 }}>
          No incidents opened in the last {data.days} days.
        </div>
      ) : (
        <div style={{ display: "flex", gap: 12, flexWrap: "wrap", marginBottom: 12 }}>
          {timingTile("MTTA (median)", mtta, "acknowledged")}
          {timingTile("MTTR (median)", mttr, "resolved")}
        </div>
      )}
      <div style={{ display: "flex", gap: 12, flexWrap: "wrap", marginBottom: 16 }}>
        <Tile
          label="Data downtime"
          value={`${fmtNum(downtime.total_minutes)} min`}
          n={`across ${dsCount}${dsCount === 10 ? "+" : ""} dataset${dsCount === 1 ? "" : "s"}`}
          definition={downtime.definition}
        />
        <Tile
          label="Noise (suppressed)"
          value={funnel.suppressed_pct == null ? "—" : `${funnel.suppressed_pct}%`}
          explainer={funnel.suppressed_pct == null ? "no exceptions created in this window" : undefined}
          n={`${funnel.suppressed} of ${funnel.created} exceptions`}
          definition={funnel.definition}
        />
      </div>

      <div className="card card-pad" style={{ marginBottom: 16, display: "grid", gap: 8 }}>
        <h3 style={{ margin: 0 }}>Daily trend (UTC)</h3>
        <Trend label="Incidents opened" values={series("incidents_opened")} current={`${sum("incidents_opened")} in window`} />
        <Trend label="Incidents resolved" values={series("incidents_resolved")} current={`${sum("incidents_resolved")} in window`} />
        <Trend label="Exceptions created" values={series("exceptions_created")} current={`${sum("exceptions_created")} in window`} />
        <Trend label="Downtime minutes" values={series("downtime_minutes")} current={`${fmtNum(sum("downtime_minutes"))} min in window`} />
      </div>

      <div className="card card-pad" style={{ marginBottom: 16 }}>
        <h3 style={{ marginTop: 0, display: "flex", gap: 6, alignItems: "center" }}>
          Noise funnel <Definition text={funnel.definition} />
        </h3>
        {funnel.created === 0 ? (
          <div className="sub">No exceptions created in the last {data.days} days.</div>
        ) : (
          <table className="data">
            <caption className="sr-only">Noise funnel</caption>
            <thead>
              <tr><th scope="col">Stage</th><th scope="col" style={{ textAlign: "right" }}>Count</th><th scope="col" style={{ textAlign: "right" }}>Share</th></tr>
            </thead>
            <tbody>
              {([
                ["Created", funnel.created, 100],
                ["Triaged", funnel.triaged, funnel.triaged_pct],
                ["Suppressed (expected + muted)", funnel.suppressed, funnel.suppressed_pct],
                ["Resolved", funnel.resolved, funnel.resolved_pct],
                ["Still open / acknowledged", funnel.still_open, funnel.still_open_pct],
              ] as const).map(([stage, n, p]) => (
                <tr key={stage}>
                  <td>{stage}</td>
                  <td style={{ textAlign: "right" }}>{fmtNum(n)}</td>
                  <td style={{ textAlign: "right" }}>{p == null ? "—" : `${p}%`}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {downtime.top.length > 0 && (
        <div className="card card-pad" style={{ marginBottom: 16 }}>
          <h3 style={{ marginTop: 0 }}>Most downtime</h3>
          <table className="data">
            <caption className="sr-only">Datasets with the most downtime</caption>
            <thead><tr><th scope="col">Dataset</th><th scope="col" style={{ textAlign: "right" }}>Minutes</th></tr></thead>
            <tbody>
              {downtime.top.map((d) => (
                <tr key={d.dataset_id}>
                  <td><Link to={`/datasets/${d.dataset_id}`}>{d.name}</Link></td>
                  <td style={{ textAlign: "right" }}>{fmtNum(d.minutes)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <h2>Check hygiene</h2>
      <HygieneTable title="Never failed (90d)" definition={hygiene.definitions.never_failed} items={hygiene.never_failed} valueLabel="Runs" />
      <HygieneTable title="Alerts nobody reads" definition={hygiene.definitions.untriaged} items={hygiene.untriaged} valueLabel="Untriaged exceptions" exceptionsLink />
      <HygieneTable title="Highest median violations" definition={hygiene.definitions.noisy} items={hygiene.noisy} valueLabel="Median violations / run" />
    </>
  );
}

export default function ReliabilityOpsTab() {
  const [days, setDays] = useState<number>(30);
  const [filters, setFilters] = useState({ domain: "", team: "" });
  const [draft, setDraft] = useState(filters);
  const params = { days, ...filters };
  const { data, isLoading, error } = useQuery({
    queryKey: qk.ops.summary(params),
    queryFn: () => {
      const qs = new URLSearchParams({ days: String(days) });
      if (filters.domain.trim()) qs.set("domain", filters.domain.trim());
      if (filters.team.trim()) qs.set("team", filters.team.trim());
      return api.get<OpsSummary>(`/ops/summary?${qs}`);
    },
    placeholderData: keepPreviousData,
  });

  const apply = (e: FormEvent) => {
    e.preventDefault();
    setFilters(draft);
  };

  return (
    <div>
      <form onSubmit={apply} className="chip-row" style={{ alignItems: "flex-end", gap: 10, marginBottom: 12, flexWrap: "wrap" }}>
        <label style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 12 }}>
          Window
          <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {WINDOWS.map((w) => <option key={w} value={w}>Last {w} days</option>)}
          </select>
        </label>
        <label style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 12 }}>
          Domain
          <input value={draft.domain} onChange={(e) => setDraft({ ...draft, domain: e.target.value })} placeholder="All domains" />
        </label>
        <label style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 12 }}>
          Team
          <input value={draft.team} onChange={(e) => setDraft({ ...draft, team: e.target.value })} placeholder="All teams" />
        </label>
        <button type="submit" className="btn small">Apply</button>
      </form>
      <ErrorBox error={error} />
      {isLoading && <Spinner label="Loading operations metrics…" />}
      {data && <OpsView data={data} />}
    </div>
  );
}

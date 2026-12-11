// Reliability dashboard (#102): SLA attainment, error budgets, MTTR and a
// per-SLA attainment trend. Editors can define dataset SLAs and re-evaluate.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useRef, useState } from "react";
import type { CSSProperties, KeyboardEvent } from "react";
import { Link, useSearchParams } from "react-router";
import { api } from "../api/client";
import type {
  Dataset,
  Reliability,
  Sla,
  SlaDetail,
  SLAEvaluation,
  SLATargetType,
  SLAWindow,
} from "../api/types";
import { canEdit, useAuth } from "../auth";
import { useConfirm } from "../components/confirm";
import { Sparkline } from "../components/Sparkline";
import { ErrorBox, Icon, Spinner } from "../components/ui";
import { timeAgo } from "../lib/format";
import ReliabilityOpsTab from "./ReliabilityOpsTab";

function pct(x: number): string {
  return `${(x * 100).toFixed(2)}%`;
}

function fmtDuration(seconds: number | null): string {
  if (seconds == null) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  if (seconds < 86400) return `${(seconds / 3600).toFixed(1)}h`;
  return `${(seconds / 86400).toFixed(1)}d`;
}

function attainmentTone(sla: Sla): string {
  if (!sla.latest) return "neutral";
  if (sla.latest.breached) return "danger";
  // within 1 budget-doubling of the objective → warn
  return sla.latest.budget_consumed >= 0.5 ? "warn" : "ok";
}

// Attainment trend: the shared dependency-free sparkline on a 0..1 scale with the
// objective as a dashed reference line.
function AttainmentSparkline({ evals, objective }: { evals: SLAEvaluation[]; objective: number }) {
  return (
    <Sparkline
      values={evals.map((e) => e.attainment)}
      min={0}
      max={1}
      reference={objective}
      label="Attainment trend"
    />
  );
}

const FIELD: CSSProperties = { display: "flex", flexDirection: "column", gap: 3, fontSize: 12 };

/** Body of PATCH /sla/{id} — only the fields the endpoint accepts (SLAUpdate). */
interface SlaPatch {
  name?: string;
  target_type?: SLATargetType;
  objective?: number;
  window?: SLAWindow;
  enabled?: boolean;
}

/** Inline editor for an existing SLA (#289). PATCH /sla/{id} was wired but had no
 *  UI, so changing an objective meant delete-and-recreate — which threw away the
 *  evaluation history the burn-down chart is built from. */
function EditSlaForm({ sla, onClose }: { sla: Sla; onClose: () => void }) {
  const qc = useQueryClient();
  const confirm = useConfirm();
  const [name, setName] = useState(sla.name);
  const [targetType, setTargetType] = useState<SLATargetType>(sla.target_type);
  // Percent in the UI, 0..1 on the wire. Round-tripped at 2dp so re-saving an
  // untouched form can't drift the stored objective.
  const [objectivePct, setObjectivePct] = useState(Number((sla.objective * 100).toFixed(2)));
  const [window, setWindow] = useState<SLAWindow>(sla.window);
  const [enabled, setEnabled] = useState(sla.enabled);
  // One editor per SLA card, all on the same page — ids must be per-instance or
  // every card's error message would point at the first card's inputs.
  const uid = useId();
  const nameErrId = `${uid}-name-err`;
  const pctErrId = `${uid}-pct-err`;

  const trimmed = name.trim();
  const nameBlank = !trimmed;
  // The endpoint takes 0 < objective <= 1. Reject an emptied/out-of-range box here
  // rather than clamping it — silently saving 0.01% when the analyst cleared the
  // field would be worse than refusing.
  const pctValid = Number.isFinite(objectivePct) && objectivePct > 0 && objectivePct <= 100;
  const objective = Number((objectivePct / 100).toFixed(6));
  const patch: SlaPatch = {};
  if (!nameBlank && trimmed !== sla.name) patch.name = trimmed;
  if (targetType !== sla.target_type) patch.target_type = targetType;
  if (pctValid && objective !== Number(sla.objective.toFixed(6))) patch.objective = objective;
  if (window !== sla.window) patch.window = window;
  if (enabled !== sla.enabled) patch.enabled = enabled;
  const dirty =
    Object.keys(patch).length > 0 ||
    trimmed !== sla.name ||
    (!pctValid && objectivePct !== Number((sla.objective * 100).toFixed(2)));
  const invalid = nameBlank || !pctValid;

  const save = useMutation({
    mutationFn: () => api.patch<Sla>(`/sla/${sla.id}`, patch),
    onSuccess: () => {
      // The PATCH re-evaluates the SLA server-side, so the rollup and the
      // burn-down both need to refetch.
      qc.invalidateQueries({ queryKey: ["reliability"] });
      qc.invalidateQueries({ queryKey: ["sla", sla.id] });
      onClose();
    },
  });

  // Never drop typed edits without asking (enterprise bar).
  const cancel = async () => {
    if (dirty && !(await confirm({
      title: "Discard changes?",
      body: `Your edits to “${sla.name}” haven't been saved.`,
      confirmLabel: "Discard",
      cancelLabel: "Keep editing",
      danger: true,
    })))
      return;
    onClose();
  };

  return (
    <form
      aria-label={`Edit SLA ${sla.name}`}
      style={{ marginTop: 10, borderTop: "1px solid var(--border)", paddingTop: 10 }}
      onSubmit={(e) => {
        e.preventDefault();
        if (invalid || save.isPending) return;
        if (!dirty) {
          onClose();
          return;
        }
        save.mutate();
      }}
    >
      <div style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "flex-end" }}>
        <label style={{ ...FIELD, flex: 1, minWidth: 180 }}>
          <span className="sub">Name</span>
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            aria-required
            aria-invalid={nameBlank}
            aria-describedby={nameBlank ? nameErrId : undefined}
          />
        </label>
        <label style={FIELD}>
          <span className="sub">Target</span>
          <select value={targetType} onChange={(e) => setTargetType(e.target.value as SLATargetType)}>
            <option value="check_success">All checks pass</option>
            <option value="freshness">Freshness</option>
            <option value="volume">Volume</option>
          </select>
        </label>
        <label style={FIELD}>
          <span className="sub">Objective %</span>
          <input
            type="number"
            min={0.1}
            max={100}
            step={0.1}
            value={objectivePct}
            aria-required
            aria-invalid={!pctValid}
            aria-describedby={pctValid ? undefined : pctErrId}
            onChange={(e) => setObjectivePct(Number(e.target.value))}
            style={{ width: 90 }}
          />
        </label>
        <label style={FIELD}>
          <span className="sub">Window</span>
          <select value={window} onChange={(e) => setWindow(e.target.value as SLAWindow)}>
            <option value="rolling_7d">Rolling 7 days</option>
            <option value="rolling_30d">Rolling 30 days</option>
          </select>
        </label>
        <label style={{ ...FIELD, flexDirection: "row", alignItems: "center", gap: 6 }}>
          <input
            type="checkbox"
            checked={enabled}
            onChange={(e) => setEnabled(e.target.checked)}
            style={{ marginTop: 0, width: "auto" }}
          />
          <span className="sub">Enabled</span>
        </label>
        <button type="submit" className="primary small" disabled={invalid || save.isPending}>
          {save.isPending ? "Saving…" : "Save changes"}
        </button>
        <button type="button" className="small ghost" onClick={() => void cancel()} disabled={save.isPending}>
          Cancel
        </button>
      </div>
      {/* Linked to the input they describe and announced when they appear —
          previously they were loose red text a screen reader never tied to a
          control, and Save just sat there disabled with no explanation (#260). */}
      {nameBlank && (
        <div className="field-error" id={nameErrId} role="alert">
          Name can't be empty.
        </div>
      )}
      {!pctValid && (
        <div className="field-error" id={pctErrId} role="alert">
          Objective must be greater than 0% and at most 100%.
        </div>
      )}
      <div className="sub" style={{ marginTop: 6 }}>
        Scope ({sla.scope} · {sla.scope_label}) can't be changed — create a new SLA to track a different
        target. Saving re-evaluates the SLA immediately; its history is kept.
      </div>
      <ErrorBox error={save.error} />
    </form>
  );
}

function SlaCard({ sla }: { sla: Sla }) {
  const { user } = useAuth();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState(false);
  const detail = useQuery({
    queryKey: ["sla", sla.id],
    queryFn: () => api.get<SlaDetail>(`/sla/${sla.id}`),
    enabled: open,
  });
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["reliability"] });
    qc.invalidateQueries({ queryKey: ["sla", sla.id] });
  };
  const evaluate = useMutation({
    mutationFn: () => api.post<Sla>(`/sla/${sla.id}/evaluate`),
    onSuccess: invalidate,
  });
  const remove = useMutation({
    mutationFn: () => api.del<void>(`/sla/${sla.id}`),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["reliability"] }),
  });

  const l = sla.latest;
  const tone = attainmentTone(sla);
  return (
    <div className="card card-pad" style={{ marginBottom: 12 }}>
      <div style={{ display: "flex", justifyContent: "space-between", gap: 12, alignItems: "flex-start" }}>
        <div>
          <div style={{ fontWeight: 700, color: "var(--text-dark)" }}>{sla.name}</div>
          <div className="sub">
            {/* Link the scope out of the dead-end card to where you'd act on a breach (#D11). */}
            {sla.scope === "dataset" ? (
              <Link to={`/datasets/${sla.scope_id}`}>{sla.scope_label}</Link>
            ) : sla.scope === "check" ? (
              <Link to={`/checks/${sla.scope_id}`}>{sla.scope_label}</Link>
            ) : (
              sla.scope_label
            )}{" "}
            · {sla.target_type} · {sla.window.replace("rolling_", "")} · objective {pct(sla.objective)}
          </div>
        </div>
        <div style={{ textAlign: "right" }}>
          <div style={{ fontSize: 26, fontWeight: 800, color: `var(--${tone === "ok" ? "ok" : tone === "warn" ? "warn-strong" : tone === "danger" ? "danger" : "text"})` }}>
            {l ? pct(l.attainment) : "—"}
          </div>
          {l?.breached && <span className="pill tone-danger">breached</span>}
        </div>
      </div>

      <div className="chip-row" style={{ marginTop: 10 }}>
        <span className="pill tone-neutral">{l ? `${l.good} good / ${l.bad} bad` : "no runs"}</span>
        <span className="pill tone-neutral">budget {l ? `${Math.round(Math.min(1, l.budget_consumed) * 100)}%` : "—"}</span>
        <span className="pill tone-neutral">MTTR {fmtDuration(l?.mttr_seconds ?? null)}</span>
        {!sla.enabled && <span className="pill tone-warn">disabled</span>}
        <span className="sub" style={{ alignSelf: "center" }}>
          {l ? `evaluated ${timeAgo(l.evaluated_at)}` : ""}
        </span>
      </div>

      <div className="toolbar" style={{ marginTop: 10 }}>
        <button className="btn small ghost" onClick={() => setOpen((v) => !v)}>
          <Icon name={open ? "up" : "down"} size={12} /> {open ? "Hide trend" : "Show trend"}
        </button>
        {(sla.scope === "dataset" ? sla.scope_id : sla.dataset_id) != null && (
          <Link
            className="btn small ghost"
            to={`/datasets/${sla.scope === "dataset" ? sla.scope_id : sla.dataset_id}/exceptions`}
          >
            <Icon name="alert" size={12} /> Exceptions
          </Link>
        )}
        <div className="right">
          {canEdit(user) && (
            <>
              {/* Open-only, not a disclosure toggle: closing the editor must go through
                  the form's own Cancel, which asks before discarding typed edits. A
                  toggle here unmounted EditSlaForm — and its local state — silently. */}
              <button
                className="btn small ghost"
                onClick={() => setEditing(true)}
                disabled={editing}
                title="Edit this SLA's objective, target, window or name"
              >
                <Icon name="settings" size={12} /> Edit
              </button>
              <button className="btn small" onClick={() => evaluate.mutate()} disabled={evaluate.isPending}>
                <Icon name="refresh" size={12} /> Re-evaluate
              </button>
              <button
                className="btn small ghost"
                onClick={async () => {
                  if (
                    await confirm({
                      title: "Delete SLA?",
                      body: `“${sla.name}” and its evaluation history will be removed.`,
                      confirmLabel: "Delete SLA",
                      danger: true,
                    })
                  )
                    remove.mutate();
                }}
                disabled={remove.isPending}
              >
                <Icon name="x" size={12} /> Delete
              </button>
            </>
          )}
        </div>
      </div>
      <ErrorBox error={evaluate.error || remove.error} />

      {editing && canEdit(user) && <EditSlaForm sla={sla} onClose={() => setEditing(false)} />}

      {open && (
        <div style={{ marginTop: 10 }}>
          {detail.isLoading && <Spinner label="Loading trend…" />}
          {detail.data && (
            <>
              <AttainmentSparkline evals={detail.data.evaluations} objective={sla.objective} />
              <div className="sub" style={{ marginTop: 4 }}>
                Attainment over the last {detail.data.evaluations.length} evaluation(s); dashed line = objective.
              </div>
            </>
          )}
        </div>
      )}
    </div>
  );
}

function NewSlaForm() {
  const qc = useQueryClient();
  const [datasetId, setDatasetId] = useState<number | "">("");
  const [name, setName] = useState("");
  const [targetType, setTargetType] = useState<"check_success" | "freshness" | "volume">("check_success");
  const [objectivePct, setObjectivePct] = useState(99);
  const [window, setWindow] = useState<"rolling_7d" | "rolling_30d">("rolling_30d");
  const captionId = useId();

  const datasets = useQuery({ queryKey: ["datasets"], queryFn: () => api.get<Dataset[]>("/datasets") });
  const create = useMutation({
    mutationFn: () =>
      api.post<Sla>("/sla", {
        name,
        scope: "dataset",
        scope_id: datasetId,
        target_type: targetType,
        objective: Math.min(1, Math.max(0.01, objectivePct / 100)),
        window,
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["reliability"] });
      setName("");
      setDatasetId("");
    },
  });

  return (
    <div className="card card-pad" style={{ marginBottom: 16 }}>
      <div id={captionId} style={{ fontWeight: 700, color: "var(--text-dark)", marginBottom: 8 }}>
        New SLA
      </div>
      {/* The caption is a heading-ish div, so the controls under it are tied to
          it as a named group rather than being read as five loose fields. */}
      <div
        role="group"
        aria-labelledby={captionId}
        style={{ display: "flex", gap: 10, flexWrap: "wrap", alignItems: "flex-end" }}
      >
        <label style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 12 }}>
          <span className="sub">Dataset</span>
          <select
            value={datasetId}
            aria-required
            onChange={(e) => setDatasetId(e.target.value ? Number(e.target.value) : "")}
          >
            <option value="">Select…</option>
            {(datasets.data ?? []).map((d) => (
              <option key={d.id} value={d.id}>
                {d.schema_name ? `${d.schema_name}.` : ""}
                {d.table_name}
              </option>
            ))}
          </select>
        </label>
        <label style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 12 }}>
          <span className="sub">Target</span>
          <select value={targetType} onChange={(e) => setTargetType(e.target.value as typeof targetType)}>
            <option value="check_success">All checks pass</option>
            <option value="freshness">Freshness</option>
            <option value="volume">Volume</option>
          </select>
        </label>
        <label style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 12 }}>
          <span className="sub">Objective %</span>
          <input
            type="number"
            min={1}
            max={100}
            step={0.1}
            value={objectivePct}
            onChange={(e) => setObjectivePct(Number(e.target.value))}
            style={{ width: 90 }}
          />
        </label>
        <label style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 12 }}>
          <span className="sub">Window</span>
          <select value={window} onChange={(e) => setWindow(e.target.value as typeof window)}>
            <option value="rolling_7d">Rolling 7 days</option>
            <option value="rolling_30d">Rolling 30 days</option>
          </select>
        </label>
        <label style={{ display: "flex", flexDirection: "column", gap: 3, fontSize: 12, flex: 1, minWidth: 160 }}>
          <span className="sub">Name (optional)</span>
          <input value={name} onChange={(e) => setName(e.target.value)} placeholder="e.g. Orders freshness" />
        </label>
        <button onClick={() => create.mutate()} disabled={!datasetId || create.isPending}>
          {create.isPending ? "Creating…" : "Create SLA"}
        </button>
      </div>
      <ErrorBox error={create.error} />
    </div>
  );
}

type ReliabilityTab = "slas" | "ops";
const TABS: { id: ReliabilityTab; label: string }[] = [
  { id: "slas", label: "SLAs" },
  { id: "ops", label: "Operations" },
];

export default function ReliabilityPage() {
  const { user } = useAuth();
  const [params, setParams] = useSearchParams();
  const tab: ReliabilityTab = params.get("tab") === "ops" ? "ops" : "slas";
  const tabRefs = useRef<Record<ReliabilityTab, HTMLButtonElement | null>>({ slas: null, ops: null });
  const { data, isLoading, error } = useQuery({
    queryKey: ["reliability"],
    queryFn: () => api.get<Reliability>("/sla/reliability"),
    enabled: tab === "slas",
  });

  const select = (next: ReliabilityTab, focus = false) => {
    const qs = new URLSearchParams(params);
    if (next === "ops") qs.set("tab", "ops");
    else qs.delete("tab");
    setParams(qs, { replace: true });
    if (focus) tabRefs.current[next]?.focus();
  };
  // WAI-ARIA tabs: arrows move (and activate) between tabs, Home/End jump.
  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    const i = TABS.findIndex((t) => t.id === tab);
    const to =
      e.key === "ArrowRight" ? TABS[(i + 1) % TABS.length]
      : e.key === "ArrowLeft" ? TABS[(i - 1 + TABS.length) % TABS.length]
      : e.key === "Home" ? TABS[0]
      : e.key === "End" ? TABS[TABS.length - 1]
      : null;
    if (!to) return;
    e.preventDefault();
    select(to.id, true);
  };

  return (
    <div className="page">
      <div className="page-header">
        <div>
          <h1>Reliability</h1>
          <div className="sub">
            {tab === "ops"
              ? "How fast the team acknowledges and resolves incidents, how much alerting is noise, and which checks need attention."
              : "SLA attainment, error budgets and time-to-resolve across your datasets."}
          </div>
        </div>
        {tab === "slas" && data && (
          <div className="chip-row" style={{ alignItems: "center" }}>
            <span className="pill tone-neutral">{data.total} SLAs</span>
            <span className={`pill tone-${data.breached ? "danger" : "ok"}`}>{data.breached} breached</span>
          </div>
        )}
      </div>
      <div className="tabs" role="tablist" aria-label="Reliability views" onKeyDown={onKeyDown}>
        {TABS.map((t) => (
          <button
            key={t.id}
            ref={(el) => { tabRefs.current[t.id] = el; }}
            type="button"
            role="tab"
            id={`reliability-tab-${t.id}`}
            aria-selected={tab === t.id}
            aria-controls={`reliability-panel-${t.id}`}
            tabIndex={tab === t.id ? 0 : -1}
            className={`tab${tab === t.id ? " on" : ""}`}
            onClick={() => select(t.id)}
          >
            {t.label}
          </button>
        ))}
      </div>
      <div role="tabpanel" id={`reliability-panel-${tab}`} aria-labelledby={`reliability-tab-${tab}`}>
        {tab === "ops" ? (
          <ReliabilityOpsTab />
        ) : (
          <>
            <ErrorBox error={error} />
            {canEdit(user) && <NewSlaForm />}
            {isLoading && <Spinner label="Loading SLAs…" />}
            {data && data.slas.length === 0 && (
              <div className="card card-pad sub">
                No SLAs yet. {canEdit(user) ? "Create one above" : "Ask an editor to define one"} — or set a
                dataset's freshness SLA in its Knowledge tab and it'll be tracked here automatically.
              </div>
            )}
            {data?.slas.map((s) => (
              <SlaCard key={s.id} sla={s} />
            ))}
          </>
        )}
      </div>
    </div>
  );
}

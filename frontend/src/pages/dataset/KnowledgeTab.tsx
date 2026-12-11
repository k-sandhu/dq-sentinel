import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useState } from "react";
import { api } from "../../api/client";
import { qk } from "../../api/queryKeys";
import type { Knowledge } from "../../api/types";
import { canEdit, useAuth } from "../../auth";
import MaintenanceWindowsEditor from "../../components/MaintenanceWindowsEditor";
import { ErrorBox, Spinner } from "../../components/ui";
import { useUnsavedGuard } from "../../lib/useUnsavedGuard";
import PiiSuggestions from "./PiiSuggestions";

const EMPTY: Knowledge = {
  business_context: "",
  known_issues: "",
  importance: "medium",
  owner: "",
  domain: "",
  team: "",
  freshness_sla_hours: null,
  slo_target_score: null,
  slo_window_days: null,
  slo_enabled: true,
  pii_columns: [],
  upstream_tables: [],
  notes: "",
  maintenance_windows: [],
};

const splitList = (text: string) => text.split(",").map((s) => s.trim()).filter(Boolean);

function parseOptionalNumber(raw: string): { value: number | null; invalid: boolean } {
  if (raw.trim() === "") return { value: null, invalid: false };
  const value = Number(raw);
  return Number.isFinite(value) ? { value, invalid: false } : { value: null, invalid: true };
}

export default function KnowledgeTab({ datasetId }: { datasetId: number }) {
  const { user } = useAuth();
  const qc = useQueryClient();
  const editable = canEdit(user);
  const [form, setForm] = useState<Knowledge>(EMPTY);
  const [piiText, setPiiText] = useState("");
  const [upstreamText, setUpstreamText] = useState("");
  const [sloTargetText, setSloTargetText] = useState("");
  const [sloWindowText, setSloWindowText] = useState("");
  const [saved, setSaved] = useState(false);
  // Ids for the controls whose caption, hint or error has to be associated
  // explicitly (#260). useId keeps them unique if the tab is ever mounted twice.
  const uid = useId();
  const id = {
    freshness: `${uid}-freshness`,
    freshnessCaption: `${uid}-freshness-caption`,
    freshnessHint: `${uid}-freshness-hint`,
    pii: `${uid}-pii`,
    piiCaption: `${uid}-pii-caption`,
    piiHint: `${uid}-pii-hint`,
    upstream: `${uid}-upstream`,
    upstreamCaption: `${uid}-upstream-caption`,
    upstreamHint: `${uid}-upstream-hint`,
    sloGroup: `${uid}-slo-group`,
    sloEnabled: `${uid}-slo-enabled`,
    sloHint: `${uid}-slo-hint`,
    target: `${uid}-target`,
    targetCaption: `${uid}-target-caption`,
    targetErr: `${uid}-target-err`,
    window: `${uid}-window`,
    windowCaption: `${uid}-window-caption`,
    windowErr: `${uid}-window-err`,
  };

  const { data, isLoading, error } = useQuery({
    queryKey: qk.knowledge.detail(datasetId),
    queryFn: () => api.get<Knowledge>(`/datasets/${datasetId}/knowledge`),
  });

  useEffect(() => {
    if (data) {
      setForm({ ...EMPTY, ...data });
      setPiiText((data.pii_columns ?? []).join(", "));
      setUpstreamText((data.upstream_tables ?? []).join(", "));
      setSloTargetText(data.slo_target_score == null ? "" : String(data.slo_target_score));
      setSloWindowText(data.slo_window_days == null ? "" : String(data.slo_window_days));
    }
  }, [data]);

  const set = <K extends keyof Knowledge>(key: K, value: Knowledge[K]) =>
    setForm((f) => ({ ...f, [key]: value }));
  const targetParsed = parseOptionalNumber(sloTargetText);
  const windowParsed = parseOptionalNumber(sloWindowText);
  const targetInvalid =
    targetParsed.invalid || (targetParsed.value !== null && (targetParsed.value < 0 || targetParsed.value > 100));
  const windowInvalid = windowParsed.invalid || (windowParsed.value !== null && windowParsed.value <= 0);
  const maintenanceInvalid = (form.maintenance_windows ?? []).some((w) => w.days.length === 0 || !w.start || !w.end);

  const save = useMutation({
    mutationFn: () => {
      if (targetInvalid || windowInvalid) throw new Error("Fix invalid SLO fields before saving.");
      if (maintenanceInvalid) throw new Error("Each maintenance window needs at least one day and a start/end time.");
      return api.put<Knowledge>(`/datasets/${datasetId}/knowledge`, {
        ...form,
        freshness_sla_hours: form.freshness_sla_hours || null,
        slo_target_score: targetParsed.value,
        slo_window_days: windowParsed.value,
        pii_columns: splitList(piiText),
        upstream_tables: splitList(upstreamText),
        // Never echo suggestions back: omitted = the server keeps the fresh copy a
        // re-profile may have written since this form loaded (#245).
        pii_suggestions: undefined,
      });
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: qk.knowledge.detail(datasetId) });
      setSaved(true);
      setTimeout(() => setSaved(false), 2500);
    },
  });

  // Dirty = the loaded form differs from what's on the server (and we're not mid-save).
  const baseline =
    data != null
      ? `${JSON.stringify({ ...EMPTY, ...data })}|${(data.pii_columns ?? []).join(", ")}|${(
          data.upstream_tables ?? []
        ).join(", ")}|${data.slo_target_score ?? ""}|${data.slo_window_days ?? ""}`
      : null;
  const dirty =
    baseline !== null && !save.isPending && `${JSON.stringify(form)}|${piiText}|${upstreamText}|${sloTargetText}|${sloWindowText}` !== baseline;

  // One guard for every way this form can be abandoned: the dataset tab strip, any
  // sidebar/breadcrumb link, a global-search hit, or a tab close (BF-3, #284).
  useUnsavedGuard(dirty, "Your unsaved edits to this table's knowledge will be discarded.");

  if (isLoading) return <Spinner />;

  const sloTargetLabel = !form.slo_enabled
    ? "disabled"
    : targetInvalid
      ? "invalid target"
      : targetParsed.value === null
      ? "importance default"
      : "explicit target";

  return (
    <div className="grid cols-2" style={{ alignItems: "start" }}>
      <div className="card card-pad">
        <h3>Table knowledge</h3>
        <p style={{ fontSize: 12.5, color: "var(--text-light)", marginTop: 0 }}>
          Everything you record here is fed to the AI when it generates checks, explores the data and
          investigates failures — the more context, the sharper the checks.
        </p>
        <ErrorBox error={error || save.error} />
        {saved && <div className="info-box">Saved.</div>}
        <fieldset disabled={!editable} style={{ border: "none", padding: 0, margin: 0 }}>
          <legend className="sr-only">Table knowledge</legend>
          <label className="field">
            Business context
            <textarea
              value={form.business_context}
              onChange={(e) => set("business_context", e.target.value)}
              placeholder="What this table represents, where it comes from, who consumes it…"
            />
          </label>
          <label className="field">
            Known issues
            <textarea
              value={form.known_issues}
              onChange={(e) => set("known_issues", e.target.value)}
              placeholder="Issues that usually come up: late-arriving partitions, dup events after retries, currency typos…"
            />
          </label>
          <div className="form-row">
            <label className="field">
              Importance
              <select value={form.importance} onChange={(e) => set("importance", e.target.value as Knowledge["importance"])}>
                <option value="low">low</option>
                <option value="medium">medium</option>
                <option value="high">high</option>
                <option value="critical">critical</option>
              </select>
            </label>
            <label className="field">
              Owner
              <input type="text" value={form.owner} onChange={(e) => set("owner", e.target.value)} placeholder="team-data@company.com" />
            </label>
          </div>
          <div className="form-row">
            <label className="field">
              Domain
              <input type="text" value={form.domain} onChange={(e) => set("domain", e.target.value)} placeholder="Finance" />
            </label>
            <label className="field">
              Team
              <input type="text" value={form.team} onChange={(e) => set("team", e.target.value)} placeholder="Revenue ops" />
            </label>
          </div>
          <div className="form-row">
            {/* The hint sits inside the <label>, so leaving the association
                implicit folded it into the accessible name. Name the control
                from the caption span; the hint stays a description. */}
            <label className="field" htmlFor={id.freshness}>
              <span id={id.freshnessCaption}>Freshness SLA (hours)</span>
              <input
                id={id.freshness}
                type="number"
                aria-labelledby={id.freshnessCaption}
                aria-describedby={id.freshnessHint}
                value={form.freshness_sla_hours ?? ""}
                onChange={(e) => set("freshness_sla_hours", e.target.value ? Number(e.target.value) : null)}
                placeholder="24"
              />
              <div className="field-hint" id={id.freshnessHint}>
                Used as the threshold for generated freshness checks
              </div>
            </label>
            <label className="field" htmlFor={id.pii}>
              <span id={id.piiCaption}>PII columns</span>
              <input
                id={id.pii}
                type="text"
                aria-labelledby={id.piiCaption}
                aria-describedby={id.piiHint}
                value={piiText}
                onChange={(e) => setPiiText(e.target.value)}
                placeholder="email, full_name"
              />
              <div className="field-hint" id={id.piiHint}>
                Comma-separated. Values in these columns are redacted before being sent to the LLM.
              </div>
            </label>
          </div>
          <div className="form-row">
            <label className="field" htmlFor={id.upstream}>
              <span id={id.upstreamCaption}>Upstream tables</span>
              <input
                id={id.upstream}
                type="text"
                aria-labelledby={id.upstreamCaption}
                aria-describedby={id.upstreamHint}
                value={upstreamText}
                onChange={(e) => setUpstreamText(e.target.value)}
                placeholder="erp_export, staging.orders_raw"
              />
              <div className="field-hint" id={id.upstreamHint}>
                Comma-separated. Tables this one is loaded from — the RCA agent will investigate them.
                Views are detected automatically from their definitions.
              </div>
            </label>
          </div>
          <div className="form-row">
            {/* Was a <label> nested inside a <label> — invalid, and it made the
                checkbox's accessible name the whole block ("Reliability SLO
                Enabled Target source: …"). A group caption + one label per
                control instead. */}
            <div className="field-set" role="group" aria-labelledby={id.sloGroup}>
              <span className="field-caption" id={id.sloGroup}>
                Reliability SLO
              </span>
              <label
                htmlFor={id.sloEnabled}
                style={{ display: "flex", alignItems: "center", gap: 8, fontWeight: 500, fontSize: 12.5, marginTop: 8 }}
              >
                <input
                  id={id.sloEnabled}
                  type="checkbox"
                  checked={form.slo_enabled}
                  aria-describedby={id.sloHint}
                  onChange={(e) => set("slo_enabled", e.target.checked)}
                  style={{ width: "auto", marginTop: 0 }}
                />
                Enabled
              </label>
              <div className="field-hint" id={id.sloHint}>
                Target source: {sloTargetLabel}
              </div>
            </div>
            <label className="field" htmlFor={id.target}>
              <span id={id.targetCaption}>Target score</span>
              <input
                id={id.target}
                type="number"
                min={0}
                max={100}
                step={0.1}
                value={sloTargetText}
                onChange={(e) => {
                  const raw = e.target.value;
                  setSloTargetText(raw);
                  const parsed = parseOptionalNumber(raw);
                  if (!parsed.invalid) set("slo_target_score", parsed.value);
                }}
                placeholder="Importance default"
                aria-labelledby={id.targetCaption}
                aria-invalid={targetInvalid}
                aria-describedby={targetInvalid ? id.targetErr : undefined}
              />
              {/* Announced and linked, not colour-only: the old copy was a tinted
                  hint div a screen reader never connected to the input. */}
              {targetInvalid && (
                <span className="field-error" id={id.targetErr} role="alert">
                  Use 0-100.
                </span>
              )}
            </label>
            <label className="field" htmlFor={id.window}>
              <span id={id.windowCaption}>Window days</span>
              <input
                id={id.window}
                type="number"
                min={1}
                step={1}
                value={sloWindowText}
                onChange={(e) => {
                  const raw = e.target.value;
                  setSloWindowText(raw);
                  const parsed = parseOptionalNumber(raw);
                  if (!parsed.invalid) set("slo_window_days", parsed.value);
                }}
                placeholder="30"
                aria-labelledby={id.windowCaption}
                aria-invalid={windowInvalid}
                aria-describedby={windowInvalid ? id.windowErr : undefined}
              />
              {windowInvalid && (
                <span className="field-error" id={id.windowErr} role="alert">
                  Use a positive number.
                </span>
              )}
            </label>
          </div>
          <MaintenanceWindowsEditor
            value={form.maintenance_windows ?? []}
            onChange={(next) => set("maintenance_windows", next)}
            disabled={!editable}
          />
          <label className="field">
            Other notes
            <textarea value={form.notes} onChange={(e) => set("notes", e.target.value)} placeholder="Anything else an analyst (or the AI) should know" />
          </label>
          {editable && (
            <button className="primary" onClick={() => save.mutate()} disabled={save.isPending || targetInvalid || windowInvalid || maintenanceInvalid}>
              {save.isPending ? "Saving…" : "Save knowledge"}
            </button>
          )}
        </fieldset>
      </div>
      <div style={{ display: "grid", gap: 16 }}>
        <PiiSuggestions
          datasetId={datasetId}
          suggestions={data?.pii_suggestions ?? []}
          editable={editable}
          blocked={dirty}
        />
        <div className="card card-pad" style={{ background: "var(--card2)" }}>
          <h3>How knowledge is used</h3>
          <ul style={{ fontSize: 13, lineHeight: 1.8, paddingLeft: 18, margin: 0 }}>
            <li><strong>Known issues</strong> → the AI proposes checks that catch recurrences.</li>
            <li><strong>Freshness SLA</strong> → sets thresholds on generated freshness checks (severity becomes <em>error</em>).</li>
            <li><strong>Importance</strong> → scales the severity of proposals.</li>
            <li><strong>PII columns</strong> → values are redacted from every LLM prompt and tool result.</li>
            <li><strong>Maintenance windows</strong> → alerts are held during scheduled loads; runs still happen and are marked.</li>
            <li><strong>Context & notes</strong> → grounds the root-cause analyst when it investigates failures.</li>
            <li>Triage decisions (marking exceptions <em>expected</em> with notes) build up institutional memory alongside this page.</li>
          </ul>
        </div>
      </div>
    </div>
  );
}

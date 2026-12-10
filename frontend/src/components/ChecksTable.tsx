import type { QueryClient } from "@tanstack/react-query";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Fragment, memo, useCallback, useId, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router";
import { api } from "../api/client";
import { qk } from "../api/queryKeys";
import type { Check, CheckBulkTransitionOut, CheckTypeInfo, Run } from "../api/types";
import { canEdit, useAuth } from "../auth";
import { checkTypeLabel, originLabel } from "../lib/checkMeta";
import { describeSchedule, timeAgo } from "../lib/format";
import CheckHistory from "./CheckHistory";
import { orderCheckResults, resultGroup } from "./CheckViews";
import { useConfirm } from "./confirm";
import CheckParamsForm, { validateParams } from "./CheckParamsForm";
import { EmptyState, ErrorBox, Icon, Modal, SeverityBadge, StatusPill } from "./ui";

/**
 * Invalidate every cache a check mutation can stale (#285).
 *
 * A check transition changes far more than the checks list. The dataset header
 * and the datasets index render `active_checks` / `open_exceptions` rollups, the
 * home dashboard counts active/proposed/failing checks, and a dataset's monitor
 * pack embeds the managed check rows verbatim. Invalidating only ["checks"] left
 * the header saying "3 active checks" while the table under it listed 4 — the
 * app contradicting itself inside one viewport.
 *
 * `qk.datasets.all` is the bare ["datasets"] prefix, so one call covers the
 * index, the per-connection list AND `qk.datasets.detail(id)` — no per-id call
 * is needed (and none is possible here: this table also renders the cross-
 * dataset /checks page, where rows span many datasets). Same for
 * `qk.monitorPack.all`, which mirrors MonitorPackTab invalidating `qk.checks.all`
 * in the other direction.
 *
 * Exported so the dataset Checks tab shares exactly one definition of "what a
 * check mutation dirties" instead of drifting from this one.
 */
export function invalidateCheckCaches(qc: QueryClient): void {
  qc.invalidateQueries({ queryKey: qk.checks.all });
  qc.invalidateQueries({ queryKey: qk.runs.all });
  qc.invalidateQueries({ queryKey: qk.dashboard.all });
  qc.invalidateQueries({ queryKey: qk.datasets.all });
  qc.invalidateQueries({ queryKey: qk.monitorPack.all });
}

function paramsSummary(c: Check): string {
  const entries = Object.entries(c.params ?? {});
  if (!entries.length) return "";
  return entries
    .map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : String(v)}`)
    .join(", ");
}

function EditCheckModal({ check, onClose }: { check: Check; onClose: () => void }) {
  const qc = useQueryClient();
  const { data: types } = useQuery({
    queryKey: qk.checkTypes.list(),
    queryFn: () => api.get<CheckTypeInfo[]>("/checks/types"),
  });
  const [name, setName] = useState(check.name);
  const [severity, setSeverity] = useState(check.severity);
  const [scheduleKind, setScheduleKind] = useState(check.schedule_kind ?? "interval");
  const [scheduleExpr, setScheduleExpr] = useState(check.schedule_expr ?? "1440");
  const [params, setParams] = useState<Record<string, unknown>>(check.params ?? {});
  // useId, not hand-written ids: this modal is rendered from a table that can be
  // mounted more than once on a page, and duplicate ids point a label at the
  // wrong input.
  const uid = useId();
  const scheduleKindId = `${uid}-schedule-kind`;
  const scheduleExprId = `${uid}-schedule-expr`;
  const scheduleGroupId = `${uid}-schedule-group`;

  const selected = types?.find((t) => t.key === check.check_type);
  const paramErrors = validateParams(selected?.params ?? [], params);
  const hasParamErrors = Object.keys(paramErrors).length > 0;

  const dirty =
    name !== check.name ||
    severity !== check.severity ||
    scheduleKind !== (check.schedule_kind ?? "interval") ||
    scheduleExpr !== (check.schedule_expr ?? "1440") ||
    JSON.stringify(params) !== JSON.stringify(check.params ?? {});

  const save = useMutation({
    mutationFn: async () =>
      api.patch<Check>(`/checks/${check.id}`, {
        name,
        severity,
        schedule_kind: scheduleKind,
        schedule_expr: scheduleExpr,
        params,
      }),
    onSuccess: () => {
      // An edit can move severity/schedule/params, all of which feed the dataset
      // and dashboard rollups — same invalidation set as every other mutation.
      invalidateCheckCaches(qc);
      onClose();
    },
  });

  return (
    <Modal
      title="Edit check"
      onClose={onClose}
      dirty={dirty}
      footer={
        <>
          <button onClick={onClose}>Cancel</button>
          <button
            className="primary"
            onClick={() => save.mutate()}
            disabled={save.isPending || hasParamErrors}
          >
            Save
          </button>
        </>
      }
    >
      <ErrorBox error={save.error} />
      <label className="field">
        Name
        <input type="text" value={name} onChange={(e) => setName(e.target.value)} />
      </label>
      <div className="form-row">
        <label className="field">
          Severity
          <select value={severity} onChange={(e) => setSeverity(e.target.value as Check["severity"])}>
            <option value="info">info</option>
            <option value="warn">warn</option>
            <option value="error">error</option>
          </select>
        </label>
        {/* Two controls, one caption: a <label> can only name the first of them,
            so the expression box used to reach a screen reader with no name at
            all — just a placeholder that disappears the moment you type (#260).
            Group them and name each one. */}
        <div className="field-set" role="group" aria-labelledby={scheduleGroupId}>
          <span className="field-caption" id={scheduleGroupId}>
            Schedule
          </span>
          <div style={{ display: "flex", gap: 6 }}>
            <select
              id={scheduleKindId}
              aria-label="Schedule kind"
              value={scheduleKind}
              onChange={(e) => setScheduleKind(e.target.value)}
              style={{ width: 110 }}
            >
              <option value="interval">interval</option>
              <option value="cron">cron</option>
            </select>
            <input
              id={scheduleExprId}
              type="text"
              aria-label={scheduleKind === "interval" ? "Interval in minutes" : "Cron expression"}
              value={scheduleExpr}
              onChange={(e) => setScheduleExpr(e.target.value)}
              placeholder={scheduleKind === "interval" ? "minutes, e.g. 1440" : "0 6 * * *"}
            />
          </div>
        </div>
      </div>
      <div className="field-group-label">
        Parameters
        <span className="field-hint" style={{ fontWeight: 400, marginLeft: 6 }}>
          {checkTypeLabel(check.check_type)}
          {check.column_name ? ` · ${check.column_name}` : ""}
        </span>
      </div>
      <CheckParamsForm specs={selected?.params} params={params} onChange={setParams} errors={paramErrors} />
    </Modal>
  );
}

// Above this many pending proposals, the panel starts collapsed when it shares
// the page with real checks — a wall of proposals must never bury the active
// rules the page exists to show (UX benchmark P2: 133 proposals pushed the
// checks table ~15 screens down).
const PROPOSALS_COLLAPSE_THRESHOLD = 5;

/**
 * One results row. Memoized because the table re-renders on every piece of
 * local UI state (run spinner, edit / history modal, bulk notices) and every
 * 20 s background refetch; with a few hundred checks, re-rendering each row's
 * links, badges and action menu for a spinner on one of them is the bulk of
 * that work. Every callback prop is referentially stable (state setters,
 * TanStack `mutate`, useCallback), so a row re-renders only when its own check
 * object or running flag changes.
 */
const CheckRow = memo(function CheckRow({
  c,
  showDataset,
  editable,
  running,
  onOpen,
  onRun,
  onEdit,
  onSetStatus,
  onHistory,
  onArchive,
}: {
  c: Check;
  showDataset: boolean;
  editable: boolean;
  running: boolean;
  onOpen: (id: number) => void;
  onRun: (id: number) => void;
  onEdit: (c: Check) => void;
  onSetStatus: (v: { id: number; status: string }) => void;
  onHistory: (c: Check) => void;
  onArchive: (c: Check) => void;
}) {
  return (
    <tr className="clickable" onClick={() => onOpen(c.id)}>
      <td>
        <div style={{ fontWeight: 600 }}>
          <Link to={`/checks/${c.id}`} className="row-title-link" onClick={(e) => e.stopPropagation()}>
            {c.name}
          </Link>
        </div>
        <div style={{ fontSize: 11.5, color: "var(--text-light)" }}>
          {checkTypeLabel(c.check_type)}
          {c.column_name ? ` · ${c.column_name}` : ""} ·{" "}
          <span className={`badge ${c.origin === "llm" ? "ai" : ""}`} style={{ fontSize: 10 }}>
            {originLabel(c.origin)}
          </span>
        </div>
      </td>
      {showDataset && (
        <td>
          <Link to={`/datasets/${c.dataset_id}/checks`} onClick={(e) => e.stopPropagation()}>
            {c.dataset_name}
          </Link>
        </td>
      )}
      <td>
        <SeverityBadge severity={c.severity} />
      </td>
      <td style={{ fontSize: 12, color: "var(--text-light)" }}>
        {describeSchedule(c.schedule_kind, c.schedule_expr)}
      </td>
      <td>
        <StatusPill value={c.status} />
      </td>
      <td>
        {c.last_status ? (
          <>
            <StatusPill value={c.last_status} />{" "}
            <span style={{ fontSize: 11.5, color: "var(--text-light)" }}>{timeAgo(c.last_run_at)}</span>
          </>
        ) : (
          <span style={{ color: "var(--text-light)" }}>never ran</span>
        )}
      </td>
      {editable && (
        <td style={{ whiteSpace: "nowrap", textAlign: "right" }}>
          <div className="check-row-controls">
          <button
            className="small"
            disabled={running}
            onClick={(e) => {
              e.stopPropagation();
              onRun(c.id);
            }}
            title="Run now"
          >
            {running ? <span className="spinner" style={{ width: 12, height: 12 }} /> : <Icon name="play" size={12} />}
            Run
          </button>
          <button className="small" onClick={(e) => { e.stopPropagation(); onEdit(c); }}>Edit</button>
          <details className="check-row-actions" onClick={(e) => e.stopPropagation()}>
          <summary aria-label={`More actions for ${c.name}`}>More actions</summary>
          {c.status === "active" ? (
            <button
              className="small"
              onClick={(e) => {
                e.stopPropagation();
                onSetStatus({ id: c.id, status: "disabled" });
              }}
            >
              Pause
            </button>
          ) : (
            <button
              className="small"
              onClick={(e) => {
                e.stopPropagation();
                onSetStatus({ id: c.id, status: "active" });
              }}
            >
              Resume
            </button>
          )}{" "}
          <button
            className="small"
            onClick={(e) => {
              e.stopPropagation();
              onHistory(c);
            }}
            title="Version history & rollback"
          >
            History
          </button>{" "}
          <button
            className="small danger"
            onClick={(e) => {
              e.stopPropagation();
              onArchive(c);
            }}
          >
            Archive
          </button>
          </details>
          </div>
        </td>
      )}
    </tr>
  );
});

export default function ChecksTable({
  checks,
  showDataset = true,
  onRunFinished,
}: {
  checks: Check[];
  showDataset?: boolean;
  onRunFinished?: (run: Run) => void;
}) {
  const { user } = useAuth();
  const qc = useQueryClient();
  const confirm = useConfirm();
  const navigate = useNavigate();
  const editable = canEdit(user);
  const [editing, setEditing] = useState<Check | null>(null);
  const [historyFor, setHistoryFor] = useState<Check | null>(null);
  const [runningId, setRunningId] = useState<number | null>(null);
  // null = automatic (collapse only when the wall would bury the checks table);
  // true/false = the user's explicit toggle for this visit.
  const [proposalsToggled, setProposalsToggled] = useState<boolean | null>(null);
  const [bulk, setBulk] = useState<{ verb: string; total: number } | null>(null);
  const [bulkError, setBulkError] = useState<string | null>(null);
  const [bulkNotice, setBulkNotice] = useState<string | null>(null);

  // Shared by activate / dismiss / bulk-transition / archive / pause / resume /
  // run-now — every one of them moves a dataset rollup (#285).
  const invalidate = () => invalidateCheckCaches(qc);

  const setStatus = useMutation({
    mutationFn: ({ id, status }: { id: number; status: string }) =>
      api.patch<Check>(`/checks/${id}`, { status }),
    onSuccess: invalidate,
  });

  const archive = useMutation({
    mutationFn: (id: number) => api.del(`/checks/${id}`),
    onSuccess: invalidate,
  });

  const runNow = useMutation({
    mutationFn: (id: number) => api.post<Run>(`/checks/${id}/run`),
    onMutate: (id) => setRunningId(id),
    onSettled: () => setRunningId(null),
    onSuccess: (run) => {
      invalidate();
      onRunFinished?.(run);
    },
  });

  // Derived once per data change, not on every spinner / modal toggle: the
  // sort is O(n log n) string compares over the whole list.
  const proposed = useMemo(() => checks.filter((c) => c.status === "proposed"), [checks]);
  const rest = useMemo(
    () => orderCheckResults(checks.filter((c) => c.status !== "proposed" && c.status !== "archived"), showDataset),
    [checks, showDataset],
  );
  // Group heading to insert before row i (null = same group as the row above).
  const groupHeads = useMemo(() => {
    const labels = rest.map((c) => resultGroup(c, showDataset));
    return labels.map((label, i) => (i === 0 || label !== labels[i - 1] ? label : null));
  }, [rest, showDataset]);

  // Stable row callbacks so the memoized CheckRow can skip re-rendering.
  const runCheck = runNow.mutate;
  const setCheckStatus = setStatus.mutate;
  const archiveCheckMutate = archive.mutate;
  const openCheck = useCallback((id: number) => navigate(`/checks/${id}`), [navigate]);
  const archiveCheck = useCallback(
    async (c: Check) => {
      if (
        await confirm({
          title: "Archive check",
          danger: true,
          confirmLabel: "Archive",
          body: (
            <>
              Archive <strong>{c.name}</strong>? It stops running and leaves the
              active list.
            </>
          ),
        })
      )
        archiveCheckMutate(c.id);
    },
    [confirm, archiveCheckMutate],
  );
  // Auto-collapse only when proposals share the page with real checks. When the
  // view is proposals-only (the "proposed" filter, a fresh dataset tab), force
  // the panel open regardless of any earlier Collapse click — a persisted
  // override must never hide the only rows on screen (codex review).
  const collapseByDefault =
    proposed.length > PROPOSALS_COLLAPSE_THRESHOLD && rest.length > 0;
  const showProposals = collapseByDefault ? (proposalsToggled ?? false) : true;

  async function runBulk(verb: "activate" | "dismiss") {
    const ids = proposed.map((c) => c.id);
    const ok = await confirm({
      title: verb === "activate" ? "Activate all proposals" : "Dismiss all proposals",
      danger: verb === "dismiss",
      confirmLabel: verb === "activate" ? `Activate ${ids.length}` : `Dismiss ${ids.length}`,
      body:
        verb === "activate" ? (
          <>
            Activate all <strong>{ids.length}</strong> proposed checks? They start running on
            their listed schedules. You can pause or archive any of them later.
          </>
        ) : (
          <>
            Dismiss all <strong>{ids.length}</strong> proposed checks? They are removed from
            proposals; generating checks again can re-propose them.
          </>
        ),
    });
    if (!ok) return;
    setBulkError(null);
    setBulkNotice(null);
    setBulk({ verb, total: ids.length });
    try {
      // One atomic request; the server transitions only rows still 'proposed'
      // and reports per-id outcomes, so counts here are authoritative even if
      // another editor was working the same list (codex review).
      const res = await api.post<CheckBulkTransitionOut>("/checks/bulk-transition", {
        ids,
        action: verb,
      });
      const changed = verb === "activate" ? res.activated : res.dismissed;
      const skipped = res.skipped_not_proposed + res.not_found;
      setBulkNotice(
        skipped > 0
          ? `${changed} ${verb === "activate" ? "activated" : "dismissed"} · ${skipped} skipped (changed or removed while you reviewed) — list refreshed.`
          : `${changed} proposal${changed === 1 ? "" : "s"} ${verb === "activate" ? "activated" : "dismissed"}.`,
      );
    } catch (e) {
      setBulkError(e instanceof Error ? e.message : "Bulk action failed — list refreshed.");
    } finally {
      setBulk(null);
      invalidate();
    }
  }

  if (!checks.length) {
    return (
      <EmptyState
        title="No checks yet"
        hint="Profile the dataset, then generate checks — or add one manually."
      />
    );
  }

  return (
    <>
      <ErrorBox error={setStatus.error || runNow.error || archive.error} />
      {bulkError && <div className="error-box" role="alert">{bulkError}</div>}
      {/* Live region: progress + authoritative outcome, announced to screen
          readers (button-label changes inside a disabled control are not). */}
      <div role="status" aria-live="polite">
        {bulk && (
          <div className="info-box">
            {bulk.verb === "activate" ? "Activating" : "Dismissing"} {bulk.total} proposal
            {bulk.total === 1 ? "" : "s"}…
          </div>
        )}
        {!bulk && bulkNotice && <div className="info-box">{bulkNotice}</div>}
      </div>
      {proposed.length > 0 && (
        <div className="card" style={{ marginBottom: 16, borderColor: "var(--purple)" }} aria-busy={bulk !== null}>
          <div
            className="card-pad"
            style={{
              paddingBottom: 8,
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 8,
              flexWrap: "wrap",
            }}
          >
            <h3 style={{ margin: 0 }}>
              <span style={{ color: "var(--purple)" }}>●</span> Proposed checks ({proposed.length}) — review
              and activate
            </h3>
            <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
              {editable && (
                <>
                  <button
                    className="small"
                    disabled={bulk !== null}
                    onClick={() => runBulk("activate")}
                  >
                    {bulk?.verb === "activate" ? "Activating…" : `Activate all (${proposed.length})`}
                  </button>
                  <button
                    className="small danger"
                    disabled={bulk !== null}
                    onClick={() => runBulk("dismiss")}
                  >
                    {bulk?.verb === "dismiss" ? "Dismissing…" : `Dismiss all (${proposed.length})`}
                  </button>
                </>
              )}
              {collapseByDefault && (
                <button
                  className="small ghost"
                  aria-expanded={showProposals}
                  onClick={() => setProposalsToggled(!showProposals)}
                >
                  {showProposals ? "Collapse" : `Review proposals (${proposed.length})`}
                </button>
              )}
            </div>
          </div>
          {!showProposals && (
            <div className="card-pad" style={{ paddingTop: 0, color: "var(--text-light)", fontSize: 12.5 }}>
              Collapsed so your active checks stay in reach — nothing is activated without review.
            </div>
          )}
          {showProposals && (
          <div className="table-wrap">
            <table className="data">
              <tbody>
                {proposed.map((c) => (
                  <tr key={c.id} className="clickable" onClick={() => navigate(`/checks/${c.id}`)}>
                    <td style={{ width: 24 }}>
                      <span className={`badge ${c.origin === "llm" ? "ai" : ""}`}>{originLabel(c.origin)}</span>
                    </td>
                    <td>
                      <div style={{ fontWeight: 700, color: "var(--text-dark)" }}>
                        <Link to={`/checks/${c.id}`} className="row-title-link" onClick={(e) => e.stopPropagation()}>
                          {checkTypeLabel(c.check_type)}
                        </Link>
                        {c.column_name && <span style={{ fontWeight: 400 }}> on </span>}
                        {c.column_name && <code>{c.column_name}</code>}
                        {showDataset && (
                          <span style={{ fontWeight: 400, color: "var(--text-light)" }}> · {c.dataset_name}</span>
                        )}
                      </div>
                      <details className="check-details" onClick={(e) => e.stopPropagation()}>
                        <summary>Rationale & parameters</summary>
                        <div>{c.rationale || "No rationale provided."}</div>
                        <div className="rowdata">{paramsSummary(c) || "No parameters"}</div>
                      </details>
                    </td>
                    <td style={{ whiteSpace: "nowrap" }}>
                      <SeverityBadge severity={c.severity} />
                    </td>
                    <td style={{ whiteSpace: "nowrap", color: "var(--text-light)", fontSize: 12 }}>
                      {describeSchedule(c.schedule_kind, c.schedule_expr)}
                    </td>
                    {editable && (
                      <td style={{ whiteSpace: "nowrap", textAlign: "right" }}>
                        {/* Row actions pause while a bulk transition is in
                            flight — racing the bulk snapshot invites double
                            transitions (codex review). */}
                        <button
                          className="primary small"
                          disabled={bulk !== null}
                          onClick={(e) => {
                            e.stopPropagation();
                            setStatus.mutate({ id: c.id, status: "active" });
                          }}
                        >
                          <Icon name="check" size={13} /> Activate
                        </button>{" "}
                        <button
                          className="small"
                          disabled={bulk !== null}
                          onClick={(e) => {
                            e.stopPropagation();
                            setEditing(c);
                          }}
                        >
                          Edit
                        </button>{" "}
                        <button
                          className="small danger"
                          disabled={bulk !== null}
                          onClick={async (e) => {
                            e.stopPropagation();
                            if (
                              await confirm({
                                title: "Dismiss proposed check",
                                danger: true,
                                confirmLabel: "Dismiss",
                                body: (
                                  <>
                                    Dismiss the proposed <strong>{checkTypeLabel(c.check_type)}</strong>
                                    {c.column_name ? (
                                      <>
                                        {" "}
                                        on <code>{c.column_name}</code>
                                      </>
                                    ) : null}{" "}
                                    check? It will be removed from proposals.
                                  </>
                                ),
                              })
                            )
                              archive.mutate(c.id);
                          }}
                        >
                          Dismiss
                        </button>
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          )}
        </div>
      )}

      {rest.length > 0 && (
        <div className="card">
          <div className="table-wrap">
            <table className="data">
              <thead>
                <tr>
                  <th>Check</th>
                  {showDataset && <th>Dataset</th>}
                  <th>Severity</th>
                  <th>Schedule</th>
                  <th>Status</th>
                  <th>Last result</th>
                  {editable && <th style={{ textAlign: "right" }}>Actions</th>}
                </tr>
              </thead>
              <tbody>
                {rest.map((c, index) => (
                  <Fragment key={c.id}>
                  {groupHeads[index] != null && (
                    <tr className="check-group"><th scope="rowgroup" colSpan={5 + Number(showDataset) + Number(editable)}>{groupHeads[index]}</th></tr>
                  )}
                  <CheckRow
                    c={c}
                    showDataset={showDataset}
                    editable={editable}
                    running={runningId === c.id}
                    onOpen={openCheck}
                    onRun={runCheck}
                    onEdit={setEditing}
                    onSetStatus={setCheckStatus}
                    onHistory={setHistoryFor}
                    onArchive={archiveCheck}
                  />
                  </Fragment>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
      {editing && <EditCheckModal check={editing} onClose={() => setEditing(null)} />}
      {historyFor && (
        <Modal
          title={`Version history — ${historyFor.name}`}
          onClose={() => setHistoryFor(null)}
          footer={<button onClick={() => setHistoryFor(null)}>Close</button>}
        >
          <CheckHistory checkId={historyFor.id} />
        </Modal>
      )}
    </>
  );
}

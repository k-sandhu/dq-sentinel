// State orchestration for the exceptions triage workspace (#63):
// URL params <-> filters, layout grid, the central triage mutation, the
// keyboard handler, and detail-panel focus management.
//
// Embedded usage (dataset Exceptions tab, run drill-ins) passes pinned filters
// via props; those are added to every request and never appear as user controls.

import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router";
import { ApiError, api } from "../../api/client";
import { qk } from "../../api/queryKeys";
import type { Assignee, ExceptionFacets, ExceptionPage, ExceptionRecord } from "../../api/types";
import { canEdit, useAuth } from "../../auth";
import BulkBar from "./BulkBar";
import DetailPanel from "./DetailPanel";
import ExceptionTable from "./ExceptionTable";
import FilterBar from "./FilterBar";
import SavedViews from "./SavedViews";
import ShortcutsHelp from "./ShortcutsHelp";
import { CONFLICT_MESSAGE, PAGE_SIZE, SELECTION_CAP, parseFilters, toApiParams } from "./shared";
import type { WorkspaceFilters } from "./shared";

interface TriagePayload {
  status?: string;
  note?: string;
  assigned_to_id?: number | null;
  clear_assignee?: boolean;
}

/**
 * Drop just-triaged ids that the refetched page no longer contains (#286).
 *
 * Only the ids this mutation touched are candidates: a single-row triage from
 * the detail panel must never disturb a bulk selection that spans pages, and
 * rows nobody triaged are still exactly as visible as they were before.
 */
export function pruneTriagedSelection(
  selected: ReadonlySet<number>,
  triagedIds: readonly number[],
  visibleIds: ReadonlySet<number>,
): { next: Set<number>; dropped: number } {
  const triaged = new Set(triagedIds);
  const next = new Set<number>();
  let dropped = 0;
  for (const id of selected) {
    if (triaged.has(id) && !visibleIds.has(id)) dropped += 1;
    else next.add(id);
  }
  return { next, dropped };
}

export default function ExceptionsWorkspace({
  datasetId,
  runId,
  checkId,
}: {
  datasetId?: number;
  runId?: number;
  checkId?: number;
}) {
  const { user } = useAuth();
  const editable = canEdit(user);
  const qc = useQueryClient();
  const [sp, setSp] = useSearchParams();
  const filters = useMemo(() => parseFilters(sp), [sp]);

  // Selection survives paging (store ids); focus + toast are local UI state.
  // The ref mirrors `selected` so the post-refetch prune — which runs in a
  // promise continuation, outside React's render cycle — reads the committed
  // set synchronously instead of a stale closure or a lagging effect.
  const [selected, setSelectedState] = useState<Set<number>>(new Set());
  const selectedRef = useRef<Set<number>>(selected);
  // Optimistic concurrency (#166): the row `version` each selected id had when
  // the analyst selected it — sent as `expected_versions` so a teammate's
  // concurrent triage 409s instead of being silently overwritten. Captured at
  // selection time because selection survives paging (the row may no longer be
  // on screen when the bulk action fires).
  const selectionVersions = useRef<Map<number, number>>(new Map());
  const itemsRef = useRef<ExceptionRecord[]>([]);
  const setSelected = useCallback(
    (next: Set<number> | ((cur: Set<number>) => Set<number>)) => {
      const value = typeof next === "function" ? next(selectedRef.current) : next;
      const versions = selectionVersions.current;
      for (const id of [...versions.keys()]) if (!value.has(id)) versions.delete(id);
      for (const id of value) {
        if (versions.has(id)) continue;
        const row = itemsRef.current.find((r) => r.id === id);
        if (row) versions.set(id, row.version);
      }
      selectedRef.current = value;
      setSelectedState(value);
    },
    [],
  );
  const [focusedId, setFocusedId] = useState<number | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const [helpOpen, setHelpOpen] = useState(false);
  const rowRefs = useRef<Map<number, HTMLTableRowElement>>(new Map());
  const lastFocusedRow = useRef<HTMLElement | null>(null);

  const pinned = { datasetId, runId, checkId };
  const apiParams = useMemo(() => toApiParams(filters, pinned).toString(), [filters, datasetId, runId, checkId]);
  const listParams = useMemo(() => {
    const p = new URLSearchParams(apiParams);
    p.set("limit", String(PAGE_SIZE));
    p.set("offset", String(filters.offset));
    if (filters.sort && filters.sort !== "newest") p.set("sort", filters.sort);
    return p.toString();
  }, [apiParams, filters.offset, filters.sort]);

  const list = useQuery({
    queryKey: qk.exceptions.list(listParams),
    queryFn: () => api.get<ExceptionPage>(`/exceptions?${listParams}`),
    refetchInterval: 30_000, // teammates triage the same queue (#63 concurrency)
    placeholderData: keepPreviousData, // keep rows on filter change — no flicker
  });

  const facetsQ = useQuery({
    queryKey: qk.exceptionsFacets.list(apiParams),
    queryFn: () => api.get<ExceptionFacets>(`/exceptions/facets?${apiParams}`),
    refetchInterval: 30_000,
    placeholderData: keepPreviousData,
  });

  const { data: assignees = [] } = useQuery({
    queryKey: qk.assignees.list(),
    queryFn: () => api.get<Assignee[]>("/auth/assignees"),
    staleTime: 5 * 60_000,
  });

  const items = useMemo(() => list.data?.items ?? [], [list.data]);
  itemsRef.current = items;
  const total = list.data?.total ?? 0;
  const openExc = filters.sel != null ? items.find((e) => e.id === filters.sel) ?? null : null;

  // ----- URL helpers -----
  const update = useCallback(
    (patch: Partial<WorkspaceFilters>) => {
      const next = new URLSearchParams(sp);
      const setMulti = (key: string, vals: string[]) => {
        next.delete(key);
        for (const v of vals) next.append(key, v);
      };
      for (const [k, v] of Object.entries(patch)) {
        if (k === "status" || k === "severity") setMulti(k, v as string[]);
        else if (k === "sel") {
          if (v == null) next.delete("sel");
          else next.set("sel", String(v));
        } else if (v === "" || v == null || (k === "offset" && v === 0) || (k === "sort" && v === "newest") || (k === "group" && v === "none")) {
          next.delete(k);
        } else {
          next.set(k, String(v));
        }
      }
      setSp(next, { replace: true });
    },
    [sp, setSp],
  );

  const applyViewParams = useCallback(
    (paramStr: string) => {
      // Replace all filter params with the saved view's set (keep nothing).
      setSelected(new Set());
      setSp(new URLSearchParams(paramStr), { replace: false });
    },
    [setSelected, setSp],
  );

  const clearAll = useCallback(() => {
    setSelected(new Set());
    setSp(new URLSearchParams(), { replace: false });
  }, [setSelected, setSp]);

  // ----- selection -----
  const toggleSelect = useCallback((id: number) => {
    setSelected((cur) => {
      const next = new Set(cur);
      if (next.has(id)) next.delete(id);
      else if (next.size < SELECTION_CAP) next.add(id);
      return next;
    });
  }, [setSelected]);

  const toggleGroup = useCallback((ids: number[]) => {
    setSelected((cur) => {
      const next = new Set(cur);
      const allIn = ids.every((id) => next.has(id));
      if (allIn) ids.forEach((id) => next.delete(id));
      else ids.forEach((id) => next.size < SELECTION_CAP && next.add(id));
      return next;
    });
  }, [setSelected]);

  // Triaging can push rows out of the current view (resolve inside a
  // status=open queue). Selection is by id, so without this the bulk bar keeps
  // counting rows that left the page and the NEXT action re-targets them —
  // a mis-triage generator on a big queue (#286).
  //
  // Timing: invalidateQueries() resolves only after the active refetch settles,
  // so we read the cache *after* the await — never the page the mutation
  // started from. We then read whichever exception lists are ACTIVE right now,
  // so a filter change mid-flight prunes against the page actually on screen.
  const pruneSelectionAfterRefetch = useCallback(
    async (triagedIds: number[]) => {
      await qc.invalidateQueries({ queryKey: qk.exceptions.all });
      const visible = new Set<number>();
      for (const [, page] of qc.getQueriesData<ExceptionPage>({
        queryKey: qk.exceptions.all,
        type: "active",
      })) {
        for (const row of page?.items ?? []) visible.add(row.id);
      }
      const { next, dropped } = pruneTriagedSelection(selectedRef.current, triagedIds, visible);
      if (dropped === 0) return; // two-step triage (ack -> assign) keeps its rows
      setSelected(next);
      // Never shrink the selection silently — say what left.
      const msg = `${dropped} triaged row${dropped === 1 ? "" : "s"} left this view — deselected`;
      setToast((prev) => (prev ? `${prev} · ${msg}` : msg));
    },
    [qc, setSelected],
  );

  // `expected_versions` for a triage of `ids`: the selection-time version, else
  // the version of the row as currently rendered (panel / focused-row triage).
  // The backend rejects a partial map (fail-closed), so if any id's version is
  // unknown we omit the field rather than send an incomplete one.
  const expectedVersionsFor = useCallback((ids: number[]): Record<number, number> | undefined => {
    const out: Record<number, number> = {};
    for (const id of ids) {
      const v = selectionVersions.current.get(id) ?? itemsRef.current.find((r) => r.id === id)?.version;
      if (v == null) return undefined;
      out[id] = v;
    }
    return out;
  }, []);

  // After a 409 the stale rows refetch; re-capture the selected rows' versions
  // from the fresh pages so the analyst's retry isn't rejected forever.
  const refreshAfterConflict = useCallback(async () => {
    await qc.invalidateQueries({ queryKey: qk.exceptions.all });
    void qc.invalidateQueries({ queryKey: qk.exceptionEvents.all });
    for (const [, page] of qc.getQueriesData<ExceptionPage>({ queryKey: qk.exceptions.all })) {
      for (const row of page?.items ?? []) {
        if (selectionVersions.current.has(row.id)) selectionVersions.current.set(row.id, row.version);
      }
    }
  }, [qc]);

  // ----- the one triage mutation (panel, bulk bar, and keyboard share it) -----
  const triage = useMutation({
    mutationFn: ({
      ids,
      payload,
      expectedVersions,
    }: {
      ids: number[];
      payload: TriagePayload;
      expectedVersions?: Record<number, number>;
    }) =>
      api.post<ExceptionRecord[]>("/exceptions/triage", {
        ids,
        ...payload,
        ...(expectedVersions ? { expected_versions: expectedVersions } : {}),
      }),
    onSuccess: (returned, { ids }) => {
      // If fewer came back than requested, someone else already triaged some.
      if (returned.length < ids.length) {
        setToast(`${ids.length - returned.length} already triaged by someone else`);
      }
      qc.invalidateQueries({ queryKey: qk.exceptionsFacets.all });
      qc.invalidateQueries({ queryKey: qk.exceptionViewCounts.all });
      qc.invalidateQueries({ queryKey: qk.dashboard.all });
      qc.invalidateQueries({ queryKey: qk.datasets.all });
      // Deliberately NOT awaited: v5 keeps a mutation `isPending` until its
      // callbacks settle, so awaiting here would leave the bulk bar disabled
      // for as long as the refetch takes — indefinitely if it pauses offline.
      // Until it settles the table still shows the pre-triage rows, so the
      // selection continues to match what the analyst can see.
      void pruneSelectionAfterRefetch(ids).catch(() => {
        /* refetch failed: the list is stale too, so keep the selection as-is */
      });
    },
    onError: (e) => {
      if (e instanceof ApiError && e.status === 409) {
        // Whole-payload-stale (distinct from the partial-success toast above):
        // say what happened and what we did about it, then refetch.
        setToast(CONFLICT_MESSAGE);
        void refreshAfterConflict().catch(() => {
          /* refetch failed: the list error box reports it */
        });
        return;
      }
      setToast(e instanceof Error ? e.message : "Triage failed");
    },
  });

  const doTriage = useCallback(
    (ids: number[], payload: TriagePayload, opts?: { onSuccess?: () => void }) => {
      if (!editable || ids.length === 0) return;
      triage.mutate(
        { ids, payload, expectedVersions: expectedVersionsFor(ids) },
        opts?.onSuccess ? { onSuccess: () => opts.onSuccess?.() } : undefined,
      );
    },
    [editable, triage, expectedVersionsFor],
  );

  // Bulk/keyboard apply to the current selection if non-empty, else focused row.
  const targetIds = useCallback((): number[] => {
    if (selected.size > 0) return [...selected];
    if (focusedId != null) return [focusedId];
    return [];
  }, [selected, focusedId]);

  const openPanel = useCallback(
    (exc: ExceptionRecord) => {
      lastFocusedRow.current = rowRefs.current.get(exc.id) ?? null;
      setFocusedId(exc.id);
      update({ sel: exc.id });
    },
    [update],
  );

  const closePanel = useCallback(() => update({ sel: null }), [update]);

  // Toast auto-dismiss.
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 4000);
    return () => clearTimeout(t);
  }, [toast]);

  // Keep a valid focused row as the page changes.
  useEffect(() => {
    if (items.length === 0) {
      setFocusedId(null);
    } else if (focusedId == null || !items.some((e) => e.id === focusedId)) {
      setFocusedId(items[0].id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [items]);

  // ----- keyboard handler (guarded exactly like Layout's "/" handler) -----
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      // Never swallow modifier combos (Cmd+R etc.).
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      const el = document.activeElement as HTMLElement | null;
      const tag = el?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || ((tag === "BUTTON" || tag === "SUMMARY") && e.key !== "?" && e.key !== "Escape") || el?.isContentEditable) return;

      const idx = focusedId != null ? items.findIndex((x) => x.id === focusedId) : -1;
      const moveTo = (n: number) => {
        const clamped = Math.max(0, Math.min(items.length - 1, n));
        const next = items[clamped];
        if (!next) return;
        setFocusedId(next.id);
        rowRefs.current.get(next.id)?.scrollIntoView({ block: "nearest" });
        if (filters.sel != null) update({ sel: next.id }); // panel follows focus
      };

      switch (e.key) {
        case "j":
          e.preventDefault();
          moveTo(idx < 0 ? 0 : idx + 1);
          return;
        case "k":
          e.preventDefault();
          moveTo(idx < 0 ? 0 : idx - 1);
          return;
        case "x":
          if (editable && focusedId != null) {
            e.preventDefault();
            toggleSelect(focusedId);
          }
          return;
        case "o":
        case "Enter": {
          const cur = items[idx];
          if (cur) {
            e.preventDefault();
            openPanel(cur);
          }
          return;
        }
        case "Escape":
          if (filters.sel != null) closePanel();
          else if (selected.size > 0) setSelected(new Set());
          return;
        case "?":
          e.preventDefault();
          setHelpOpen((o) => !o);
          return;
      }

      if (!editable) return;
      const letterStatus: Record<string, string> = { a: "acknowledged", e: "expected", r: "resolved", m: "muted", u: "open" };
      if (e.key in letterStatus) {
        const ids = targetIds();
        if (ids.length) {
          e.preventDefault();
          doTriage(ids, { status: letterStatus[e.key] });
        }
        return;
      }
      if (e.key === "A" && e.shiftKey && user) {
        const ids = targetIds();
        if (ids.length) {
          e.preventDefault();
          doTriage(ids, { assigned_to_id: user.id });
        }
      }
    }
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [items, focusedId, filters.sel, selected, editable, user, doTriage, toggleSelect, openPanel, closePanel, targetIds, update]);

  const panelOpen = openExc != null;

  return (
    <div className={`xw-root${panelOpen ? " xw-panel-open" : ""}`}>
      <div className="xw-main">
        <SavedViews currentParams={sp.toString()} pinned={pinned} onApply={applyViewParams} />
        <FilterBar
          filters={filters}
          facets={facetsQ.data}
          assignees={assignees}
          exportUrl={apiParams}
          update={update}
          clearAll={clearAll}
          onError={(message) => setToast(message)}
        />
        {(list.error || facetsQ.error) && (
          <div className="error-box">
            {(list.error as Error)?.message ?? (facetsQ.error as Error)?.message}
          </div>
        )}
        <ExceptionTable
          items={items}
          total={total}
          offset={filters.offset}
          pageSize={PAGE_SIZE}
          loading={list.isFetching}
          group={filters.group}
          selected={selected}
          focusedId={focusedId}
          editable={editable}
          hideDataset={!!datasetId}
          rowRefs={rowRefs}
          onToggleSelect={toggleSelect}
          onToggleGroup={toggleGroup}
          onOpen={openPanel}
          onPage={(off) => update({ offset: off })}
        />
        {editable && selected.size > 0 && (
          <BulkBar
            count={selected.size}
            assignees={assignees}
            triaging={triage.isPending}
            onTriage={(payload) => doTriage([...selected], payload)}
            onClear={() => setSelected(new Set())}
          />
        )}
      </div>

      {panelOpen && openExc && (
        <DetailPanel
          exc={openExc}
          assignees={assignees}
          onClose={closePanel}
          onTriage={doTriage}
          triaging={triage.isPending}
          returnFocusRef={lastFocusedRow}
        />
      )}

      {toast && (
        <div className="xw-toast" role="status">
          {toast}
        </div>
      )}
      {helpOpen && <ShortcutsHelp onClose={() => setHelpOpen(false)} />}
    </div>
  );
}

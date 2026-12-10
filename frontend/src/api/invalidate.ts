import type { QueryClient } from "@tanstack/react-query";
import { qk } from "./queryKeys";

/**
 * Invalidate every cache a check mutation can stale (#285, #214).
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
 * is needed (and none is possible here: the checks table also renders the cross-
 * dataset /checks page, where rows span many datasets). Same for
 * `qk.monitorPack.all`, which mirrors MonitorPackTab invalidating `qk.checks.all`
 * in the other direction. `qk.dashboard.all` also covers the console key that
 * HomePage and My work share.
 *
 * Every check mutation (edit, status, archive, run-now, restore, create,
 * contract activation) uses this ONE definition of "what a check mutation
 * dirties" so the sets cannot drift apart again.
 */
export function invalidateCheckCaches(qc: QueryClient): void {
  qc.invalidateQueries({ queryKey: qk.checks.all });
  qc.invalidateQueries({ queryKey: qk.checkVersions.all });
  qc.invalidateQueries({ queryKey: qk.runs.all });
  qc.invalidateQueries({ queryKey: qk.dashboard.all });
  qc.invalidateQueries({ queryKey: qk.datasets.all });
  qc.invalidateQueries({ queryKey: qk.monitorPack.all });
  // Run history behind the monitor-pack evidence strip and the home scorecard
  // pass-rates both move when a check runs / changes status.
  qc.invalidateQueries({ queryKey: qk.monitorEvidence.all });
  qc.invalidateQueries({ queryKey: qk.scorecards.all });
}

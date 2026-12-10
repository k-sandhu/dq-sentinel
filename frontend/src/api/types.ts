// Mirrors backend/app/schemas.py — keep in sync when the API changes.

export type Role = "viewer" | "editor" | "admin";
export type Severity = "info" | "warn" | "error";
export type CheckStatus = "proposed" | "active" | "disabled" | "archived";
export type RunStatus = "pass" | "warn" | "fail" | "error";
export type ExceptionStatus = "open" | "acknowledged" | "expected" | "resolved" | "muted";
export type ContractStatus = "draft" | "active" | "deprecated";
export type ContractConformanceStatus = "pass" | "breached" | "unknown";

export interface User {
  id: number;
  email: string;
  name: string;
  role: Role;
  is_active: boolean;
  created_at: string;
}

export interface TokenOut {
  access_token: string;
  token_type: string;
  user: User;
}

// per-connection grant (#26 PR2 / #159): admin-managed access scoping
export type GrantRole = "viewer" | "editor";

export interface Grant {
  id: number;
  user_id: number;
  connection_id: number;
  connection_name: string;
  role: GrantRole;
  created_at: string;
}

/** POST /auth/users/{user_id}/grants body — upsert on (user, connection). */
export interface GrantIn {
  connection_id: number;
  role: GrantRole;
}

export interface Connection {
  id: number;
  name: string;
  kind: string;
  dsn_masked: string;
  created_at: string;
  dataset_count: number;
}

export interface ConnectionTest {
  ok: boolean;
  message: string;
  table_count: number | null;
}

export interface EngineInfo {
  kind: string;
  label: string;
  dsn_example: string;
  driver_installed: boolean;
  install_extra: string | null;
  notes: string | null;
}

export interface TableInfo {
  schema_name: string | null;
  table_name: string;
  kind: "table" | "view";
  registered_dataset_id: number | null;
}

export interface ColumnInfo {
  name: string;
  dtype: string;
  nullable: boolean;
}

/**
 * Is the monitoring itself working? (#262) Orthogonal to `health`: a check that
 * ERRORED never evaluated the data, so it writes no exceptions — an all-errored
 * dataset used to read "fail · 0 open exceptions" with nothing to triage.
 * `broken`/`degraded` mean REPAIR (an engineer fixes the check or the source),
 * not TRIAGE.
 */
export type DatasetMonitoring = "ok" | "degraded" | "broken" | "unknown";

export interface Dataset {
  id: number;
  connection_id: number;
  connection_name: string;
  schema_name: string | null;
  table_name: string;
  display_name: string;
  row_count: number | null;
  last_profiled_at: string | null;
  created_at: string;
  active_checks: number;
  open_exceptions: number;
  /** Data-quality verdict. `error` folds into `fail` here — see `monitoring`. */
  health: "pass" | "warn" | "fail" | "unknown" | null;
  monitoring: DatasetMonitoring;
  failing_checks: number;
  errored_checks: number;
  /** Redacted reason for the newest errored run; full text on that run's page. */
  last_error: string | null;
  last_error_run_id: number | null;
  importance: string | null;
  owner: string | null;
  domain: string | null;
  team: string | null;
  slo_target_score: number | null;
  slo_window_days: number | null;
  slo_enabled: boolean;
}

export interface Preview {
  columns: string[];
  rows: unknown[][];
  total_rows: number | null;
}

export interface TopValue {
  value: unknown;
  count: number;
}

export interface ColumnProfile {
  name: string;
  dtype: string;
  kind: "numeric" | "temporal" | "string" | "boolean" | "other";
  null_count: number;
  null_pct: number;
  distinct_count: number;
  distinct_pct: number;
  min?: unknown;
  max?: unknown;
  mean?: number | null;
  stddev?: number | null;
  quantiles: Record<string, number>;
  min_len?: number | null;
  avg_len?: number | null;
  max_len?: number | null;
  patterns: Record<string, number>;
  top_values: TopValue[];
  sample_values: unknown[];
}

export interface Profile {
  id: number;
  dataset_id: number;
  created_at: string;
  row_count: number;
  sampled_rows: number;
  columns: ColumnProfile[];
  table_facts: {
    pk_candidates?: string[];
    temporal_columns?: { name: string; max: string }[];
    column_count?: number;
    // How the rich stats were sampled (#269). Absent on profiles written before it.
    // `representative: false` means the rows are the head of the table, not a sample,
    // so mean/stddev/quantiles describe one slice — don't present them as population
    // stats. `sample_stats` / `population_stats` name which fields are which.
    sampling?: {
      method: 'full' | 'reservoir' | 'bernoulli' | 'random_sort' | 'head';
      representative: boolean;
      reproducible: boolean;
      sampled: boolean;
      seed: number | null;
      rows: number;
      requested_rows: number;
      row_count: number | null;
      sample_stats: string[];
      population_stats: string[];
    };
  };
}

// ---- schema history (#101) ----
export interface SchemaColumn {
  name: string;
  dtype: string;
  nullable: boolean;
  ordinal: number;
}

export interface SchemaChangeSummary {
  added: string[];
  removed: string[];
  type_changed: number;
  nullability_changed: number;
  reordered: boolean;
}

export interface SchemaSnapshot {
  id: number;
  dataset_id: number;
  captured_at: string;
  source: string; // profile | check | baseline
  is_baseline: boolean;
  baseline_scope: string; // manual | contract:<id>
  fingerprint: string;
  columns: SchemaColumn[];
  change_summary: SchemaChangeSummary | null; // vs the chronologically previous snapshot
}

export interface SchemaHistory {
  dataset_id: number;
  pinned_baseline_id: number | null;
  snapshots: SchemaSnapshot[]; // newest first
}

// ---- scorecard history (#119) ----
export type ScorecardGrain = "global" | "domain" | "team" | "owner" | "importance" | "dataset";

export interface ScorecardHistoryPoint {
  grain: ScorecardGrain;
  key: string;
  label: string;
  snapshot_date: string;
  score: number | null;
  slo_target: number | null;
  slo_status: ScorecardSloStatus;
  dataset_count: number;
  active_check_count: number;
  open_exception_count: number;
  breached_dataset_count: number;
  detail: Record<string, unknown>;
  created_at: string;
}

export interface ScorecardHistory {
  grain: ScorecardGrain;
  key: string | null;
  days: number;
  sparse: boolean; // missing days are omitted; clients should render gaps
  points: ScorecardHistoryPoint[]; // oldest first, then key for multi-series requests
}

/** Profile-time PII classification suggestion (#245). Evidence is counts and
 * categories only — never a sampled value. Only `pii_columns` is enforced. */
export interface PiiSuggestion {
  column: string;
  category: string; // email | phone | national_id | credit_card | ip_address | date_of_birth | person_name | address | financial | demographic | other
  score: number; // 0..1
  reasons: string[];
  status: "suggested" | "accepted" | "dismissed";
}

export interface Knowledge {
  dataset_id?: number;
  business_context: string;
  known_issues: string;
  importance: "low" | "medium" | "high" | "critical";
  owner: string;
  domain: string;
  team: string;
  freshness_sla_hours: number | null;
  slo_target_score: number | null;
  slo_window_days: number | null;
  slo_enabled: boolean;
  pii_columns: string[];
  /** Tables this one is loaded from (#32); the RCA agent investigates them. */
  upstream_tables: string[];
  notes: string;
  /** Noise controls (#61): recurring load windows; notifications held inside them. */
  maintenance_windows: MaintenanceWindow[];
  updated_at?: string | null;
  // Read-only here: send it only to change it (omitted = server keeps its copy).
  pii_suggestions?: PiiSuggestion[];
}

/** Mirrors schemas.MaintenanceWindow (#61). days = weekdays the window STARTS (0=Monday). */
export interface MaintenanceWindow {
  days: number[];
  start: string; // HH:MM
  end: string; // HH:MM; end < start wraps past midnight
  tz: string; // IANA name, default "UTC"
}

export interface Check {
  id: number;
  dataset_id: number;
  dataset_name: string;
  name: string;
  check_type: string;
  column_name: string | null;
  params: Record<string, unknown>;
  severity: Severity;
  status: CheckStatus;
  origin: string;
  rationale: string;
  schedule_kind: string | null;
  schedule_expr: string | null;
  next_run_at: string | null;
  last_run_at: string | null;
  last_status: string | null;
  created_at: string;
  /** Noise controls (#61): outcome flipped >= 3 times in the last 10 runs. */
  flaky: boolean;
}

// ---- check versioning + rollback (#185) ----
export interface CheckVersion {
  id: number;
  check_id: number;
  version: number;
  name: string;
  check_type: string;
  column_name: string | null;
  params: Record<string, unknown>;
  severity: Severity;
  rationale: string;
  schedule_kind: string | null;
  schedule_expr: string | null;
  change_note: string;
  created_by: string | null;
  created_at: string;
  is_current: boolean;
}

// ---- managed monitor packs (issues #111/#113/#115) ----
export type MonitorKind = "freshness" | "volume" | "schema" | "drift";
export type MonitorPackStatus = "ready" | "partial" | "pending_profile" | "disabled" | "error" | string;

export interface MonitorPackConfig {
  version?: number;
  monitors: Record<MonitorKind, boolean>;
  cadence: Record<string, number>;
  sensitivity: Record<string, number>;
  limits?: Record<string, number>;
  overrides?: Record<string, unknown>;
}

export interface MonitorPackSkipped {
  kind: MonitorKind | string;
  column_name: string | null;
  code: string;
  reason: string;
}

export interface MonitorPackReconciliation {
  status: string;
  profile_id: number | null;
  created: number;
  updated: number;
  disabled: number;
  skipped: MonitorPackSkipped[];
  message: string;
}

export interface MonitorPack {
  id: number;
  dataset_id: number;
  enabled: boolean;
  config: MonitorPackConfig;
  status: MonitorPackStatus;
  last_error: string;
  created_at: string;
  updated_at: string;
  last_reconciled_at: string | null;
  reconciliation: MonitorPackReconciliation | null;
  managed_checks: Check[];
}

export type MonitorPackState = MonitorPack;

export interface MonitorPackUpdate {
  enabled?: boolean | null;
  config?: MonitorPackConfig | Record<string, unknown> | null;
}

export interface CheckTypeInfo {
  key: string;
  label: string;
  description: string;
  needs_column: boolean;
  params: {
    name: string;
    type: string;
    required: boolean;
    default: unknown;
    description: string;
    // Closed choice set (e.g. aggregate_rule `agg`); the params form renders a select.
    options?: unknown[];
  }[];
}

export interface GenerateResult {
  created: number;
  skipped_duplicates: number;
  mode: "llm" | "heuristic";
  explored: boolean;
  checks: Check[];
}

// ---- data contracts (#105) ----
export interface DataContract {
  id: number;
  dataset_id: number;
  name: string;
  version: string;
  status: ContractStatus;
  spec: Record<string, unknown>;
  created_by_id: number | null;
  created_at: string;
  activated_at: string | null;
  version_count: number;
}

export interface DataContractVersion {
  id: number;
  contract_id: number;
  version: string;
  spec: Record<string, unknown>;
  created_by_id: number | null;
  created_at: string;
}

export interface DataContractExport {
  format: "odcs";
  yaml: string;
}

export interface DataContractApplyResult {
  contract: DataContract;
  created_checks: Check[];
  updated_checks: Check[];
  schema_pinned: boolean;
}

export interface ContractClauseConformance {
  clause_id: string;
  kind: "schema" | "freshness" | "volume" | "quality";
  label: string;
  status: ContractConformanceStatus;
  check_id: number | null;
  check_status: RunStatus | null;
  detail: string;
  expected: Record<string, unknown>;
  observed: Record<string, unknown>;
}

export interface DataContractConformance {
  contract_id: number;
  dataset_id: number;
  status: ContractConformanceStatus;
  clauses: ContractClauseConformance[];
  generated_at: string;
}

export interface DataContractDiff {
  contract_id: number;
  from_version_id: number;
  to_version_id: number;
  added: string[];
  removed: string[];
  changed: string[];
}

/** `Run.metrics.effective_threshold` — the band a run was judged against (#199). */
export interface EffectiveThreshold {
  threshold_mode: "count" | "ratio";
  fail_at: number;
  warn_at: number | null;
  threshold_source: "check" | "monitor_pack" | "default";
  /** Observed value compared to the band: the violation count, or violations / rows in ratio mode. */
  basis: number;
}

export interface Run {
  id: number;
  check_id: number;
  check_name: string;
  check_type: string;
  dataset_id: number;
  dataset_name: string;
  started_at: string;
  finished_at: string | null;
  status: RunStatus;
  violation_count: number;
  rows_evaluated: number | null;
  metrics: Record<string, unknown>;
  error_message: string;
  triggered_by: string;
  exception_count: number;
}

// ---- reconciliation run metrics (#230) — shapes of Run.metrics for recon_* checks ----
// Side "a" is the check's own (primary) dataset, side "b" the counterpart connection.
export type ReconBand = "pass" | "warn" | "fail";

export interface ReconRowCountMetrics {
  count_a: number;
  count_b: number;
  delta: number;
  pct: number; // percent of max(|count_a|, 1)
  band: ReconBand; // "warn" = near miss: the run passes, no exceptions
  threshold_mode: "count" | "ratio";
  warn_at: number | null;
  fail_at: number | null;
  duration_a_ms: number;
  duration_b_ms: number;
  counterpart_connection_id: number;
}

export interface ReconMeasure {
  measure: string; // e.g. "sum(quantity)"
  a: number | string | null;
  b: number | string | null;
  delta: number | null; // null when compared exactly (non-numeric / NULL side)
  pct: number | null;
  ok: boolean;
}

export interface ReconAggregateMetrics {
  measures: ReconMeasure[];
  out_of_tolerance: number;
  duration_a_ms: number;
  duration_b_ms: number;
  counterpart_connection_id: number;
}

// ---- exceptions (workbench: #55 identity, #56 triage workflow, #57 API v2) ----
export interface ExceptionRecord {
  id: number;
  run_id: number;
  check_id: number;
  check_name: string;
  check_type: string;
  check_severity: Severity;
  column_name: string | null;
  dataset_id: number;
  dataset_name: string;
  row_data: Record<string, unknown>;
  reason: string;
  outlier_score: number | null;
  status: ExceptionStatus;
  note: string;
  marked_by: string | null;
  marked_at: string | null;
  created_at: string;
  // identity & recurrence (#55)
  fingerprint: string | null;
  first_seen_at: string | null;
  last_seen_at: string | null;
  last_run_id: number | null;
  occurrence_count: number;
  version: number; // optimistic-concurrency token for triage (#156)
  // triage workflow (#56)
  assigned_to_id: number | null;
  assigned_to: string | null;
  /** Only on POST /exceptions/triage responses (#212): status right before that request. */
  previous_status?: ExceptionStatus | null;
  /** Noise controls (#61): muted until this UTC time, then lapses back to open. */
  snoozed_until: string | null;
}

export interface ExceptionEvent {
  id: number;
  exception_id: number;
  kind: string; // status | comment | assign | system
  from_status: string;
  to_status: string;
  comment: string;
  user: string | null; // resolved display name; null = system action
  created_at: string;
}

// ---- exception "why it failed" attribution (D6 / #176) — Mirrors backend/app/schemas.py ----
export interface AttributionRow {
  columns: string[];
  cells: unknown[]; // parallel to columns; pii columns rendered as "[REDACTED]"
}

export interface AttributionFactor {
  column: string;
  label: string; // e.g. "status = refunded"
  pct: number; // 0..100 — % of failing rows with this value
  fail_count: number;
  healthy_count: number;
  lift: number;
}

export interface ExceptionAttribution {
  exception_id: number;
  computable: boolean;
  reason: string; // "" when computable; else no_failing_rows | no_row_predicate | all_columns_redacted | no_healthy_rows | source_unavailable
  columns: string[];
  good_rows: AttributionRow[];
  bad_rows: AttributionRow[];
  factors: AttributionFactor[];
  summary: string;
  generated_at: string;
}

export interface Assignee {
  id: number;
  name: string;
  email: string;
}

// ---- exceptions API v2 (#57) ----
export interface FacetEntry {
  id: number;
  name: string;
  count: number;
}

/** Per-id results of POST /checks/bulk-transition — authoritative outcomes so
 *  the UI never guesses what "failed" means (codex review on the bulk PR). */
export interface CheckBulkTransitionOut {
  outcomes: Record<number, string>;
  activated: number;
  dismissed: number;
  skipped_not_proposed: number;
  not_found: number;
}

export interface ExceptionFacets {
  status: Record<string, number>;
  severity: Record<string, number>;
  check_type: Record<string, number>;
  datasets: FacetEntry[];
  total: number;
}

/** Absolute result counts for the built-in saved-view chips — each field equals
 *  the `total` the list endpoint returns for that view's exact params. */
export interface ExceptionViewCounts {
  my_open: number;
  new_today: number;
  high_severity: number;
  recurring: number;
  unassigned: number;
  expected: number;
}

export interface ExceptionPage {
  items: ExceptionRecord[];
  total: number;
  limit: number;
  offset: number;
}

export interface RcaHypothesis {
  statement: string;
  verdict: "supported" | "refuted" | "inconclusive";
  evidence: string;
}

export interface RcaEvidence {
  title: string;
  sql: string;
  finding: string;
}

export interface RcaAction {
  action: string;
  kind: "fix_data" | "fix_pipeline" | "adjust_check" | "investigate" | "upstream";
}

/** A recent non-passing check on an upstream table, at investigation time. */
export interface RcaUpstreamFailure {
  check: string;
  check_type: string;
  status: string;
  run_id: number | null;
  at: string | null;
}

/** An upstream table of the investigated dataset (#32). Assembled by the backend from
 *  lineage + owner-declared upstreams — context, not model output. */
export interface RcaUpstream {
  table: string;
  source: string; // "view definition" | "declared by owner"
  dataset_id: number | null;
  health: string; // pass | warn | fail | unknown
  failing_checks: number;
  open_exceptions: number;
  recent_failures: RcaUpstreamFailure[];
}

/** Structured RCA payload (backend `RcaReport` in schemas.py). The API fills every
 *  key from the agent's submit_report call; the optional markers only cover payloads
 *  stored by an older/other producer, which `version` lets us render best-effort.
 *  `confidence` is genuinely null when the model did not state one. */
export interface RcaReport {
  version?: number;
  hypotheses?: RcaHypothesis[];
  evidence?: RcaEvidence[];
  likely_cause?: string;
  recommended_actions?: RcaAction[];
  confidence?: "low" | "medium" | "high" | null;
  upstream?: RcaUpstream[];
}

export interface RcaSession {
  id: number;
  dataset_id: number;
  dataset_name: string;
  check_run_id: number | null;
  question: string;
  status: "running" | "complete" | "failed";
  report_md: string;
  report_json: RcaReport | null;
  root_cause_summary: string;
  transcript: TranscriptStep[];
  model: string;
  created_at: string;
  finished_at: string | null;
}

/** One step appended by the agent loop (backend llm/client.py: run_agent_loop).
 *  text -> content: string; sql -> sql + purpose; tool -> name + content: the tool
 *  input object; result -> content: string + error; final -> content: the report. */
export interface TranscriptStep {
  type: "text" | "sql" | "tool" | "result" | "final";
  content?: unknown;
  sql?: string;
  purpose?: string;
  name?: string;
  error?: boolean;
}

export interface Exploration {
  insights: {
    title: string;
    detail: string;
    risk: "low" | "medium" | "high";
    column: string | null;
    suggested_check_type: string | null;
  }[];
  queries_run: number;
}

export interface TrendPoint {
  day: string;
  passed: number;
  warned: number;
  failed: number;
  errored: number;
}

export interface Dashboard {
  datasets: number;
  active_checks: number;
  proposed_checks: number;
  runs_24h: number;
  failing_checks: number;
  open_exceptions: number;
  llm_enabled: boolean;
  pass_rate_7d: number | null;
  trend: TrendPoint[];
  recent_runs: Run[];
  worst_datasets: Dataset[];
}

// ---- daily operating console / "My work" (#64) ----
export interface DatasetMover {
  dataset_id: number;
  dataset_name: string;
  opened_24h: number;
  resolved_24h: number;
  open_total: number;
}

export interface DashboardConsole {
  new_exceptions_24h: number;
  resolved_24h: number;
  regressed_open: number;
  assigned_to_me_open: number;
  open_total: number;
  failing_now: Check[];
  movers: DatasetMover[];
  open_incidents: number;
  incident_activity: Record<string, number>; // UTC date -> incident count, last 90 days (#175)
}

// ---- executive scorecards (issues #118-#120) ----
export type ScorecardSloStatus = "met" | "at_risk" | "breached" | "unknown" | "disabled";
export type ScorecardSloTargetSource = "explicit" | "importance_default" | "disabled";
export type ScorecardDimension = "domain" | "team" | "owner" | "importance";

export interface ScorecardDataset {
  dataset_id: number;
  table_name: string;
  display_name: string;
  schema_name: string | null;
  domain: string;
  team: string;
  owner: string;
  importance: "low" | "medium" | "high" | "critical";
  score: number | null;
  base_score: number | null;
  exception_penalty: number;
  slo_target: number | null;
  slo_target_source: ScorecardSloTargetSource;
  slo_status: ScorecardSloStatus;
  score_gap: number | null;
  active_checks: number;
  passing_checks: number;
  warning_checks: number;
  failing_checks: number;
  error_checks: number;
  unknown_checks: number;
  open_exceptions: number;
  score_drivers: Record<string, unknown>;
}

export interface ScorecardDatasetPage {
  total: number;
  limit: number;
  offset: number;
  items: ScorecardDataset[];
}

export interface ScorecardRollup {
  dimension: string;
  key: string;
  label: string;
  score: number | null;
  slo_target: number | null;
  slo_status: ScorecardSloStatus;
  score_gap: number | null;
  total_datasets: number;
  scored_datasets: number;
  unknown_datasets: number;
  active_checks: number;
  passing_checks: number;
  warning_checks: number;
  failing_checks: number;
  error_checks: number;
  unknown_checks: number;
  open_exceptions: number;
  importance_weight: number;
  slo_met: number;
  slo_at_risk: number;
  slo_breached: number;
  slo_unknown: number;
  slo_disabled: number;
}

export interface ScorecardSummary {
  score: number | null;
  slo_target: number | null;
  slo_status: ScorecardSloStatus;
  score_gap: number | null;
  total_datasets: number;
  scored_datasets: number;
  unknown_datasets: number;
  active_checks: number;
  passing_checks: number;
  warning_checks: number;
  failing_checks: number;
  error_checks: number;
  unknown_checks: number;
  open_exceptions: number;
  slo_met: number;
  slo_at_risk: number;
  slo_breached: number;
  slo_unknown: number;
  slo_disabled: number;
  worst_rollups: ScorecardRollup[];
  top_failing_datasets: ScorecardDataset[];
}

export interface Health {
  status: string;
  version: string;
  llm_enabled: boolean;
  llm_provider: string | null;
  llm_model: string | null;
  /**
   * Why AI features are off despite a configured API key (#266). Null when the
   * LLM is enabled AND when nothing is configured at all — a non-null value
   * means a key is set but unused. Names env vars only, never key material.
   */
  llm_disabled_reason: string | null;
}

// ---- SLA tracking (#102) ----
export type SLAScope = "dataset" | "check";
export type SLATargetType = "freshness" | "volume" | "check_success";
export type SLAWindow = "rolling_7d" | "rolling_30d";

export interface SLAEvaluation {
  id: number;
  evaluated_at: string;
  window_start: string;
  window_end: string;
  attainment: number; // 0..1
  budget_consumed: number; // 0..2 (clamped)
  good: number;
  bad: number;
  breached: boolean;
  mttr_seconds: number | null;
  mttd_seconds: number | null;
}

export interface Sla {
  id: number;
  name: string;
  scope: SLAScope;
  scope_id: number;
  target_type: SLATargetType;
  objective: number; // 0..1
  window: SLAWindow;
  enabled: boolean;
  created_at: string;
  scope_label: string;
  dataset_id: number | null;
  latest: SLAEvaluation | null;
}

export interface SlaDetail extends Sla {
  evaluations: SLAEvaluation[]; // oldest -> newest
}

export interface Reliability {
  total: number;
  breached: number;
  slas: Sla[];
}

// ---- workbench ----
export interface QueryRunResult {
  columns: string[];
  rows: unknown[][];
  row_count: number;
  truncated: boolean;
  elapsed_ms: number;
}

export interface SchemaTable {
  schema_name: string | null;
  table_name: string;
  kind: "table" | "view";
  columns: ColumnInfo[];
}

export interface Ddl {
  table_name: string;
  ddl: string;
  source: "database" | "synthesized";
}

export interface Suggestion {
  title: string;
  sql: string;
  rationale: string;
}

export interface SuggestResult {
  mode: "llm" | "heuristic";
  connection_id: number;
  suggestions: Suggestion[];
}

export interface ConnectionHealth {
  id: number;
  name: string;
  ok: boolean;
  message: string;
  latency_ms: number | null;
}

// ---- saved queries (team snippet library) ----
export interface SavedQuery {
  id: number;
  connection_id: number;
  dataset_id: number | null;
  name: string;
  description: string;
  sql: string;
  tags: string[];
  created_by_id: number | null;
  created_by: string | null;
  created_at: string;
  updated_at: string;
  last_run_at: string | null;
}

// ---- MCP ----
export interface McpServer {
  id: number;
  name: string;
  url: string;
  description: string;
  enabled: boolean;
  has_token: boolean;
  created_at: string;
}

// ---- notification rules / incident integrations (issues #27/#114) ----
export type NotifyChannel =
  | "slack"
  | "email"
  | "webhook"
  | "teams"
  | "pagerduty"
  | "jira"
  | "servicenow";

export interface NotificationRule {
  id: number;
  dataset_id: number | null; // null = all datasets
  dataset_name: string; // "" when dataset_id is null
  min_severity: Severity;
  channel: NotifyChannel;
  target: string; // webhook URL or comma-separated emails ("" = global Slack default); masked by the API for webhook/teams
  on_error_runs: boolean;
  dedupe_window_minutes?: number | null;
  escalation_delay_minutes?: number | null;
  max_escalation_level?: number | null;
  enabled: boolean;
  created_at: string;
}

// ---- incidents (issue #114) ----
export type IncidentStatus = "open" | "acknowledged" | "resolved";
export type IncidentSeverity = Severity;
export type IncidentExternalRefs = Record<string, unknown>;

export interface IncidentRecord {
  id: number;
  dataset_id: number;
  dataset_name: string;
  check_id: number;
  check_name: string;
  current_run_id: number | null;
  dedupe_key: string;
  title: string;
  severity: IncidentSeverity;
  status: IncidentStatus;
  failure_status: RunStatus;
  first_seen_at: string;
  last_seen_at: string;
  resolved_at: string | null;
  occurrence_count: number;
  last_notified_at: string | null;
  next_escalation_at: string | null;
  escalation_level: number;
  external_refs: IncidentExternalRefs;
  created_at: string;
  updated_at: string;
}

export interface IncidentEvent {
  id: number;
  incident_id: number;
  kind: string;
  detail: Record<string, unknown>;
  user: string | null;
  created_at: string;
}

export interface IncidentDetail extends IncidentRecord {
  events: IncidentEvent[];
}

// ---- public data status page (D9 / #179) — Mirrors backend/app/schemas.py ----
// A deliberate allowlist subset of incident/dataset state — no external_refs,
// dedupe_key, event detail, user names, or row-level data.
export type DataHealth = "operational" | "delayed" | "degraded" | "unknown";

export interface StatusDataset {
  id: number;
  name: string;
  health: DataHealth;
  open_incidents: number;
  last_incident_at: string | null;
}

export interface StatusUpdate {
  kind: string; // safe subset: opened | occurred | acknowledged | resolved | recovered
  title: string;
  dataset_name: string;
  severity: Severity;
  at: string;
}

export interface DataStatus {
  overall: DataHealth;
  operational: number;
  delayed: number;
  degraded: number;
  datasets: StatusDataset[];
  updates: StatusUpdate[];
  generated_at: string;
}

// ---- ad-hoc dashboards ----
export type VizType = "number" | "bar" | "line" | "area" | "pie" | "table";

export interface PanelViz {
  type: VizType;
  x: string | null;
  y: string | null;
}

export interface Panel {
  title: string;
  description: string;
  sql: string;
  viz: PanelViz;
  columns: string[];
  rows: unknown[][];
  error: string | null;
  elapsed_ms: number;
}

export interface AdhocDashboardMeta {
  id: number;
  dataset_id: number;
  title: string;
  focus: string;
  origin: "llm" | "heuristic";
  created_at: string;
  last_refreshed_at: string | null;
  panel_count: number;
}

export interface AdhocDashboard extends AdhocDashboardMeta {
  panels: Panel[];
}

// --- DDL & lineage (issue #51) ---
export type LineageHealth = "pass" | "warn" | "fail" | "unknown";

export interface ColumnLineageNode {
  id: string;
  table_id: string;
  column: string;
  dtype: string;
  nullable: boolean;
  dataset_id: number | null;
}

export interface LineageNode {
  id: string; // lowercased "schema.table" when schema_name is set, else "table"
  schema_name: string | null;
  table_name: string;
  kind: "table" | "view";
  dataset_id: number | null; // null = external / unregistered node
  health: LineageHealth;
  failing_checks: number;
  open_exceptions: number;
  owner: string;
  importance: string;
  columns: ColumnLineageNode[];
}

export interface LineageEdge {
  source: string; // upstream node id — data flows source -> target
  target: string; // the view selecting from source
}

export interface ColumnLineageEdge {
  source: string;
  target: string;
  kind: "direct" | "derived" | "aggregate" | "unresolved";
  expression: string | null;
}

export interface LineageGraph {
  nodes: LineageNode[];
  edges: LineageEdge[];
  column_edges: ColumnLineageEdge[];
  parse_errors: number; // view definitions that could not be parsed
  qualify_errors: number; // view column lineage could not be resolved
  truncated: boolean; // graph capped at 300 nodes
}

export interface DatasetDdl {
  dataset_id: number;
  ddl: string;
  source: "database" | "synthesized";
  kind: "table" | "view";
}

// ---- assistant chat ----
export type ChatStep =
  | { type: "text"; content: string }
  | { type: "sql"; sql: string; purpose: string }
  | { type: "result"; content: string; error: boolean }
  | { type: "tool"; name: string; content: Record<string, unknown> }
  | {
      type: "chart";
      title: string;
      sql: string;
      viz: PanelViz;
      columns: string[];
      rows: unknown[][];
      elapsed_ms: number;
    }
  | { type: "error"; content: string };

export interface ChatMessage {
  id: number;
  role: "user" | "assistant";
  content: string;
  steps: ChatStep[];
  created_at: string;
}

export interface ChatSession {
  id: number;
  title: string;
  model: string;
  created_at: string;
  updated_at: string;
  message_count: number;
}

export interface ChatSessionDetail extends ChatSession {
  messages: ChatMessage[];
}

// server -> client WebSocket events
export type ChatWsEvent =
  | { type: "session"; session: Omit<ChatSession, "message_count">; messages: ChatMessage[] }
  | { type: "message_saved"; message: ChatMessage }
  | { type: "status"; state: "thinking" | "tool"; tool?: string; detail?: string }
  | { type: "step"; step: ChatStep }
  | { type: "assistant_message"; message: ChatMessage }
  | { type: "error"; detail: string }
  | { type: "done" };

// --- exceptions paged envelope (issue #57) ---
// GET /exceptions returns this envelope; metric/exceptions dashboard widgets read
// `total` (the count) and `items` (the rows) from it with their stored params, so
// a widget's number is always identical to the triage queue's for the same filters.
// (ExceptionPage is declared once, above with the exceptions types — a second
// identical declaration merged silently and would drift on a one-sided edit.)

// ---- audit log (issue #30) ----
export interface AuditEntry {
  id: number;
  user_id: number | null;
  user: string | null; // resolved display name; null = system/anonymous
  action: string;
  entity_type: string;
  entity_id: number | null;
  detail: Record<string, unknown>;
  request_id: string;
  client_ip: string;
  created_at: string;
}

export interface AuditPage {
  items: AuditEntry[];
  total: number;
  limit: number;
  offset: number;
}

// --- custom dashboards (issues #67/#68) ---
// This Widget union mirrors backend/app/schemas.py (the authoritative contract).
export type Visibility = "private" | "team";
export type WidgetSpan = 1 | 2;
export type WidgetType =
  | "metric"
  | "exceptions"
  | "checks"
  | "sql"
  | "note"
  | "status_matrix"
  | "trend";

// `params` keys mirror the GET /exceptions query contract (#57); values are strings.
export type WidgetParams = Record<string, string>;

export interface WidgetBase {
  id: string; // client-generated uuid
  title: string;
  span: WidgetSpan;
}

export interface MetricWidget extends WidgetBase {
  type: "metric";
  config: { params: WidgetParams; warn_at: number | null; danger_at: number | null };
}

export interface ExceptionsWidget extends WidgetBase {
  type: "exceptions";
  config: { params: WidgetParams; limit: number }; // limit clamped 1..10
}

export interface ChecksWidget extends WidgetBase {
  type: "checks";
  config: { dataset_ids: number[]; only_failing: boolean }; // dataset_ids capped at 20
}

// Server-executed snapshot — written ONLY by POST /dashboards/custom/{id}/refresh.
export interface WidgetSnapshot {
  columns: string[];
  rows: unknown[][];
  refreshed_at: string; // UTC; the UI labels freshness
  error: string | null;
  elapsed_ms: number;
}

export interface SqlWidget extends WidgetBase {
  type: "sql";
  config: { connection_id: number; sql: string; viz: PanelViz };
  snapshot?: WidgetSnapshot | null;
}

export interface NoteWidget extends WidgetBase {
  type: "note";
  config: { markdown: string };
}

// Checks (possibly across datasets/connections) × recent UTC days, ✓/✗ per day.
// Resolved live through GET /insights/check-matrix (#69); cap 25 checks.
export interface StatusMatrixWidget extends WidgetBase {
  type: "status_matrix";
  config: { check_ids: number[]; days: 7 | 14 | 30 };
}

// New-exceptions-per-day for an exceptions filter, via GET /insights/exception-series.
export interface TrendWidget extends WidgetBase {
  type: "trend";
  config: { params: WidgetParams; days: number };
}

export type Widget =
  | MetricWidget
  | ExceptionsWidget
  | ChecksWidget
  | SqlWidget
  | NoteWidget
  | StatusMatrixWidget
  | TrendWidget;

export interface DashboardLayout {
  version: 1;
  widgets: Widget[];
}

// ---- insights API (#69): curated app-metadata aggregates ----
// One UTC day for one check. `status` is the WORST run status that day
// (precedence error > fail > warn > pass); null = no run that day.
export interface CheckMatrixCell {
  status: RunStatus | null;
  runs: number;
}

export interface CheckMatrixRow {
  check_id: number;
  check_name: string;
  dataset_id: number; // for the "open this check's dataset" row link
  dataset_name: string;
  connection_name: string;
  severity: string;
  cells: CheckMatrixCell[]; // parallel to CheckMatrixOut.columns
}

export interface CheckMatrixOut {
  columns: string[]; // ISO dates, oldest -> newest, UTC days
  rows: CheckMatrixRow[];
}

export interface SeriesPoint {
  t: string; // ISO date (UTC day)
  value: number;
}

export interface ExceptionSeriesOut {
  points: SeriesPoint[]; // one per UTC day, oldest -> newest
  total: number;
}

export interface CustomDashboardMeta {
  id: number;
  name: string;
  description: string;
  owner_id: number;
  owner_name: string;
  owner_active: boolean;
  visibility: Visibility;
  widget_count: number;
  created_at: string;
  updated_at: string;
}

export interface CustomDashboard extends CustomDashboardMeta {
  layout: DashboardLayout;
  can_edit: boolean;
}

// ---- global search (issue #43) ----
export interface SearchHit {
  type: "dataset" | "check" | "connection" | "saved_query";
  id: number;
  title: string;
  subtitle: string;
  url: string;
}

export interface SearchOut {
  hits: SearchHit[];
}

// ---- in-app documentation browser ----
export interface DocSummary {
  slug: string;
  title: string;
  size_bytes: number;
  updated_at: string;
}

export interface DocContent extends DocSummary {
  markdown: string;
}

// --- built-in data catalog ---
export interface CatalogTablePreview {
  table_name: string;
  importance: string;
  pii: boolean;
  freshness_sla_hours: number | null;
}

export interface CatalogEntry {
  key: string;
  title: string;
  description: string;
  domain: string;
  source_system: string;
  engine: string;
  tags: string[];
  connected: boolean;
  connection_id: number | null;
  table_count: number;
  check_count: number;
  has_contract: boolean;
  pii: boolean;
  owner: string;
  importance: string;
  tables: CatalogTablePreview[];
}

export interface ApiToken {
  id: number; name: string; role: "viewer" | "editor"; connection_scope: number[] | null;
  created_by_id: number | null; created_at: string; last_used_at: string | null;
  expires_at: string; revoked_at: string | null;
}
export interface ApiTokenCreated extends ApiToken { token: string }

// ---- operations analytics (#248) — mirrors schemas.Ops*Out ----
/** MTTA/MTTR. `count` = incidents opened in the window; `measured` = those that
 *  contribute (acknowledged for MTTA, resolved for MTTR). null mean/median means
 *  nothing to measure — render "—", never 0. */
export interface OpsTiming {
  count: number;
  measured: number;
  mean_seconds: number | null;
  median_seconds: number | null;
  definition: string;
}
export interface OpsActionRate {
  total: number;
  actioned: number;
  rate: number | null;
  definition: string;
}
export interface OpsDowntimeDataset {
  dataset_id: number;
  name: string;
  minutes: number;
}
export interface OpsDowntime {
  total_minutes: number;
  top: OpsDowntimeDataset[];
  definition: string;
}
export interface OpsFunnel {
  created: number;
  triaged: number;
  suppressed: number;
  resolved: number;
  still_open: number;
  triaged_pct: number | null;
  suppressed_pct: number | null;
  resolved_pct: number | null;
  still_open_pct: number | null;
  definition: string;
}
export interface OpsHygieneItem {
  check_id: number;
  check_name: string;
  dataset_id: number;
  dataset_name: string;
  value: number;
}
export interface OpsHygiene {
  never_failed: OpsHygieneItem[];
  untriaged: OpsHygieneItem[];
  noisy: OpsHygieneItem[];
  definitions: Record<string, string>;
}
export interface OpsDailyPoint {
  day: string;
  incidents_opened: number;
  incidents_resolved: number;
  exceptions_created: number;
  downtime_minutes: number;
}
export interface OpsSummary {
  days: number;
  window_start: string;
  window_end: string;
  window_label: string;
  domain: string | null;
  team: string | null;
  mtta: OpsTiming;
  mttr: OpsTiming;
  action_rate: OpsActionRate;
  downtime: OpsDowntime;
  funnel: OpsFunnel;
  hygiene: OpsHygiene;
  daily: OpsDailyPoint[];
}

// --- checks-as-code (#238; format: docs/checks-as-code-format.md) ---
export interface BundleCheck {
  name: string; type: string; column?: string | null; params?: Record<string, unknown>;
  severity?: Severity; schedule_kind?: "interval" | "cron" | null; schedule_expr?: string | null;
  status?: "proposed" | "active" | "disabled"; rationale?: string | null;
}
export interface BundleDataset { connection: string; schema?: string | null; table: string; checks: BundleCheck[] }
export interface Bundle { version: 1; datasets: BundleDataset[] }
export interface PlanError { path: string; message: string }
export interface PlanFieldChange { before: unknown; after: unknown }
export interface PlanAction {
  dataset: string; name: string; check_id: number | null; check_type: string; column: string | null;
  rename: boolean; previous_name: string | null; changes: Record<string, PlanFieldChange>;
}
export interface PlanSummary { creates: number; updates: number; deletes: number }
export interface PlanOut {
  plan_hash: string; prune: boolean; creates: PlanAction[]; updates: PlanAction[];
  deletes: PlanAction[]; errors: PlanError[]; summary: PlanSummary;
}
export interface ApplyResultOut { applied: PlanSummary; plan_hash: string }

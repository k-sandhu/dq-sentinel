"""Pydantic request/response schemas. Mirror changes into frontend/src/api/types.ts."""

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, ValidationError, field_validator

Role = Literal["viewer", "editor", "admin"]
Severity = Literal["info", "warn", "error"]
CheckStatus = Literal["proposed", "active", "disabled", "archived"]
RunStatus = Literal["pass", "warn", "fail", "error"]
ExceptionStatus = Literal["open", "acknowledged", "expected", "resolved", "muted"]
IncidentStatus = Literal["open", "acknowledged", "resolved"]
ContractStatus = Literal["draft", "active", "deprecated"]
ContractConformanceStatus = Literal["pass", "breached", "unknown"]

# Shared pagination guard rail for the list endpoints (#274). A raw `offset`
# reaches the driver as invalid SQL on a negative value (an unhandled 500), and
# an unbounded one asks the DB to walk past rows it will then throw away. List
# endpoints declare `offset` as ``Query(default=0, ge=0, le=MAX_OFFSET)`` so a
# malformed page is a 422 at the edge. Deliberately generous — 2000 pages at the
# default page size — because it is a runaway guard, not a product limit; bulk
# readers should use the capped exports, not deep paging.
MAX_OFFSET = 100_000


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---- auth / users ----
class LoginIn(BaseModel):
    email: EmailStr
    password: str


class UserOut(ORMModel):
    id: int
    email: str
    name: str
    role: Role
    is_active: bool
    created_at: datetime


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class ApiTokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    role: Literal["viewer", "editor"] = "viewer"
    connection_scope: list[Annotated[int, Field(strict=True, gt=0)]] = Field(min_length=1)
    expires_in_days: int = Field(default=400, ge=1, le=400)


class ApiTokenOut(ORMModel):
    id: int
    name: str
    role: Literal["viewer", "editor"]
    connection_scope: list[int] | None
    created_by_id: int | None
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime
    revoked_at: datetime | None


class ApiTokenCreatedOut(ApiTokenOut):
    token: str


class AssigneeOut(ORMModel):
    """Minimal active-user shape for the triage assignee picker (#56).

    Any authenticated user may list these; deliberately omits role/is_active so
    a non-admin assignee dropdown doesn't leak authorization state.
    """

    id: int
    name: str
    email: str


class UserCreate(BaseModel):
    email: EmailStr
    name: str = ""
    password: str = Field(min_length=8)
    role: Role = "viewer"


class UserUpdate(BaseModel):
    name: str | None = None
    password: str | None = Field(default=None, min_length=8)
    role: Role | None = None
    is_active: bool | None = None


# ---- per-connection grants (#26 PR2 / #159) ----
GrantRole = Literal["viewer", "editor"]


class GrantIn(BaseModel):
    connection_id: int
    role: GrantRole = "viewer"


class GrantOut(ORMModel):
    id: int
    user_id: int
    connection_id: int
    connection_name: str = ""
    role: GrantRole
    created_at: datetime


# ---- connections ----
class ConnectionIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    dsn: str = Field(description="SQLAlchemy URL, e.g. sqlite:///C:/data/shop.sqlite")


class ConnectionOut(ORMModel):
    id: int
    name: str
    kind: str
    dsn_masked: str = ""
    created_at: datetime
    dataset_count: int = 0


class ConnectionTestOut(BaseModel):
    ok: bool
    message: str
    table_count: int | None = None


class EngineInfo(BaseModel):
    """A supported source-engine kind + driver availability (GET /connections/engines)."""

    kind: str
    label: str
    dsn_example: str
    driver_installed: bool
    install_extra: str | None = None
    notes: str | None = None


class TableInfo(BaseModel):
    schema_name: str | None = None
    table_name: str
    kind: Literal["table", "view"] = "table"
    registered_dataset_id: int | None = None


class ColumnInfo(BaseModel):
    name: str
    dtype: str
    nullable: bool = True


# ---- datasets ----
class DatasetRegisterIn(BaseModel):
    connection_id: int
    tables: list[TableInfo]


class DatasetOut(ORMModel):
    id: int
    connection_id: int
    connection_name: str = ""
    schema_name: str | None
    table_name: str
    display_name: str
    row_count: int | None
    last_profiled_at: datetime | None
    created_at: datetime
    active_checks: int = 0
    open_exceptions: int = 0
    # The data-quality verdict. Unchanged on purpose: `error` still folds into
    # `fail` here, because these four values are keyed off by the datasets health
    # filter, the lineage overlay and StatusPage's tone map. The operational half
    # lives in `monitoring` below (#262).
    health: str | None = None  # pass | warn | fail | unknown
    # Is the monitoring itself working? ok | degraded | broken | unknown. A check
    # that ERRORED never evaluated the data and writes zero exceptions, so an
    # all-errored dataset used to read "fail - 0 open exceptions" with nothing to
    # triage. These say whether a red dataset needs TRIAGE or REPAIR, and point at
    # the errored run (which carries the full error + remedy link).
    monitoring: str = "unknown"
    failing_checks: int = 0
    errored_checks: int = 0
    last_error: str | None = None  # redacted (core/errors.py) — raw text on the run
    last_error_run_id: int | None = None
    importance: str | None = None  # from table knowledge
    owner: str | None = None
    domain: str | None = None
    team: str | None = None
    slo_target_score: float | None = None
    slo_window_days: int | None = None
    slo_enabled: bool = True


class PreviewOut(BaseModel):
    columns: list[str]
    rows: list[list[Any]]
    total_rows: int | None = None


# ---- profiles ----
class TopValue(BaseModel):
    value: Any
    count: int


class ColumnProfileOut(BaseModel):
    name: str
    dtype: str
    kind: Literal["numeric", "temporal", "string", "boolean", "other"]
    null_count: int
    null_pct: float
    distinct_count: int
    distinct_pct: float
    min: Any = None
    max: Any = None
    mean: float | None = None
    stddev: float | None = None
    quantiles: dict[str, float] = {}
    min_len: int | None = None
    avg_len: float | None = None
    max_len: int | None = None
    patterns: dict[str, float] = {}
    top_values: list[TopValue] = []
    sample_values: list[Any] = []


class ProfileOut(BaseModel):
    id: int
    dataset_id: int
    created_at: datetime
    row_count: int
    sampled_rows: int
    columns: list[ColumnProfileOut]
    table_facts: dict[str, Any] = {}


# ---- schema history (#101) ----
class SchemaColumnOut(BaseModel):
    name: str
    dtype: str
    nullable: bool
    ordinal: int


class SchemaChangeSummary(BaseModel):
    added: list[str] = []
    removed: list[str] = []
    type_changed: int = 0
    nullability_changed: int = 0
    reordered: bool = False


class SchemaSnapshotOut(BaseModel):
    id: int
    dataset_id: int
    captured_at: datetime
    source: str
    is_baseline: bool
    baseline_scope: str = "manual"
    fingerprint: str
    columns: list[SchemaColumnOut]
    change_summary: SchemaChangeSummary | None = None  # vs the chronologically previous snapshot


class SchemaHistoryOut(BaseModel):
    dataset_id: int
    pinned_baseline_id: int | None = None
    snapshots: list[SchemaSnapshotOut]  # newest first


# ---- scorecard history (#119) ----
ScorecardGrain = Literal["global", "domain", "team", "owner", "importance", "dataset"]


class ScorecardHistoryPoint(ORMModel):
    grain: ScorecardGrain
    key: str
    label: str
    snapshot_date: date
    score: float | None = None
    slo_target: float | None = None
    slo_status: str
    dataset_count: int
    active_check_count: int
    open_exception_count: int
    breached_dataset_count: int
    detail: dict[str, Any] = {}
    created_at: datetime


class ScorecardHistoryOut(BaseModel):
    grain: ScorecardGrain
    key: str | None = None
    days: int
    sparse: bool = True  # missing days are omitted; clients should render gaps
    points: list[ScorecardHistoryPoint] = []  # oldest first, then key for multi-series requests


# ---- SLA tracking (#102) ----
SLAScope = Literal["dataset", "check"]
SLATargetType = Literal["freshness", "volume", "check_success"]
SLAWindow = Literal["rolling_7d", "rolling_30d"]


class SLAIn(BaseModel):
    name: str = ""
    scope: SLAScope = "dataset"
    scope_id: int
    target_type: SLATargetType = "check_success"
    objective: float = Field(0.99, gt=0, le=1)
    window: SLAWindow = "rolling_30d"
    enabled: bool = True


class SLAUpdate(BaseModel):
    name: str | None = None
    target_type: SLATargetType | None = None
    objective: float | None = Field(default=None, gt=0, le=1)
    window: SLAWindow | None = None
    enabled: bool | None = None


class SLAEvaluationOut(ORMModel):
    id: int
    evaluated_at: datetime
    window_start: datetime
    window_end: datetime
    attainment: float
    budget_consumed: float
    good: int
    bad: int
    breached: bool
    mttr_seconds: int | None = None
    mttd_seconds: int | None = None


class SLAOut(BaseModel):
    id: int
    name: str
    scope: SLAScope
    scope_id: int
    target_type: SLATargetType
    objective: float
    window: SLAWindow
    enabled: bool
    created_at: datetime
    scope_label: str = ""  # dataset/check display name
    dataset_id: int | None = None  # the dataset this SLA rolls up to
    latest: SLAEvaluationOut | None = None  # most recent rollup


class SLADetailOut(SLAOut):
    evaluations: list[SLAEvaluationOut] = []  # recent rollups, oldest→newest (burn-down)


class ReliabilityOut(BaseModel):
    total: int
    breached: int
    slas: list[SLAOut]


# ---- scorecards (#118) ----
ScorecardSloStatus = Literal["met", "at_risk", "breached", "unknown", "disabled"]
ScorecardSloTargetSource = Literal["explicit", "importance_default", "disabled"]
ScorecardDimension = Literal["domain", "team", "owner", "importance"]


class ScorecardDatasetOut(BaseModel):
    dataset_id: int
    table_name: str
    display_name: str
    schema_name: str | None = None
    domain: str = ""
    team: str = ""
    owner: str = ""
    importance: Literal["low", "medium", "high", "critical"] = "medium"
    score: float | None = None
    base_score: float | None = None
    exception_penalty: float = 0.0
    slo_target: float | None = None
    slo_target_source: ScorecardSloTargetSource = "importance_default"
    slo_status: ScorecardSloStatus = "unknown"
    score_gap: float | None = None
    active_checks: int = 0
    passing_checks: int = 0
    warning_checks: int = 0
    failing_checks: int = 0
    error_checks: int = 0
    unknown_checks: int = 0
    open_exceptions: int = 0
    score_drivers: dict[str, Any] = Field(default_factory=dict)


class ScorecardDatasetPageOut(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[ScorecardDatasetOut]


class ScorecardRollupOut(BaseModel):
    dimension: str
    key: str
    label: str
    score: float | None = None
    slo_target: float | None = None
    slo_status: ScorecardSloStatus = "unknown"
    score_gap: float | None = None
    total_datasets: int = 0
    scored_datasets: int = 0
    unknown_datasets: int = 0
    active_checks: int = 0
    passing_checks: int = 0
    warning_checks: int = 0
    failing_checks: int = 0
    error_checks: int = 0
    unknown_checks: int = 0
    open_exceptions: int = 0
    importance_weight: float = 0.0
    slo_met: int = 0
    slo_at_risk: int = 0
    slo_breached: int = 0
    slo_unknown: int = 0
    slo_disabled: int = 0


class ScorecardSummaryOut(BaseModel):
    score: float | None = None
    slo_target: float | None = None
    slo_status: ScorecardSloStatus = "unknown"
    score_gap: float | None = None
    total_datasets: int = 0
    scored_datasets: int = 0
    unknown_datasets: int = 0
    active_checks: int = 0
    passing_checks: int = 0
    warning_checks: int = 0
    failing_checks: int = 0
    error_checks: int = 0
    unknown_checks: int = 0
    open_exceptions: int = 0
    slo_met: int = 0
    slo_at_risk: int = 0
    slo_breached: int = 0
    slo_unknown: int = 0
    slo_disabled: int = 0
    worst_rollups: list[ScorecardRollupOut] = Field(default_factory=list)
    top_failing_datasets: list[ScorecardDatasetOut] = Field(default_factory=list)


# ---- knowledge ----
class MaintenanceWindow(BaseModel):
    """Recurring load window (#61); see core/windows.py for semantics."""

    days: list[int] = Field(min_length=1, max_length=7)
    start: str
    end: str
    tz: str = "UTC"

    @field_validator("days")
    @classmethod
    def _days(cls, v: list[int]) -> list[int]:
        if any(d < 0 or d > 6 for d in v):
            raise ValueError("days must be weekday numbers 0 (Monday) to 6 (Sunday)")
        return sorted(set(v))

    @field_validator("start", "end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        from app.core.windows import parse_hhmm

        try:
            parse_hhmm(v)
        except ValueError as exc:
            raise ValueError(f"time must be HH:MM (00:00-23:59), got {v!r}") from exc
        return v

    @field_validator("tz")
    @classmethod
    def _tz(cls, v: str) -> str:
        from app.core.windows import valid_tz

        if not valid_tz(v):
            raise ValueError(f"unknown IANA timezone {v!r}")
        return v


class PiiSuggestion(BaseModel):
    """A profile-time PII classification suggestion (#245). Evidence is counts and
    categories only — never a sampled value. Only ``pii_columns`` is enforced."""

    column: str
    category: str = "other"
    score: float = Field(ge=0, le=1)
    reasons: list[str] = []
    status: Literal["suggested", "accepted", "dismissed"] = "suggested"


class PiiDecisionIn(BaseModel):
    column: str = Field(min_length=1, max_length=255)


class KnowledgeIn(BaseModel):
    business_context: str = ""
    known_issues: str = ""
    importance: Literal["low", "medium", "high", "critical"] = "medium"
    owner: str = ""
    domain: str = ""
    team: str = ""
    freshness_sla_hours: int | None = None
    slo_target_score: float | None = Field(default=None, ge=0, le=100)
    slo_window_days: int | None = Field(default=None, gt=0)
    slo_enabled: bool = True
    pii_columns: list[str] = []
    # Tables this one is loaded from (#32) — "table" or "schema.table". Covers physical
    # tables whose lineage can't be derived from a view definition; the RCA agent is
    # told to investigate them. Future target for OpenLineage ingestion.
    upstream_tables: list[str] = Field(default_factory=list, max_length=50)
    notes: str = ""
    maintenance_windows: list[MaintenanceWindow] = Field(default_factory=list, max_length=50)
    # None = "leave the stored suggestions alone". A stale form must never wipe the
    # suggestions a fresh profile just computed (put_knowledge pops None).
    pii_suggestions: list[PiiSuggestion] | None = None

    @field_validator("upstream_tables", mode="before")
    @classmethod
    def _clean_upstream_tables(cls, v: Any) -> Any:
        if v is None:
            return []
        if not isinstance(v, list):
            return v
        out: list[str] = []
        for item in v:
            name = str(item).strip() if item is not None else ""
            if name and name.lower() not in {o.lower() for o in out}:
                out.append(name[:255])
        return out


class KnowledgeOut(KnowledgeIn):
    model_config = ConfigDict(from_attributes=True)
    dataset_id: int
    updated_at: datetime | None = None
    pii_suggestions: list[PiiSuggestion] = []

    @field_validator("pii_suggestions", mode="before")
    @classmethod
    def _none_is_empty(cls, v: Any) -> Any:
        return v or []

    @field_validator("maintenance_windows", mode="before")
    @classmethod
    def _null_windows(cls, v):
        return v or []  # rows predating 0018 hold NULL


# ---- checks ----
class CheckIn(BaseModel):
    dataset_id: int
    name: str = ""
    check_type: str
    column_name: str | None = None
    params: dict[str, Any] = {}
    severity: Severity = "error"
    rationale: str = ""
    schedule_kind: Literal["interval", "cron"] | None = "interval"
    schedule_expr: str | None = "1440"
    status: CheckStatus = "active"


class CheckUpdate(BaseModel):
    name: str | None = None
    column_name: str | None = None
    params: dict[str, Any] | None = None
    severity: Severity | None = None
    rationale: str | None = None
    schedule_kind: Literal["interval", "cron"] | None = None
    schedule_expr: str | None = None
    status: CheckStatus | None = None


class CheckOut(ORMModel):
    id: int
    dataset_id: int
    dataset_name: str = ""
    name: str
    check_type: str
    column_name: str | None
    params: dict[str, Any]
    severity: Severity
    status: CheckStatus
    origin: str
    rationale: str
    schedule_kind: str | None
    schedule_expr: str | None
    next_run_at: datetime | None
    last_run_at: datetime | None
    last_status: str | None
    created_at: datetime
    # Noise controls (#61): outcome flipped >= 3 times in the last 10 runs
    # (core/flakiness.py). Only computed by the checks list/get endpoints.
    flaky: bool = False


class CheckVersionOut(ORMModel):
    id: int
    check_id: int
    version: int
    name: str
    check_type: str
    column_name: str | None
    params: dict[str, Any]
    severity: Severity
    rationale: str
    schedule_kind: str | None
    schedule_expr: str | None
    change_note: str
    created_by: str | None = None  # display name, joined
    created_at: datetime
    is_current: bool = False  # highest version == the live check definition


class CheckRestoreIn(BaseModel):
    version: int


# ---- monitor packs (issue #115) ----
MonitorKind = Literal["freshness", "volume", "schema", "drift"]


class MonitorPackUpdate(BaseModel):
    enabled: bool | None = None
    config: dict[str, Any] | None = None


class MonitorPackSkipped(BaseModel):
    kind: MonitorKind | str
    column_name: str | None = None
    code: str = ""
    reason: str


class MonitorPackReconciliationOut(BaseModel):
    status: str
    profile_id: int | None = None
    created: int = 0
    updated: int = 0
    disabled: int = 0
    skipped: list[MonitorPackSkipped] = []
    message: str = ""


class MonitorPackOut(ORMModel):
    id: int
    dataset_id: int
    enabled: bool
    config: dict[str, Any]
    status: str
    last_error: str
    created_at: datetime
    updated_at: datetime
    last_reconciled_at: datetime | None
    reconciliation: MonitorPackReconciliationOut | None = None
    managed_checks: list[CheckOut] = []


class GenerateChecksIn(BaseModel):
    dataset_id: int
    use_llm: bool = True  # falls back to heuristics when LLM unavailable
    explore: bool = False  # run the progressive exploration agent first (LLM only)


class GenerateChecksOut(BaseModel):
    created: int
    skipped_duplicates: int
    mode: Literal["llm", "heuristic"]
    explored: bool = False
    checks: list[CheckOut]


class CheckBulkTransitionIn(BaseModel):
    """Bulk activate/dismiss for PROPOSED checks (review remediation on the
    proposal-wall PR): the transition is conditional on each row still being
    status='proposed' server-side, so concurrent editors can't be clobbered."""

    ids: Annotated[list[int], Field(min_length=1, max_length=500)]
    action: Literal["activate", "dismiss"]


class CheckBulkTransitionOut(BaseModel):
    # id -> activated | dismissed | skipped_not_proposed | not_found
    outcomes: dict[int, str]
    activated: int = 0
    dismissed: int = 0
    skipped_not_proposed: int = 0
    not_found: int = 0


class CheckTypeInfo(BaseModel):
    key: str
    label: str
    description: str
    needs_column: bool
    params: list[dict[str, Any]]


# ---- data contracts (#105) ----
class DataContractCreate(BaseModel):
    name: str = Field(default="", max_length=255)
    version: str = Field(default="0.1.0", min_length=1, max_length=50)
    status: ContractStatus = "draft"
    spec: dict[str, Any] | None = None


class DataContractUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    version: str | None = Field(default=None, min_length=1, max_length=50)
    status: ContractStatus | None = None
    spec: dict[str, Any] | None = None


class DataContractOut(ORMModel):
    id: int
    dataset_id: int
    name: str
    version: str
    status: ContractStatus
    spec: dict[str, Any]
    created_by_id: int | None
    created_at: datetime
    activated_at: datetime | None
    version_count: int = 0


class DataContractVersionOut(ORMModel):
    id: int
    contract_id: int
    version: str
    spec: dict[str, Any]
    created_by_id: int | None
    created_at: datetime


class DataContractImportIn(BaseModel):
    yaml: str = Field(min_length=1)
    activate: bool = False


class DataContractExportOut(BaseModel):
    format: Literal["odcs"] = "odcs"
    yaml: str


class DataContractApplyOut(BaseModel):
    contract: DataContractOut
    created_checks: list[CheckOut] = Field(default_factory=list)
    updated_checks: list[CheckOut] = Field(default_factory=list)
    schema_pinned: bool = False


class ContractClauseConformance(BaseModel):
    clause_id: str
    kind: Literal["schema", "freshness", "volume", "quality"]
    label: str
    status: ContractConformanceStatus
    check_id: int | None = None
    check_status: RunStatus | None = None
    detail: str = ""
    expected: dict[str, Any] = Field(default_factory=dict)
    observed: dict[str, Any] = Field(default_factory=dict)


class DataContractConformanceOut(BaseModel):
    contract_id: int
    dataset_id: int
    status: ContractConformanceStatus
    clauses: list[ContractClauseConformance] = Field(default_factory=list)
    generated_at: datetime


class DataContractDiffOut(BaseModel):
    contract_id: int
    from_version_id: int
    to_version_id: int
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)
    changed: list[str] = Field(default_factory=list)


# ---- runs ----
class RunOut(ORMModel):
    id: int
    check_id: int
    check_name: str = ""
    check_type: str = ""
    dataset_id: int
    dataset_name: str = ""
    started_at: datetime
    finished_at: datetime | None
    status: RunStatus
    violation_count: int
    rows_evaluated: int | None
    metrics: dict[str, Any]
    error_message: str
    triggered_by: str
    exception_count: int = 0


# ---- incidents (issues #112 / #110) ----
class IncidentEventOut(ORMModel):
    id: int
    incident_id: int
    kind: str
    detail: dict[str, Any]
    user: str | None = None
    created_at: datetime


class IncidentOut(ORMModel):
    id: int
    dataset_id: int
    dataset_name: str = ""
    check_id: int
    check_name: str = ""
    current_run_id: int | None
    dedupe_key: str
    title: str
    severity: Severity
    status: IncidentStatus
    failure_status: RunStatus
    first_seen_at: datetime
    last_seen_at: datetime
    resolved_at: datetime | None
    occurrence_count: int
    last_notified_at: datetime | None
    next_escalation_at: datetime | None
    escalation_level: int
    external_refs: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class IncidentDetailOut(IncidentOut):
    events: list[IncidentEventOut] = []


# ---- public data-status page (D9 / #179) ----
# A deliberate ALLOWLIST subset for a viewer-safe, stakeholder-facing status page.
# NOT a filtered IncidentOut: it never carries external_refs, dedupe_key, event
# `detail` blobs, assignee/user names, or any row-level data. Public health
# vocabulary (operational/delayed/degraded) maps from the app's pass/warn/fail.
DataHealth = Literal["operational", "delayed", "degraded", "unknown"]


class StatusDatasetOut(BaseModel):
    id: int
    name: str
    health: DataHealth
    open_incidents: int
    last_incident_at: datetime | None = None


class StatusUpdateOut(BaseModel):
    kind: str  # safe subset only: opened | occurred | acknowledged | resolved | recovered
    title: str  # incident title (check + dataset; carries no row samples)
    dataset_name: str
    severity: Severity
    at: datetime


class DataStatusOut(BaseModel):
    overall: DataHealth
    operational: int
    delayed: int
    degraded: int
    datasets: list[StatusDatasetOut]
    updates: list[StatusUpdateOut]
    generated_at: datetime


class IncidentActionIn(BaseModel):
    note: str = Field(default="", max_length=2_000)


# ---- exceptions (workbench: #55 identity, #56 triage workflow, #57 API v2) ----
class ExceptionOut(ORMModel):
    id: int
    run_id: int
    check_id: int
    check_name: str = ""
    check_type: str = ""
    check_severity: Severity = "error"  # denormalized from the check for the triage table
    column_name: str | None = None
    dataset_id: int
    dataset_name: str = ""
    row_data: dict[str, Any]
    reason: str
    outlier_score: float | None
    status: ExceptionStatus
    note: str
    marked_by: str | None = None
    marked_at: datetime | None
    created_at: datetime
    # --- identity & recurrence (#55) ---
    fingerprint: str | None = None
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    last_run_id: int | None = None
    occurrence_count: int = 1
    version: int = 1  # optimistic-concurrency token for triage (#156)
    # --- triage workflow (#56) ---
    assigned_to_id: int | None = None
    assigned_to: str | None = None  # resolved display name ("(inactive)" suffix when deactivated)
    # Set only on POST /exceptions/triage responses (#212): the row's status immediately
    # BEFORE that request, read under the row lock. Lets the UI offer an Undo that
    # re-applies the true prior state (not a possibly stale client-side copy).
    previous_status: ExceptionStatus | None = None
    snoozed_until: datetime | None = None  # muted until then, then lapses to open (#61)


class TriageIn(BaseModel):
    # Bulk cap (#56): bounds transaction size, payload, and event-write amplification.
    ids: list[int] = Field(max_length=1000)
    status: ExceptionStatus | None = None  # optional: comment/assign without a status change
    note: str = ""
    assigned_to_id: int | None = None
    clear_assignee: bool = False
    # Optimistic concurrency (#156): id -> version the client last read. When
    # present, triage 409s if any listed row changed underneath the client.
    expected_versions: dict[int, int] | None = None
    # Noise controls (#61): with status="muted", mute only for this many hours
    # (cap 30 days) — the record lapses back to open afterwards.
    snooze_hours: int | None = Field(default=None, ge=1, le=720)


class ExceptionEventOut(ORMModel):
    id: int
    exception_id: int
    kind: str  # status | comment | assign | system
    from_status: str = ""
    to_status: str = ""
    comment: str = ""
    user: str | None = None  # resolved display name; None = system action
    created_at: datetime


class CommentIn(BaseModel):
    comment: str = Field(min_length=1)
    expected_version: int | None = None  # optimistic concurrency (#156): 409 if stale


# ---- exception "why it failed" attribution (D6 / #176) ----
# Deterministic, PII-safe good-vs-bad + column attribution. Row cells are already
# pii-redacted; factors never reference a pii column. `computable=false` carries a
# `reason` for the honest empty state (no fabricated chart).
class AttributionRow(BaseModel):
    columns: list[str]
    cells: list[Any]  # parallel to columns; pii columns rendered as "[REDACTED]"


class AttributionFactor(BaseModel):
    column: str
    label: str  # e.g. "status = refunded"
    pct: int  # 0..100 — % of failing rows with this value
    fail_count: int
    healthy_count: int
    lift: float


class ExceptionAttributionOut(BaseModel):
    exception_id: int
    computable: bool
    reason: str = ""  # "" when computable; else no_failing_rows | no_row_predicate |
    # all_columns_redacted | no_healthy_rows | source_unavailable
    columns: list[str] = []
    good_rows: list[AttributionRow] = []
    bad_rows: list[AttributionRow] = []
    factors: list[AttributionFactor] = []
    summary: str = ""
    generated_at: datetime


# ---- exceptions API v2 (#57) ----
class FacetEntry(BaseModel):
    id: int
    name: str
    count: int


class ExceptionFacets(BaseModel):
    status: dict[str, int]
    severity: dict[str, int]
    check_type: dict[str, int]
    datasets: list[FacetEntry]  # {id, name, count}, ordered by count desc, top 20
    total: int


class ExceptionViewCounts(BaseModel):
    """Absolute result counts for the built-in saved-view chips. Each chip
    REPLACES the current filters when clicked, so its badge must be
    filter-independent — every field equals the `total` the list endpoint
    would return for that view's exact params."""

    my_open: int
    new_today: int
    high_severity: int
    recurring: int
    unassigned: int
    expected: int


class ExceptionPage(BaseModel):
    items: list[ExceptionOut]
    total: int
    limit: int
    offset: int


# ---- RCA ----
class RcaStartIn(BaseModel):
    dataset_id: int | None = None
    check_run_id: int | None = None
    question: str = ""


class RcaHypothesis(BaseModel):
    statement: str
    verdict: Literal["supported", "refuted", "inconclusive"]
    evidence: str = ""


class RcaEvidence(BaseModel):
    title: str
    sql: str = ""
    finding: str = ""


class RcaAction(BaseModel):
    action: str
    kind: Literal["fix_data", "fix_pipeline", "adjust_check", "investigate", "upstream"]


class RcaUpstreamFailure(BaseModel):
    check: str
    check_type: str = ""
    status: str = ""
    run_id: int | None = None
    at: datetime | None = None


class RcaUpstream(BaseModel):
    """An upstream table of the investigated dataset with its check health at
    investigation time (#32). Assembled from lineage, not written by the model."""

    table: str
    source: str = ""  # "view definition" | "declared by owner"
    dataset_id: int | None = None
    health: str = "unknown"
    failing_checks: int = 0
    open_exceptions: int = 0
    recent_failures: list[RcaUpstreamFailure] = Field(default_factory=list)


class RcaReport(BaseModel):
    """Structured RCA payload (#287). Normalized on write by llm/rca_agent.py;
    `version` lets the UI render older/newer shapes best-effort."""

    version: int = 1
    hypotheses: list[RcaHypothesis] = Field(default_factory=list)
    evidence: list[RcaEvidence] = Field(default_factory=list)
    likely_cause: str = ""
    recommended_actions: list[RcaAction] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high"] | None = None
    upstream: list[RcaUpstream] = Field(default_factory=list)


# Keys that identify a stored payload as one of *our* structured reports. Every field
# on RcaReport is optional (so an older/thinner shape still renders), which means a
# foreign payload would otherwise validate into an empty report — see RcaOut below.
RCA_REPORT_KEYS = frozenset({"version", "hypotheses", "evidence", "likely_cause", "recommended_actions"})


class RcaOut(ORMModel):
    id: int
    dataset_id: int
    dataset_name: str = ""
    check_run_id: int | None
    question: str
    status: str
    report_md: str
    report_json: RcaReport | None = None
    root_cause_summary: str
    transcript: list[Any]
    model: str
    created_at: datetime
    finished_at: datetime | None

    @field_validator("report_json", mode="before")
    @classmethod
    def _tolerate_unreadable_report(cls, v: Any) -> Any:
        """`report_json` is a free-form JSON column, so serve it only when we can
        actually read it: it must be a dict carrying at least one `RCA_REPORT_KEYS`
        key *and* validate. Anything else — a foreign shape, a payload with none of
        our keys, an unparseable one — becomes None so the UI falls back to the
        markdown report (#312). Accepting a foreign payload would serve an empty
        structured report and imply the agent found nothing; raising would 500 the
        whole RCA tab. Neither is acceptable."""
        if v is None or isinstance(v, RcaReport):
            return v
        if not isinstance(v, dict) or not RCA_REPORT_KEYS.intersection(v):
            return None
        try:
            return RcaReport.model_validate(v)
        except ValidationError:
            return None


# ---- assistant chat ----
class ChatSessionCreateIn(BaseModel):
    title: str = Field(default="", max_length=300)


class ChatMessageOut(ORMModel):
    id: int
    role: Literal["user", "assistant"]
    content: str
    steps: list[Any]
    created_at: datetime


class ChatSessionOut(ORMModel):
    id: int
    title: str
    model: str
    created_at: datetime
    updated_at: datetime
    message_count: int = 0


class ChatSessionDetailOut(ChatSessionOut):
    messages: list[ChatMessageOut] = []


# ---- workbench / queries ----
class QueryRunIn(BaseModel):
    connection_id: int
    sql: str
    limit: int = Field(default=200, ge=1, le=2000)


class QueryRunOut(BaseModel):
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    truncated: bool
    elapsed_ms: int


class SchemaTable(BaseModel):
    schema_name: str | None = None
    table_name: str
    kind: Literal["table", "view"] = "table"
    columns: list[ColumnInfo] = []


class DdlOut(BaseModel):
    table_name: str
    ddl: str
    source: Literal["database", "synthesized"]


class SuggestIn(BaseModel):
    connection_id: int | None = None
    dataset_id: int | None = None
    check_id: int | None = None
    run_id: int | None = None
    exception_id: int | None = None
    goal: str = ""


class Suggestion(BaseModel):
    title: str
    sql: str
    rationale: str = ""


class SuggestOut(BaseModel):
    mode: Literal["llm", "heuristic"]
    connection_id: int
    suggestions: list[Suggestion]


class ConnectionHealth(BaseModel):
    id: int
    name: str
    ok: bool
    message: str
    latency_ms: int | None = None


# ---- saved queries (team snippet library) ----
class SavedQueryIn(BaseModel):
    connection_id: int
    dataset_id: int | None = None  # set => pin to this dataset
    name: str = Field(min_length=1, max_length=255)
    description: str = ""
    sql: str = Field(min_length=1)
    tags: list[str] = []


class SavedQueryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    sql: str | None = Field(default=None, min_length=1)
    tags: list[str] | None = None
    dataset_id: int | None = None  # null leaves the pin unchanged; use unpin=True to clear
    unpin: bool = False  # explicitly clear the dataset pin


class SavedQueryOut(ORMModel):
    id: int
    connection_id: int
    dataset_id: int | None
    name: str
    description: str
    sql: str
    tags: list[str]
    created_by_id: int | None
    created_by: str | None = None
    created_at: datetime
    updated_at: datetime
    last_run_at: datetime | None


# ---- MCP servers ----
class McpServerIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=8)
    auth_token: str = ""
    description: str = ""
    enabled: bool = True


class McpServerUpdate(BaseModel):
    name: str | None = None
    url: str | None = None
    auth_token: str | None = None  # empty string clears; None leaves unchanged
    description: str | None = None
    enabled: bool | None = None


class McpServerOut(ORMModel):
    id: int
    name: str
    url: str
    description: str
    enabled: bool
    has_token: bool = False
    created_at: datetime


# ---- notification rules (issue #27) ----
NotifyChannel = Literal["slack", "email", "webhook", "teams", "pagerduty", "jira", "servicenow"]


class NotificationRuleIn(BaseModel):
    dataset_id: int | None = None  # None = all datasets
    min_severity: Severity = "error"
    channel: NotifyChannel
    target: str = ""  # webhook URL or comma-separated emails ("" = global Slack default)
    on_error_runs: bool = True
    dedupe_window_minutes: int = Field(default=60, ge=1, le=10_080)
    escalation_delay_minutes: int | None = Field(default=None, ge=1, le=10_080)
    max_escalation_level: int = Field(default=0, ge=0, le=10)
    enabled: bool = True


class NotificationRuleUpdate(BaseModel):
    dataset_id: int | None = None
    min_severity: Severity | None = None
    channel: NotifyChannel | None = None
    target: str | None = None
    on_error_runs: bool | None = None
    dedupe_window_minutes: int | None = Field(default=None, ge=1, le=10_080)
    escalation_delay_minutes: int | None = Field(default=None, ge=1, le=10_080)
    max_escalation_level: int | None = Field(default=None, ge=0, le=10)
    enabled: bool | None = None


class NotificationRuleOut(ORMModel):
    id: int
    dataset_id: int | None
    dataset_name: str = ""  # "" when dataset_id is None (all datasets)
    min_severity: Severity
    channel: NotifyChannel
    target: str
    on_error_runs: bool
    dedupe_window_minutes: int
    escalation_delay_minutes: int | None
    max_escalation_level: int
    enabled: bool
    created_at: datetime


# ---- audit log (issue #30) ----
class AuditEntryOut(ORMModel):
    id: int
    user_id: int | None
    user: str | None = None  # resolved display name (name or email), None = system/anonymous
    action: str
    entity_type: str
    entity_id: int | None
    detail: dict[str, Any]
    request_id: str
    client_ip: str
    created_at: datetime


class AuditPage(BaseModel):
    items: list[AuditEntryOut]
    total: int
    limit: int
    offset: int


# ---- ad-hoc dashboards ----
class PanelViz(BaseModel):
    type: Literal["number", "bar", "line", "area", "pie", "table"] = "table"
    x: str | None = None
    y: str | None = None


class PanelSpec(BaseModel):
    title: str
    description: str = ""
    sql: str
    viz: PanelViz = PanelViz()


class PanelData(PanelSpec):
    columns: list[str] = []
    rows: list[list[Any]] = []
    error: str | None = None
    elapsed_ms: int = 0


class GenerateDashboardIn(BaseModel):
    dataset_id: int
    focus: str = ""


class AdhocDashboardMeta(ORMModel):
    id: int
    dataset_id: int
    title: str
    focus: str
    origin: str
    created_at: datetime
    last_refreshed_at: datetime | None
    panel_count: int = 0


class AdhocDashboardOut(AdhocDashboardMeta):
    panels: list[PanelData] = []


# ---- dashboard ----
class TrendPoint(BaseModel):
    day: str
    passed: int
    warned: int
    failed: int
    errored: int


class DashboardOut(BaseModel):
    datasets: int
    active_checks: int
    proposed_checks: int
    runs_24h: int
    failing_checks: int
    open_exceptions: int
    llm_enabled: bool
    pass_rate_7d: float | None
    trend: list[TrendPoint]
    recent_runs: list[RunOut]
    worst_datasets: list[DatasetOut]


class DatasetMover(BaseModel):
    dataset_id: int
    dataset_name: str
    opened_24h: int
    resolved_24h: int
    open_total: int


class DashboardConsoleOut(BaseModel):
    """Analyst's 9am work queue (#64): rolling-24h counters (NOT calendar days),
    what's failing right now, and the datasets with the most new exceptions. All
    "24h" numbers are rolling windows from utcnow(), labeled "last 24h" in the UI."""

    new_exceptions_24h: int
    resolved_24h: int
    regressed_open: int
    assigned_to_me_open: int
    open_total: int
    failing_now: list[CheckOut]
    movers: list[DatasetMover]
    open_incidents: int = 0
    incident_activity: dict[str, int] = {}  # UTC date -> incident count, last 90 days (#175)


# --- DDL & lineage (issue #51) ---
class DatasetDdlOut(BaseModel):
    """Source definition of a dataset's table/view.

    (Named DatasetDdlOut because the workbench already uses DdlOut for
    GET /connections/{id}/ddl with a different shape.)
    """

    dataset_id: int
    ddl: str
    source: Literal["database", "synthesized"]
    kind: Literal["table", "view"] = "table"


class ColumnLineageNode(BaseModel):
    id: str
    table_id: str
    column: str
    dtype: str = ""
    nullable: bool = True
    dataset_id: int | None = None


class LineageNode(BaseModel):
    id: str  # "schema.table" when schema_name is set, else "table" (lowercased)
    schema_name: str | None = None
    table_name: str
    kind: Literal["table", "view"] = "table"
    dataset_id: int | None = None  # null for unregistered/external tables
    health: Literal["pass", "warn", "fail", "unknown"] = "unknown"
    failing_checks: int = 0
    open_exceptions: int = 0
    owner: str = ""
    importance: str = ""
    columns: list[ColumnLineageNode] = Field(default_factory=list)


class LineageEdge(BaseModel):
    source: str  # upstream node id — data flows source -> target
    target: str  # the view selecting from source


class ColumnLineageEdge(BaseModel):
    source: str
    target: str
    kind: Literal["direct", "derived", "aggregate", "unresolved"] = "direct"
    expression: str | None = None


class LineageGraph(BaseModel):
    nodes: list[LineageNode] = Field(default_factory=list)
    edges: list[LineageEdge] = Field(default_factory=list)
    column_edges: list[ColumnLineageEdge] = Field(default_factory=list)
    parse_errors: int = 0  # view definitions sqlglot could not parse
    qualify_errors: int = 0  # view column lineage could not be resolved
    truncated: bool = False  # graph exceeded the node cap and was cut off


# ---- custom dashboards (issue #67) -----------------------------------------
# The widget JSON contract below is authoritative for BOTH this backend and
# frontend/src/api/types.ts — keep the two mirrored exactly.

# Allowed keys for metric/exceptions widget `params`. These mirror the
# GET /exceptions query contract from #57 (rich filters); the frontend resolves
# the widget by calling that endpoint with these stored params and reading the
# `total` of its envelope — so a widget's count is ALWAYS the same number the
# triage queue would show for the same filters. Never build a parallel count.
EXCEPTION_PARAM_KEYS = frozenset(
    {
        "status",
        "severity",
        "check_type",
        "dataset_id",
        "check_id",
        "run_id",
        "assignee",
        "recurrence",
        "seen_since",
        "q",
        "sort",
    }
)

MAX_WIDGETS = 12  # quota policy; per-tenant quotas (multi-tenancy track) hook here
MAX_DATASET_IDS = 20  # checks-widget cap; same quota posture
MAX_NOTE_CHARS = 5_000
SNAPSHOT_ROW_CAP = 200  # rows persisted per sql-widget snapshot (quota policy)
MAX_MATRIX_CHECKS = 25  # status-matrix widget / insights check-matrix cap (cost bound)
MATRIX_DAYS = (7, 14, 30)  # allowed check-matrix windows (UTC days)
MAX_SERIES_DAYS = 90  # exception-series window cap (cost bound)

Visibility = Literal["private", "team"]
WidgetSpan = Literal[1, 2]


def _validate_param_keys(params: dict[str, str]) -> dict[str, str]:
    """Reject params keys not in the #57 allowlist; coerce values to strings."""
    bad = set(params) - EXCEPTION_PARAM_KEYS
    if bad:
        raise ValueError(
            f"Unknown filter param(s): {', '.join(sorted(bad))}. "
            f"Allowed: {', '.join(sorted(EXCEPTION_PARAM_KEYS))}"
        )
    return {k: str(v) for k, v in params.items()}


class WidgetBase(BaseModel):
    id: str = Field(min_length=1, max_length=64)  # client-generated uuid
    title: str = Field(min_length=1, max_length=200)
    span: WidgetSpan = 1


class MetricWidgetConfig(BaseModel):
    params: dict[str, str] = {}
    warn_at: float | None = None  # tone thresholds on the count (null = never)
    danger_at: float | None = None

    @field_validator("params")
    @classmethod
    def _params_ok(cls, v: dict[str, str]) -> dict[str, str]:
        return _validate_param_keys(v)


class MetricWidget(WidgetBase):
    type: Literal["metric"] = "metric"
    config: MetricWidgetConfig


class ExceptionsWidgetConfig(BaseModel):
    params: dict[str, str] = {}
    limit: int = Field(default=5, ge=1, le=10)  # clamped 1..10

    @field_validator("params")
    @classmethod
    def _params_ok(cls, v: dict[str, str]) -> dict[str, str]:
        return _validate_param_keys(v)


class ExceptionsWidget(WidgetBase):
    type: Literal["exceptions"] = "exceptions"
    config: ExceptionsWidgetConfig


class ChecksWidgetConfig(BaseModel):
    dataset_ids: list[int] = []
    only_failing: bool = False

    @field_validator("dataset_ids")
    @classmethod
    def _cap_ids(cls, v: list[int]) -> list[int]:
        if len(v) > MAX_DATASET_IDS:
            raise ValueError(f"At most {MAX_DATASET_IDS} datasets per checks widget")
        return v


class ChecksWidget(WidgetBase):
    type: Literal["checks"] = "checks"
    config: ChecksWidgetConfig


class WidgetSnapshot(BaseModel):
    """Server-executed sql-widget result. WRITTEN ONLY BY THE SERVER (the /refresh
    endpoint); client-sent snapshots are stripped on every write. `refreshed_at`
    is mandatory so the UI can label freshness honestly (data was captured with
    the refresher's authority, not the viewer's — same posture as ad-hoc boards)."""

    columns: list[str] = []
    rows: list[list[Any]] = []
    refreshed_at: datetime
    error: str | None = None
    elapsed_ms: int = 0


class SqlWidgetConfig(BaseModel):
    connection_id: int
    sql: str
    viz: PanelViz = PanelViz()


class SqlWidget(WidgetBase):
    type: Literal["sql"] = "sql"
    config: SqlWidgetConfig
    # Optional on input (and ignored — server-owned); populated on output.
    snapshot: WidgetSnapshot | None = None


class NoteWidgetConfig(BaseModel):
    markdown: str = Field(default="", max_length=MAX_NOTE_CHARS)


class NoteWidget(WidgetBase):
    type: Literal["note"] = "note"
    config: NoteWidgetConfig


class StatusMatrixWidgetConfig(BaseModel):
    """Checks (possibly across datasets/connections) x recent UTC days. The
    renderer fetches ``GET /insights/check-matrix`` with these ids; ``days`` is
    one of the allowed windows. Cross-connection is free — all check runs live in
    one app DB, so "checks from different databases" is just ``check_id IN (...)``.
    """

    check_ids: list[int] = []
    days: Literal[7, 14, 30] = 14

    @field_validator("check_ids")
    @classmethod
    def _cap_ids(cls, v: list[int]) -> list[int]:
        if len(v) > MAX_MATRIX_CHECKS:
            raise ValueError(f"At most {MAX_MATRIX_CHECKS} checks per status-matrix widget")
        return v


class StatusMatrixWidget(WidgetBase):
    type: Literal["status_matrix"] = "status_matrix"
    config: StatusMatrixWidgetConfig


class TrendWidgetConfig(BaseModel):
    """New-exceptions-per-day for an exceptions filter — the trend #67 deferred.
    ``params`` shares the metric/exceptions widget allowlist; the renderer fetches
    ``GET /insights/exception-series`` with them."""

    params: dict[str, str] = {}
    days: int = Field(default=30, ge=1, le=MAX_SERIES_DAYS)

    @field_validator("params")
    @classmethod
    def _params_ok(cls, v: dict[str, str]) -> dict[str, str]:
        return _validate_param_keys(v)


class TrendWidget(WidgetBase):
    type: Literal["trend"] = "trend"
    config: TrendWidgetConfig


Widget = Annotated[
    MetricWidget
    | ExceptionsWidget
    | ChecksWidget
    | SqlWidget
    | NoteWidget
    | StatusMatrixWidget
    | TrendWidget,
    Field(discriminator="type"),
]


class DashboardLayout(BaseModel):
    version: Literal[1] = 1  # mandatory artifact version (epic standard #7)
    widgets: list[Widget] = []

    @field_validator("widgets")
    @classmethod
    def _cap_and_dedupe(cls, v: list[Widget]) -> list[Widget]:
        if len(v) > MAX_WIDGETS:
            raise ValueError(f"A dashboard may have at most {MAX_WIDGETS} widgets")
        ids = [w.id for w in v]
        if len(set(ids)) != len(ids):
            raise ValueError("Widget ids must be unique within a dashboard")
        return v


class CustomDashboardCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str = ""
    visibility: Visibility = "private"
    layout: DashboardLayout = DashboardLayout()


class CustomDashboardUpdate(BaseModel):
    """Full-layout replace (the UI always sends the whole layout — there is no
    widget-level PATCH). All fields optional so partial metadata edits work.
    `owner_id` is honored for admins only (owner reassignment on offboarding)."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = None
    visibility: Visibility | None = None
    layout: DashboardLayout | None = None
    owner_id: int | None = None  # admin-only; ignored for non-admins in the router


class CustomDashboardMeta(ORMModel):
    id: int
    name: str
    description: str
    owner_id: int
    owner_name: str = ""  # joined display field (serialize.py pattern)
    owner_active: bool = True  # offboarding: owner shown "(inactive)" in the UI
    visibility: Visibility
    widget_count: int = 0
    created_at: datetime
    updated_at: datetime


class CustomDashboardOut(CustomDashboardMeta):
    layout: DashboardLayout = DashboardLayout()
    can_edit: bool = False  # owner or admin — drives the builder Edit toggle


# --- insights API (issue #69): curated app-metadata aggregates ---
class CheckMatrixCell(BaseModel):
    """One UTC day for one check. ``status`` is the WORST run status that day
    (precedence error > fail > warn > pass); None means no run that day."""

    status: RunStatus | None = None
    runs: int = 0  # runs that day (tooltip data)


class CheckMatrixRow(BaseModel):
    check_id: int
    check_name: str
    dataset_id: int  # for the "open this check's dataset" row link
    dataset_name: str
    connection_name: str
    severity: str
    cells: list[CheckMatrixCell]  # parallel to ``CheckMatrixOut.columns``


class CheckMatrixOut(BaseModel):
    columns: list[str]  # ISO dates, oldest -> newest, UTC days
    rows: list[CheckMatrixRow]


class SeriesPoint(BaseModel):
    t: str  # ISO date (UTC day)
    value: int


class ExceptionSeriesOut(BaseModel):
    points: list[SeriesPoint]  # one per UTC day in the window, oldest -> newest
    total: int  # new exceptions in the window (sum of points)


# --- global search (issue #43) ---
class SearchHit(BaseModel):
    type: Literal["dataset", "check", "connection", "saved_query"]
    id: int
    title: str  # e.g. "shop.orders" / check name / connection name
    subtitle: str  # e.g. connection name / dataset name / kind
    url: str  # SPA path the frontend navigates to, e.g. "/datasets/12"


class SearchOut(BaseModel):
    hits: list[SearchHit] = []


# --- in-app documentation browser ---
class DocSummary(BaseModel):
    slug: str  # filename without .md, used as the URL segment
    title: str  # first markdown H1, or the slug if none
    size_bytes: int
    updated_at: datetime


class DocContent(DocSummary):
    markdown: str


# --- built-in data catalog ---
class CatalogTablePreview(BaseModel):
    table_name: str
    importance: str = "medium"
    pii: bool = False
    freshness_sla_hours: int | None = None


class CatalogEntryOut(BaseModel):
    key: str
    title: str
    description: str
    domain: str
    source_system: str
    engine: str
    tags: list[str] = []
    connected: bool = False
    connection_id: int | None = None
    table_count: int = 0
    check_count: int = 0
    has_contract: bool = False
    pii: bool = False
    owner: str = ""
    importance: str = "medium"
    tables: list[CatalogTablePreview] = []


# --- operations analytics (#248) ---
class OpsTimingOut(BaseModel):
    """MTTA / MTTR. ``count`` = incidents opened in the window; ``measured`` = the
    ones contributing (acknowledged for MTTA, resolved for MTTR). Mean/median are
    ``None`` when ``measured == 0`` — never a fake 0s."""

    count: int
    measured: int
    mean_seconds: float | None = None
    median_seconds: float | None = None
    definition: str


class OpsActionRateOut(BaseModel):
    total: int
    actioned: int
    rate: float | None = None  # 0..1; None when no incidents opened in the window
    definition: str


class OpsDowntimeDatasetOut(BaseModel):
    dataset_id: int
    name: str
    minutes: float


class OpsDowntimeOut(BaseModel):
    total_minutes: float
    top: list[OpsDowntimeDatasetOut] = []
    definition: str


class OpsFunnelOut(BaseModel):
    created: int
    triaged: int
    suppressed: int
    resolved: int
    still_open: int
    triaged_pct: float | None = None
    suppressed_pct: float | None = None
    resolved_pct: float | None = None
    still_open_pct: float | None = None
    definition: str


class OpsHygieneItemOut(BaseModel):
    check_id: int
    check_name: str
    dataset_id: int
    dataset_name: str
    value: float


class OpsHygieneOut(BaseModel):
    never_failed: list[OpsHygieneItemOut] = []
    untriaged: list[OpsHygieneItemOut] = []
    noisy: list[OpsHygieneItemOut] = []
    definitions: dict[str, str] = {}


class OpsDailyPointOut(BaseModel):
    day: date
    incidents_opened: int
    incidents_resolved: int
    exceptions_created: int
    downtime_minutes: float


class OpsSummaryOut(BaseModel):
    days: int
    window_start: datetime  # naive UTC
    window_end: datetime  # naive UTC
    window_label: str  # e.g. "last 30d (UTC)"
    domain: str | None = None
    team: str | None = None
    mtta: OpsTimingOut
    mttr: OpsTimingOut
    action_rate: OpsActionRateOut
    downtime: OpsDowntimeOut
    funnel: OpsFunnelOut
    hygiene: OpsHygieneOut
    daily: list[OpsDailyPointOut] = []


# --- checks-as-code bundles (#238) ---------------------------------------------
# The canonical, portable, secret-free bundle format (docs/checks-as-code-format.md).
# extra="forbid" everywhere: an unknown key is a typo or a newer format, never
# something to silently ignore in a file that decides what the scheduler runs.
class BundleCheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=500)
    type: str = Field(min_length=1, max_length=50)
    column: str | None = Field(default=None, max_length=255)
    params: dict[str, Any] = {}
    severity: Severity = "error"
    schedule_kind: Literal["interval", "cron"] | None = "interval"
    schedule_expr: str | None = Field(default="1440", max_length=100)
    status: Literal["proposed", "active", "disabled"] = "active"
    # Absent/null = unmanaged (left as-is on update, "" on create).
    rationale: str | None = None


class BundleDatasetIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    connection: str = Field(min_length=1, max_length=255)
    # ``schema`` shadows a BaseModel attribute, so the field is aliased.
    schema_name: str | None = Field(default=None, alias="schema", max_length=255)
    table: str = Field(min_length=1, max_length=255)
    checks: list[BundleCheckIn] = []


class BundleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1]
    datasets: list[BundleDatasetIn] = []


class ChecksAsCodePlanIn(BaseModel):
    # YAML text or an already-parsed object; parse_bundle validates either.
    bundle: str | dict[str, Any]
    prune: bool = False


class ChecksAsCodeApplyIn(ChecksAsCodePlanIn):
    plan_hash: str = Field(min_length=64, max_length=64)


class PlanError(BaseModel):
    path: str
    message: str


class PlanFieldChange(BaseModel):
    before: Any = None
    after: Any = None


class PlanAction(BaseModel):
    dataset: str  # "<connection>/<schema>.<table>" (schema omitted when null)
    name: str
    check_id: int | None = None  # live check (updates/deletes); None for creates
    check_type: str
    column: str | None = None
    rename: bool = False
    previous_name: str | None = None  # set when rename=True
    changes: dict[str, PlanFieldChange] = {}


class PlanSummary(BaseModel):
    creates: int = 0
    updates: int = 0
    deletes: int = 0


class PlanOut(BaseModel):
    plan_hash: str
    prune: bool = False
    creates: list[PlanAction] = []
    updates: list[PlanAction] = []
    deletes: list[PlanAction] = []
    errors: list[PlanError] = []
    summary: PlanSummary


class ApplyResultOut(BaseModel):
    applied: PlanSummary
    plan_hash: str

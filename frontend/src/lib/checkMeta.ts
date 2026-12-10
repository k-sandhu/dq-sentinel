// Display metadata for check types — extend when adding a type to
// backend/app/core/check_types.py.

export const CHECK_TYPE_LABELS: Record<string, string> = {
  not_null: "Not null",
  unique: "Unique",
  accepted_values: "Accepted values",
  range: "Range",
  string_length: "String length",
  regex_match: "Pattern match",
  freshness: "Freshness",
  row_count_min: "Min row count",
  row_count_anomaly: "Row count anomaly",
  custom_sql: "Custom SQL",
  ml_outlier: "ML outlier",
  distribution_drift: "Distribution drift",
  schema_change: "Schema change",
  schema_contract: "Schema contract",
  composite_unique: "Composite unique",
  referential_integrity: "Referential integrity",
  aggregate_rule: "Aggregate rule",
  // Cross-connection reconciliation (#230) — counts/aggregates on both sides.
  recon_row_count: "Recon: row count",
  recon_aggregate: "Recon: aggregates",
};

export function checkTypeLabel(key: string): string {
  return CHECK_TYPE_LABELS[key] ?? key;
}

export const RUN_STATUS_COLORS: Record<string, string> = {
  pass: "var(--ok)",
  warn: "var(--warn)",
  fail: "var(--danger)",
  error: "var(--danger-dark)",
};

export function originLabel(origin: string): string {
  return { llm: "AI", heuristic: "Auto", manual: "Manual", system: "System" }[origin] ?? origin;
}

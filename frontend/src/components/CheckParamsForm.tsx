// Schema-driven param editor for checks (BF-7). Renders typed fields per check
// type from the registry schema exposed by GET /checks/types, with inline
// validation, a live "effective params" preview, and a raw-JSON escape hatch
// kept in sync with the fields. The single source of truth is the `params`
// object owned by the parent modal; this component is fully controlled.

import { useEffect, useId, useMemo, useRef, useState } from "react";
import type { CheckTypeInfo } from "../api/types";

export type ParamSpec = CheckTypeInfo["params"][number];

// Pass/warn/fail threshold params (#199) are cross-cutting: the runner honours
// them for every check type. The backend declares them on every registry entry;
// these mirrors are a fallback so an analyst never has to reach for raw JSON.
const TOLERANCE_SPEC: ParamSpec = {
  name: "tolerance",
  type: "number",
  required: false,
  default: null,
  description: "Allow up to N violations before the check fails",
};
const THRESHOLD_MODE_SPEC: ParamSpec = {
  name: "threshold_mode",
  type: "string",
  required: false,
  default: "count",
  description: "count compares the violation count; ratio compares violations / rows evaluated",
  options: ["count", "ratio"],
};
const WARN_AT_SPEC: ParamSpec = {
  name: "warn_at",
  type: "number",
  required: false,
  default: null,
  description: "Violations above this warn instead of passing (must be <= fail_at; a 0-1 fraction in ratio mode)",
};
const FAIL_AT_SPEC: ParamSpec = {
  name: "fail_at",
  type: "number",
  required: false,
  default: null,
  description: "Violations above this fail (a 0-1 fraction in ratio mode; count mode defaults to tolerance)",
};
const THRESHOLD_SPECS: ParamSpec[] = [TOLERANCE_SPEC, THRESHOLD_MODE_SPEC, WARN_AT_SPEC, FAIL_AT_SPEC];
const THRESHOLD_NAMES = new Set(THRESHOLD_SPECS.map((s) => s.name));

export type ParamValues = Record<string, unknown>;

/** Param specs to render for a check type, including the universal threshold fields. */
export function paramSpecsFor(specs: ParamSpec[] | undefined): ParamSpec[] {
  const base = specs ?? [];
  const have = new Set(base.map((p) => p.name));
  const missing = THRESHOLD_SPECS.filter((p) => !have.has(p.name));
  return missing.length ? [...base, ...missing] : base;
}

function toNumber(v: unknown): number | null {
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v === "string" && v.trim() !== "" && Number.isFinite(Number(v))) return Number(v);
  return null;
}

/**
 * Cross-field threshold validation — mirrors app/core/thresholds.validate_threshold_params
 * so the analyst sees the 422 reason inline before submitting.
 */
export function validateThresholds(values: ParamValues): Record<string, string> {
  const errors: Record<string, string> = {};
  const rawMode = values.threshold_mode;
  const mode = isEmpty(rawMode) ? "count" : String(rawMode).toLowerCase();
  if (mode !== "count" && mode !== "ratio") errors.threshold_mode = "Must be count or ratio";
  const nums: Record<string, number | null> = {};
  for (const key of ["tolerance", "fail_at", "warn_at"]) {
    const v = values[key];
    if (isEmpty(v)) {
      nums[key] = null;
      continue;
    }
    const n = toNumber(v);
    nums[key] = n;
    if (n === null) errors[key] = "Must be a number";
    else if (n < 0) errors[key] = "Must be 0 or more";
    else if (mode === "ratio" && key !== "tolerance" && n > 1) errors[key] = "Ratio mode: a fraction between 0 and 1";
  }
  if (errors.fail_at || errors.warn_at || errors.tolerance) return errors;
  if (mode === "count" && nums.fail_at !== null && nums.tolerance !== null && nums.fail_at !== nums.tolerance) {
    errors.fail_at = "Set either tolerance or fail_at (same count threshold), not both";
  }
  if (nums.warn_at !== null) {
    const fail = nums.fail_at ?? (mode === "count" ? nums.tolerance : null);
    if (fail === null) errors.warn_at = "Set fail_at too — warn_at must sit at or below it";
    else if (nums.warn_at > fail) errors.warn_at = "Must be less than or equal to fail_at";
  }
  return errors;
}

function isEmpty(v: unknown): boolean {
  return v === undefined || v === null || v === "" || (Array.isArray(v) && v.length === 0);
}

// `number`-typed params are usually numeric, but some (notably range's min/max,
// which the registry documents as "numeric/date") legitimately hold date or
// datetime strings — the backend inlines them as SQL literals. Treat a value as
// acceptable for a number field when it is a real number, a numeric string, or a
// date-parseable string, so editing an existing date-bounded check never breaks.
function isNumberLike(v: unknown): boolean {
  if (typeof v === "number") return Number.isFinite(v);
  if (typeof v !== "string") return false;
  const s = v.trim();
  if (s === "") return false;
  if (Number.isFinite(Number(s))) return true;
  return !Number.isNaN(Date.parse(s)); // tolerate 2024-01-01, ISO timestamps, etc.
}

/** Per-field validation errors keyed by param name (empty object = valid). */
export function validateParams(specs: ParamSpec[], values: ParamValues): Record<string, string> {
  const errors: Record<string, string> = {};
  for (const spec of paramSpecsFor(specs)) {
    const v = values[spec.name];
    if (spec.required && isEmpty(v)) {
      errors[spec.name] = "Required";
      continue;
    }
    if (isEmpty(v)) continue;
    if (spec.type === "number" && !THRESHOLD_NAMES.has(spec.name) && !isNumberLike(v)) {
      errors[spec.name] = "Must be a number or date";
    }
    if (spec.type === "json" && typeof v === "string") {
      errors[spec.name] = "Must be valid JSON";
    }
  }
  return { ...errors, ...validateThresholds(values) };
}

// Drop empties so the submitted params object stays minimal and matches what the
// backend's validate_check would keep.
function compactParams(specs: ParamSpec[], values: ParamValues): ParamValues {
  const out: ParamValues = {};
  for (const spec of paramSpecsFor(specs)) {
    const v = values[spec.name];
    if (!isEmpty(v)) out[spec.name] = v;
  }
  // Preserve any extra keys the user set via raw JSON that aren't in the schema.
  for (const [k, v] of Object.entries(values)) {
    if (!(k in out) && !isEmpty(v)) out[k] = v;
  }
  return out;
}

function listToText(v: unknown): string {
  if (Array.isArray(v)) return v.join(", ");
  return v == null ? "" : String(v);
}

function textToList(text: string): string[] {
  return text
    .split(/[\n,]/)
    .map((s) => s.trim())
    .filter((s) => s.length > 0);
}

function jsonText(v: unknown): string {
  if (v === undefined || v === null) return "";
  return typeof v === "string" ? v : JSON.stringify(v, null, 2);
}

// Structured params (e.g. recon_aggregate's `aggregates` list of objects, #230).
// Holds the analyst's raw text locally so typing isn't reformatted mid-edit; emits
// the parsed value when the text is valid JSON, else the raw string (which
// validateParams flags as "Must be valid JSON").
function JsonTextarea({
  id,
  value,
  invalid,
  a11y,
  onChange,
}: {
  id: string;
  value: unknown;
  invalid: boolean;
  a11y: Record<string, unknown>;
  onChange: (v: unknown) => void;
}) {
  const [draft, setDraft] = useState(() => jsonText(value));
  // Re-sync when the value changes from outside (raw-JSON panel, type switch).
  useEffect(() => {
    let current: unknown = draft;
    try {
      current = JSON.parse(draft);
    } catch {
      /* in-progress text: compare as a string */
    }
    if (JSON.stringify(current) !== JSON.stringify(value ?? "")) setDraft(jsonText(value));
  }, [value]); // `draft` deliberately omitted: only an external value change re-syncs
  return (
    <textarea
      id={id}
      rows={5}
      value={draft}
      placeholder='[{"column": "amount", "agg": "sum", "tolerance_pct": 0.01}]'
      style={{ fontFamily: "var(--mono)", fontSize: 12 }}
      aria-invalid={invalid || undefined}
      {...a11y}
      onChange={(e) => {
        const text = e.target.value;
        setDraft(text);
        if (text.trim() === "") return onChange(undefined);
        try {
          onChange(JSON.parse(text));
        } catch {
          onChange(text);
        }
      }}
    />
  );
}

function Field({
  spec,
  value,
  error,
  onChange,
}: {
  spec: ParamSpec;
  value: unknown;
  error?: string;
  onChange: (v: unknown) => void;
}) {
  const id = useId();
  const errId = `${id}-err`;
  const hintId = `${id}-hint`;
  const labelId = `${id}-label`;
  const describedBy = [spec.description ? hintId : null, error ? errId : null].filter(Boolean).join(" ");
  const options = (spec as ParamSpec & { options?: unknown[] }).options;

  // The <label> wraps the hint and the error too (that is what puts them in the
  // right place visually), so leaving the name to the implicit association would
  // fold both into the accessible name — and the name would then *change* as the
  // analyst types. Point every control at the caption span instead: the name is
  // the param, the hint/error stay in aria-describedby where they belong (#258).
  const a11y = {
    "aria-labelledby": labelId,
    "aria-describedby": describedBy || undefined,
    "aria-required": spec.required || undefined,
  } as const;

  const label = (
    <span id={labelId}>
      {spec.name}
      {spec.required && <span className="req"> *</span>}
    </span>
  );

  let control: React.ReactNode;
  if (spec.type === "boolean") {
    // Default booleans to their schema default when unset so the control reflects
    // effective behaviour (e.g. accepted_values case_sensitive defaults to true).
    const checked = value === undefined ? Boolean(spec.default) : Boolean(value);
    return (
      <label className="field check-param-bool" htmlFor={id}>
        <input
          id={id}
          type="checkbox"
          checked={checked}
          {...a11y}
          onChange={(e) => onChange(e.target.checked)}
        />
        <span>
          {label}
          {spec.description && (
            <span id={hintId} className="field-hint" style={{ display: "block" }}>
              {spec.description}
            </span>
          )}
        </span>
      </label>
    );
  } else if (Array.isArray(options) && options.length > 0) {
    control = (
      <select
        id={id}
        value={value == null ? "" : String(value)}
        aria-invalid={error ? true : undefined}
        {...a11y}
        onChange={(e) => onChange(e.target.value === "" ? undefined : e.target.value)}
      >
        {!spec.required && <option value="">— none —</option>}
        {options.map((o) => (
          <option key={String(o)} value={String(o)}>
            {String(o)}
          </option>
        ))}
      </select>
    );
  } else if (spec.type === "list") {
    control = (
      <textarea
        id={id}
        rows={2}
        value={listToText(value)}
        placeholder="comma or newline separated"
        aria-invalid={error ? true : undefined}
        {...a11y}
        onChange={(e) => {
          const list = textToList(e.target.value);
          onChange(list.length ? list : undefined);
        }}
      />
    );
  } else if (spec.type === "json") {
    control = (
      <JsonTextarea id={id} value={value} invalid={!!error} a11y={a11y} onChange={onChange} />
    );
  } else if (spec.type === "sql") {
    control = (
      <textarea
        id={id}
        rows={4}
        value={value == null ? "" : String(value)}
        style={{ fontFamily: "var(--mono)", fontSize: 12 }}
        aria-invalid={error ? true : undefined}
        {...a11y}
        onChange={(e) => onChange(e.target.value === "" ? undefined : e.target.value)}
      />
    );
  } else if (spec.type === "number") {
    // A native number input can't display a non-numeric string (e.g. a date
    // bound on a range check), so fall back to text when the value isn't numeric
    // — the value stays visible and editable, and numeric input still coerces.
    const numeric = value === undefined || value === null || value === "" || typeof value === "number";
    control = (
      <input
        id={id}
        type={numeric ? "number" : "text"}
        value={value === undefined || value === null ? "" : String(value)}
        placeholder={spec.default != null ? `default ${spec.default}` : undefined}
        inputMode={numeric ? "decimal" : undefined}
        aria-invalid={error ? true : undefined}
        {...a11y}
        onChange={(e) => {
          const raw = e.target.value;
          if (raw === "") return onChange(undefined);
          const n = Number(raw);
          onChange(raw.trim() !== "" && Number.isFinite(n) ? n : raw);
        }}
      />
    );
  } else {
    // string and any unknown type fall back to a text input
    control = (
      <input
        id={id}
        type="text"
        value={value == null ? "" : String(value)}
        placeholder={spec.default != null ? `default ${spec.default}` : undefined}
        aria-invalid={error ? true : undefined}
        {...a11y}
        onChange={(e) => onChange(e.target.value === "" ? undefined : e.target.value)}
      />
    );
  }

  return (
    <label className="field" htmlFor={id}>
      {label}
      {control}
      {spec.description && (
        <span id={hintId} className="field-hint">
          {spec.description}
        </span>
      )}
      {error && (
        <span id={errId} className="field-error" role="alert">
          {error}
        </span>
      )}
    </label>
  );
}

export default function CheckParamsForm({
  specs,
  params,
  onChange,
  errors,
}: {
  specs: ParamSpec[] | undefined;
  params: ParamValues;
  onChange: (next: ParamValues) => void;
  errors?: Record<string, string>;
}) {
  const allSpecs = useMemo(() => paramSpecsFor(specs), [specs]);
  const effective = useMemo(() => compactParams(allSpecs, params), [allSpecs, params]);
  const effectiveJson = useMemo(() => JSON.stringify(effective, null, 2), [effective]);

  const [advanced, setAdvanced] = useState(false);
  const [rawDraft, setRawDraft] = useState(effectiveJson);
  const [rawError, setRawError] = useState<string | null>(null);
  const advId = useId();

  // Keep the raw-JSON draft mirrored to the fields whenever the panel is closed,
  // or when the user isn't actively editing it (panel open + draft already
  // matches the canonical form). This is the "stays in sync" guarantee.
  const advancedRef = useRef(advanced);
  advancedRef.current = advanced;
  useEffect(() => {
    if (!advancedRef.current) {
      setRawDraft(effectiveJson);
      setRawError(null);
    }
  }, [effectiveJson]);

  const setField = (name: string, value: unknown) => {
    const next = { ...params };
    if (value === undefined) delete next[name];
    else next[name] = value;
    onChange(next);
  };

  const applyRaw = (text: string) => {
    setRawDraft(text);
    if (text.trim() === "") {
      setRawError(null);
      onChange({});
      return;
    }
    try {
      const parsed = JSON.parse(text);
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
        setRawError("Params must be a JSON object");
        return;
      }
      setRawError(null);
      onChange(parsed as ParamValues);
    } catch (e) {
      setRawError(e instanceof Error ? e.message : "Invalid JSON");
    }
  };

  return (
    // A group, so a screen reader announces which set of controls a bare param
    // name like `min` / `max` belongs to instead of reading them as loose inputs.
    <div className="check-params" role="group" aria-label="Check parameters">
      {allSpecs.map((spec) => (
        <Field
          key={spec.name}
          spec={spec}
          value={params[spec.name]}
          error={errors?.[spec.name]}
          onChange={(v) => setField(spec.name, v)}
        />
      ))}

      <div className="check-params-preview" aria-live="polite">
        <div className="check-params-preview-label">Effective params</div>
        <pre>{effectiveJson}</pre>
      </div>

      <div className="check-params-advanced">
        <button
          type="button"
          className="ghost small check-params-toggle"
          aria-expanded={advanced}
          aria-controls={advId}
          onClick={() => {
            if (!advanced) setRawDraft(effectiveJson);
            setAdvanced((a) => !a);
          }}
        >
          {advanced ? "▾" : "▸"} Advanced (raw JSON)
        </button>
        {advanced && (
          <div id={advId} className="field" style={{ marginTop: 8, marginBottom: 0 }}>
            <textarea
              rows={5}
              value={rawDraft}
              aria-label="Raw params JSON"
              aria-invalid={rawError ? true : undefined}
              aria-describedby={rawError ? `${advId}-err` : undefined}
              style={{ fontFamily: "var(--mono)", fontSize: 12 }}
              onChange={(e) => applyRaw(e.target.value)}
            />
            {rawError ? (
              <span id={`${advId}-err`} className="field-error" role="alert">
                {rawError}
              </span>
            ) : (
              <span className="field-hint">Edits here update the fields above.</span>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

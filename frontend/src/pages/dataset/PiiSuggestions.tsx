import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../../api/client";
import { qk } from "../../api/queryKeys";
import type { Knowledge, PiiSuggestion } from "../../api/types";
import { ErrorBox } from "../../components/ui";

const CATEGORY_LABEL: Record<string, string> = {
  email: "Email",
  phone: "Phone",
  national_id: "National ID",
  credit_card: "Card number",
  ip_address: "IP address",
  date_of_birth: "Date of birth",
  person_name: "Person name",
  address: "Address",
  financial: "Financial",
  demographic: "Demographic",
  other: "Other",
};

/**
 * Profile-time PII suggestions (#245). The system proposes, an editor disposes:
 * Accept appends the column to `pii_columns` (the list every redaction path
 * reads) through an audited endpoint; Dismiss is sticky — re-profiling never
 * re-suggests it. Decisions are disabled while the knowledge form has unsaved
 * edits, because a decision refreshes the form from the server.
 */
export default function PiiSuggestions({
  datasetId,
  suggestions,
  editable,
  blocked,
}: {
  datasetId: number;
  suggestions: PiiSuggestion[];
  editable: boolean;
  blocked: boolean;
}) {
  const qc = useQueryClient();
  const [announce, setAnnounce] = useState("");
  const decide = useMutation({
    mutationFn: ({ column, action }: { column: string; action: "accept" | "dismiss" }) =>
      api.post<Knowledge>(`/datasets/${datasetId}/knowledge/pii-suggestions/${action}`, { column }),
    onSuccess: (data, { column, action }) => {
      qc.setQueryData(qk.knowledge.detail(datasetId), data);
      qc.invalidateQueries({ queryKey: qk.knowledge.detail(datasetId) });
      qc.invalidateQueries({ queryKey: qk.datasets.detail(datasetId) });
      setAnnounce(
        action === "accept"
          ? `${column} added to PII columns; its values are now redacted.`
          : `Suggestion for ${column} dismissed.`,
      );
    },
  });

  const pending = suggestions.filter((s) => s.status === "suggested");
  const reviewed = suggestions.filter((s) => s.status !== "suggested");
  const disabled = !editable || blocked || decide.isPending;

  return (
    <section className="card card-pad" aria-labelledby={`pii-sugg-${datasetId}`}>
      <h3 id={`pii-sugg-${datasetId}`}>Suggested PII columns</h3>
      <p style={{ fontSize: 12.5, color: "var(--text-light)", marginTop: 0 }}>
        Detected from the latest profile by column name and value shape. Nothing is redacted until
        an editor accepts a suggestion.
      </p>
      <ErrorBox error={decide.error} />
      <div role="status" aria-live="polite" className={announce ? "info-box" : "sr-only"}>
        {announce}
      </div>
      {blocked && editable && pending.length > 0 && (
        <div className="field-hint">Save or discard your knowledge edits to review suggestions.</div>
      )}
      {pending.length === 0 ? (
        <p style={{ fontSize: 13, margin: "8px 0 0" }}>
          {suggestions.length === 0
            ? "No suggestions yet — profile the table to detect likely PII columns."
            : "No pending suggestions."}
        </p>
      ) : (
        <ul style={{ listStyle: "none", padding: 0, margin: 0 }}>
          {pending.map((s) => (
            <li key={s.column} style={{ borderTop: "1px solid var(--border)", padding: "10px 0" }}>
              <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                <code>{s.column}</code>
                <span className="badge">{CATEGORY_LABEL[s.category] ?? s.category}</span>
                <span style={{ fontSize: 12, color: "var(--text-light)" }}>
                  confidence {Math.round(s.score * 100)}%
                </span>
                {editable && (
                  <span style={{ marginLeft: "auto", display: "flex", gap: 6 }}>
                    <button
                      type="button"
                      className="primary"
                      disabled={disabled}
                      aria-label={`Accept ${s.column} as PII`}
                      onClick={() => decide.mutate({ column: s.column, action: "accept" })}
                    >
                      Accept
                    </button>
                    <button
                      type="button"
                      disabled={disabled}
                      aria-label={`Dismiss PII suggestion for ${s.column}`}
                      onClick={() => decide.mutate({ column: s.column, action: "dismiss" })}
                    >
                      Dismiss
                    </button>
                  </span>
                )}
              </div>
              <ul style={{ fontSize: 12.5, margin: "6px 0 0", paddingLeft: 18 }}>
                {s.reasons.map((r) => (
                  <li key={r}>{r}</li>
                ))}
              </ul>
            </li>
          ))}
        </ul>
      )}
      {reviewed.length > 0 && (
        <details style={{ marginTop: 10 }}>
          <summary>Reviewed ({reviewed.length})</summary>
          <ul style={{ fontSize: 12.5, paddingLeft: 18 }}>
            {reviewed.map((s) => (
              <li key={s.column}>
                <code>{s.column}</code> — {s.status === "accepted" ? "accepted as PII" : "dismissed"}
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}

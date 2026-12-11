"""PII column classification at profile time (#245) — suggest, a human confirms.

Pure, deterministic heuristics over the already-stored ``Profile.columns`` JSON:
no source queries (profiling already paid for the evidence). The output is a list
of SUGGESTIONS ``{column, category, score, reasons, status}`` kept on
``TableKnowledge.pii_suggestions``. Nothing here changes redaction: only
``TableKnowledge.pii_columns`` is enforced, and only an editor moves a column
there (accept endpoint / knowledge PUT — both audited).

PII discipline inside the detector itself (AGENTS.md golden rule 8, "Privacy in
prompts"): a suggestion stores a classification, a score and COUNTS
("9/12 sampled values match email") — never a sampled value. The optional LLM
refinement sends only shape-redacted samples (``shape_redact``). Keep both
properties when refactoring; ``tests/test_pii_detect.py`` asserts them.

Tuning knobs (a constants change, nothing else):

* ``STRONG_NAME_POINTS`` / ``WEAK_NAME_POINTS`` — column-name lexicon tiers.
  Precision at the strong tier (unambiguous tokens), recall at the weak tier.
* ``PROFILER_EMAIL_POINTS`` — the profiler's ``patterns['email']`` hit-ratio
  (computed over a 5000-row scan) at or above ``PROFILER_EMAIL_MIN``.
* ``VALUE_SHAPE_POINTS`` — when >= ``VALUE_SHAPE_MIN_FRACTION`` of the column's
  stored ``sample_values`` + ``top_values`` (~15 values, at least
  ``VALUE_SHAPE_MIN_VALUES``) match one ``VALUE_PATTERNS`` shape. Card numbers
  and Canadian SINs additionally need a valid Luhn checksum, else no points.
* ``SUGGEST_FLOOR`` — minimum score to surface; ``MAX_SUGGESTIONS`` caps the queue.
* ``LLM_BAND`` — only ambiguous scores in this half-open band go to the LLM.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy.orm import Session

from app import models

log = logging.getLogger(__name__)

STRONG_NAME_POINTS = 0.6
WEAK_NAME_POINTS = 0.3
PROFILER_EMAIL_POINTS = 0.4
PROFILER_EMAIL_MIN = 0.5
VALUE_SHAPE_POINTS = 0.4
VALUE_SHAPE_MIN_FRACTION = 0.6
VALUE_SHAPE_MIN_VALUES = 3
SUGGEST_FLOOR = 0.3
MAX_SUGGESTIONS = 50
LLM_BAND = (0.3, 0.7)

STATUSES = ("suggested", "accepted", "dismissed")

# Single tokens after word-boundary splitting (snake_case, spaces, camelCase) —
# never substrings, so "themail"/"remainder" do not hit "email"/"name".
STRONG_NAME_TOKENS: dict[str, str] = {
    "email": "email",
    "ssn": "national_id",
    "sin": "national_id",
    "nino": "national_id",
    "phone": "phone",
    "mobile": "phone",
    "telephone": "phone",
    "dob": "date_of_birth",
    "birth": "date_of_birth",
    "birthdate": "date_of_birth",
    "birthday": "date_of_birth",
    "passport": "national_id",
    "iban": "financial",
}
# Multi-token strong phrases (matched as consecutive tokens).
STRONG_NAME_PHRASES: dict[tuple[str, ...], str] = {
    ("e", "mail"): "email",
    ("social", "security"): "national_id",
    ("tax", "id"): "national_id",
    ("national", "id"): "national_id",
    ("credit", "card"): "credit_card",
    ("card", "number"): "credit_card",
    ("date", "of", "birth"): "date_of_birth",
}
WEAK_NAME_TOKENS: dict[str, str] = {
    "name": "person_name",
    "surname": "person_name",
    "firstname": "person_name",
    "lastname": "person_name",
    "fullname": "person_name",
    "address": "address",
    "street": "address",
    "city": "address",
    "zip": "address",
    "zipcode": "address",
    "postal": "address",
    "postcode": "address",
    "ip": "ip_address",
    "salary": "financial",
    "gender": "demographic",
}
# "first"/"last" are deliberately NOT tokens: alone they are timestamps/ordinals
# ("last_updated"); "first_name" hits via "name". And "name" qualified by a
# non-person entity ("product_name") is not a person name.
NON_PERSON_QUALIFIERS = {
    "product", "category", "file", "table", "column", "schema", "company", "brand",
    "store", "item", "host", "app", "event", "project", "dataset", "model", "campaign",
    "country", "region", "state", "team", "department", "dept",
    "metric", "job", "task", "service", "queue", "bucket", "database", "db", "org",
}

_CARD_RE = re.compile(r"^\d(?:[ -]?\d){12,18}$")
VALUE_PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$"),
    # E.164 (+ then 8-15 digits) or a separator-formatted NANP number. A bare
    # 10-digit integer is NOT a phone: ids and amounts look exactly like that.
    "phone": re.compile(
        r"^(?:\+[1-9]\d{7,14}|(?:\+?1[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4})$"
    ),
    # Dashed US SSN only (bare 9 digits is too ambiguous); excludes never-issued areas.
    "ssn": re.compile(r"^(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}$"),
    # Canadian SIN (Luhn-checked below) and UK National Insurance number.
    "sin": re.compile(r"^\d{3}[ -]\d{3}[ -]\d{3}$"),
    "nino": re.compile(r"^[A-CEGHJ-PR-TW-Z]{2}\d{6}[A-D]$"),
    "ipv4": re.compile(
        r"^(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)$"
    ),
    "credit_card": _CARD_RE,
}
LUHN_PATTERNS = {"credit_card", "sin"}
PATTERN_CATEGORY = {
    "email": "email",
    "phone": "phone",
    "ssn": "national_id",
    "sin": "national_id",
    "nino": "national_id",
    "ipv4": "ip_address",
    "credit_card": "credit_card",
}
PATTERN_LABEL = {
    "email": "email",
    "phone": "phone number",
    "ssn": "US SSN",
    "sin": "Canadian SIN (Luhn-valid)",
    "nino": "UK NI number",
    "ipv4": "IPv4 address",
    "credit_card": "card number (Luhn-valid)",
}


def luhn_valid(digits: str) -> bool:
    """Luhn mod-10 checksum over the digits of ``digits`` (separators ignored)."""
    ds = [int(c) for c in str(digits) if c.isdigit()]
    if len(ds) < 2:
        return False
    total = 0
    for i, d in enumerate(reversed(ds)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def name_tokens(name: str) -> list[str]:
    """Word-boundary tokens: split camelCase, then on any non-alphanumeric."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name))
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", s)
    return [t for t in re.split(r"[^A-Za-z0-9]+", s.lower()) if t]


def _name_signals(tokens: list[str]) -> tuple[str | None, str | None, str | None, str | None]:
    """(strong_hit, strong_category, weak_hit, weak_category) from name tokens."""
    for phrase, cat in STRONG_NAME_PHRASES.items():
        n = len(phrase)
        for i in range(len(tokens) - n + 1):
            if tuple(tokens[i : i + n]) == phrase:
                return "_".join(phrase), cat, None, None
    strong = next((t for t in tokens if t in STRONG_NAME_TOKENS), None)
    if strong:
        return strong, STRONG_NAME_TOKENS[strong], None, None
    tokset = set(tokens)
    weak = None
    for t in tokens:
        if t not in WEAK_NAME_TOKENS:
            continue
        if t == "name" and tokset & NON_PERSON_QUALIFIERS:
            continue
        weak = t
        break
    return None, None, weak, WEAK_NAME_TOKENS.get(weak) if weak else None


def _candidate_values(col: dict[str, Any]) -> list[str]:
    """Distinct stringified non-null values from the stored profile evidence."""
    seen: dict[str, None] = {}
    for v in col.get("sample_values") or []:
        if v is not None and not isinstance(v, bool):
            seen.setdefault(str(v).strip(), None)
    for tv in col.get("top_values") or []:
        v = tv.get("value") if isinstance(tv, dict) else None
        if v is not None and not isinstance(v, bool):
            seen.setdefault(str(v).strip(), None)
    return [s for s in seen if s]


def _value_shape(values: list[str]) -> tuple[str, int] | None:
    """Best (pattern, hits) when >= VALUE_SHAPE_MIN_FRACTION of values match it."""
    if len(values) < VALUE_SHAPE_MIN_VALUES:
        return None
    best: tuple[str, int] | None = None
    for pname, pat in VALUE_PATTERNS.items():
        hits = sum(
            1
            for v in values
            if pat.match(v) and (pname not in LUHN_PATTERNS or luhn_valid(v))
        )
        if hits / len(values) >= VALUE_SHAPE_MIN_FRACTION and (best is None or hits > best[1]):
            best = (pname, hits)
    return best


def classify_column(col: dict[str, Any]) -> dict[str, Any]:
    """Score one ``Profile.columns`` entry 0..1 with category + human-readable reasons.

    Reasons cite evidence as counts only — never a sampled value.
    """
    name = str(col.get("name", ""))
    score = 0.0
    reasons: list[str] = []
    category: str | None = None

    strong, strong_cat, weak, weak_cat = _name_signals(name_tokens(name))
    if strong:
        score += STRONG_NAME_POINTS
        reasons.append(f"name contains '{strong}'")
        category = strong_cat
    elif weak:
        score += WEAK_NAME_POINTS
        reasons.append(f"name contains '{weak}'")
        category = weak_cat

    email_ratio = (col.get("patterns") or {}).get("email")
    if isinstance(email_ratio, (int, float)) and email_ratio >= PROFILER_EMAIL_MIN:
        score += PROFILER_EMAIL_POINTS
        reasons.append(f"profiler: {round(email_ratio * 100)}% of scanned values are email-shaped")
        category = category or "email"

    values = _candidate_values(col)
    shape = _value_shape(values)
    if shape:
        pname, hits = shape
        score += VALUE_SHAPE_POINTS
        reasons.append(f"{hits}/{len(values)} sampled values match {PATTERN_LABEL[pname]}")
        # Value evidence is more specific than a name token ("contact" → phone).
        category = PATTERN_CATEGORY[pname] if not strong else category

    return {
        "column": name,
        "category": category or "other",
        "score": round(min(score, 1.0), 2),
        "reasons": reasons,
    }


def score_column(col: dict[str, Any]) -> tuple[float, list[str]]:
    """Spec-shaped convenience wrapper: ``(score, reasons)``."""
    out = classify_column(col)
    return out["score"], out["reasons"]


def suggest_pii(
    profile_columns: list[dict[str, Any]],
    pii_columns: list[str],
    prior: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Suggestions for columns scoring >= SUGGEST_FLOOR, capped at MAX_SUGGESTIONS.

    Columns already enforced in ``pii_columns`` are skipped unless a human already
    decided on them. Prior ``accepted``/``dismissed`` statuses are preserved
    (dismissed is sticky — never re-nag); their score/reasons refresh.
    """
    enforced = {str(c).lower() for c in pii_columns or []}
    decided = {
        str(p.get("column")): p
        for p in prior or []
        if isinstance(p, dict) and p.get("status") in ("accepted", "dismissed")
    }
    fresh: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    seen: set[str] = set()
    for col in profile_columns or []:
        name = str(col.get("name", ""))
        if not name or name in seen:
            continue
        seen.add(name)
        if name in decided:
            c = classify_column(col)
            kept.append({**c, "status": decided[name]["status"]})
            continue
        if name.lower() in enforced:
            continue
        c = classify_column(col)
        if c["score"] >= SUGGEST_FLOOR:
            fresh.append({**c, "status": "suggested"})
    # Decisions about columns that vanished from the profile stay as the record.
    for name, p in decided.items():
        if name not in seen:
            kept.append(dict(p))
    fresh.sort(key=lambda s: (-s["score"], s["column"]))
    return kept + fresh[:MAX_SUGGESTIONS]


# ---------------------------------------------------------------------------
# Optional LLM refinement (only when an LLM is configured; never required).
# ---------------------------------------------------------------------------

LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "columns": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "column": {"type": "string"},
                    "score": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["column", "score", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["columns"],
    "additionalProperties": False,
}

LLM_SYSTEM = (
    "You classify database columns as personal data (PII) or not. For each column you get "
    "its name, type, null/distinct ratios, profiler pattern ratios and up to 3 sample values "
    "whose SHAPE is preserved but every letter is replaced by 'a' and every digit by '9'. "
    "Return a JSON object {columns: [{column, score, reason}]} with score in [0,1] = the "
    "probability the column holds PII, and a one-sentence reason."
)


def shape_redact(value: Any) -> str:
    """Shape-preserving redaction: letters→'a', digits→'9', punctuation kept.

    ``jo.doe@x.com`` → ``aa.aaa@a.aaa``. Raw candidate-PII values never leave the
    box (AGENTS.md golden rule 8).
    """
    out = []
    for ch in str(value)[:64]:
        if ch.isdigit():
            out.append("9")
        elif ch.isalpha():
            out.append("a")
        else:
            out.append(ch)
    return "".join(out)


def llm_refine(
    suggestions: list[dict[str, Any]], profile_columns: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Re-score ambiguous suggestions with ONE structured LLM call.

    Any failure (no provider, timeout, bad JSON) keeps the heuristic result.
    The LLM may adjust a score and add a reason; it never deletes evidence.
    """
    from app.llm import client as llm_client

    if not llm_client.llm_enabled():
        return suggestions
    lo, hi = LLM_BAND
    ambiguous = {
        s["column"] for s in suggestions if s.get("status") == "suggested" and lo <= s["score"] < hi
    }
    if not ambiguous:
        return suggestions
    by_name = {str(c.get("name")): c for c in profile_columns or []}
    lines = []
    for name in sorted(ambiguous):
        col = by_name.get(name, {})
        samples = [shape_redact(v) for v in _candidate_values(col)[:3]]
        lines.append(
            f"- column={name!r} dtype={col.get('dtype')!r} null_pct={col.get('null_pct')} "
            f"distinct_pct={col.get('distinct_pct')} patterns={col.get('patterns') or {}} "
            f"sample_shapes={samples}"
        )
    try:
        resp = llm_client.complete(
            LLM_SYSTEM, "Columns:\n" + "\n".join(lines), json_schema=LLM_SCHEMA, max_tokens=1500
        )
        data = llm_client.parse_json_text(resp.text)
        verdicts = {
            str(v["column"]): v
            for v in (data.get("columns") or [])
            if isinstance(v, dict) and str(v.get("column")) in ambiguous
        }
    except Exception as exc:  # noqa: BLE001 - LLM is an optional refinement
        log.debug("pii llm refinement skipped: %s", type(exc).__name__)
        return suggestions
    out = []
    for s in suggestions:
        v = verdicts.get(s["column"])
        if v is None:
            out.append(s)
            continue
        try:
            score = round(min(max(float(v.get("score")), 0.0), 1.0), 2)
        except (TypeError, ValueError):
            out.append(s)
            continue
        reason = str(v.get("reason") or "").strip()[:200]
        reasons = list(s["reasons"]) + ([f"llm: {reason}"] if reason else [])
        out.append({**s, "score": score, "reasons": reasons})
    return out


def refresh_pii_suggestions(db: Session, dataset: models.Dataset, profile: models.Profile) -> None:
    """Recompute and stage ``pii_suggestions`` for ``dataset`` from ``profile``.

    Creates the knowledge row if absent; stages changes (the caller commits).
    NEVER raises — a detector bug must not fail profiling or pack reconciliation.
    """
    try:
        k = dataset.knowledge
        cols = list(profile.columns or [])
        pii = list(k.pii_columns or []) if k is not None else []
        prior = list(k.pii_suggestions or []) if k is not None else []
        suggestions = llm_refine(suggest_pii(cols, pii, prior), cols)
        if k is None:
            k = models.TableKnowledge(dataset_id=dataset.id)
            db.add(k)
            dataset.knowledge = k
        # Reassign (never mutate in place): plain JSON columns don't track mutation.
        k.pii_suggestions = suggestions
    except Exception as exc:  # noqa: BLE001 - classification must never fail profiling
        # Type only: the message could quote a value from the profile evidence.
        log.warning("pii suggestion refresh failed for dataset %s: %s", dataset.id, type(exc).__name__)

"""Pure tests for the profile-time PII detector (#245)."""

import json

import pytest

from app.core import pii_detect as pd_
from app.core.pii_detect import (
    classify_column,
    llm_refine,
    luhn_valid,
    name_tokens,
    shape_redact,
    suggest_pii,
)
from app.llm.providers import LlmResponse


def col(name, samples=(), top=(), patterns=None, dtype="TEXT"):
    return {
        "name": name,
        "dtype": dtype,
        "null_pct": 0.0,
        "distinct_pct": 1.0,
        "patterns": patterns or {},
        "sample_values": list(samples),
        "top_values": [{"value": v, "count": 1} for v in top],
    }


# ---------------------------------------------------------------- lexicon ----
@pytest.mark.parametrize("name", ["email_address", "customerEmail", "EMAIL", "contact email"])
def test_email_name_token_hits_on_word_boundaries(name):
    out = classify_column(col(name))
    assert out["score"] >= 0.6
    assert out["category"] == "email"
    assert any("'email'" in r for r in out["reasons"])


@pytest.mark.parametrize("name", ["themail", "remainder", "emailing_list"])
def test_substrings_do_not_hit(name):
    assert classify_column(col(name))["score"] == 0.0


@pytest.mark.parametrize(
    "name,category",
    [
        ("ssn", "national_id"),
        ("social_security_number", "national_id"),
        ("PhoneNumber", "phone"),
        ("date_of_birth", "date_of_birth"),
        ("dob", "date_of_birth"),
        ("credit_card_number", "credit_card"),
        ("passport_no", "national_id"),
    ],
)
def test_strong_tokens(name, category):
    out = classify_column(col(name))
    assert out["score"] == pytest.approx(0.6)
    assert out["category"] == category


@pytest.mark.parametrize(
    "name,category",
    [("first_name", "person_name"), ("lastName", "person_name"), ("street_address", "address"),
     ("ip", "ip_address"), ("zip", "address")],
)
def test_weak_tokens(name, category):
    out = classify_column(col(name))
    assert out["score"] == pytest.approx(0.3)
    assert out["category"] == category


@pytest.mark.parametrize("name", ["product_name", "last_updated", "first_seen", "category_name", "zipper"])
def test_weak_false_positives_do_not_score(name):
    assert classify_column(col(name))["score"] == 0.0


def test_name_tokens_split_camel_snake_and_space():
    assert name_tokens("customerEmailAddress") == ["customer", "email", "address"]
    assert name_tokens("HTTPServer_ip") == ["http", "server", "ip"]
    assert name_tokens("Date of Birth") == ["date", "of", "birth"]


# ------------------------------------------------------------------- luhn ----
def test_luhn_known_good_and_bad():
    assert luhn_valid("4111111111111111")
    assert luhn_valid("4111 1111 1111 1111")
    assert luhn_valid("5500-0000-0000-0004")
    assert not luhn_valid("4111111111111112")
    assert not luhn_valid("1234567812345678")
    assert not luhn_valid("")


GOOD_CARDS = ["4111111111111111", "5500000000000004", "340000000000009", "6011000000000004",
              "4012888888881881", "5105105105105100"]
BAD_CARDS = ["4111111111111112", "5500000000000005", "340000000000008", "6011000000000005",
             "4012888888881882", "5105105105105101"]


def test_card_values_with_luhn_score():
    out = classify_column(col("ref", samples=GOOD_CARDS))
    assert out["score"] == pytest.approx(0.4)
    assert out["category"] == "credit_card"
    assert "6/6 sampled values match card number (Luhn-valid)" in out["reasons"]


def test_card_shaped_values_without_luhn_get_no_points():
    assert classify_column(col("ref", samples=BAD_CARDS))["score"] == 0.0


def test_numeric_card_values_are_checked_too():
    out = classify_column(col("ref", samples=[int(c) for c in GOOD_CARDS], dtype="INTEGER"))
    assert out["category"] == "credit_card"


# ----------------------------------------------------------- value shapes ----
def _emails(n):
    return [f"u{i}@example.com" for i in range(n)]


def test_value_fraction_threshold_9_of_15_scores():
    vals = _emails(9) + [f"plain{i}" for i in range(6)]
    out = classify_column(col("contact", samples=vals[:5], top=vals[5:]))
    assert out["score"] == pytest.approx(0.4)
    assert "9/15 sampled values match email" in out["reasons"]


def test_value_fraction_threshold_2_of_15_does_not_score():
    vals = _emails(2) + [f"plain{i}" for i in range(13)]
    assert classify_column(col("contact", samples=vals[:5], top=vals[5:]))["score"] == 0.0


@pytest.mark.parametrize(
    "values,category",
    [
        (["+14165550123", "+442071838750", "+61293744000"], "phone"),
        (["(416) 555-0123", "416-555-0199", "+1 416 555 0100"], "phone"),
        (["123-45-6789", "234-56-7890", "345-67-8901"], "national_id"),
        (["046 454 286", "130 692 544", "193 456 787"], "national_id"),  # Luhn-valid SINs
        (["AB123456C", "CE654321D", "JG103759A"], "national_id"),
        (["10.0.0.1", "192.168.1.20", "8.8.8.8"], "ip_address"),
    ],
)
def test_value_detectors_true_positives(values, category):
    out = classify_column(col("field", samples=values))
    assert out["score"] == pytest.approx(0.4), out
    assert out["category"] == category


@pytest.mark.parametrize(
    "values",
    [
        ["4165550123", "4165550199", "4165550100"],  # bare 10-digit ints: ids, not phones
        ["000-12-3456", "666-12-3456", "900-12-3456"],  # never-issued SSN areas
        ["046 454 287", "130 692 545", "193 456 788"],  # SIN shape without Luhn
        ["256.1.1.1", "1.2.3", "10.0.0.300"],  # not IPv4
        ["2024-01-15", "2024-02-01", "2023-12-31"],  # dates
        ["12:30:00", "08:15:00", "23:59:59"],
    ],
)
def test_value_detectors_false_positives(values):
    assert classify_column(col("field", samples=values))["score"] == 0.0


def test_too_few_values_do_not_score():
    assert classify_column(col("field", samples=["a@b.co", "c@d.co"]))["score"] == 0.0


def test_profiler_email_ratio_scores_and_signals_add_up():
    out = classify_column(col("email", samples=_emails(5), patterns={"email": 0.97}))
    assert out["score"] == 1.0  # 0.6 + 0.4 + 0.4 clamped
    assert "profiler: 97% of scanned values are email-shaped" in out["reasons"]
    assert classify_column(col("x", patterns={"email": 0.4}))["score"] == 0.0


def test_reasons_never_contain_sampled_values():
    secrets = ["jane.doe@corp.com", "123-45-6789", "4111111111111111", "+14165550123"]
    for s in secrets:
        out = classify_column(col("email", samples=[s] * 3 + [s + "x"], top=[s]))
        assert s not in json.dumps(out)


# --------------------------------------------------------------- suggest ----
def test_suggest_floor_and_skips_enforced():
    cols = [col("email"), col("first_name"), col("amount"), col("ssn")]
    out = suggest_pii(cols, pii_columns=["SSN"], prior=[])
    assert [s["column"] for s in out] == ["email", "first_name"]
    assert all(s["status"] == "suggested" for s in out)
    assert out[0]["score"] >= out[1]["score"]


def test_suggest_caps_at_50():
    cols = [col(f"email_{i}") for i in range(80)]
    assert len(suggest_pii(cols, [], [])) == pd_.MAX_SUGGESTIONS


def test_dismissed_is_sticky_and_accepted_preserved_scores_refresh():
    prior = [
        {"column": "email", "category": "email", "score": 0.1, "reasons": [], "status": "dismissed"},
        {"column": "phone", "category": "phone", "score": 0.2, "reasons": [], "status": "accepted"},
        {"column": "first_name", "category": "person_name", "score": 0.9, "reasons": [],
         "status": "suggested"},
        {"column": "gone_col", "category": "email", "score": 0.6, "reasons": [], "status": "dismissed"},
    ]
    out = {s["column"]: s for s in suggest_pii(
        [col("email"), col("phone"), col("first_name")], pii_columns=["phone"], prior=prior
    )}
    assert out["email"]["status"] == "dismissed"
    assert out["email"]["score"] == pytest.approx(0.6)  # refreshed
    assert out["phone"]["status"] == "accepted"  # kept even though enforced
    assert out["first_name"]["status"] == "suggested"
    assert out["first_name"]["score"] == pytest.approx(0.3)  # stale 0.9 refreshed
    assert out["gone_col"]["status"] == "dismissed"  # the decision record survives


# ------------------------------------------------------------------- llm ----
def test_shape_redact():
    assert shape_redact("jo.doe@x.com") == "aa.aaa@a.aaa"
    assert shape_redact("123-45-6789") == "999-99-9999"
    assert shape_redact("+1 (416) 555") == "+9 (999) 999"


def test_llm_off_returns_heuristics_unchanged():
    sugg = suggest_pii([col("first_name")], [], [])
    assert llm_refine(sugg, [col("first_name")]) == sugg


def test_llm_refines_ambiguous_band_with_shapes_only(monkeypatch):
    from app.llm import client as llm_client

    seen = {}

    def fake_complete(system, prompt, json_schema=None, **_kw):
        seen["prompt"] = prompt
        assert json_schema is pd_.LLM_SCHEMA
        return LlmResponse(text=json.dumps({"columns": [
            {"column": "first_name", "score": 0.85, "reason": "person given names"},
            {"column": "email", "score": 0.0, "reason": "should be ignored (not ambiguous)"},
        ]}))

    monkeypatch.setattr(llm_client, "llm_enabled", lambda: True)
    monkeypatch.setattr(llm_client, "complete", fake_complete)
    cols = [col("first_name", samples=["Jane", "Omar", "Li"]), col("email", patterns={"email": 1.0})]
    out = {s["column"]: s for s in llm_refine(suggest_pii(cols, [], []), cols)}
    assert out["first_name"]["score"] == pytest.approx(0.85)
    assert out["first_name"]["reasons"][-1] == "llm: person given names"
    assert out["first_name"]["reasons"][0] == "name contains 'name'"  # evidence kept
    assert out["email"]["score"] == pytest.approx(1.0)  # outside the band: untouched
    assert "Jane" not in seen["prompt"] and "aaaa" in seen["prompt"]


def test_llm_failure_keeps_heuristics(monkeypatch):
    from app.llm import client as llm_client

    def boom(*_a, **_kw):
        raise TimeoutError("provider timed out")

    monkeypatch.setattr(llm_client, "llm_enabled", lambda: True)
    monkeypatch.setattr(llm_client, "complete", boom)
    sugg = suggest_pii([col("first_name")], [], [])
    assert llm_refine(sugg, [col("first_name")]) == sugg

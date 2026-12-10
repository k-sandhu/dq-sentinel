"""Per-check pass/warn/fail thresholds (#199, epic #198).

One pure evaluator, ``compute_status``, is the single pass/warn/fail boundary
for a check result — the live runner calls it, and a future preview/back-test
(#200/#201) will call the same function so a preview verdict is identical to the
eventual live verdict.

Model (all optional, stored in ``Check.params`` — no migration):

* ``threshold_mode``: ``count`` (default) compares the raw violation count;
  ``ratio`` compares ``violation_count / max(rows_evaluated, 1)``.
* ``fail_at``: violations above this fail (severity-mapped). In count mode the
  legacy ``tolerance`` param is the same knob.
* ``warn_at``: violations above this (and ``<= fail_at``) warn.

Band (boundaries are inclusive on the lower side)::

    basis <= warn_at            -> pass
    warn_at < basis <= fail_at  -> warn
    basis > fail_at             -> severity-mapped (error -> fail, info/warn -> warn)

With no ``warn_at`` the band collapses to today's rule — ``basis <= fail_at``
passes, anything above is severity-mapped — so a tolerance-only (or
threshold-less) check produces exactly the status it always has.

Effective thresholds resolve by precedence, whole-block (the first level that
sets any threshold key wins, so a count ``warn_at`` is never paired with a
ratio ``fail_at`` from another level): ``check.params`` →
``DatasetMonitorPack.config['sensitivity']`` → ``Settings`` defaults.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # check_types imports this module for validation; avoid the cycle
    from app.core.check_types import CheckResult

THRESHOLD_MODES = ("count", "ratio")
THRESHOLD_KEYS = ("threshold_mode", "fail_at", "warn_at", "tolerance")

# severity -> status when the basis is above fail_at (unchanged from the
# pre-#199 runner._status_for).
_SEVERITY_STATUS = {"info": "warn", "warn": "warn", "error": "fail"}


@dataclass(frozen=True)
class Thresholds:
    mode: str = "count"
    fail_at: float = 0
    warn_at: float | None = None
    source: str = "default"  # check | monitor_pack | default

    def basis(self, result: CheckResult) -> float:
        if self.mode == "ratio":
            # max(.., 1): an empty table (0 rows) has basis 0, never a ZeroDivisionError.
            return result.violation_count / max(result.rows_evaluated or 0, 1)
        return result.violation_count

    def as_metrics(self, result: CheckResult) -> dict[str, Any]:
        """The ``effective_threshold`` block recorded on every CheckRun (auditability)."""
        basis = self.basis(result)
        return {
            "threshold_mode": self.mode,
            "fail_at": self.fail_at,
            "warn_at": self.warn_at,
            "threshold_source": self.source,
            "basis": round(basis, 6) if isinstance(basis, float) else basis,
        }


# Check types whose runner already applies its OWN warn/fail band to a measure
# other than the violation count (recon: the cross-connection gap, #230). Their
# warn_at/fail_at params mean something else, so the generic band never applies:
# they get the neutral default (any violation row -> severity status).
SELF_JUDGED_TYPES = frozenset({"recon_row_count", "recon_aggregate"})


def compute_status(result: CheckResult, thresholds: Thresholds, severity: str) -> str:
    """Pure pass/warn/fail verdict. No DB, no I/O — shared by runner and preview."""
    basis = thresholds.basis(result)
    if thresholds.warn_at is not None and basis <= thresholds.warn_at:
        return "pass"
    if basis <= thresholds.fail_at:
        return "pass" if thresholds.warn_at is None else "warn"
    return _SEVERITY_STATUS.get(severity, "fail")


# ---- parsing -----------------------------------------------------------------


def _number(name: str, value: Any) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"'{name}' must be a number")
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"'{name}' must be a number") from None
    if not math.isfinite(n):
        raise ValueError(f"'{name}' must be a finite number")
    return int(n) if n.is_integer() else n


def _has_threshold(block: dict[str, Any] | None) -> bool:
    return isinstance(block, dict) and any(block.get(k) not in (None, "") for k in THRESHOLD_KEYS)


def _from_block(block: dict[str, Any], source: str) -> Thresholds:
    mode = str(block.get("threshold_mode") or "count").lower()
    if mode not in THRESHOLD_MODES:
        raise ValueError(f"'threshold_mode' must be one of {list(THRESHOLD_MODES)}")
    fail_raw = block.get("fail_at")
    if fail_raw not in (None, ""):
        fail_at = _number("fail_at", fail_raw)
    elif mode == "count":
        # Legacy knob, read exactly as the pre-#199 runner did.
        fail_at = int(block.get("tolerance", 0) or 0)
    else:
        fail_at = 0
    warn_raw = block.get("warn_at")
    warn_at = _number("warn_at", warn_raw) if warn_raw not in (None, "") else None
    if warn_at is not None and warn_at > fail_at:
        # Mixed/invalid stored config: no warn zone rather than an inverted band.
        warn_at = None
    return Thresholds(mode=mode, fail_at=fail_at, warn_at=warn_at, source=source)


def resolve_thresholds(
    params: dict[str, Any] | None,
    pack_config: dict[str, Any] | None = None,
    settings: Any = None,
) -> Thresholds:
    """Effective thresholds: check params → monitor-pack sensitivity → Settings."""
    if _has_threshold(params):
        return _from_block(params or {}, "check")
    sensitivity = (pack_config or {}).get("sensitivity") if isinstance(pack_config, dict) else None
    if _has_threshold(sensitivity):
        return _from_block(sensitivity, "monitor_pack")
    if settings is not None:
        fail_ratio = getattr(settings, "default_fail_ratio", None)
        if fail_ratio is not None:
            return _from_block(
                {
                    "threshold_mode": "ratio",
                    "fail_at": fail_ratio,
                    "warn_at": getattr(settings, "default_warn_ratio", None),
                },
                "default",
            )
        return Thresholds(fail_at=int(getattr(settings, "default_tolerance", 0) or 0))
    return Thresholds()


def thresholds_for_check(db, check) -> Thresholds:
    """Resolve the effective thresholds for a persisted check (one pack lookup)."""
    from app.config import get_settings
    from app.models import DatasetMonitorPack

    if getattr(check, "check_type", None) in SELF_JUDGED_TYPES:
        return Thresholds()
    params = check.params or {}
    pack_config = None
    if not _has_threshold(params):
        pack = (
            db.query(DatasetMonitorPack.config)
            .filter(DatasetMonitorPack.dataset_id == check.dataset_id)
            .first()
        )
        pack_config = pack[0] if pack else None
    return resolve_thresholds(params, pack_config, get_settings())


def validate_threshold_params(params: dict[str, Any]) -> dict[str, Any]:
    """Validate + normalize the threshold keys of a check's params (in place copy).

    Raises ValueError (→ 422) on a bad mode, a non-numeric/negative value, a
    ratio outside [0, 1], ``warn_at`` without a fail threshold, or
    ``warn_at > fail_at``.
    """
    out = dict(params)
    mode_raw = out.get("threshold_mode")
    if mode_raw not in (None, ""):
        mode = str(mode_raw).lower()
        if mode not in THRESHOLD_MODES:
            raise ValueError(f"'threshold_mode' must be one of {list(THRESHOLD_MODES)}")
        out["threshold_mode"] = mode
    else:
        out.pop("threshold_mode", None)
        mode = "count"
    for key in ("tolerance", "fail_at", "warn_at"):
        if out.get(key) in (None, ""):
            out.pop(key, None)
            continue
        n = _number(key, out[key])
        if n < 0:
            raise ValueError(f"'{key}' must be >= 0")
        if mode == "ratio" and key != "tolerance" and n > 1:
            raise ValueError(f"'{key}' is a ratio in ratio mode and must be between 0 and 1")
        out[key] = n
    if mode == "count" and "fail_at" in out and "tolerance" in out and out["fail_at"] != out["tolerance"]:
        raise ValueError("Set either 'tolerance' or 'fail_at' (they are the same count threshold), not both")
    if "warn_at" in out:
        fail_at = out.get("fail_at", out.get("tolerance") if mode == "count" else None)
        if fail_at is None:
            raise ValueError("'warn_at' requires 'fail_at'")
        if out["warn_at"] > fail_at:
            raise ValueError("'warn_at' must be <= 'fail_at'")
    return out

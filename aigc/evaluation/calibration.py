"""Calibration of the recorded task assessments against what actually happened.

Only reviewed rows carry an outcome (`delivered_unreviewed` rows have no review signal), so every rate
here is conditional on a task having been reviewed. That is a selection effect: low-risk tasks are
mostly delivered unreviewed, so levels such as "low" are thin by construction.
"""

import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import aigc.core  # noqa: F401  (import order: aigc.core must load before aigc.verification)
from aigc.core.experience import Experience

LEVELS = ("low", "medium", "high")
ORDERED_DIMENSIONS = ("difficulty", "uncertainty", "risk")
MIN_PER_LEVEL = 10

_is_success = Experience._is_success


def wilson(k: int, n: int, z: float = 1.96) -> Tuple[float, float]:
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1.0 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4))


def reviewed(rows: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return [r for r in rows if r.get("status") != "delivered_unreviewed"]


def _group(rows: Sequence[Mapping[str, Any]], dim: str) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        key = str(r.get(dim) or "unknown")
        g = out.setdefault(key, {"n": 0, "success": 0})
        g["n"] += 1
        g["success"] += 1 if _is_success(r, "worker") else 0
    for g in out.values():
        g["rate"] = round(g["success"] / g["n"], 4) if g["n"] else None
        g["wilson95"] = wilson(g["success"], g["n"])
    return out


def _ordered(levels: Mapping[str, Mapping[str, Any]], min_per_level: int) -> Optional[bool]:
    """True when the success rate does not rise with the assessed level; None if a level is too thin."""
    rates = []
    for lv in LEVELS:
        g = levels.get(lv)
        if not g or g["n"] < min_per_level:
            return None
        rates.append(g["rate"])
    return bool(rates[0] >= rates[1] >= rates[2])


def calibration(rows: Sequence[Mapping[str, Any]], min_per_level: int = MIN_PER_LEVEL) -> Dict[str, Any]:
    rev = reviewed(rows)
    out: Dict[str, Any] = {
        "reviewed_rows": len(rev),
        "unreviewed_rows": len(rows) - len(rev),
        "min_per_level": min_per_level,
        "dimensions": {},
        "note": (
            "success = delivered, deterministic checks passed, first review approved, no thumbs-down. "
            "A well-calibrated assessment has a success rate that falls as the assessed level rises; "
            "'ordered' is None until every level has enough reviewed rows."
        ),
    }
    for dim in ORDERED_DIMENSIONS:
        levels = _group(rev, dim)
        out["dimensions"][dim] = {"levels": levels, "ordered": _ordered(levels, min_per_level)}
    out["dimensions"]["category"] = {"levels": _group(rev, "category"), "ordered": None}

    with_reviewer = [r for r in rev if r.get("reviewer")]
    changed = [
        r for r in with_reviewer
        if r.get("corrected") or r.get("disagreement") or (r.get("first_verdict") not in (None, "approve"))
    ]
    out["review_yield"] = {
        "reviewed_with_reviewer": len(with_reviewer),
        "review_changed_outcome": len(changed),
        "rate": round(len(changed) / len(with_reviewer), 4) if with_reviewer else None,
    }

    unrev = [r for r in rows if r.get("status") == "delivered_unreviewed"]
    fb_down = sum(1 for r in unrev if str(r.get("user_feedback") or "").lower() == "down")
    fb_any = sum(1 for r in unrev if str(r.get("user_feedback") or "").lower() in ("up", "down"))
    out["unreviewed_feedback"] = {
        "rows": len(unrev),
        "with_feedback": fb_any,
        "thumbs_down": fb_down,
        "note": "Misses among unreviewed rows are only visible through user thumbs-down.",
    }
    return out

"""Replay of the Beta-Binomial candidate scoring, with parity against the real implementation.

Defaults and the success rule are read from `aigc.core.experience` (never copied), so the replay
cannot drift from the kernel. The kernel is not changed and nothing here is applied to it.

What the data can and cannot show: each row only records the outcome for the agent that actually ran,
so we can score how well a prior *predicts* that agent's next outcome (prequential Brier / log-loss).
We cannot tell whether a different choice would have done better, so `z` (LCB strictness) and
`min_samples` only change rankings and are NOT identifiable from this data.
"""

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import aigc.core  # noqa: F401
from aigc.core import experience as _exp
from aigc.evaluation.sources import chronological

_is_success = _exp.Experience._is_success
_is_score_sample = _exp.Experience._is_score_sample

GRID_STRENGTH = (0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0)
GRID_MEAN = (0.3, 0.5, 0.7, 0.9)
MIN_EVAL_ROWS = 30
HOLDOUT_FRAC = 0.3
MIN_HOLDOUT = 10
T_THRESHOLD = 2.0
MIN_GAIN = 0.002
_EPS = 1e-9


@dataclass(frozen=True)
class ScoreParams:
    min_samples: int
    alpha: float
    beta: float
    z: float


def default_params() -> ScoreParams:
    return ScoreParams(
        min_samples=_exp._MIN_SAMPLES_FOR_ADJUSTMENT,
        alpha=_exp._PRIOR_ALPHA,
        beta=_exp._PRIOR_BETA,
        z=_exp._LCB_Z,
    )


def score_candidates_param(
    rows: Sequence[Mapping[str, Any]],
    category: str,
    candidates: Sequence[str],
    role: str = "worker",
    params: Optional[ScoreParams] = None,
) -> Dict[str, Dict[str, Any]]:
    """Same selection and maths as `Experience.score_candidates`, with parameters."""
    p = params or default_params()
    field_name = "reviewer" if role == "reviewer" else "worker"
    relevant = [
        r for r in rows
        if _is_score_sample(r, role) and (not category or r.get("category") == category)
    ]
    out: Dict[str, Dict[str, Any]] = {}
    for aid in candidates:
        hist = [r for r in relevant if r.get(field_name) == aid]
        n = len(hist)
        if n < p.min_samples:
            out[aid] = {"score": 0.50, "lcb": 0.50, "samples": n}
            continue
        successes = sum(1 for r in hist if _is_success(r, role))
        alpha = p.alpha + float(successes)
        beta = p.beta + float(n - successes)
        total = alpha + beta
        mean = alpha / total
        se = math.sqrt((mean * (1.0 - mean)) / (total + 1.0))
        lcb = round(max(0.0, mean - p.z * se), 4)
        out[aid] = {"score": lcb, "lcb": lcb, "samples": n}
    return out


def prequential(rows: Sequence[Mapping[str, Any]], role: str, alpha: float, beta: float) -> List[Dict[str, Any]]:
    """Chronological one-step-ahead predictions: each row is predicted from earlier rows only."""
    field_name = "reviewer" if role == "reviewer" else "worker"
    hist: Dict[Tuple[Any, Any], Tuple[int, int]] = {}
    out: List[Dict[str, Any]] = []
    for r in chronological(list(rows)):
        agent = r.get(field_name)
        if not agent or not _is_score_sample(r, role):
            continue
        key = (r.get("category"), agent)
        s, n = hist.get(key, (0, 0))
        pred = (alpha + s) / (alpha + beta + n)
        y = 1 if _is_success(r, role) else 0
        out.append(
            {
                "p": pred,
                "y": y,
                "brier": (pred - y) ** 2,
                "logloss": -(y * math.log(max(pred, _EPS)) + (1 - y) * math.log(max(1.0 - pred, _EPS))),
            }
        )
        hist[key] = (s + y, n + 1)
    return out


def _mean(xs: Sequence[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def _paired_t(diffs: Sequence[float]) -> Tuple[float, float]:
    """(mean, t) for paired per-row differences; t is 0 or inf when the spread is zero."""
    m = _mean(diffs)
    if len(diffs) < 2:
        return m, 0.0
    var = sum((d - m) ** 2 for d in diffs) / (len(diffs) - 1)
    if var <= 0:
        return m, (math.inf if m > 0 else 0.0)
    return m, m / math.sqrt(var / len(diffs))


def evaluate_role(rows: Sequence[Mapping[str, Any]], role: str) -> Dict[str, Any]:
    d = default_params()
    base = prequential(rows, role, d.alpha, d.beta)
    n = len(base)
    res: Dict[str, Any] = {
        "role": role,
        "n": n,
        "defaults": {
            "alpha": d.alpha,
            "beta": d.beta,
            "brier": round(_mean([b["brier"] for b in base]), 4) if n else None,
            "logloss": round(_mean([b["logloss"] for b in base]), 4) if n else None,
        },
    }
    holdout = int(round(n * HOLDOUT_FRAC))
    if n < MIN_EVAL_ROWS or holdout < MIN_HOLDOUT:
        res["status"] = "insufficient_data"
        res["detail"] = (
            f"need at least {MIN_EVAL_ROWS} reviewed {role} outcomes (and {MIN_HOLDOUT} held out); have {n}. "
            "Keep the defaults."
        )
        return res

    split = n - holdout
    best_key: Optional[Tuple[float, float]] = None
    best_train = math.inf
    best_preds: List[Dict[str, Any]] = base
    for s in GRID_STRENGTH:
        for m in GRID_MEAN:
            preds = prequential(rows, role, s * m, s * (1.0 - m))
            train = sum(p["brier"] for p in preds[:split])
            if train < best_train:
                best_train, best_key, best_preds = train, (s, m), preds
    assert best_key is not None
    s, m = best_key
    diffs = [base[i]["brier"] - best_preds[i]["brier"] for i in range(split, n)]
    gain, t = _paired_t(diffs)
    res["best_on_train"] = {"alpha": round(s * m, 4), "beta": round(s * (1.0 - m), 4)}
    res["holdout"] = {"rows": holdout, "mean_brier_gain": round(gain, 5), "t": None if math.isinf(t) else round(t, 3)}
    same = abs(s * m - d.alpha) < 1e-9 and abs(s * (1.0 - m) - d.beta) < 1e-9
    if not same and gain >= MIN_GAIN and t >= T_THRESHOLD:
        res["status"] = "consider_change"
        res["detail"] = "A different prior predicted held-out outcomes better by more than noise. Review before changing anything."
    else:
        res["status"] = "keep_defaults"
        res["detail"] = "No prior beat the defaults on held-out rows by more than noise."
    return res


def replay_report(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    return {
        "roles": {role: evaluate_role(rows, role) for role in ("worker", "reviewer")},
        "not_identifiable": (
            "z (LCB strictness) and min_samples only reorder candidates, and rows only record the agent "
            "that ran, so their effect on outcomes cannot be measured from this data."
        ),
        "applied": False,
    }

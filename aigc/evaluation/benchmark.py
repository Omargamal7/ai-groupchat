"""Regression benchmark for the real `aigc.core.router.assess` (nothing is reimplemented here).

Two different checks, kept apart on purpose:
  * golden: a snapshot of what `assess()` returns today. It changes only when a rule or threshold
    changes, and is regenerated deliberately (`python -m aigc.evaluation snapshot --write`).
  * intended: labels written by the author of the cases. They are judgment, not ground truth, so the
    report lists the misses for a human to weigh instead of treating them as failures.
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import aigc.core  # noqa: F401
from aigc.core.router import assess

DATA_DIR = Path(__file__).resolve().parent / "data"
CASES_PATH = DATA_DIR / "assess_cases.json"
GOLDEN_PATH = DATA_DIR / "assess_golden.json"
FIELDS = ("category", "risk", "difficulty", "uncertainty", "needs_review")


def load_cases(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    doc = json.loads((path or CASES_PATH).read_text(encoding="utf-8"))
    return list(doc["cases"])


def run_assess(cases: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for c in cases:
        a = assess(str(c["task"]), c.get("context"))
        out[str(c["id"])] = {f: getattr(a, f) for f in FIELDS}
    return out


def load_golden(path: Optional[Path] = None) -> Dict[str, Any]:
    return json.loads((path or GOLDEN_PATH).read_text(encoding="utf-8"))


def golden_diff(results: Mapping[str, Mapping[str, Any]], golden: Mapping[str, Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Cases whose current output differs from the snapshot."""
    changed: List[Dict[str, Any]] = []
    for cid in sorted(set(results) | set(golden)):
        cur, old = results.get(cid), golden.get(cid)
        if cur != old:
            changed.append({"id": cid, "was": old, "now": cur})
    return changed


def score(cases: Sequence[Mapping[str, Any]], results: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    n = len(cases)
    correct = {f: 0 for f in FIELDS}
    misses: List[Dict[str, Any]] = []
    tp = fp = fn = tn = 0
    for c in cases:
        got = results[str(c["id"])]
        exp = c["expected"]
        for f in FIELDS:
            if got[f] == exp[f]:
                correct[f] += 1
            else:
                misses.append({"id": c["id"], "field": f, "expected": exp[f], "got": got[f], "note": c.get("note", "")})
        e, g = bool(exp["needs_review"]), bool(got["needs_review"])
        tp += e and g
        fp += (not e) and g
        fn += e and (not g)
        tn += (not e) and (not g)
    acc = {f: round(correct[f] / n, 4) if n else None for f in FIELDS}
    return {
        "cases": n,
        "accuracy": acc,
        "needs_review": {
            "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": round(tp / (tp + fp), 4) if (tp + fp) else None,
            "recall": round(tp / (tp + fn), 4) if (tp + fn) else None,
        },
        "misses": misses,
        "note": "Intended labels are the case author's judgment, not ground truth; misses are for review.",
    }


def snapshot(cases: Optional[Sequence[Mapping[str, Any]]] = None) -> Dict[str, Any]:
    cs = list(cases) if cases is not None else load_cases()
    results = run_assess(cs)
    return {"version": 1, "outputs": results, "accuracy_floor": score(cs, results)["accuracy"]}


def write_snapshot(path: Optional[Path] = None) -> Path:
    p = path or GOLDEN_PATH
    p.write_text(json.dumps(snapshot(), indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return p

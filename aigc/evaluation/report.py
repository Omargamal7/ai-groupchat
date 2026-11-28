"""Assemble and render the evaluation report (read-only)."""

from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

import aigc.core  # noqa: F401
from aigc.evaluation import benchmark, calibration, replay, sources


def trace_summary(rows: Sequence[Mapping[str, Any]], traces: Mapping[str, Mapping[str, Any]]) -> Dict[str, Any]:
    row_ids = {str(r.get("trace_id")) for r in rows if r.get("trace_id")}
    checks: Dict[str, Dict[str, int]] = {}
    mismatched = 0
    by_id = {str(r.get("trace_id")): r for r in rows if r.get("trace_id")}
    for tid, tr in traces.items():
        for c in tr.get("checks") or []:
            if isinstance(c, dict) and c.get("name"):
                g = checks.setdefault(str(c["name"]), {"runs": 0, "failed": 0, "not_executed": 0})
                g["runs"] += 1
                g["failed"] += 0 if c.get("passed", True) else 1
                g["not_executed"] += 0 if c.get("executed", True) else 1
        row = by_id.get(tid)
        a = tr.get("assessment") if isinstance(tr.get("assessment"), dict) else {}
        if row and a and any(a.get(f) not in (None, row.get(f)) for f in ("difficulty", "risk", "uncertainty", "category")):
            mismatched += 1
    return {
        "traces": len(traces),
        "rows_without_trace": len(row_ids - set(traces)),
        "traces_without_row": len(set(traces) - row_ids),
        "assessment_mismatches": mismatched,
        "checks": checks,
        "note": "Traces keep only task_sha256, so assess() cannot be re-run on historical tasks.",
    }


def sufficiency(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    rev = calibration.reviewed(rows)
    workers: Dict[str, int] = {}
    for r in rev:
        if r.get("worker"):
            workers[str(r["worker"])] = workers.get(str(r["worker"]), 0) + 1
    ready = len(rev) >= replay.MIN_EVAL_ROWS
    return {
        "rows": len(rows),
        "reviewed_rows": len(rev),
        "reviewed_per_worker": workers,
        "needed_for_prior_tuning": replay.MIN_EVAL_ROWS,
        "ready_for_tuning": ready,
        "headline": (
            "Enough reviewed rows to evaluate priors."
            if ready
            else f"INSUFFICIENT DATA: {len(rev)} reviewed row(s); need at least {replay.MIN_EVAL_ROWS}. Keep the defaults."
        ),
    }


def build_report(home: Optional[Union[str, Path]] = None, experience: Optional[str] = None, traces: Optional[str] = None) -> Dict[str, Any]:
    base = Path(home) if home else sources.default_home()
    rows, exp_stats = sources.read_experience(experience or (base / "experience.jsonl"))
    trs, tr_stats = sources.read_traces(traces or (base / "traces"))
    return {
        "data": {"experience": exp_stats, "traces": tr_stats},
        "sufficiency": sufficiency(rows),
        "calibration": calibration.calibration(rows),
        "replay": replay.replay_report(rows),
        "traces": trace_summary(rows, trs),
        "kernel_changed": False,
    }


def build_benchmark_report() -> Dict[str, Any]:
    cases = benchmark.load_cases()
    results = benchmark.run_assess(cases)
    golden = benchmark.load_golden()
    scored = benchmark.score(cases, results)
    floor = golden.get("accuracy_floor", {})
    below = {f: {"floor": floor[f], "now": scored["accuracy"][f]} for f in floor if scored["accuracy"].get(f, 0) < floor[f]}
    return {
        "score": scored,
        "golden_changes": benchmark.golden_diff(results, golden.get("outputs", {})),
        "below_floor": below,
    }


def render_text(rep: Mapping[str, Any]) -> str:
    out: List[str] = []
    d = rep["data"]
    out.append(f"experience: {d['experience']['rows']} row(s) from {d['experience']['path']}"
               + (f"  [{d['experience']['note']}]" if d["experience"]["note"] else ""))
    out.append(f"traces:     {rep['traces']['traces']} file(s) from {d['traces']['path']}")
    out.append("")
    out.append(rep["sufficiency"]["headline"])
    for role, r in rep["replay"]["roles"].items():
        out.append(f"  {role}: {r['status']} (n={r['n']}) - {r.get('detail', '')}")
    out.append("")
    out.append("calibration (reviewed rows only):")
    for dim, v in rep["calibration"]["dimensions"].items():
        parts = [f"{lv}: {g['success']}/{g['n']}" for lv, g in sorted(v["levels"].items())]
        out.append(f"  {dim:<11} ordered={v['ordered']}  " + ", ".join(parts))
    ry = rep["calibration"]["review_yield"]
    out.append(f"  review yield: {ry['review_changed_outcome']}/{ry['reviewed_with_reviewer']}")
    if rep["traces"]["checks"]:
        out.append("deterministic checks seen in traces:")
        for name, g in sorted(rep["traces"]["checks"].items()):
            out.append(f"  {name}: runs={g['runs']} failed={g['failed']} not_executed={g['not_executed']}")
    out.append("")
    out.append("Nothing was applied or written; the kernel is unchanged. " + rep["replay"]["not_identifiable"])
    return "\n".join(out)


def render_benchmark_text(rep: Mapping[str, Any]) -> str:
    s = rep["score"]
    out = [f"assess() benchmark: {s['cases']} cases (intended labels are author judgment, not ground truth)"]
    out.append("accuracy: " + ", ".join(f"{k}={v}" for k, v in s["accuracy"].items()))
    nr = s["needs_review"]
    out.append(f"needs_review: precision={nr['precision']} recall={nr['recall']} (tp={nr['tp']} fp={nr['fp']} fn={nr['fn']} tn={nr['tn']})")
    out.append(f"golden changes since snapshot: {len(rep['golden_changes'])}")
    out.append(f"fields below recorded floor: {sorted(rep['below_floor']) or 'none'}")
    out.append(f"misses vs intended labels: {len(s['misses'])}")
    for m in s["misses"]:
        out.append(f"  {m['id']} {m['field']}: expected {m['expected']}, got {m['got']}" + (f"  ({m['note']})" if m["note"] else ""))
    return "\n".join(out)

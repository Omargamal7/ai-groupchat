"""CLI: python -m aigc.evaluation {report,benchmark,snapshot,export-inspect} ..."""

import argparse
import json
import sys
from typing import List, Optional

import aigc.core  # noqa: F401  (must load before aigc.verification)
from aigc.evaluation import benchmark, inspect_export, report


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m aigc.evaluation", description="Offline, read-only evaluation of routing data.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    rp = sub.add_parser("report", help="calibration + scoring replay over experience.jsonl and traces/")
    rp.add_argument("--home", help="data directory (default: $AI_GROUPCHAT_HOME or ~/.ai-groupchat)")
    rp.add_argument("--experience", help="path to experience.jsonl")
    rp.add_argument("--traces", help="path to the traces directory")
    rp.add_argument("--json", action="store_true")

    bp = sub.add_parser("benchmark", help="assess() regression benchmark")
    bp.add_argument("--json", action="store_true")
    bp.add_argument("--strict", action="store_true", help="exit 1 if outputs changed or fell below the recorded floor")

    sp = sub.add_parser("snapshot", help="regenerate the assess() golden snapshot")
    sp.add_argument("--write", action="store_true", help="actually write (otherwise just report what would change)")

    ep = sub.add_parser("export-inspect", help="write the benchmark as an Inspect-style JSONL dataset (unverified)")
    ep.add_argument("out")
    ep.add_argument("--force", action="store_true")

    a = ap.parse_args(argv)
    if a.cmd == "report":
        rep = report.build_report(home=a.home, experience=a.experience, traces=a.traces)
        print(json.dumps(rep, indent=1, sort_keys=True) if a.json else report.render_text(rep))
        return 0
    if a.cmd == "benchmark":
        rep = report.build_benchmark_report()
        print(json.dumps(rep, indent=1, sort_keys=True) if a.json else report.render_benchmark_text(rep))
        return 1 if a.strict and (rep["golden_changes"] or rep["below_floor"]) else 0
    if a.cmd == "snapshot":
        if a.write:
            print(f"wrote {benchmark.write_snapshot()}")
            return 0
        if not benchmark.GOLDEN_PATH.is_file():
            print("no snapshot yet; pass --write to create it.")
            return 0
        rep = report.build_benchmark_report()
        print(f"{len(rep['golden_changes'])} case(s) differ from the snapshot; pass --write to regenerate it.")
        return 0
    if a.cmd == "export-inspect":
        try:
            p = inspect_export.write_jsonl(benchmark.load_cases(), a.out, force=a.force)
        except FileExistsError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        print(f"wrote {p} (field names unverified against inspect_ai)")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

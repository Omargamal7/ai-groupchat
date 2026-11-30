"""Tests for aigc.evaluation: parity with the real scoring, gating, read-only access, benchmark guards."""

import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import aigc.core  # noqa: F401  (import order: aigc.core before aigc.verification)
from aigc.core import experience as exp_mod
from aigc.core.experience import Experience
from aigc.evaluation import benchmark, calibration, inspect_export, replay, report, sources

ROOT = Path(__file__).resolve().parent.parent


def row(i, worker="gpt", category="general", status="delivered", **kw):
    base = {
        "ts": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00",
        "trace_id": f"t{i}",
        "category": category,
        "difficulty": "low",
        "risk": "low",
        "uncertainty": "low",
        "worker": worker,
        "reviewer": "claude",
        "status": status,
        "deterministic_passed": True,
        "first_verdict": "approve",
        "corrected": False,
        "failed": False,
        "disagreement": False,
    }
    base.update(kw)
    return base


def write_jsonl(path, rows):
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


class ParityWithRealScoringTests(unittest.TestCase):
    def test_default_params_are_read_from_the_kernel_not_copied(self):
        d = replay.default_params()
        self.assertEqual((d.min_samples, d.alpha, d.beta, d.z), (3, 2.0, 2.0, 1.0))
        with mock.patch.object(exp_mod, "_PRIOR_ALPHA", 7.0):
            self.assertEqual(replay.default_params().alpha, 7.0)

    def test_matches_experience_score_candidates_on_random_data(self):
        rng = random.Random(1234)
        agents = ["gpt", "gemini", "claude", None]
        rows = []
        for i in range(300):
            rows.append(
                row(
                    i,
                    worker=rng.choice(agents),
                    category=rng.choice(["development", "education", "general"]),
                    status=rng.choice(["delivered", "delivered", "delivered_unreviewed", "escalated", "blocked"]),
                    reviewer=rng.choice(agents),
                    deterministic_passed=rng.random() > 0.2,
                    first_verdict=rng.choice(["approve", "approve", "revise", None]),
                    corrected=rng.random() < 0.15,
                    failed=rng.random() < 0.05,
                    user_feedback=rng.choice([None, None, "up", "down"]),
                )
            )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "experience.jsonl"
            write_jsonl(path, rows)
            real = Experience(path)
            loaded, _ = sources.read_experience(path)
            for role in ("worker", "reviewer"):
                for category in ("development", "education", "general", "", "no-such-category"):
                    want = real.score_candidates(category, ["gpt", "gemini", "claude"], role=role)
                    got = replay.score_candidates_param(loaded, category, ["gpt", "gemini", "claude"], role=role)
                    for aid, cs in want.items():
                        with self.subTest(role=role, category=category, aid=aid):
                            self.assertEqual(got[aid]["lcb"], cs.lcb)
                            self.assertEqual(got[aid]["samples"], cs.samples)

    def test_parameters_actually_change_the_result(self):
        rows = [row(i, worker="gpt") for i in range(10)]
        base = replay.score_candidates_param(rows, "general", ["gpt"])["gpt"]["lcb"]
        stronger = replay.score_candidates_param(
            rows, "general", ["gpt"], params=replay.ScoreParams(3, 20.0, 2.0, 1.0)
        )["gpt"]["lcb"]
        self.assertNotEqual(base, stronger)
        neutral = replay.score_candidates_param(rows, "general", ["gpt"], params=replay.ScoreParams(11, 2.0, 2.0, 1.0))
        self.assertEqual(neutral["gpt"]["lcb"], 0.5)


class PrequentialTests(unittest.TestCase):
    def test_each_row_is_predicted_from_earlier_rows_only(self):
        rows = [
            row(0, worker="gpt"),                       # success
            row(1, worker="gpt", corrected=True),       # failure
            row(2, worker="gpt"),                       # success
            row(3, worker="gpt", status="delivered_unreviewed"),  # excluded
        ]
        preds = replay.prequential(rows, "worker", 1.0, 1.0)
        self.assertEqual([round(p["p"], 4) for p in preds], [0.5, round(2 / 3, 4), 0.5])
        self.assertEqual([p["y"] for p in preds], [1, 0, 1])

    def test_order_is_chronological_not_file_order(self):
        a, b = row(5, worker="gpt"), row(1, worker="gpt", corrected=True)
        shuffled = replay.prequential([a, b], "worker", 1.0, 1.0)
        ordered = replay.prequential([b, a], "worker", 1.0, 1.0)
        self.assertEqual(shuffled, ordered)
        self.assertEqual([p["y"] for p in shuffled], [0, 1])

    def test_categories_do_not_share_history(self):
        rows = [row(0, category="a"), row(1, category="b")]
        self.assertEqual([p["p"] for p in replay.prequential(rows, "worker", 1.0, 1.0)], [0.5, 0.5])


class EvaluateRoleTests(unittest.TestCase):
    def test_insufficient_data_is_the_headline_for_tiny_inputs(self):
        for rows in ([], [row(0)], [row(i) for i in range(replay.MIN_EVAL_ROWS - 1)]):
            with self.subTest(n=len(rows)):
                res = replay.evaluate_role(rows, "worker")
                self.assertEqual(res["status"], "insufficient_data")
                self.assertIn("Keep the defaults", res["detail"])
        self.assertEqual(report.sufficiency([row(0)])["ready_for_tuning"], False)
        self.assertIn("INSUFFICIENT DATA", report.sufficiency([row(0)])["headline"])

    def test_a_better_prior_is_recommended_only_when_it_wins_on_held_out_rows(self):
        # 200 categories seen only 3 times each, true success rate 0.9: the default 0.5 prior is
        # clearly wrong and a prior near 0.9 predicts better on rows it never saw during selection.
        # (At 210 rows the same world is borderline and the gate declines in some seeds; 600 rows
        # recommends in every seed tried, so this test is not seed-fragile.)
        rng = random.Random(7)
        rows = []
        for i in range(600):
            rows.append(row(i, worker="gpt", category=f"cat{i % 200}", corrected=rng.random() > 0.9))
        res = replay.evaluate_role(rows, "worker")
        self.assertEqual(res["status"], "consider_change", res)
        best = res["best_on_train"]
        self.assertGreater(best["alpha"] / (best["alpha"] + best["beta"]), 0.6)
        self.assertGreater(res["holdout"]["mean_brier_gain"], replay.MIN_GAIN)

    def test_no_recommendation_when_defaults_are_already_fine(self):
        # One long, always-successful history: any prior converges, so the gain is below the bar.
        rows = [row(i, worker="gpt") for i in range(120)]
        res = replay.evaluate_role(rows, "worker")
        self.assertEqual(res["status"], "keep_defaults", res)

    def test_the_report_never_claims_to_apply_anything(self):
        rep = replay.replay_report([row(i) for i in range(5)])
        self.assertFalse(rep["applied"])
        self.assertIn("not be measured", rep["not_identifiable"])


class CalibrationTests(unittest.TestCase):
    def levels(self, rates, dim="difficulty", n=20):
        rows, i = [], 0
        for level, rate in zip(("low", "medium", "high"), rates):
            for k in range(n):
                rows.append(row(i, **{dim: level}, corrected=(k >= int(n * rate))))
                i += 1
        return rows

    def test_ordered_detects_monotonic_and_inverted_assessments(self):
        good = calibration.calibration(self.levels((0.9, 0.6, 0.3)))
        self.assertTrue(good["dimensions"]["difficulty"]["ordered"])
        bad = calibration.calibration(self.levels((0.3, 0.6, 0.9)))
        self.assertFalse(bad["dimensions"]["difficulty"]["ordered"])

    def test_thin_levels_are_not_judged(self):
        thin = calibration.calibration(self.levels((0.9, 0.6, 0.3), n=3))
        self.assertIsNone(thin["dimensions"]["difficulty"]["ordered"])

    def test_unreviewed_rows_are_excluded_and_counted(self):
        rows = [row(0), row(1, status="delivered_unreviewed", user_feedback="down")]
        cal = calibration.calibration(rows)
        self.assertEqual(cal["reviewed_rows"], 1)
        self.assertEqual(cal["unreviewed_feedback"]["thumbs_down"], 1)

    def test_wilson_interval_is_sane(self):
        lo, hi = calibration.wilson(8, 10)
        self.assertTrue(0.4 < lo < 0.8 < hi < 1.0)
        self.assertEqual(calibration.wilson(0, 0), (0.0, 1.0))


class ReadOnlyAccessTests(unittest.TestCase):
    def snapshot(self, root):
        out = {}
        for p in sorted(Path(root).rglob("*")):
            st = p.lstat()
            out[str(p.relative_to(root))] = (st.st_mode, st.st_mtime_ns, st.st_size, p.read_bytes() if p.is_file() and not p.is_symlink() else None)
        return out

    def test_report_leaves_the_data_directory_untouched_and_tolerates_junk(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            (home / "traces").mkdir(parents=True)
            exp = home / "experience.jsonl"
            exp.write_text(
                json.dumps(row(0)) + "\n\nnot json at all\n[1, 2]\n" + json.dumps(row(1, worker="gemini")) + "\n",
                encoding="utf-8",
            )
            os.chmod(exp, 0o600)
            good = {"trace_id": "t0", "checks": [{"name": "py_compile", "passed": False, "executed": True}], "assessment": {"difficulty": "high"}}
            (home / "traces" / "t0.json").write_text(json.dumps(good), encoding="utf-8")
            (home / "traces" / "bad.json").write_text("{broken", encoding="utf-8")
            (home / "traces" / "huge.json").write_text(" " * (sources.MAX_TRACE_BYTES + 1), encoding="utf-8")
            (home / "traces" / "link.json").symlink_to(home / "traces" / "t0.json")
            before = self.snapshot(home)

            rep = report.build_report(home=home)
            report.render_text(rep)

            self.assertEqual(self.snapshot(home), before, "the report modified the data directory")
            self.assertEqual(rep["data"]["experience"]["rows"], 2)
            self.assertEqual(rep["data"]["experience"]["malformed"], 2)
            self.assertEqual(rep["data"]["traces"]["traces"], 1)
            self.assertEqual(rep["data"]["traces"]["skipped"], 3)  # bad json, oversized, symlink
            self.assertEqual(rep["traces"]["checks"]["py_compile"]["failed"], 1)
            self.assertEqual(rep["traces"]["assessment_mismatches"], 1)

    def test_a_missing_data_directory_is_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "never-created"
            rep = report.build_report(home=home)
            self.assertFalse(home.exists())
            self.assertEqual(rep["sufficiency"]["reviewed_rows"], 0)
            self.assertIn("INSUFFICIENT DATA", report.render_text(rep))

    def test_symlinked_experience_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real.jsonl"
            write_jsonl(real, [row(0)])
            link = Path(tmp) / "experience.jsonl"
            link.symlink_to(real)
            rows, stats = sources.read_experience(link)
            self.assertEqual(rows, [])
            self.assertIn("not a regular file", stats["note"])


class BenchmarkTests(unittest.TestCase):
    def test_cases_are_well_formed_generic_and_unique(self):
        cases = benchmark.load_cases()
        self.assertGreaterEqual(len(cases), 30)
        self.assertEqual(len({c["id"] for c in cases}), len(cases))
        allowed = {
            "category": {"development", "education", "shopping", "general"},
            "risk": {"low", "medium", "high"},
            "difficulty": {"low", "medium", "high"},
            "uncertainty": {"low", "medium", "high"},
            "needs_review": {True, False},
        }
        for c in cases:
            self.assertEqual(set(c["expected"]), set(benchmark.FIELDS), c["id"])
            for f, v in c["expected"].items():
                self.assertIn(v, allowed[f], f"{c['id']}.{f}")

    def test_current_assess_matches_the_golden_snapshot_and_floor(self):
        rep = report.build_benchmark_report()
        self.assertEqual(rep["golden_changes"], [], "assess() output changed; if intended, run `snapshot --write`")
        self.assertEqual(rep["below_floor"], {})

    def test_a_threshold_change_is_caught_by_the_golden_diff(self):
        cases = benchmark.load_cases()
        golden = benchmark.load_golden()["outputs"]
        real = benchmark.assess

        def shifted(task, context=None):
            a = real(task, context)
            return a.__class__(a.category, "high", a.risk, a.uncertainty, a.needs_review, a.reasons)

        with mock.patch.object(benchmark, "assess", shifted):
            changed = benchmark.golden_diff(benchmark.run_assess(cases), golden)
        self.assertTrue(changed)

    def test_scoring_and_misses(self):
        cases = [
            {"id": "a", "task": "x", "expected": {"category": "general", "risk": "low", "difficulty": "low", "uncertainty": "low", "needs_review": False}},
            {"id": "b", "task": "y", "expected": {"category": "general", "risk": "high", "difficulty": "low", "uncertainty": "low", "needs_review": True}, "note": "n"},
        ]
        results = {
            "a": {"category": "general", "risk": "low", "difficulty": "low", "uncertainty": "low", "needs_review": False},
            "b": {"category": "general", "risk": "low", "difficulty": "low", "uncertainty": "low", "needs_review": False},
        }
        s = benchmark.score(cases, results)
        self.assertEqual(s["accuracy"]["risk"], 0.5)
        self.assertEqual(s["accuracy"]["category"], 1.0)
        self.assertEqual({(m["id"], m["field"]) for m in s["misses"]}, {("b", "risk"), ("b", "needs_review")})
        self.assertEqual(s["needs_review"]["fn"], 1)
        self.assertEqual(s["needs_review"]["recall"], 0.0)


class InspectExportTests(unittest.TestCase):
    def test_sample_shape_and_overwrite_protection(self):
        cases = benchmark.load_cases()
        samples = inspect_export.to_samples(cases)
        self.assertEqual(len(samples), len(cases))
        self.assertEqual(set(samples[0]), {"id", "input", "target", "metadata"})
        self.assertEqual(json.loads(samples[0]["target"]), cases[0]["expected"])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "inspect.jsonl"
            inspect_export.write_jsonl(cases, out)
            lines = out.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), len(cases))
            self.assertEqual(json.loads(lines[0])["id"], cases[0]["id"])
            with self.assertRaises(FileExistsError):
                inspect_export.write_jsonl(cases, out)
            inspect_export.write_jsonl(cases, out, force=True)

    def test_inspect_ai_is_never_imported(self):
        self.assertNotIn("inspect_ai", sys.modules)


class CliSubprocessTests(unittest.TestCase):
    """Runs the module in a fresh interpreter, which exposes import-order problems the suite hides."""

    def run_cli(self, *args, home=None):
        env = dict(os.environ)
        env["AI_GROUPCHAT_HOME"] = str(home or tempfile.mkdtemp(prefix="aigc-eval-home-"))
        return subprocess.run(
            [sys.executable, "-m", "aigc.evaluation", *args],
            cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=60,
        )

    def test_benchmark_strict_passes_and_report_runs_on_an_empty_home(self):
        r = self.run_cli("benchmark", "--strict")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("golden changes since snapshot: 0", r.stdout)
        with tempfile.TemporaryDirectory() as tmp:
            r = self.run_cli("report", "--json", home=tmp)
            self.assertEqual(r.returncode, 0, r.stderr)
            data = json.loads(r.stdout)
            self.assertFalse(data["sufficiency"]["ready_for_tuning"])
            self.assertFalse(data["kernel_changed"])
            self.assertEqual(os.listdir(tmp), [], "report created files in the data directory")

    def test_export_and_snapshot_without_write_do_not_modify_the_golden(self):
        golden = benchmark.GOLDEN_PATH
        before = golden.read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "inspect.jsonl"
            r = self.run_cli("export-inspect", str(out))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("unverified", r.stdout)
            self.assertEqual(self.run_cli("export-inspect", str(out)).returncode, 2)
        r = self.run_cli("snapshot")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("0 case(s) differ", r.stdout)
        self.assertEqual(golden.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()

"""Deterministic tests for Builder -> cross-vendor diff reviewer loop (v1) and Android WaitService hook."""

import ast
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from aigc.adapters.runner import Runner
from aigc.verification.diff_review import (
    PATCH_ARTIFACT_STATUSES,
    PatchArtifact,
    ReviewCache,
    ReviewJob,
    build_patch_artifact,
    capture_diff_snapshot,
    pick_reviewers,
)


def _git(repo: Path, *args: str) -> None:
    r = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )
    assert r.returncode == 0


def _make_repo(tmp: Path) -> Path:
    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    # Tracked modification + untracked file
    (repo / "app.py").write_text("x = 2\ny = 3\n", encoding="utf-8")
    (repo / "new_helper.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    return repo


def _verdict_json(sha: str, verdict: str = "approve", findings=None) -> str:
    return json.dumps({
        "schema_version": 1,
        "artifact_manifest_sha256": sha,
        "verdict": verdict,
        "findings": findings if findings is not None else [],
        "checks": ["inspected inline diff statically"],
    })


class CrossVendorDiffReviewTests(unittest.TestCase):
    def test_pick_reviewers_never_picks_same_vendor_including_seats(self):
        all_v = ["gpt", "gemini", "claude"]
        self.assertEqual(pick_reviewers("gpt", all_v), ["claude", "gemini"])
        self.assertEqual(pick_reviewers("seat-gpt-builder", all_v), ["claude", "gemini"])
        self.assertEqual(pick_reviewers("claude", all_v), ["gpt", "gemini"])
        self.assertEqual(pick_reviewers("seat-claude-fast", all_v), ["gpt", "gemini"])
        self.assertEqual(pick_reviewers("gemini", all_v), ["claude", "gpt"])
        self.assertEqual(pick_reviewers("seat-gemini-lead", all_v), ["claude", "gpt"])
        # No cross-vendor available -> empty list
        self.assertEqual(pick_reviewers("gpt", ["gpt"]), [])
        self.assertEqual(pick_reviewers("seat-claude-1", ["claude"]), [])

    def test_capture_diff_snapshot_includes_tracked_and_untracked_and_bounds_oversize(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td))
            snap = capture_diff_snapshot(repo, max_bytes=48_000)
            self.assertFalse(snap.truncated)
            self.assertIn("app.py", snap.files)
            self.assertIn("new_helper.py", snap.untracked_files)
            self.assertIn("+x = 2", snap.text)
            self.assertIn("+def add(a, b):", snap.text)

            # Oversize diff is strictly bounded
            (repo / "big.txt").write_text("A" * 10_000 + "\n", encoding="utf-8")
            capped = capture_diff_snapshot(repo, max_bytes=1024)
            self.assertTrue(capped.truncated)
            self.assertGreater(capped.total_bytes, 1024)
            self.assertLessEqual(capped.included_bytes, 1024)
            self.assertIn("DIFF TRUNCATED", capped.text)

    def test_primary_success_completes_without_calling_fallback_even_on_request_changes(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td))
            calls = []

            def fake_invoker(aid, prompt, timeout):
                calls.append(aid)
                self.assertIn("Do NOT run any tools", prompt)
                sha = prompt.split('"artifact_manifest_sha256":"')[1].split('"')[0]
                return True, _verdict_json(
                    sha,
                    verdict="request_changes",
                    findings=[{"severity": "blocking", "location": "app.py:2", "issue": "unused var y", "fix": "remove y"}],
                ), ""

            job = ReviewJob(
                builder_aid="seat-gpt-builder",
                repo_dir=repo,
                available_vendors=["gpt", "claude", "gemini"],
                invoker=fake_invoker,
            ).run()
            self.assertEqual(job.state, "completed")
            self.assertEqual(job.history, ["queued", "capturing", "running_primary", "completed"])
            self.assertEqual(calls, ["claude"])
            self.assertEqual(job.used_reviewer, "claude")
            self.assertEqual(job.verdict.verdict, "request_changes")
            self.assertEqual(len(job.verdict.findings), 1)

    def test_primary_failure_or_malformed_output_triggers_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td))
            calls = []

            def fake_invoker(aid, prompt, timeout):
                calls.append(aid)
                sha = prompt.split('"artifact_manifest_sha256":"')[1].split('"')[0]
                if aid == "claude":
                    return True, "not valid json at all", ""
                return True, _verdict_json(sha, verdict="approve"), ""

            job = ReviewJob(
                builder_aid="gpt",
                repo_dir=repo,
                available_vendors=["gpt", "claude", "gemini"],
                invoker=fake_invoker,
            ).run()
            self.assertEqual(job.state, "completed")
            self.assertEqual(job.history, ["queued", "capturing", "running_primary", "running_fallback", "completed"])
            self.assertEqual(calls, ["claude", "gemini"])
            self.assertEqual(job.used_reviewer, "gemini")
            self.assertIn("malformed verdict", job.primary_error)

    def test_no_other_vendor_makes_zero_calls(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td))
            calls = []
            job = ReviewJob(
                builder_aid="claude",
                repo_dir=repo,
                available_vendors=["claude"],
                invoker=lambda aid, p, t: (calls.append(aid), (True, "", ""))[1],
            ).run()
            self.assertEqual(job.state, "failed")
            self.assertEqual(calls, [])
            self.assertIn("No cross-vendor reviewer", job.error)

    def test_stop_cancels_fake_cli_subprocess_tree_without_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _make_repo(tmp)
            fake_cli = tmp / "slow_reviewer.py"
            fake_cli.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n", encoding="utf-8")
            fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IXUSR)

            runner = Runner()
            calls = []

            def proc_invoker(aid, prompt, timeout):
                calls.append(aid)
                res = runner.call(aid, [sys.executable, str(fake_cli)], None, timeout, repo)
                if res.get("aborted") == "cancelled":
                    return False, "", "cancelled"
                return True, res.get("out", ""), ""

            job = ReviewJob(
                builder_aid="gpt",
                repo_dir=repo,
                available_vendors=["gpt", "claude", "gemini"],
                invoker=proc_invoker,
                cancel=runner.cancel,
                timeout_sec=20.0,
            )

            t = threading.Thread(target=job.run)
            t.start()
            # Wait briefly until primary subprocess starts, then Stop
            deadline = time.monotonic() + 3.0
            while not runner.procs and time.monotonic() < deadline:
                time.sleep(0.05)
            runner.stop_all()
            t.join(timeout=5.0)

            self.assertFalse(t.is_alive())
            self.assertEqual(job.state, "cancelled")
            self.assertEqual(calls, ["claude"])
            self.assertNotIn("running_fallback", job.history)

    def test_android_wait_service_called_on_turn_start_actions(self):
        html = (Path(__file__).resolve().parents[1] / "aigc/interfaces/web/index.html").read_text("utf-8")
        self.assertIn("function notifyTurnStarted()", html)
        self.assertGreaterEqual(html.count("notifyTurnStarted()"), 6)
        self.assertIn('id="reviewDiffBtn"', html)
        self.assertIn("function openReviewDiff()", html)
        self.assertIn('"/api/review/diff"', html)



    def test_review_deduplication_cache_hit_and_goal_model_invalidation(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td))
            cache = ReviewCache()
            calls = []

            def fake_invoker(aid, prompt, timeout):
                calls.append(aid)
                sha = prompt.split('"artifact_manifest_sha256":"')[1].split('"')[0]
                return True, _verdict_json(sha, verdict="approve"), ""

            # 1st run populates cache and records timings
            j1 = ReviewJob(
                builder_aid="gpt", repo_dir=repo, available_vendors=["gpt", "claude", "gemini"],
                invoker=fake_invoker, task="Check edge cases", cache=cache, reviewer_model="sonnet",
            ).run()
            self.assertEqual(j1.state, "completed")
            self.assertFalse(j1.cache_hit)
            self.assertEqual(len(calls), 1)
            self.assertGreaterEqual(j1.timings["total_ms"], 0)
            self.assertGreaterEqual(j1.timings["capture_ms"], 0)

            # 2nd identical run hits cache -> 0 additional CLI calls
            j2 = ReviewJob(
                builder_aid="gpt", repo_dir=repo, available_vendors=["gpt", "claude", "gemini"],
                invoker=fake_invoker, task="Check edge cases", cache=cache, reviewer_model="sonnet",
            ).run()
            self.assertEqual(j2.state, "completed")
            self.assertTrue(j2.cache_hit)
            self.assertEqual(j2.history, ["queued", "capturing", "completed"])
            self.assertEqual(len(calls), 1)

            # Different Goal invalidates cache -> invokes CLI again
            j3 = ReviewJob(
                builder_aid="gpt", repo_dir=repo, available_vendors=["gpt", "claude", "gemini"],
                invoker=fake_invoker, task="Check performance", cache=cache, reviewer_model="sonnet",
            ).run()
            self.assertFalse(j3.cache_hit)
            self.assertEqual(len(calls), 2)

            # Different reviewer model invalidates cache -> invokes CLI again
            j4 = ReviewJob(
                builder_aid="gpt", repo_dir=repo, available_vendors=["gpt", "claude", "gemini"],
                invoker=fake_invoker, task="Check performance", cache=cache, reviewer_model="opus",
            ).run()
            self.assertFalse(j4.cache_hit)
            self.assertEqual(len(calls), 3)

            # force=True bypasses cache
            j5 = ReviewJob(
                builder_aid="gpt", repo_dir=repo, available_vendors=["gpt", "claude", "gemini"],
                invoker=fake_invoker, task="Check performance", cache=cache, reviewer_model="opus", force=True,
            ).run()
            self.assertFalse(j5.cache_hit)
            self.assertEqual(len(calls), 4)

    def test_job_to_dict_serializes_verdict_and_fallback_uses_own_cache_key(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _make_repo(Path(td))
            cache = ReviewCache()
            calls = []

            def fake_invoker(aid, prompt, timeout):
                calls.append(aid)
                sha = prompt.split('"artifact_manifest_sha256":"')[1].split('"')[0]
                if aid == "claude":
                    return False, "", "claude temporary error"
                return True, _verdict_json(sha, verdict="approve"), ""

            j1 = ReviewJob(
                builder_aid="gpt", repo_dir=repo, available_vendors=["gpt", "claude", "gemini"],
                invoker=fake_invoker, task="Check fallback cache", cache=cache,
                reviewer_model="sonnet", fallback_model="gemini-pro",
            ).run()
            self.assertEqual(j1.state, "completed")
            self.assertEqual(j1.used_reviewer, "gemini")
            d1 = j1.to_dict()
            self.assertIsInstance(d1["verdict"], dict)
            self.assertEqual(d1["verdict"]["verdict"], "approve")
            self.assertEqual(d1["verdict"]["reviewer"], "gemini")

            # Primary key (claude) must NOT be poisoned with gemini's verdict
            primary_key = ReviewCache.make_key(repo, j1.snapshot.sha256, "Check fallback cache", "claude", "sonnet")
            fallback_key = ReviewCache.make_key(repo, j1.snapshot.sha256, "Check fallback cache", "gemini", "gemini-pro")
            self.assertIsNone(cache.get(primary_key))
            self.assertIsNotNone(cache.get(fallback_key))

            # Second run retries primary (claude fails), then hits fallback cache without calling gemini again
            j2 = ReviewJob(
                builder_aid="gpt", repo_dir=repo, available_vendors=["gpt", "claude", "gemini"],
                invoker=fake_invoker, task="Check fallback cache", cache=cache,
                reviewer_model="sonnet", fallback_model="gemini-pro",
            ).run()
            self.assertEqual(j2.state, "completed")
            self.assertTrue(j2.cache_hit)
            self.assertEqual(j2.used_reviewer, "gemini")
            self.assertEqual(calls, ["claude", "gemini", "claude"])

    def test_cap_argv_prompt_bounds_size_and_preserves_fence(self):
        from aigc.adapters.review_invoker import MAX_ARGV_PROMPT_BYTES, _cap_argv_prompt

        big = "HEADER\nDIFF-abc\n" + ("x" * 150_000) + "\nEND-DIFF-abc\n"
        capped = _cap_argv_prompt(big)
        self.assertLessEqual(len(capped.encode("utf-8")), MAX_ARGV_PROMPT_BYTES)
        self.assertIn("PROMPT TRUNCATED FOR CLI ARG LIMIT", capped)
        self.assertTrue(capped.rstrip().endswith("END-DIFF-abc"))

    def test_review_diff_ui_includes_force_checkbox(self):
        html = (Path(__file__).resolve().parents[1] / "aigc/interfaces/web/index.html").read_text("utf-8")
        self.assertIn('id="rdForce"', html)


class PatchArtifactTests(unittest.TestCase):
    def _sample_patch_data(self, diff_text: str = "diff --git a/a.py b/a.py\n+x = 2\n"):
        return {
            "base_commit": "abc123def",
            "files": [
                {"path": "a.py", "status": "modified", "insertions": 1, "deletions": 0},
                {"path": "b.py", "status": "added", "insertions": 3, "deletions": 0},
            ],
            "insertions": 4,
            "deletions": 0,
            "diff_text": diff_text,
            "patch_sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        }

    def test_round_trip_serialization_and_can_apply(self):
        art = build_patch_artifact(
            self._sample_patch_data(),
            artifact_id="patch-001",
            session_id="sess-42",
            repo_dir="/tmp/repo",
            worktree_dir="/tmp/wt/sess-42",
            summary="Update a.py and add b.py",
            agent="seat-claude-builder",
        )
        self.assertEqual(art.status, "pending_approval")
        self.assertTrue(art.can_apply())
        self.assertEqual(art.base_commit, "abc123def")
        self.assertEqual(art.agent, "seat-claude-builder")

        encoded = json.dumps(art.to_dict())
        decoded = json.loads(encoded)
        self.assertEqual(decoded["files_changed"], 2)
        self.assertTrue(decoded["can_apply"])

        restored = PatchArtifact.from_dict(decoded)
        self.assertEqual(restored, art)
        self.assertTrue(restored.can_apply())

    def test_preview_truncation_and_auto_summary(self):
        huge_diff = "diff --git a/big.py b/big.py\n" + ("+line\n" * 2000)
        art = build_patch_artifact(
            self._sample_patch_data(diff_text=huge_diff),
            session_id="sess-trunc",
            repo_dir="/tmp/repo",
            worktree_dir="/tmp/wt/sess-trunc",
            max_preview_chars=250,
        )
        self.assertLessEqual(len(art.diff_preview), 250)
        self.assertIn("PREVIEW TRUNCATED", art.diff_preview)
        self.assertEqual(art.summary, "2 file(s) changed (+4/-0)")

        # Tiny max_preview_chars still honors strict length cap.
        tiny = build_patch_artifact(
            self._sample_patch_data(diff_text=huge_diff),
            max_preview_chars=20,
        )
        self.assertLessEqual(len(tiny.diff_preview), 20)

    def test_status_transitions_and_fail_closed_can_apply(self):
        art = build_patch_artifact(
            self._sample_patch_data(),
            artifact_id="patch-life",
            session_id="sess-life",
            repo_dir="/tmp/repo",
            worktree_dir="/tmp/wt/sess-life",
        )
        self.assertEqual(
            PATCH_ARTIFACT_STATUSES,
            ("pending_approval", "approved", "applied", "rejected", "expired"),
        )
        self.assertTrue(art.can_apply())

        art.transition("approved")
        self.assertEqual(art.status, "approved")
        self.assertTrue(art.can_apply())

        art.transition("applied", applied_at=1234.5)
        self.assertEqual(art.status, "applied")
        self.assertEqual(art.applied_at, 1234.5)
        self.assertFalse(art.can_apply())

        # Terminal state cannot transition again.
        with self.assertRaises(ValueError):
            art.transition("rejected")

        # Rejected and expired are also terminal and non-appliable.
        for terminal in ("rejected", "expired"):
            card = build_patch_artifact(
                self._sample_patch_data(),
                repo_dir="/tmp/repo",
                worktree_dir="/tmp/wt/t",
            )
            card.transition(terminal, error=f"marked {terminal}")
            self.assertEqual(card.status, terminal)
            self.assertFalse(card.can_apply())
            self.assertEqual(card.error, f"marked {terminal}")
            with self.assertRaises(ValueError):
                card.transition("applied")

        # Invalid status fails closed.
        with self.assertRaises(ValueError):
            PatchArtifact(
                id="bad",
                session_id="s",
                repo_dir="/r",
                worktree_dir="/w",
                base_commit="abc",
                summary="bad",
                status="unknown_status",
            )

        # Missing sha256 or empty files -> can_apply() is False.
        no_sha = PatchArtifact(
            id="p-nosha",
            session_id="s",
            repo_dir="/r",
            worktree_dir="/w",
            base_commit="abc",
            summary="no sha",
            files=[{"path": "a.py", "status": "modified", "insertions": 1, "deletions": 0}],
            patch_sha256="",
        )
        self.assertFalse(no_sha.can_apply())

    def test_diff_review_module_is_kernel_pure(self):
        diff_review_py = Path(__file__).resolve().parents[1] / "aigc/verification/diff_review.py"
        tree = ast.parse(diff_review_py.read_text(encoding="utf-8"), filename=str(diff_review_py))
        forbidden = (
            "aigc.adapters",
            "aigc.config",
            "aigc.chat",
            "aigc.interfaces",
            "aigc.execution",
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                names = [mod] + [f"{mod}.{a.name}" for a in node.names]
            else:
                continue
            for name in names:
                for bad in forbidden:
                    self.assertFalse(
                        name == bad or name.startswith(bad + "."),
                        f"aigc/verification/diff_review.py illegally imports {name}",
                    )


if __name__ == "__main__":
    unittest.main()

"""Deterministic tests for Approve-Writes WorktreeManager and git/snapshot worktree lifecycle."""

import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from aigc.execution.workspaces import (
    WorktreeError,
    WorktreeManager,
    WorktreeSession,
    apply_worktree_patch,
    collect_patch,
    create_worktree,
    diff_snapshots,
    discard_worktree,
    is_git_repo,
    snapshot_dir,
)
import aigc.core  # noqa: F401 (initialize core package before verification.__init__)
from aigc.verification.diff_review import build_patch_artifact


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_TERMINAL_PROMPT": "0",
    }
    res = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return res.stdout


def _make_git_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init")
    (repo / "app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial commit")
    return repo


class WorktreeManagerTests(unittest.TestCase):
    def test_is_git_repo_and_existing_snapshot_apis_intact(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _make_git_repo(tmp)
            plain = tmp / "plain"
            plain.mkdir()
            (plain / "a.txt").write_text("v1\n", encoding="utf-8")

            self.assertTrue(is_git_repo(repo))
            self.assertFalse(is_git_repo(plain))
            self.assertFalse(is_git_repo(tmp / "does-not-exist"))

            before = snapshot_dir(plain)
            (plain / "a.txt").write_text("v2-longer\n", encoding="utf-8")
            (plain / "b.txt").write_text("new\n", encoding="utf-8")
            after = snapshot_dir(plain)
            diff = diff_snapshots(before, after)
            self.assertEqual(diff["created"], ["b.txt"])
            self.assertEqual(diff["modified"], ["a.txt"])

    def test_create_collect_apply_and_discard_git_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _make_git_repo(tmp)
            staging = tmp / "worktrees"

            session = create_worktree(repo, "sess-01", base_ref="HEAD", worktrees_root=staging)
            self.assertEqual(session["mode"], "git")
            self.assertEqual(session["session_id"], "sess-01")
            wt_dir = Path(session["worktree_dir"])
            self.assertTrue(wt_dir.is_dir())
            self.assertNotEqual(wt_dir.resolve(), repo.resolve())
            self.assertEqual(session["base_commit"], _git(repo, "rev-parse", "HEAD").strip())

            # Edit tracked file and add a new untracked nested file in the worktree only.
            (wt_dir / "app.py").write_text("x = 10\ny = 2\nz = 3\n", encoding="utf-8")
            (wt_dir / "pkg").mkdir()
            (wt_dir / "pkg" / "helper.py").write_text("def double(v):\n    return v * 2\n", encoding="utf-8")

            # Main repo working tree MUST stay completely clean before approval.
            self.assertEqual(_git(repo, "status", "--porcelain"), "")
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "x = 1\ny = 2\n")
            self.assertFalse((repo / "pkg" / "helper.py").exists())

            # Collect patch and verify deterministic SHA-256 + accurate stats.
            patch = collect_patch(wt_dir, session["base_commit"])
            expected_sha = hashlib.sha256(patch["diff_text"].encode("utf-8")).hexdigest()
            self.assertEqual(patch["patch_sha256"], expected_sha)
            self.assertEqual(patch["files_changed"], 2)
            self.assertEqual(patch["insertions"], 4)  # app.py (+2) + helper.py (+2)
            self.assertEqual(patch["deletions"], 1)   # app.py (-1)
            by_path = {f["path"]: f for f in patch["files"]}
            self.assertEqual(by_path["app.py"]["status"], "modified")
            self.assertEqual(by_path["pkg/helper.py"]["status"], "added")
            self.assertIn("pkg/helper.py", patch["untracked_files"])

            # Verify PatchArtifact integration cleanly consumes collect_patch() output.
            card = build_patch_artifact(
                patch,
                session_id=session["session_id"],
                repo_dir=str(repo),
                worktree_dir=str(wt_dir),
                base_commit=session["base_commit"],
                agent="claude",
            )
            self.assertTrue(card.can_apply())
            self.assertEqual(card.patch_sha256, expected_sha)

            # Apply succeeds when SHA-256 matches and repo is clean.
            res = apply_worktree_patch(
                repo,
                wt_dir,
                session["base_commit"],
                expected_sha256=patch["patch_sha256"],
            )
            self.assertTrue(res["applied"])
            self.assertEqual(res["patch_sha256"], expected_sha)
            self.assertEqual(len(res["files"]), 2)
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "x = 10\ny = 2\nz = 3\n")
            self.assertEqual(
                (repo / "pkg" / "helper.py").read_text(encoding="utf-8"),
                "def double(v):\n    return v * 2\n",
            )

            # Discard removes directory and prunes git worktree metadata cleanly.
            self.assertTrue(discard_worktree(repo, wt_dir))
            self.assertFalse(wt_dir.exists())
            wt_list = _git(repo, "worktree", "list", "--porcelain")
            self.assertNotIn(str(wt_dir), wt_list)
            git_wt_meta = repo / ".git" / "worktrees"
            self.assertTrue(not git_wt_meta.exists() or list(git_wt_meta.iterdir()) == [])

    def test_apply_fails_closed_on_empty_or_mismatched_sha256(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _make_git_repo(tmp)
            session = create_worktree(repo, "sha-check", worktrees_root=tmp / "wt")
            wt_dir = Path(session["worktree_dir"])
            (wt_dir / "app.py").write_text("x = 99\ny = 2\n", encoding="utf-8")

            with self.assertRaises(ValueError):
                apply_worktree_patch(repo, wt_dir, session["base_commit"], expected_sha256="")

            with self.assertRaises(ValueError):
                apply_worktree_patch(repo, wt_dir, session["base_commit"], expected_sha256="0" * 64)

            # Main repo remained completely untouched.
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "x = 1\ny = 2\n")
            self.assertTrue(discard_worktree(repo, wt_dir))

    def test_apply_fails_closed_on_conflicting_repo_edits_without_partial_writes(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _make_git_repo(tmp)
            session = create_worktree(repo, "conflict-check", worktrees_root=tmp / "wt")
            wt_dir = Path(session["worktree_dir"])

            # Worktree edits tracked app.py AND adds a new untracked file.
            (wt_dir / "app.py").write_text("x = 42\ny = 2\n", encoding="utf-8")
            (wt_dir / "added_in_wt.py").write_text("a = 1\n", encoding="utf-8")
            patch = collect_patch(wt_dir, session["base_commit"])

            # Concurrent conflicting edit in main repo on app.py.
            (repo / "app.py").write_text("x = 777\ny = 888\n", encoding="utf-8")

            with self.assertRaises(WorktreeError):
                apply_worktree_patch(
                    repo,
                    wt_dir,
                    session["base_commit"],
                    expected_sha256=patch["patch_sha256"],
                )

            # Zero partial state: app.py keeps user's edit and untracked file was NOT copied.
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "x = 777\ny = 888\n")
            self.assertFalse((repo / "added_in_wt.py").exists())
            self.assertTrue(discard_worktree(repo, wt_dir))

    def test_apply_fails_closed_on_untracked_destination_collision_without_partial_writes(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _make_git_repo(tmp)
            session = create_worktree(repo, "untracked-collision", worktrees_root=tmp / "wt")
            wt_dir = Path(session["worktree_dir"])

            (wt_dir / "app.py").write_text("x = 2\ny = 2\n", encoding="utf-8")
            (wt_dir / "notes.txt").write_text("from worktree\n", encoding="utf-8")
            patch = collect_patch(wt_dir, session["base_commit"])

            # Main repo independently created notes.txt.
            (repo / "notes.txt").write_text("from user\n", encoding="utf-8")

            with self.assertRaises(WorktreeError):
                apply_worktree_patch(
                    repo,
                    wt_dir,
                    session["base_commit"],
                    expected_sha256=patch["patch_sha256"],
                )

            # Neither tracked edit nor untracked overwrite was applied.
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "x = 1\ny = 2\n")
            self.assertEqual((repo / "notes.txt").read_text(encoding="utf-8"), "from user\n")
            self.assertTrue(discard_worktree(repo, wt_dir))

    def test_apply_rejects_escaping_symlink_in_worktree(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _make_git_repo(tmp)
            outside = tmp / "secret.txt"
            outside.write_text("TOP SECRET\n", encoding="utf-8")

            session = create_worktree(repo, "symlink-guard", worktrees_root=tmp / "wt")
            wt_dir = Path(session["worktree_dir"])

            os.symlink(str(outside), wt_dir / "escape_link")
            patch = collect_patch(wt_dir, session["base_commit"])
            # collect_patch must not read the external file contents.
            self.assertNotIn("TOP SECRET", patch["diff_text"])

            with self.assertRaises(ValueError):
                apply_worktree_patch(
                    repo,
                    wt_dir,
                    session["base_commit"],
                    expected_sha256=patch["patch_sha256"],
                )

            self.assertFalse((repo / "escape_link").exists())
            self.assertFalse((repo / "escape_link").is_symlink())
            self.assertTrue(discard_worktree(repo, wt_dir))

    def test_invalid_session_ids_and_traversal_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = _make_git_repo(tmp)
            bad_ids = [
                "",
                ".",
                "..",
                "../escape",
                "a/b",
                "a\\b",
                "bad session",
                "sess..traversal",
                "x" * 65,
                "-ok/../../etc",
            ]
            for sid in bad_ids:
                with self.subTest(session_id=sid):
                    with self.assertRaises(ValueError):
                        create_worktree(repo, sid, worktrees_root=tmp / "wt")

            with self.assertRaises(ValueError):
                discard_worktree(repo, repo)

    def test_non_git_snapshot_fallback_lifecycle(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            plain = tmp / "plain_project"
            plain.mkdir()
            (plain / "main.txt").write_text("line1\nline2\n", encoding="utf-8")
            (plain / "old.txt").write_text("remove me\n", encoding="utf-8")

            mgr = WorktreeManager(worktrees_root=tmp / "staging")
            session = mgr.create_worktree(plain, "snap-01")
            self.assertEqual(session["mode"], "snapshot")
            self.assertIsInstance(mgr.get_session("snap-01"), WorktreeSession)

            wt_dir = Path(session["worktree_dir"])
            (wt_dir / "main.txt").write_text("line1\nline2-edited\nline3\n", encoding="utf-8")
            (wt_dir / "added.txt").write_text("brand new\n", encoding="utf-8")
            (wt_dir / "old.txt").unlink()

            # Original folder untouched before approval.
            self.assertEqual((plain / "main.txt").read_text(encoding="utf-8"), "line1\nline2\n")
            self.assertTrue((plain / "old.txt").exists())
            self.assertFalse((plain / "added.txt").exists())

            patch = mgr.collect_patch(wt_dir)
            self.assertEqual(patch["mode"], "snapshot")
            self.assertEqual(patch["files_changed"], 3)
            self.assertEqual(
                patch["patch_sha256"],
                hashlib.sha256(patch["diff_text"].encode("utf-8")).hexdigest(),
            )

            # Conflict check: modify main.txt in plain_project -> must fail closed.
            (plain / "main.txt").write_text("concurrent edit\n", encoding="utf-8")
            with self.assertRaises(WorktreeError):
                mgr.apply_worktree_patch(plain, wt_dir, expected_sha256=patch["patch_sha256"])
            self.assertFalse((plain / "added.txt").exists())
            self.assertTrue((plain / "old.txt").exists())

            # Restore baseline and apply cleanly.
            (plain / "main.txt").write_text("line1\nline2\n", encoding="utf-8")
            res = mgr.apply_worktree_patch(plain, wt_dir, expected_sha256=patch["patch_sha256"])
            self.assertTrue(res["applied"])
            self.assertEqual((plain / "main.txt").read_text(encoding="utf-8"), "line1\nline2-edited\nline3\n")
            self.assertEqual((plain / "added.txt").read_text(encoding="utf-8"), "brand new\n")
            self.assertFalse((plain / "old.txt").exists())

            self.assertEqual(mgr.discard_all(), 1)
            self.assertFalse(wt_dir.exists())
            self.assertEqual(mgr.list_sessions(), [])


if __name__ == "__main__":
    unittest.main()

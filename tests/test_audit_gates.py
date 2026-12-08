"""Audit regression gates (zero-dependency Python 3.9+ unittest).

Pending P0/Phase-B gates are marked @unittest.expectedFailure so main stays
green on CI while tracking every open defect. Once a ticket fixes a gate,
unittest flags an unexpected success so the decorator can be removed to lock
the fix permanently.
"""

import ast
import unittest
from pathlib import Path

from aigc.core.contracts import ReviewVerdict

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestAuditGates(unittest.TestCase):
    def test_kernel_and_verification_have_no_forbidden_imports(self):
        """Kernel purity: core/ and verification/ must not import adapters/config/chat/interfaces."""
        forbidden = ("aigc.adapters", "aigc.config", "aigc.chat", "aigc.interfaces")
        for sub in ("aigc/core", "aigc/verification"):
            for py in (REPO_ROOT / sub).rglob("*.py"):
                tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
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
                                f"{py.relative_to(REPO_ROOT)} illegally imports {name}",
                            )

    @unittest.expectedFailure  # Remove once P0 diff-review ticket lands
    def test_review_verdict_has_to_dict(self):
        """P0 #1: start_diff_review and ReviewJob.to_dict require ReviewVerdict.to_dict()."""
        self.assertTrue(
            hasattr(ReviewVerdict, "to_dict"),
            "ReviewVerdict must define to_dict()",
        )

    @unittest.expectedFailure  # Remove once P0 diff-review ticket lands
    def test_app_has_no_missing_add_msg_calls(self):
        """P0 #1: App.start_diff_review must use chat.add(), not nonexistent self._add_msg()."""
        src = (REPO_ROOT / "aigc/chat/app.py").read_text(encoding="utf-8")
        self.assertNotIn("self._add_msg(", src)

    @unittest.expectedFailure  # Remove once P0 diff-review ticket lands
    def test_app_imports_review_invoker_from_adapters(self):
        """P0 #1 / PR #10: App.start_diff_review must import default_cli_invoker from aigc.adapters.review_invoker."""
        src = (REPO_ROOT / "aigc/chat/app.py").read_text(encoding="utf-8")
        self.assertIn("from aigc.adapters.review_invoker import default_cli_invoker", src)

    @unittest.expectedFailure  # Remove once P0 RPC-adapters ticket lands
    def test_rpc_adapters_scrub_env_and_avoid_1byte_reads(self):
        """P0 #3 & Runtime: RPC backends must pass sanitized env= and avoid 1-byte os.read(fd, 1)."""
        for rel in ("aigc/adapters/codex_rpc.py", "aigc/adapters/pi_rpc.py"):
            src = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("os.read(fd, 1)", src, f"{rel} still uses 1-byte syscall reads")
            tree = ast.parse(src, filename=rel)
            popen_calls = [
                n for n in ast.walk(tree)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Attribute)
                and n.func.attr == "Popen"
            ]
            self.assertTrue(popen_calls, f"{rel} has no Popen calls to verify")
            for call in popen_calls:
                kw_names = {kw.arg for kw in call.keywords if kw.arg}
                self.assertIn("env", kw_names, f"{rel} spawns subprocess without sanitized env=")

    @unittest.expectedFailure  # Remove once P0 RPC-adapters ticket lands
    def test_pi_rpc_on_failure_is_single_arg(self):
        """P0 #2: on_failure callback must match free_pool.record_failure(error) 1-arg arity."""
        src = (REPO_ROOT / "aigc/adapters/pi_rpc.py").read_text(encoding="utf-8")
        tree = ast.parse(src, filename="aigc/adapters/pi_rpc.py")
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "on_failure"
            ):
                self.assertEqual(
                    len(node.args),
                    1,
                    f"pi_rpc.py calls on_failure with {len(node.args)} args (expected 1)",
                )

    @unittest.expectedFailure  # Remove once Phase B quota defaults ticket lands
    def test_default_verify_policy_is_not_auto(self):
        """Phase B quota gate: prevent 6-9x default call amplification."""
        from aigc import config

        self.assertIn(
            config.DEFAULT_CONFIG.get("verify_policy"),
            ("manual", "high_risk"),
            "DEFAULT_CONFIG['verify_policy'] should default to 'manual' or 'high_risk'",
        )


if __name__ == "__main__":
    unittest.main()

"""Review policy and usefulness scoring regressions; only fake provider calls."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from tests.fakes import FakeRunners
from tests.test_http_e2e import _ServerTestBase


class ReviewPolicyTests(_ServerTestBase):
    def test_auto_is_selective_and_manual_is_not_automatic(self):
        from aigc import config
        self.assertEqual(config.DEFAULT_CONFIG["verify_policy"], "manual")
        self.assertEqual(self.app.public_cfg()["verify_policy"], "manual")
        fakes = FakeRunners()
        fakes.set_reply("gpt", "A direct answer.")
        def review(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            digest = re.search(r'"artifact_manifest_sha256"\s*:\s*"([0-9a-f]{64})"', rules + "\n" + convo)
            self.assertIsNotNone(digest)
            text = json.dumps(dict(schema_version=1, artifact_manifest_sha256=digest.group(1),
                                   verdict="approve", findings=[], checks=["Checked"]))
            return {"ok":True, "text":text, "meta":{}}
        for aid in ("gemini","claude"):
            fakes.set_sequence(aid, [review])
        with fakes.patched(self.gc):
            for policy, task, expected in (
                ("auto", "@gpt Write a short sentence about a cat.", False),
                ("auto", "@gpt Explain the security implications of deleting a database.", True),
                ("manual", "@gpt Explain the security implications of deleting a database.", False),
                ("always", "@gpt Write a short sentence about a cat.", True),
            ):
                self.app.cfg["verify_policy"] = policy
                before = len(fakes.calls)
                status, _, _ = self._api_post("/api/send", {"text": task}, token=self.token)
                self.assertEqual(status, 200)
                m = [m for m in self._wait_idle()["messages"] if m["role"] == "gpt"][-1]
                self.assertEqual("verification" in m.get("meta",{}), expected, (policy,task))
                self.assertEqual(len(fakes.calls)-before, 2 if expected else 1)

    def test_single_ai_auto_verify_does_not_escalate_or_call_reviewer(self):
        fakes = FakeRunners()
        fakes.set_reply("gpt", "Use backups and least-privilege credentials before deleting data.")
        # Disable gemini and claude so only gpt is enabled in this thread.
        self.app.update_panel({
            "agents": {
                "gpt": {"enabled": True},
                "gemini": {"enabled": False},
                "claude": {"enabled": False},
            }
        })
        with fakes.patched(self.gc):
            for policy in ("auto", "always"):
                self.app.cfg["verify_policy"] = policy
                before = len(fakes.calls)
                status, _, _ = self._api_post(
                    "/api/send",
                    {"text": "@gpt Explain the security implications of deleting a database."},
                    token=self.token,
                )
                self.assertEqual(status, 200)
                m = [m for m in self._wait_idle()["messages"] if m["role"] == "gpt"][-1]
                self.assertEqual(len(fakes.calls) - before, 1, policy)
                ver = m.get("meta", {}).get("verification")
                self.assertIsNotNone(ver, policy)
                self.assertEqual(ver["status"], "delivered_unreviewed", policy)
                self.assertEqual(ver["calls"], 0, policy)
                self.assertEqual(ver["reviewer"], "", policy)
                self.assertEqual(ver["escalation_reasons"], [], policy)

    def test_deterministic_failure_short_circuits_before_ai_reviewer(self):
        fakes = FakeRunners()
        # Broken Python fence triggers py_compile failure deterministically.
        fakes.set_reply("gpt", "```python\ndef broken(:\n    pass\n```")
        reviewer_calls = []
        def fail_if_called(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            reviewer_calls.append(sel)
            raise AssertionError("Paid AI reviewer must NOT be invoked when deterministic checks fail")
        for aid in ("gemini", "claude"):
            fakes.set_sequence(aid, [fail_if_called])

        self.app.cfg["verify_policy"] = "auto"
        self.app.cfg["domain_checks"] = ["py_compile"]
        with fakes.patched(self.gc):
            before = len(fakes.calls)
            status, _, _ = self._api_post(
                "/api/send",
                {"text": "@gpt Write a Python auth helper script for database migration."},
                token=self.token,
            )
            self.assertEqual(status, 200)
            m = [m for m in self._wait_idle()["messages"] if m["role"] == "gpt"][-1]
            # Only the worker call should happen; AI reviewer call count must be 0.
            self.assertEqual(len(fakes.calls) - before, 1)
            self.assertEqual(len(reviewer_calls), 0)
            ver = m.get("meta", {}).get("verification")
            self.assertIsNotNone(ver)
            self.assertEqual(ver["status"], "escalated")
            self.assertFalse(ver["deterministic"]["passed"])
            self.assertEqual(ver["calls"], 0)
            self.assertTrue(any("deterministic checks failed" in r for r in ver["escalation_reasons"]))

            # Explicit verify on the same failed draft must ALSO short-circuit with 0 AI reviewer calls.
            ok, payload = self.app.verify_message(m["seq"])
            self.assertTrue(ok)
            self.assertEqual(len(reviewer_calls), 0)
            self.assertEqual(payload["status"], "escalated")
            self.assertFalse(payload["deterministic"]["passed"])
            self.assertEqual(payload["calls"], 0)
            self.assertFalse(self.app.busy)


class ReviewerScoringTests(unittest.TestCase):
    def test_correct_rejection_is_not_penalized_and_unrated_is_neutral(self):
        from aigc.core.experience import Experience
        from aigc.evaluation.replay import score_candidates_param
        with tempfile.TemporaryDirectory() as d:
            exp = Experience(Path(d)/"exp.jsonl")
            for i in range(5):
                exp.record(dict(trace_id="strict"+str(i), reviewer="gpt", status="escalated",
                                first_verdict="request_changes", final_verdict="request_changes",
                                failed=True, user_feedback="up"))
                exp.record(dict(trace_id="lenient"+str(i), reviewer="claude", status="delivered",
                                first_verdict="approve", final_verdict="approve",
                                deterministic_passed=True, user_feedback="down"))
                exp.record(dict(trace_id="unknown"+str(i), reviewer="gemini", status="escalated",
                                first_verdict="escalate", failed=True))
            scores=exp.score_candidates("general",["gpt","claude","gemini"],role="reviewer")
            self.assertGreater(scores["gpt"].lcb, scores["claude"].lcb)
            self.assertEqual(scores["gemini"].samples,0)
            self.assertEqual(scores["gemini"].lcb,0.5)
            replay=score_candidates_param(exp.entries(), "general", ["gpt","claude","gemini"],role="reviewer")
            for aid in scores:
                self.assertEqual(scores[aid].lcb,replay[aid]["lcb"])
                self.assertEqual(scores[aid].samples,replay[aid]["samples"])

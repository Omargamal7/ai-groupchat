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
        self.assertEqual(config.DEFAULT_CONFIG["verify_policy"], "auto")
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

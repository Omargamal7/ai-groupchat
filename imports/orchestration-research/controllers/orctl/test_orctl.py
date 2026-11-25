#!/usr/bin/env python3
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import orctl

class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.state = patch.object(orctl, "STATE", root)
        self.dbfile = patch.object(orctl, "DATABASE", root / "tests.sqlite3")
        self.state.start()
        self.dbfile.start()
        self.addCleanup(self.state.stop)
        self.addCleanup(self.dbfile.stop)
        self.db = orctl.setup()
        self.addCleanup(self.db.close)

    def execute(self, task, responses):
        with patch.object(orctl, "run_adapter", side_effect=responses) as runner, \
             patch.object(orctl, "choose_reviewer", return_value="codex"), \
             patch.object(orctl, "healthy", return_value=True), \
             patch.object(orctl.shutil, "which", return_value="/bin/mock"), \
             contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = orctl.execute(self.db, task)
            return code, stdout.getvalue(), runner.call_count

    def test_approved(self):
        first = json.dumps({"summary":"A finding","evidence":[],"uncertainty":[]})
        review = json.dumps({"verdict":"APPROVE","reason":"adequate","verified":[]})
        code,output,calls = self.execute("Explain a Python script concept", [first,review])
        self.assertEqual(code,0)
        self.assertEqual(calls,2)
        self.assertIn('"status": "APPROVE"',output)

    def test_correction_and_re_review(self):
        first = json.dumps({"summary":"Incomplete","evidence":[]})
        revise = json.dumps({"verdict":"REVISE","reason":"unsupported","corrections":["Fix claim"]})
        corrected = json.dumps({"summary":"Fixed","evidence":["Example"]})
        approve = json.dumps({"verdict":"APPROVE","reason":"okay"})
        code,output,calls = self.execute("Explain code review", [first,revise,corrected,approve])
        self.assertEqual(code,0)
        self.assertEqual(calls,4)
        self.assertIn('"status": "APPROVE"',output)

    def test_toddle_handoff_never_calls_cli(self):
        with patch.object(orctl,"run_adapter") as runner, contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = orctl.execute(self.db,"Check Sam homework in Toddle")
        self.assertEqual(code,3)
        self.assertIn("WAITING_GPT_BROWSER",stdout.getvalue())
        runner.assert_not_called()

    def test_implicit_school_toddle_routing(self):
        for task in ("Check Alex homework today", "Find assignments for Sam",
                     "Check the school announcements", "Read Sam's assessment deadlines"):
            self.assertTrue(orctl.is_toddle(task), task)
        self.assertFalse(orctl.is_toddle("Create a generic science worksheet"))
        self.assertFalse(orctl.is_toddle("Compare headphones on Noon"))

    def test_replayed_review_does_not_repeat_model_calls(self):
        first = json.dumps({"summary":"Incomplete","evidence":[]})
        revise = json.dumps({"verdict":"REVISE","corrections":["Fix detail"]})
        fixed = json.dumps({"summary":"Corrected","evidence":["Confirmed"]})
        approved = json.dumps({"verdict":"APPROVE","reason":"adequate"})
        with patch.object(orctl, "run_adapter", side_effect=[fixed,approved]) as runner, \
             patch.object(orctl.shutil, "which", return_value="/bin/mock"), \
             contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = orctl.execute(self.db,"Explain subprocess",job_id="replay123",
                                 first_pass_result=first,review_result_override=revise,
                                 reviewer_override="claude")
        self.assertEqual(code,0)
        self.assertEqual(runner.call_count,2)
        self.assertEqual([c.args[2] for c in runner.call_args_list],["correction","re_review"])
        self.assertIn('"status": "APPROVE"',stdout.getvalue())

    def test_quota_reset_timer_parsing(self):
        with patch.object(orctl,"STATE",Path(self.tmp.name)):
            orctl.mark_unhealthy("fake","RESOURCE_EXHAUSTED Resets in 0h01m00s")
            delta=orctl.cooldowns()["fake"]["until"]-orctl.time.time()
        self.assertGreater(delta,110)
        self.assertLess(delta,130)

    def test_failed_review_never_counts_as_approved(self):
        first=json.dumps({"summary":"Unverified finding","evidence":[]})
        errors=[first]+[RuntimeError("quota reached")]*4
        with patch.object(orctl,"mark_unhealthy"):
            code,output,_=self.execute("Explain a Python script",errors)
        self.assertEqual(code,2)
        self.assertIn("NEEDS_REVIEW",output)
        self.assertIn("Unverified finding",output)

if __name__ == "__main__":
    unittest.main(verbosity=2)

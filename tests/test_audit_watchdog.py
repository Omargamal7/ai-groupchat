import json
import sys
import tempfile
import unittest
from unittest.mock import patch

from aigc.adapters.gemini import AuditActivity, run_gemini
from aigc.adapters.runner import QuietDraft, Runner
from aigc.chat.final_output import AR_AUDITOR, AR_SCRIBE, audit_ready


class AuditWatchdogTests(unittest.TestCase):
    def test_activity_renews_idle_deadline_but_empty_event_does_not(self):
        with patch("aigc.adapters.gemini.time.monotonic", return_value=0) as clock:
            a = AuditActivity()
            for t in (100, 200, 300, 400):
                clock.return_value = t
                a.update({"thinking_delta": "checking"})
                self.assertEqual(a.expires, t + 120)
            clock.return_value = 450
            a.update({})
            self.assertEqual(a.expires, 520)

    def test_repeated_completed_commands(self):
        a = AuditActivity()
        event = {"tool_name": "run_command", "state": "done",
                 "tool_info": {"parameters": {"command": "same"}}}
        for _ in range(5):
            self.assertIsNone(a.update(event))
        self.assertIn("identical", a.update(event))
        self.assertIsNone(a.update(dict(event, tool_name="other")))

    def test_watchdog_kills_idle_and_active_processes_at_distinct_limits(self):
        with tempfile.TemporaryDirectory() as cwd:
            for idle, cap, expected in ((0.15, 4, "idle"), (3, 0.3, "absolute")):
                a = AuditActivity()
                a.idle = idle
                cmd = [sys.executable, "-u", "-c", "import time; time.sleep(10)"]
                if expected == "absolute":
                    cmd[-1] = "import time\nwhile True: print(1); time.sleep(.02)"
                r = Runner().call(AR_AUDITOR, cmd, None, cap, cwd, lambda line: a.touch(), activity=a)
                self.assertTrue(r["timed_out"])
                self.assertEqual(a.reason, expected)

    def test_adapter_stream_extends_deadline_and_labels_idle_timeout(self):
        class FakeCLI:
            def call(self, aid, cmd, stdin, timeout, cwd, on_line, *, activity):
                clock.return_value = 310
                on_line(json.dumps({"event": "step_update", "step_update": {
                    "step_type": "agent_response", "text_delta": "unfinished"}}))
                deadlines.append(activity.expires)
                activity.reason = "idle"
                return dict(rc=-15, timed_out=True, aborted="", err="interrupted", out="")

        deadlines = []
        sel = dict(mode="normal", full=True, aid=AR_AUDITOR, model="test", audit_watchdog=True)
        draft = QuietDraft()
        with patch("aigc.adapters.gemini.time.monotonic", return_value=250) as clock:
            result = run_gemini(FakeCLI(), "fake", sel, ".", "", "", 1200, draft, {"dirs": []})
        self.assertEqual(deadlines, [430])
        self.assertEqual(draft.text, "unfinished")
        self.assertTrue(result["timed_out"])
        self.assertIn("120 s", result["error"])

    def test_missing_or_partial_audit_never_qualifies(self):
        draft = dict(role=AR_SCRIBE, kind="msg", text="=== DRAFT ===\nL1: test")
        audit = dict(role=AR_AUDITOR, kind="msg", text="=== CORRECTIONS ===\nNO CORRECTIONS")
        for last in (dict(audit, text="IMAGE NOT OPENED"), dict(audit, meta={"stopped": True}),
                     dict(audit, kind="error"), draft, dict(role="user")):
            self.assertFalse(audit_ready([draft, audit, last]))

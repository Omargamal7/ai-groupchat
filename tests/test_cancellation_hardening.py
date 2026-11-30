"""Cancellation must stop launches, concurrent processes and reviewer fallback."""
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_http_e2e import _ServerTestBase
from tests.fakes import FakeRunners


class CancellationTests(_ServerTestBase):
    def test_cancelled_runner_refuses_spawn(self):
        runner = self.app.runner
        marker = self.tmp_path / "spawned"
        runner.stop_all()
        res = runner.call("gpt", [sys.executable, "-c",
            "from pathlib import Path; Path(%r).touch()" % str(marker)], None, 2, self.tmp_path)
        self.assertFalse(marker.exists())
        self.assertEqual(res["aborted"], "cancelled")

    def test_stop_kills_both_calls_to_same_agent(self):
        runner = self.app.runner
        results = []
        def run(marker):
            res = runner.call("gpt", [sys.executable, "-c",
                "from pathlib import Path; import time; Path(%r).touch(); time.sleep(15)" % str(marker)],
                None, 20, self.tmp_path)
            results.append(res)
        markers = [self.tmp_path / ("ready%d" % i) for i in range(2)]
        threads = [threading.Thread(target=run, args=(p,), daemon=True) for p in markers]
        try:
            for t in threads: t.start()
            deadline = time.monotonic() + 5
            while not all(p.exists() for p in markers) and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(all(p.exists() for p in markers))
            runner.stop_all()
            for t in threads: t.join(3)
            self.assertTrue(all(not t.is_alive() for t in threads))
            self.assertEqual(len(results), 2)
            self.assertTrue(all(r["aborted"] == "cancelled" for r in results))
        finally:
            runner.stop_all()

    def test_stop_during_prompt_build_never_calls_provider(self):
        from aigc.chat import app
        started, release = threading.Event(), threading.Event()
        original = app.build_prompt
        def slow(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(5))
            return original(*args, **kwargs)
        fakes = FakeRunners()
        with fakes.patched(self.gc), patch.object(app, "build_prompt", slow):
            try:
                status, _, _ = self._api_post("/api/send", {"text":"@gpt hello"}, token=self.token)
                self.assertEqual(status, 200)
                self.assertTrue(started.wait(5))
                self.app.stop()
            finally:
                release.set()
            self._wait_idle()
        self.assertEqual(fakes.calls, [])

    def test_stop_during_review_does_not_fallback_or_save_approval(self):
        self.app.cfg["verify_policy"] = "manual"
        fakes = FakeRunners()
        fakes.set_reply("gpt", "A draft")
        started, release = threading.Event(), threading.Event()
        for aid in ("claude", "gemini"):
            fakes.set_blocking(aid, "", started, release)
        with fakes.patched(self.gc):
            st, _, _ = self._api_post("/api/send", {"text":"@gpt hello"}, token=self.token)
            self.assertEqual(st, 200)
            seq = self._wait_idle()["messages"][-1]["seq"]
            replies = []
            t = threading.Thread(target=lambda: replies.append(self.app.verify_message(seq)), daemon=True)
            try:
                t.start()
                self.assertTrue(started.wait(5))
                self.app.stop()
                t.join(5)
                self.assertFalse(t.is_alive())
            finally:
                release.set()
            self.assertEqual(len(fakes.calls), 2)
            self.assertFalse(replies[0][0])
            self.assertNotIn("verification", self.app.chat.find(seq).get("meta", {}))

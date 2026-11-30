"""Tests for runtime rollback feature flag (AIGC_ORCHESTRATION and config.json)."""

import http.client
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from tests.fakes import FakeCLISuite, isolated_env


def _bind_app(gc, app):
    import sys

    gc.APP = app
    mod_name = getattr(gc.Handler, "__module__", None)
    if mod_name and mod_name in sys.modules and hasattr(sys.modules[mod_name], "APP"):
        sys.modules[mod_name].APP = app


class TestRollbackFlag(unittest.TestCase):
    def setUp(self):
        self._old_env = os.environ.get("AIGC_ORCHESTRATION")
        os.environ.pop("AIGC_ORCHESTRATION", None)
        self._tmp = tempfile.TemporaryDirectory(prefix="aigc-rollback-")
        self.tmp_path = Path(self._tmp.name)
        self._ctx = isolated_env(self.tmp_path)
        self.gc = self._ctx.__enter__()
        self.fake_clis = FakeCLISuite(self.tmp_path)

        self.app = self.gc.App()
        self.app.cfg["bins"] = self.fake_clis.bins_cfg()
        self.app.cfg["memo_agent"] = "off"
        self.app.cfg["verify_policy"] = "manual"  # ordinary chat tests isolate generation from review
        self.app.save_cfg()
        _bind_app(self.gc, self.app)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.gc.Handler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.token = self.app.cfg["token"]
        self._srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._srv_thread.start()

    def tearDown(self):
        try:
            self.app.runner.stop_all()
            self.app.bg_runner.stop_all()
        finally:
            if self._old_env is None:
                os.environ.pop("AIGC_ORCHESTRATION", None)
            else:
                os.environ["AIGC_ORCHESTRATION"] = self._old_env
            self.srv.shutdown()
            self.srv.server_close()
            self._srv_thread.join(timeout=3)
            self._ctx.__exit__(None, None, None)
            self._tmp.cleanup()

    def _req(self, method, path, payload=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            body = json.dumps(payload).encode("utf-8") if payload is not None else None
            hdrs = {"X-Token": self.token}
            if body is not None:
                hdrs["Content-Type"] = "application/json"
                hdrs["Content-Length"] = str(len(body))
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw)
        finally:
            conn.close()

    def _wait_idle(self, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st, data = self._req("GET", "/api/state?since=0")
            if st == 200 and not data["busy"]:
                return data
            time.sleep(0.03)
        self.fail("Timed out waiting for app to become idle")

    def test_is_orchestration_enabled_env_and_cfg(self):
        from aigc import config

        self.assertTrue(config.is_orchestration_enabled({}))
        self.assertFalse(config.is_orchestration_enabled({"orchestration_enabled": False}))
        for val in ("0", "false", "FALSE", "off", "No"):
            os.environ["AIGC_ORCHESTRATION"] = val
            self.assertFalse(config.is_orchestration_enabled({"orchestration_enabled": True}))
        for val in ("1", "true", "TRUE", "on", "Yes"):
            os.environ["AIGC_ORCHESTRATION"] = val
            self.assertTrue(config.is_orchestration_enabled({"orchestration_enabled": False}))

    def test_env_disable_returns_503_on_verify_while_chat_continues(self):
        self.fake_clis.set_scenario("claude", {"mode": "ok", "text": "Normal chat still works"})
        st, _ = self._req("POST", "/api/send", {"text": "@claude hello"})
        self.assertEqual(st, 200)
        state = self._wait_idle()
        ai_seq = state["messages"][-1]["seq"]

        os.environ["AIGC_ORCHESTRATION"] = "0"
        st, cfg = self._req("GET", "/api/config")
        self.assertEqual(st, 200)
        self.assertFalse(cfg["orchestration_enabled"])

        st, body = self._req("POST", "/api/verify", {"seq": ai_seq})
        self.assertEqual(st, 503)
        self.assertEqual(body.get("error"), "orchestration disabled")

        # Existing chat continues working normally
        self.fake_clis.set_scenario("gpt", {"mode": "ok", "text": "GPT ok under rollback"})
        st, _ = self._req("POST", "/api/send", {"text": "@gpt ping"})
        self.assertEqual(st, 200)
        state = self._wait_idle()
        self.assertEqual(state["messages"][-1]["role"], "gpt")
        self.assertEqual(state["messages"][-1]["text"], "GPT ok under rollback")

    def test_config_json_disable_returns_503_on_verify_while_chat_continues(self):
        self.fake_clis.set_scenario("gpt", {"mode": "ok", "text": "GPT reply"})
        st, _ = self._req("POST", "/api/send", {"text": "@gpt check"})
        self.assertEqual(st, 200)
        state = self._wait_idle()
        ai_seq = state["messages"][-1]["seq"]

        st, cfg = self._req("POST", "/api/config", {"orchestration_enabled": False})
        self.assertEqual(st, 200)
        self.assertFalse(cfg["orchestration_enabled"])

        # Persisted to config.json
        saved = json.loads(self.gc.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertFalse(saved["orchestration_enabled"])

        st, body = self._req("POST", "/api/verify", {"seq": ai_seq})
        self.assertEqual(st, 503)
        self.assertEqual(body.get("error"), "orchestration disabled")

        # Normal chat path still succeeds
        self.fake_clis.set_scenario("claude", {"mode": "ok", "text": "Claude ok"})
        st, _ = self._req("POST", "/api/send", {"text": "@claude ping"})
        self.assertEqual(st, 200)
        state = self._wait_idle()
        self.assertEqual(state["messages"][-1]["text"], "Claude ok")

        # Re-enable restores flag
        st, cfg = self._req("POST", "/api/config", {"orchestration_enabled": True})
        self.assertEqual(st, 200)
        self.assertTrue(cfg["orchestration_enabled"])


if __name__ == "__main__":
    unittest.main()

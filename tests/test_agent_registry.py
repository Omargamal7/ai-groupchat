"""Opt-in, fail-closed ACP registration and real fake-subprocess integration."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aigc.adapters.acp import AcpExecutionBackend, ANY_PROVIDER
from aigc.adapters.registry import AgentRegistry, AgentProfile
from aigc.core.budget import Cancelled
from aigc.core.contracts import ProviderCallRequest
from tests.test_acp_backend import AcpBackendCase, FAKE_AGENT, pid_gone
from tests.test_http_e2e import _ServerTestBase


class RegistryTests(unittest.TestCase):
    def test_missing_malformed_and_untrusted_config_are_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "agents.json"
            self.assertEqual(AgentRegistry(p).reviewer_ids(), [])
            p.write_text("{")
            self.assertTrue(AgentRegistry(p).error)
            p.write_text(json.dumps({"reviewers": {
                "acp-codex": {"enabled": True, "model": "m", "trust_local_mode": True},
                "acp-goose": {"enabled": True, "model": "m", "trust_local_mode": True, "billing_confirmed": True},
                "arbitrary-shell": {"enabled": True, "model": "m", "trust_local_mode": True, "billing_confirmed": True},
            }}))
            self.assertEqual(AgentRegistry(p).reviewer_ids(), [])
            with patch("subprocess.Popen", side_effect=AssertionError("discovery must not spawn")):
                self.assertGreater(len(AgentRegistry(p).inventory()), 10)


class AcpNegotiationTests(AcpBackendCase):
    def test_modern_config_option_mode(self):
        b = self.backend(modes=["auto", "chat"], config_mode=True)
        self.assertTrue(b.invoke(self.request()).ok)
        self.assertEqual(self.received("session/set_config_option")[0]["params"]["value"], "chat")
        self.assertFalse(self.received("session/set_mode"))

    def test_pinned_model_mismatch_blocks_prompt(self):
        b = self.backend()
        b.expected_model = "different-model"
        self.assertFalse(b.capabilities("fake", "reviewer").read_only_enforced)
        self.assertFalse(self.received("session/prompt"))

    def test_cancellation_kills_actual_prompt_process(self):
        b = self.backend(behavior="hang")
        b.cancel = threading.Event()
        errors = []
        def run():
            try:
                b.invoke(self.request(timeout_sec=60))
            except BaseException as exc:
                errors.append(exc)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        end = time.monotonic() + 10
        while time.monotonic() < end and not self.received("session/prompt"):
            time.sleep(.025)
        self.assertTrue(self.received("session/prompt"))
        b.cancel.set()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertIsInstance(errors[0], Cancelled)
        for r in self.records():
            if r.get("hello"):
                self.assertTrue(pid_gone(r["pid"]))

    def test_billing_environment_keys_removed(self):
        b = self.backend()
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "fake", "OPENAI_API_KEY": "fake"}):
            self.assertNotIn("OPENROUTER_API_KEY", b._env())
            self.assertNotIn("OPENAI_API_KEY", b._env())


class AppRegistryTests(_ServerTestBase):
    def setUp(self):
        super().setUp()
        self.log = self.tmp_path / "acp.log"
        scenario = self.tmp_path / "acp-scenario.json"
        scenario.write_text(json.dumps({"behavior": "review_approve", "log": str(self.log)}))
        profile = AgentProfile("acp-test", "Test ACP", (sys.executable, FAKE_AGENT, str(scenario)), "acp", "claude", "chat")
        cfg = self.tmp_path / "agents.json"
        cfg.write_text(json.dumps({"reviewers": {"acp-test": {
            "enabled": True, "trust_local_mode": True, "billing_confirmed": True, "model": "fake-model-1"}}}))
        self.app.agent_registry = AgentRegistry(cfg, profiles=(profile,))
        self.app.chat.add("user", "What is the capital of France?")
        self.msg = self.app.chat.add("gpt", "Paris is the capital of France.")

    def test_registered_reviewer_routes_via_real_fake_acp(self):
        status, _, cfg = self._api_get("/api/config", token=self.token)
        self.assertEqual(status, 200)
        self.assertTrue(cfg["agent_inventory"][0]["reviewer_enabled"])
        self.assertFalse(self.log.exists(), "inventory must not launch agents")
        status, _, reply = self._api_post("/api/verify", {"seq": self.msg["seq"], "reviewer": "acp-test"}, token=self.token)
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["reviewer"], "acp-test", reply)
        self.assertEqual(reply["status"], "delivered", reply)
        self.assertEqual(reply["calls"], 1)
        self.assertTrue(self.log.exists())

    def test_disabled_or_same_family_reviewer_rejected_before_spawn(self):
        msg = self.app.chat.add("claude", "Paris.")
        for seq, aid in [(msg["seq"], "acp-test"), (self.msg["seq"], "acp-unregistered")]:
            status, _, _ = self._api_post("/api/verify", {"seq": seq, "reviewer": aid}, token=self.token)
            self.assertEqual(status, 400)
        self.assertFalse(self.log.exists())

    def test_wrong_model_has_no_native_fallback(self):
        self.app.agent_registry.approved["acp-test"] = "wrong"
        status, _, reply = self._api_post("/api/verify", {"seq": self.msg["seq"], "reviewer": "acp-test"}, token=self.token)
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["status"], "escalated", reply)
        self.assertEqual(reply["calls"], 0)
        self.assertNotIn("session/prompt", self.log.read_text())

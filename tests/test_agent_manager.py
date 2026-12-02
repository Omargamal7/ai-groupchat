"""P1 Global Agent Manager: normalized catalog, approval, revocation, and failure gates."""
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aigc.adapters.registry  # noqa: F401
from tests.test_http_e2e import _ServerTestBase


class AgentManagerUnitTests(unittest.TestCase):
    def _reg_mod(self):
        return importlib.import_module('aigc.adapters.registry')

    def test_normalized_catalog_fields_and_lifecycle_states(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "agents.json"
            p_found = self._reg_mod().AgentProfile("acp-codex", "Codex ACP", (sys.executable,), "acp", "gpt", "read-only")
            p_miss = self._reg_mod().AgentProfile("cli-kiro", "Kiro CLI", ("definitely-missing-bin-xyz",), "cli")
            reg = self._reg_mod().AgentRegistry(cfg, profiles=(p_found, p_miss))
            inv = {row["id"]: row for row in reg.inventory()}
            self.assertEqual(inv["acp-codex"]["route_id"], "acp-codex")
            self.assertIn("version", inv["acp-codex"])
            self.assertEqual(inv["acp-codex"]["status"], "found")
            self.assertEqual(inv["acp-codex"]["auth_status"], "unverified")
            self.assertFalse(inv["acp-codex"]["inference_tested"])
            self.assertEqual(inv["acp-codex"]["price_class"], "subscription")
            self.assertEqual(inv["acp-codex"]["host"], "local")
            self.assertEqual(inv["cli-kiro"]["status"], "missing")
            self.assertEqual(inv["cli-kiro"]["health"], "missing")

    def test_approve_persist_reload_and_revoke_custom_free_route(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "agents.json"
            reg = self._reg_mod().AgentRegistry(cfg)
            entry = reg.approve_route(
                "acp-custom-free",
                harness="acp-opencode",
                name="Custom Free Model",
                model="openrouter/acme/demo:free",
                pool="free",
                chat_enabled=True,
            )
            self.assertEqual(entry["id"], "acp-custom-free")
            self.assertEqual(entry["price_class"], "free")
            self.assertTrue(entry["chat_enabled"])
            self.assertTrue(entry["custom"])
            self.assertIn("acp-custom-free", reg.chat_ids())

            reg2 = self._reg_mod().AgentRegistry(cfg)
            self.assertIn("acp-custom-free", reg2.chat_ids())
            self.assertEqual(reg2.approved["acp-custom-free"], "openrouter/acme/demo:free")
            self.assertEqual(reg2.backend("acp-custom-free", None).expected_model, "openrouter/acme/demo:free")

            self.assertTrue(reg2.revoke_route("acp-custom-free"))
            self.assertNotIn("acp-custom-free", reg2.chat_ids())
            self.assertNotIn("acp-custom-free", self._reg_mod().AgentRegistry(cfg).chat_ids())

    def test_reviewer_enabled_false_persists_on_single_family_route(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "agents.json"
            reg = self._reg_mod().AgentRegistry(cfg)
            entry = reg.approve_route(
                "acp-codex-chatonly",
                harness="acp-codex",
                name="Codex Chat Only",
                model="gpt-5",
                chat_enabled=True,
                reviewer_enabled=False,
            )
            self.assertFalse(entry["reviewer_enabled"])
            self.assertNotIn("acp-codex-chatonly", reg.reviewer_ids())
            self.assertNotIn("acp-codex-chatonly", self._reg_mod().AgentRegistry(cfg).reviewer_ids())

    def test_validation_rejects_bad_harness_ids_ori_deepseek_and_failed_saves(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "agents.json"
            reg = self._reg_mod().AgentRegistry(cfg)
            with self.assertRaises(ValueError):
                reg.approve_route("acp-bad", harness="sh -c evil", model="openrouter/a/b:free", pool="free")
            with self.assertRaises(ValueError):
                reg.approve_route("gpt", harness="acp-opencode", model="openrouter/a/b:free", pool="free")
            with self.assertRaises(ValueError):
                reg.approve_route("acp-bad-free", harness="acp-opencode", model="openrouter/a/paid", pool="free")
            with self.assertRaises(ValueError):
                reg.approve_route("acp-bad-rev", harness="acp-opencode", model="openrouter/a/b:free", pool="free", reviewer_enabled=True)
            with self.assertRaises(ValueError):
                reg.approve_route("acp-ori-ds", harness="acp-ori-free", model="deepseek/deepseek-chat", pool="deepseek")
            reg_mod = importlib.import_module("aigc.adapters.registry")
            with patch.object(reg_mod.config, "atomic_write_json", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    reg.approve_route("acp-fail-save", harness="acp-opencode", model="openrouter/a/b:free", pool="free")
            self.assertNotIn("acp-fail-save", reg.chat_ids())
            self.assertFalse(cfg.exists())

    def test_discover_models_fail_closed_free_pool_and_probe_status(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "agents.json"
            p = self._reg_mod().AgentProfile("acp-opencode", "OpenCode", (sys.executable,), "acp", "", "plan")
            reg = self._reg_mod().AgentRegistry(cfg, profiles=(p,))
            fake_catalog = {"models": [
                {"id": "openrouter/acme/demo:free", "name": "Demo Free"},
                {"id": "openrouter/acme/paid", "name": "Demo Paid"},
            ], "current": "", "modes": []}
            with patch("aigc.adapters.registry.AcpExecutionBackend.discover_models", return_value=fake_catalog),                  patch("aigc.adapters.registry.free_pool.fetch_free_ids", side_effect=OSError("offline")):
                data = reg.discover_models("acp-opencode")
            by_id = {m["id"]: m for m in data["models"]}
            self.assertFalse(by_id["openrouter/acme/demo:free"]["can_approve"])
            self.assertEqual(by_id["openrouter/acme/demo:free"]["pool_hint"], "")
            self.assertTrue(by_id["openrouter/acme/paid"]["can_approve"])
            self.assertEqual(by_id["openrouter/acme/paid"]["pool_hint"], "openrouter")
            inv = {row["id"]: row for row in reg.inventory()}
            self.assertEqual(inv["acp-opencode"]["status"], "discovered")
            self.assertEqual(inv["acp-opencode"]["discovered_count"], 2)
            self.assertIsNotNone(inv["acp-opencode"]["last_probe_at"])

    def test_malformed_agents_json_blocks_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "agents.json"
            cfg.write_text("{not valid json")
            reg = self._reg_mod().AgentRegistry(cfg)
            self.assertTrue(reg.error)
            with self.assertRaises(ValueError):
                reg.approve_route("acp-custom-free", harness="acp-opencode", model="openrouter/a/b:free", pool="free")
            self.assertEqual(cfg.read_text(), "{not valid json")


class AgentManagerHttpTests(_ServerTestBase):
    def test_http_list_approve_revoke_and_history_preservation(self):
        status, _, data = self._api_get("/api/agents", token=self.token)
        self.assertEqual(status, 200)
        self.assertIn("agents", data)
        self.assertTrue(all("route_id" in a and "price_class" in a and "auth_status" in a for a in data["agents"]))

        status, _, res = self._api_post("/api/agents/approve", {
            "id": "acp-demo-free",
            "harness": "acp-opencode",
            "name": "Demo Free",
            "model": "openrouter/acme/demo:free",
            "pool": "free",
            "chat_enabled": True,
        }, token=self.token)
        self.assertEqual(status, 200, res)
        self.assertTrue(res["ok"])
        self.assertIn("acp-demo-free", res["panel"]["agents"])
        self.assertFalse(res["panel"]["agents"]["acp-demo-free"]["enabled"])

        self.app.chat.add("acp-demo-free", "Historical answer from demo free.")
        status, _, rev = self._api_post("/api/agents/revoke", {"id": "acp-demo-free"}, token=self.token)
        self.assertEqual(status, 200, rev)
        self.assertNotIn("acp-demo-free", rev["panel"]["agents"])
        self.assertTrue(any(m["role"] == "acp-demo-free" for m in self.app.chat.messages))

    def test_http_rejects_unknown_harness_busy_state_and_save_error(self):
        status, _, _ = self._api_post("/api/agents/approve", {
            "id": "acp-evil", "harness": "cli-kiro", "model": "openrouter/a/b:free", "pool": "free",
        }, token=self.token)
        self.assertEqual(status, 400)

        self.app.busy = True
        try:
            status, _, _ = self._api_post("/api/agents/approve", {
                "id": "acp-busy", "harness": "acp-opencode", "model": "openrouter/a/b:free", "pool": "free",
            }, token=self.token)
            self.assertEqual(status, 409)
        finally:
            self.app.busy = False

        reg_mod = importlib.import_module("aigc.adapters.registry")
        with patch.object(reg_mod.config, "atomic_write_json", side_effect=OSError("no space")):
            status, _, _ = self._api_post("/api/agents/approve", {
                "id": "acp-err", "harness": "acp-opencode", "model": "openrouter/a/b:free", "pool": "free",
            }, token=self.token)
            self.assertEqual(status, 503)

    def test_simultaneous_scan_rejected_cleanly(self):
        acquired = self.app.agent_registry.scan_lock.acquire(blocking=False)
        self.assertTrue(acquired)
        try:
            with patch.object(self.app.agent_registry, "executable", return_value=sys.executable):
                status, _, res = self._api_post("/api/agents/models", {"agent": "rpc-pi"}, token=self.token)
            self.assertEqual(status, 400)
            self.assertIn("progress", res["error"].lower())
        finally:
            self.app.agent_registry.scan_lock.release()

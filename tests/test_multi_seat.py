"""Multi-seat native CLI spawning and AionUI-style Team Leader selection."""
import unittest
from unittest.mock import patch

from aigc import config
from aigc.chat.prompts import build_prompt
from tests.test_http_e2e import _ServerTestBase


class MultiSeatUnitTests(unittest.TestCase):
    def test_base_cli_and_clean_seats_and_panel_preserves_seat_settings(self):
        self.assertEqual(config.base_cli("gpt"), "gpt")
        self.assertEqual(config.base_cli("seat-gpt-1"), "gpt")
        self.assertEqual(config.base_cli("seat-gemini-lead"), "gemini")
        self.assertEqual(config.base_cli("seat-claude-rev"), "claude")
        self.assertEqual(config.base_cli("acp-codex"), "")
        cleaned = config.clean_seats({
            "seat-gpt-1": {"base": "gpt", "name": "GPT Architect", "model": "gpt-6.2-astra", "role": "Design"},
            "bad-id": {"base": "gpt", "name": "Nope"},
            "seat-gpt-2": {"base": "claude", "name": "Mismatched"},
        })
        self.assertEqual(list(cleaned.keys()), ["seat-gpt-1"])
        panel = config.clean_panel({
            "order": ["gpt", "seat-gpt-1"],
            "agents": {
                "gpt": {"enabled": True, "mode": "normal"},
                "seat-gpt-1": {"enabled": True, "model": "gpt-6.2-astra", "effort": "high", "mode": "cli", "web": False},
            },
            "leader": "seat-gpt-1",
        })
        self.assertEqual(panel["agents"]["seat-gpt-1"]["model"], "gpt-6.2-astra")
        self.assertEqual(panel["agents"]["seat-gpt-1"]["effort"], "high")
        self.assertEqual(panel["agents"]["seat-gpt-1"]["mode"], "cli")
        self.assertEqual(panel["leader"], "seat-gpt-1")

    def test_leader_and_role_injected_into_prompt_only_when_set(self):
        cfg = dict(config.DEFAULT_CONFIG, user_name="Omar", style="concise", memory_on=False)
        panel = config.clean_panel({
            "order": ["gpt", "seat-gemini-1"],
            "agents": {
                "gpt": {"enabled": True, "mode": "normal"},
                "seat-gemini-1": {"enabled": True, "mode": "normal"},
            },
            "leader": "seat-gemini-1",
        })
        meta = dict(config.AGENT_META)
        meta["seat-gemini-1"] = {
            "name": "Gemini Lead", "company": "Google", "cli": "agy",
            "via": "Google AI Pro · Seat", "base": "gemini", "role": "Coordinate architecture",
        }
        history = [{"seq": 1, "role": "user", "kind": "msg", "text": "Plan P3"}]
        lead_sys, _, _ = build_prompt("seat-gemini-1", cfg, panel, history, "reply", agent_meta=meta)
        worker_sys, _, _ = build_prompt("gpt", cfg, panel, history, "reply", agent_meta=meta)
        self.assertIn("TEAM LEADER", lead_sys)
        self.assertIn("Coordinate architecture", lead_sys)
        self.assertIn("Team Leader is Gemini Lead", worker_sys)


class MultiSeatHttpTests(_ServerTestBase):
    def test_add_multiple_seats_set_leader_run_order_and_remove_preserves_history(self):
        st1, _, s1 = self._api_post("/api/seats/add", {
            "base": "gpt", "name": "GPT Architect", "model": "gpt-6.2-astra", "role": "Architect",
        }, token=self.token)
        self.assertEqual(st1, 200, s1)
        sid1 = s1["seat"]["id"]
        self.assertEqual(sid1, "seat-gpt-1")
        self.assertEqual(s1["panel"]["agents"][sid1]["model"], "gpt-6.2-astra")

        st_dup, _, _ = self._api_post("/api/seats/add", {"id": sid1, "base": "gpt", "name": "Dup"}, token=self.token)
        self.assertEqual(st_dup, 400)

        st2, _, s2 = self._api_post("/api/seats/add", {
            "base": "gemini", "name": "Gemini Lead", "make_leader": True, "role": "Lead",
        }, token=self.token)
        self.assertEqual(st2, 200, s2)
        sid2 = s2["seat"]["id"]
        self.assertEqual(s2["panel"].get("leader"), sid2)

        st3, _, s3 = self._api_post("/api/seats/add", {"base": "gpt", "name": "GPT Builder"}, token=self.token)
        self.assertEqual(st3, 200, s3)
        self.assertEqual(s3["seat"]["id"], "seat-gpt-2")

        called_order = []
        def fake_run(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            return {"ok": True, "text": "ok", "meta": {"model": sel.get("model", "")}}

        orig_run = self.app._run_agent
        def spy_run(chat, aid, *args, **kwargs):
            called_order.append(aid)
            return orig_run(chat, aid, *args, **kwargs)

        with patch.object(self.app, "_run_agent", side_effect=spy_run), \
             patch("aigc.chat.app.resolve_bin", return_value="/usr/bin/fake"), \
             patch.dict("aigc.adapters.catalog.RUNNERS", {"gpt": fake_run, "gemini": fake_run, "claude": fake_run}):
            st, _, r = self._api_post("/api/send", {"text": "Hello team"}, token=self.token)
            self.assertEqual(st, 200, r)
            self._wait_idle()

        self.assertTrue(called_order)
        self.assertEqual(called_order[0], sid2)
        self.assertIn(sid1, called_order)

        st_rm, _, rm = self._api_post("/api/seats/remove", {"id": sid2}, token=self.token)
        self.assertEqual(st_rm, 200, rm)
        self.assertNotIn(sid2, rm["panel"]["agents"])
        self.assertFalse(rm["panel"].get("leader"))
        self.assertTrue(any(m["role"] == sid2 for m in self.app.chat.messages))

    def test_add_seat_rejects_invalid_base(self):
        st, _, _ = self._api_post("/api/seats/add", {"base": "unknown"}, token=self.token)
        self.assertEqual(st, 400)

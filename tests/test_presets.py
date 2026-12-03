"""Reusable Team Presets: built-in starters, custom save/delete, cross-device fallback, and deploy."""
import importlib
import unittest
from unittest.mock import patch

from aigc import config
from tests.test_http_e2e import _ServerTestBase


class PresetConfigUnitTests(unittest.TestCase):
    def test_clean_presets_validates_and_rejects_builtin_overwrite(self):
        cleaned = config.clean_presets({
            "free-only": {"name": "Hijack", "participants": ["gpt"]},
            "bad id!": {"name": "Bad", "participants": ["gpt"]},
            "my-squad": {
                "name": "My Squad",
                "description": "Fast trio",
                "conversation_mode": "team",
                "leader": "gpt",
                "participants": ["gpt", "seat-claude-fast", "not-real"],
                "agents": {
                    "gpt": {"model": "gpt-6.2-sol", "effort": "medium", "mode": "cli", "web": False},
                    "seat-claude-fast": {"model": "haiku", "effort": "", "mode": "cli", "web": False},
                },
                "seats": {
                    "seat-claude-fast": {"base": "claude", "name": "Claude Fast", "model": "haiku", "mode": "cli"},
                },
            },
        })
        self.assertEqual(list(cleaned.keys()), ["my-squad"])
        self.assertEqual(cleaned["my-squad"]["participants"], ["gpt", "seat-claude-fast"])
        self.assertEqual(cleaned["my-squad"]["team"]["orchestrator"], "gpt")
        self.assertEqual(cleaned["my-squad"]["team"]["executors"], ["seat-claude-fast"])


class PresetsHttpE2ETests(_ServerTestBase):
    def _get(self, path):
        return self._api_get(path, token=self.token)

    def _post(self, path, payload):
        return self._api_post(path, payload, token=self.token)

    def test_list_and_deploy_planner_fast_cli_creates_seats_and_models(self):
        app_mod = importlib.import_module("aigc.chat.app")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st, _h, body = self._get("/api/presets")
            self.assertEqual(st, 200)
            ids = [p["id"] for p in body["presets"]]
            self.assertEqual(ids[:4], ["free-only", "planner-free", "planner-fast-cli", "heavy-trio"])

            st2, _h2, dep = self._post("/api/presets/deploy", {
                "id": "planner-fast-cli",
                "new_chat": True,
                "goal": "Refactor storage layer",
            })
        self.assertEqual(st2, 200)
        self.assertTrue(dep["ok"])
        self.assertEqual(dep["leader"], "gpt")
        self.assertEqual(dep["conversation_mode"], "team")
        self.assertEqual(dep["participants"], ["gpt", "seat-claude-fast", "seat-gpt-fast", "seat-gemini-fast"])
        self.assertEqual(dep["skipped"], [])
        self.assertEqual(self.app.chat.goal, "Refactor storage layer")
        self.assertEqual(self.app.chat.panel["agents"]["gpt"]["model"], "gpt-6.2-sol")
        self.assertEqual(self.app.chat.panel["agents"]["seat-claude-fast"]["model"], "haiku")
        self.assertEqual(self.app.chat.panel["agents"]["seat-gpt-fast"]["model"], "gpt-6-luna")
        self.assertEqual(self.app.chat.panel["agents"]["seat-gemini-fast"]["model"], "gemini-4-carbon-low")
        self.assertIn("seat-claude-fast", self.app.cfg["seats"])

    def test_cross_device_partial_availability_skips_missing_members(self):
        app_mod = importlib.import_module("aigc.chat.app")
        # Simulate a device where gemini is missing, but gpt and claude are installed
        def fake_bin(aid, _cfg):
            return None if aid == "gemini" else f"/fake/{aid}"

        with patch.object(app_mod, "resolve_bin", side_effect=fake_bin):
            st, _h, dep = self._post("/api/presets/deploy", {"id": "heavy-trio", "new_chat": False})
        self.assertEqual(st, 200)
        self.assertEqual(dep["participants"], ["gpt", "claude"])
        self.assertEqual(dep["skipped"], ["gemini"])

    def test_save_from_current_deploy_and_delete_custom_preset(self):
        app_mod = importlib.import_module("aigc.chat.app")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            # Deploy heavy-trio first, then snapshot it as a custom preset
            self._post("/api/presets/deploy", {"id": "heavy-trio", "new_chat": False})
            st, _h, saved = self._post("/api/presets", {
                "name": "My Daily Duo",
                "description": "Custom saved setup",
                "from_current": True,
            })
            self.assertEqual(st, 200)
            pid = saved["preset"]["id"]
            self.assertEqual(pid, "my-daily-duo")
            self.assertFalse(saved["preset"]["builtin"])

            # Deploy the saved custom preset into a new chat
            st_dep, _hd, dep = self._post("/api/presets/deploy", {"id": pid, "new_chat": True})
            self.assertEqual(st_dep, 200)
            self.assertEqual(dep["preset"], pid)

            # Deleting built-in fails with 400
            st_bad, _hb, _ = self._post("/api/presets/delete", {"id": "free-only"})
            self.assertEqual(st_bad, 400)

            # Deleting custom succeeds
            st_del, _hdl, res_del = self._post("/api/presets/delete", {"id": pid})
            self.assertEqual(st_del, 200)
            self.assertTrue(res_del["ok"])

    def test_deploy_rejected_when_busy(self):
        self.app.busy = True
        try:
            st, _h, _ = self._post("/api/presets/deploy", {"id": "heavy-trio"})
            self.assertEqual(st, 409)
        finally:
            self.app.busy = False



    def test_orchestrated_team_turn_runs_custom_cli_seat_executors(self):
        app_mod = importlib.import_module("aigc.chat.app")
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        calls = []

        def fake_gpt(_runner, _binp, sel, _cwd, _rules, prompt, _timeout, _draft, _att):
            calls.append(("gpt", sel.get("model")))
            if '"allowed_executors"' in prompt and '"tasks"' not in prompt:
                return {"ok": True, "text": '{"action":"delegate","tasks":["Check repo"]}'}
            if '"tasks"' in prompt and '"allowed_executors"' in prompt:
                return {"ok": True, "text": '{"assignments":[{"task":0,"agent":"seat-claude-fast"}]}'}
            return {"ok": True, "text": "Synthesized answer from Claude Fast."}

        def fake_claude(_runner, _binp, sel, _cwd, _rules, _prompt, _timeout, _draft, _att):
            calls.append(("claude", sel.get("model")))
            return {"ok": True, "text": "Repo checked cleanly."}

        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"),              patch.dict(cat_mod.RUNNERS, {"gpt": fake_gpt, "claude": fake_claude}):
            st, _h, _ = self._post("/api/presets/deploy", {"id": "planner-fast-cli", "new_chat": True})
            self.assertEqual(st, 200)
            st_send, _hs, _ = self._post("/api/send", {"text": "Analyse repo"})
            self.assertEqual(st_send, 200)
            self._wait_idle(timeout=10.0)

        last = self.app.chat.messages[-1]
        self.assertEqual(last["kind"], "msg", last)
        self.assertIn("Synthesized answer", last["text"])
        self.assertIn(("claude", "haiku"), calls)


if __name__ == "__main__":
    unittest.main()

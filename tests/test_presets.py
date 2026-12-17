"""Reusable Team Presets: built-in starters, custom save/delete, cross-device fallback, and deploy."""
import importlib
import threading
import time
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

    def test_lead_worker_dynamic_resolves_tiers_and_sets_auto_handoff(self):
        app_mod = importlib.import_module("aigc.chat.app")
        chats_mod = importlib.import_module("aigc.storage.chats")
        self.app.models = {
            "claude": {"models": [{"id": "opus"}, {"id": "sonnet"}, {"id": "haiku"}]},
            "gpt": {"models": [{"id": "gpt-7-pro"}, {"id": "gpt-7-mini"}]},
            "gemini": {"models": [{"id": "gemini-5-pro"}, {"id": "gemini-5-flash"}]},
        }
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st, _h, dep = self._post("/api/presets/deploy", {
                "id": "lead-worker-dynamic",
                "new_chat": True,
                "goal": "Ship dynamic tiers",
            })
        self.assertEqual(st, 200, dep)
        self.assertTrue(dep["ok"])
        self.assertEqual(dep["leader"], "claude")
        self.assertEqual(dep["dispatch_mode"], "leader")
        self.assertEqual(self.app.chat.panel.get("leader"), "claude")
        self.assertEqual(self.app.chat.panel.get("dispatch_mode"), "leader")
        self.assertEqual(self.app.chat.panel["agents"]["claude"]["model"], "opus")
        self.assertEqual(self.app.chat.panel["agents"]["gpt"]["model"], "gpt-7-mini")
        self.assertEqual(self.app.chat.panel["agents"]["gemini"]["model"], "gemini-5-flash")

        # Persists dispatch_mode across Chat.load + set_current
        cid = self.app.chat.id
        reloaded = chats_mod.Chat.load(cid)
        self.assertIsNotNone(reloaded)
        self.app.set_current(reloaded)
        self.assertEqual(self.app.chat.panel.get("dispatch_mode"), "leader")
        self.assertEqual(self.app.chat.panel.get("leader"), "claude")

    def test_custom_dynamic_preset_preserves_explicit_model_override_and_handoff(self):
        app_mod = importlib.import_module("aigc.chat.app")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st_save, _hs, saved = self._post("/api/presets", {
                "name": "Mixed Override Squad",
                "conversation_mode": "direct",
                "participants": ["claude", "gpt", "gemini"],
                "model_tiers": {"claude": "deep", "gpt": "fast", "gemini": "balanced"},
                "handoff": {
                    "mode": "lead_worker",
                    "lead": "gemini",
                    "workers": ["claude", "gpt"],
                    "auto_handoff": True,
                },
                "agents": {
                    "gpt": {"model": "gpt-custom-pinned", "effort": "medium", "mode": "cli", "web": False},
                    "claude": {"model": "", "effort": "", "mode": "normal", "web": False},
                    "gemini": {"model": "", "effort": "", "mode": "normal", "web": False},
                },
            })
            self.assertEqual(st_save, 200, saved)
            pid = saved["preset"]["id"]
            st_dep, _hd, dep = self._post("/api/presets/deploy", {"id": pid, "new_chat": True})
        self.assertEqual(st_dep, 200, dep)
        self.assertEqual(dep["leader"], "gemini")
        self.assertEqual(dep["dispatch_mode"], "leader")
        self.assertEqual(self.app.chat.panel["leader"], "gemini")
        self.assertEqual(self.app.chat.panel["dispatch_mode"], "leader")
        # Explicit override kept; unpinned tiers resolved dynamically
        self.assertEqual(self.app.chat.panel["agents"]["gpt"]["model"], "gpt-custom-pinned")
        self.assertEqual(self.app.chat.panel["agents"]["claude"]["model"], "opus")
        self.assertEqual(self.app.chat.panel["agents"]["gemini"]["model"], "gemini-4-neon-medium")
        # Tier effort hint filled when agent effort was blank
        self.assertEqual(self.app.chat.panel["agents"]["claude"]["effort"], "high")
        self.assertEqual(self.app.chat.panel["agents"]["gpt"]["effort"], "medium")

    def test_efficiency_planner_presets_deploy_read_only_seats_and_dynamic_tiers(self):
        app_mod = importlib.import_module("aigc.chat.app")
        self.app.models = {
            "claude": {"models": [{"id": "opus"}, {"id": "sonnet"}, {"id": "haiku"}]},
            "gpt": {"models": [{"id": "gpt-7-pro"}, {"id": "gpt-7"}, {"id": "gpt-7-mini"}]},
            "gemini": {"models": [{"id": "gemini-5-pro"}, {"id": "gemini-5-medium"}, {"id": "gemini-5-flash"}]},
        }
        cases = [
            (
                "begoodboy-cloud-optimizer",
                ("seat-claude-bgb-lead", "sonnet", "high", False),
                ("seat-gpt-bgb-ci", "gpt-7-pro", "medium", True),
                ("seat-gemini-bgb-pipe", "gemini-5-pro", "", True),
            ),
            (
                "aigc-efficiency-planner",
                ("seat-claude-aigc-lead", "opus", "high", False),
                ("seat-gpt-aigc-arch", "gpt-7-pro", "high", True),
                ("seat-gemini-aigc-flow", "gemini-5-pro", "", True),
            ),
        ]
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st_list, _hl, body = self._get("/api/presets")
            self.assertEqual(st_list, 200)
            by_id = {p["id"]: p for p in body["presets"]}
            for pid, lead_spec, w1_spec, w2_spec in cases:
                lead, w1, w2 = lead_spec[0], w1_spec[0], w2_spec[0]
                self.assertIn(pid, by_id)
                self.assertTrue(by_id[pid]["builtin"])
                st, _h, dep = self._post("/api/presets/deploy", {"id": pid, "new_chat": True})
                self.assertEqual(st, 200, dep)
                self.assertTrue(dep["ok"])
                self.assertEqual(dep["conversation_mode"], "team")
                self.assertEqual(dep["leader"], lead)
                self.assertEqual(dep["dispatch_mode"], "leader")
                self.assertEqual(dep["participants"], [lead, w1, w2])
                self.assertEqual(self.app.chat.panel["team"]["orchestrator"], lead)
                self.assertEqual(self.app.chat.panel["team"]["coordinator"], lead)
                self.assertEqual(self.app.chat.panel["team"]["executors"], [w1, w2])
                self.assertEqual(self.app.chat.panel["team"]["verifier"], "")
                self.assertEqual(self.app.chat.panel["team"]["policy"], "always")
                self.assertFalse(self.app.chat.panel["full"])
                for sid, exp_model, exp_effort, exp_web in (lead_spec, w1_spec, w2_spec):
                    self.assertIn(sid, self.app.cfg["seats"])
                    ag = self.app.chat.panel["agents"][sid]
                    self.assertEqual(ag["model"], exp_model)
                    self.assertEqual(ag["effort"], exp_effort)
                    self.assertEqual(ag["mode"], "cli")
                    self.assertEqual(ag["web"], exp_web)
                    self.assertIn("ONLY", self.app.cfg["seats"][sid]["role"])

    def test_planners_executors_preset_group_chat_full_access_planners_first(self):
        app_mod = importlib.import_module("aigc.chat.app")
        planners = ["seat-gpt-astra", "seat-claude-opus", "seat-gemini-neon"]
        executors = ["seat-gemini-hydrogen", "seat-gpt-sol", "seat-claude-sonnet"]
        expected_models = {
            "seat-gpt-astra": "gpt-6.3-astra",
            "seat-claude-opus": "claude-opus-5-5",
            "seat-gemini-neon": "gemini-pro-orchestrator-neon",
            "seat-gemini-hydrogen": "gemini-4-hydrogen-high",
            "seat-gpt-sol": "gpt-6.2-sol",
            "seat-claude-sonnet": "claude-sonnet-5-5",
        }
        self.assertFalse(self.app.cfg.get("default_full"))   # Full access comes from the preset, not the global default
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st, _h, dep = self._post("/api/presets/deploy", {"id": "planners-executors", "new_chat": True})
        self.assertEqual(st, 200, dep)
        self.assertEqual(dep["conversation_mode"], "direct")
        self.assertEqual(dep["participants"], planners + executors)
        self.assertEqual(dep["skipped"], [])
        self.assertEqual(dep["dispatch_mode"], "all")
        panel = self.app.chat.panel
        self.assertTrue(panel["full"])
        self.assertEqual(panel["access_mode"], "full")
        self.assertEqual(panel["leader"], "seat-gpt-astra")
        self.assertEqual(panel["order"][:6], planners + executors)
        enabled = [a for a in panel["order"] if panel["agents"][a]["enabled"]]
        self.assertEqual(enabled, planners + executors)
        for sid, model in expected_models.items():
            self.assertIn(sid, self.app.cfg["seats"])
            self.assertEqual(panel["agents"][sid]["model"], model)
            self.assertEqual(panel["agents"][sid]["mode"], "cli")
        for sid in planners:
            self.assertTrue(self.app.cfg["seats"][sid]["role"].startswith("PLANNER"))
        for sid in executors:
            self.assertTrue(self.app.cfg["seats"][sid]["role"].startswith("EXECUTOR"))
        self.assertEqual(panel.get("speak_order"), "participants")

    def test_planners_executors_preset_runs_in_turn_even_when_global_mode_is_parallel(self):
        app_mod = importlib.import_module("aigc.chat.app")
        chats_mod = importlib.import_module("aigc.storage.chats")
        lineup = ["seat-gpt-astra", "seat-claude-opus", "seat-gemini-neon",
                  "seat-gemini-hydrogen", "seat-gpt-sol", "seat-claude-sonnet"]
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st, _h, dep = self._post("/api/presets/deploy", {"id": "planners-executors", "new_chat": True})
        self.assertEqual(st, 200, dep)
        self.app.cfg["mode"] = "parallel"
        events = []
        lock = threading.Lock()

        def fake_one(chat, aid, history, kind):
            with lock:
                events.append(("start", aid))
            time.sleep(0.02)
            with lock:
                events.append(("end", aid))
            return "ok"

        with patch.object(self.app, "_one", side_effect=fake_one):
            self.app._round_once(self.app.chat, lineup, "reply")
        expected = []
        for aid in lineup:
            expected += [("start", aid), ("end", aid)]
        self.assertEqual(events, expected)

        # The flag survives a reload from disk, and deploying a preset without it clears it.
        reloaded = chats_mod.Chat.load(self.app.chat.id)
        self.app.set_current(reloaded)
        self.assertEqual(self.app.chat.panel.get("speak_order"), "participants")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st2, _h2, dep2 = self._post("/api/presets/deploy", {"id": "heavy-trio", "new_chat": False})
        self.assertEqual(st2, 200, dep2)
        self.assertNotIn("speak_order", self.app.chat.panel)

    def test_startup_preset_save_error_reopens_last_thread(self):
        before = self.app.chat.id
        self.app.cfg["startup_preset"] = "planners-executors"
        with patch.object(self.app, "deploy_preset", side_effect=OSError("disk full")):
            self.assertIsNone(self.app.apply_startup_preset())
        self.assertEqual(self.app.chat.id, before)

    def test_startup_preset_opens_fresh_thread_and_rejects_unknown_ids(self):
        app_mod = importlib.import_module("aigc.chat.app")
        self.assertIsNone(self.app.apply_startup_preset())   # unset: reopen the last thread as before
        st_bad, _hb, _ = self._post("/api/config", {"startup_preset": "no-such-preset"})
        self.assertEqual(st_bad, 400)
        st, _h, cfg = self._post("/api/config", {"startup_preset": "planners-executors"})
        self.assertEqual(st, 200, cfg)
        self.assertEqual(cfg["startup_preset"], "planners-executors")
        before = self.app.chat.id
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            res = self.app.apply_startup_preset()
        self.assertTrue(res["ok"])
        self.assertTrue(res["new_chat"])
        self.assertNotEqual(self.app.chat.id, before)
        self.assertEqual(self.app.cfg["current_chat"], self.app.chat.id)
        self.assertTrue(self.app.chat.panel["full"])
        st_off, _ho, cfg_off = self._post("/api/config", {"startup_preset": ""})
        self.assertEqual(st_off, 200)
        self.assertEqual(cfg_off["startup_preset"], "")

    def test_skills_api_and_progressive_skill_injection_during_turn(self):
        cfg_mod = importlib.import_module("aigc.config")
        app_mod = importlib.import_module("aigc.chat.app")
        cat_mod = importlib.import_module("aigc.adapters.catalog")

        # Unauthenticated request rejected
        st_unauth, _, _ = self._api_get("/api/skills")
        self.assertEqual(st_unauth, 401)

        # Empty when no skills dir exists
        st_empty, _, body_empty = self._get("/api/skills")
        self.assertEqual(st_empty, 200)
        self.assertEqual(body_empty, {"skills": []})

        # Create a local progressive skill in isolated SKILLS_DIR
        cfg_mod.SKILLS_DIR.mkdir(parents=True, exist_ok=True)
        (cfg_mod.SKILLS_DIR / "perf-audit.md").write_text(
            "---\n"
            "name: Perf Audit\n"
            "description: Check latency hotspots before changing code\n"
            "triggers: [benchmark, profiler]\n"
            "---\n"
            "Always measure p95 latency before and after optimizing.\n",
            encoding="utf-8",
        )

        st_list, _, body_list = self._get("/api/skills")
        self.assertEqual(st_list, 200)
        self.assertEqual(len(body_list["skills"]), 1)
        sk = body_list["skills"][0]
        self.assertEqual(sk["id"], "perf-audit")
        self.assertEqual(sk["name"], "Perf Audit")
        self.assertNotIn("body", sk)

        seen_prompts = []

        def fake_gpt(_runner, _binp, _sel, _cwd, rules, convo, _timeout, _draft, _att):
            seen_prompts.append((rules, convo))
            return {"ok": True, "text": "Measured."}

        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, {"gpt": fake_gpt}):
            # Unrelated message -> zero skill injection
            st1, _, _ = self._post("/api/send", {"text": "@gpt hello world"})
            self.assertEqual(st1, 200)
            self._wait_idle(timeout=5.0)
            self.assertEqual(len(seen_prompts), 1)
            self.assertNotIn("Active skills", seen_prompts[-1][1])
            self.assertNotIn("Always measure p95 latency", seen_prompts[-1][1])

            # Explicit $perf-audit reference -> skill body injected at prompt tail
            st2, _, _ = self._post("/api/send", {"text": "@gpt run $perf-audit on api"})
            self.assertEqual(st2, 200)
            self._wait_idle(timeout=5.0)
            self.assertEqual(len(seen_prompts), 2)
            self.assertIn("Active skills", seen_prompts[-1][1])
            self.assertIn("Always measure p95 latency", seen_prompts[-1][1])
            # Static system head remains invariant
            self.assertEqual(seen_prompts[0][0], seen_prompts[1][0])


if __name__ == "__main__":
    unittest.main()

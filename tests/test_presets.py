"""Reusable Team Presets: built-in starters, custom save/delete, cross-device fallback, and deploy."""
import importlib
import json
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

    AR_LINEUP = ["seat-gpt-ar-copyist", "seat-claude-ar-harakat", "seat-gemini-ar-final"]
    AR_MODELS = {
        "seat-gpt-ar-copyist": ("gpt-6.3-astra", "high"),
        "seat-claude-ar-harakat": ("claude-opus-5-5", "high"),
        "seat-gemini-ar-final": ("gemini-4-neon-xhigh", ""),
    }

    def test_arabic_transcriber_preset_is_leaderless_ordered_group_chat_without_web(self):
        app_mod = importlib.import_module("aigc.chat.app")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st, _h, dep = self._post("/api/presets/deploy", {"id": "arabic-transcriber-v1", "new_chat": True})
        self.assertEqual(st, 200, dep)
        # Group chat, not an orchestrated team: team turns refuse attachments and never pass images.
        self.assertEqual(dep["conversation_mode"], "direct")
        self.assertEqual(dep["participants"], self.AR_LINEUP)
        self.assertEqual(dep["skipped"], [])
        self.assertEqual(dep["leader"], "")
        self.assertEqual(dep["dispatch_mode"], "all")
        panel = self.app.chat.panel
        self.assertFalse(panel.get("leader"))     # no leader: leader-only dispatch can never silence the auditors
        self.assertEqual(panel.get("speak_order"), "participants")
        self.assertTrue(panel["full"])
        self.assertEqual(panel["access_mode"], "full")
        enabled = [a for a in panel["order"] if panel["agents"][a]["enabled"]]
        self.assertEqual(enabled, self.AR_LINEUP)
        for step, sid in enumerate(self.AR_LINEUP, start=1):
            model, effort = self.AR_MODELS[sid]
            ag = panel["agents"][sid]
            self.assertEqual((ag["model"], ag["effort"], ag["mode"]), (model, effort, "normal"))
            self.assertFalse(ag["web"])
            self.assertFalse(ag.get("full_web", False))
            role = self.app.cfg["seats"][sid]["role"]
            self.assertTrue(role.startswith(f"STEP {step} of 3"), role[:40])
            self.assertLessEqual(len(config.BUILTIN_PRESETS["arabic-transcriber-v1"]["seats"][sid]["role"]), 1000)
            self.assertIn("never PASS", role.replace("Never PASS", "never PASS"))

    def test_arabic_transcriber_turn_sends_page_image_to_each_seat_in_turn(self):
        app_mod = importlib.import_module("aigc.chat.app")
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st, _h, dep = self._post("/api/presets/deploy", {"id": "arabic-transcriber-v1", "new_chat": True})
        self.assertEqual(st, 200, dep)
        # Global settings that would otherwise break the pipeline: parallel turns and leader-only dispatch.
        self.app.cfg["mode"] = "parallel"
        self.app.cfg["dispatch_mode"] = "leader"
        calls = []
        lock = threading.Lock()

        def runner(base):
            def run(_runner, _binp, sel, _cwd, rules, _prompt, _timeout, _draft, att):
                with lock:
                    calls.append({"aid": sel.get("aid"), "base": base, "model": sel.get("model"),
                                  "web": sel.get("web"), "rules": rules,
                                  "images": list(att.get("images") or []), "dirs": list(att.get("dirs") or [])})
                time.sleep(0.02)
                return {"ok": True, "text": f"{sel.get('aid')} done"}
            return run

        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake-page"
        st_up, _hu, up = self._raw_req("POST", "/api/upload", body=png,
                                       headers={"X-Token": self.token, "X-Filename": "grade5-page28.png"})
        self.assertEqual(st_up, 200)
        meta = json.loads(up.decode("utf-8"))
        self.assertEqual(meta["kind"], "image")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, {b: runner(b) for b in ("gpt", "claude", "gemini")}):
            st_send, _hs, sent = self._post("/api/send", {"text": "Transcribe this page", "attachments": [meta["id"]]})
            self.assertEqual(st_send, 200, sent)
            self._wait_idle(timeout=10.0)

        self.assertEqual([c["aid"] for c in calls], self.AR_LINEUP)
        for step, c in enumerate(calls, start=1):
            self.assertEqual(c["model"], self.AR_MODELS[c["aid"]][0])
            self.assertFalse(c["web"])
            self.assertEqual(len(c["images"]), 1, c)            # GPT gets it inline (codex -i)
            self.assertTrue(c["images"][0].endswith(".png"), c["images"])
            self.assertEqual(len(c["dirs"]), 1, c)              # Claude/Gemini open it from the upload folder
            self.assertIn(f"STEP {step} of 3", c["rules"])
        replies = [m for m in self.app.chat.messages if m["kind"] == "msg" and m["role"] != "user"]
        self.assertEqual([m["role"] for m in replies], self.AR_LINEUP)

    def test_arabic_transcriber_saves_final_text_exactly_and_notes_draft_diff(self):
        app_mod = importlib.import_module("aigc.chat.app")
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        chats_mod = importlib.import_module("aigc.storage.chats")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st, _h, dep = self._post("/api/presets/deploy", {"id": "arabic-transcriber-v1", "new_chat": True})
        self.assertEqual(st, 200, dep)
        sf = self.app.chat.panel["save_final"]
        self.assertEqual((sf["seat"], sf["section"], sf["draft_seat"], sf["draft_section"], sf["dir"]),
                         ("seat-gemini-ar-final", "TRANSCRIPTION", "seat-gpt-ar-copyist", "DRAFT", "~/Downloads"))
        out_dir = self.tmp_path / "dl"
        sf["dir"] = str(out_dir)                      # never touch a real Downloads folder in tests
        replies = {
            "gpt": "=== DRAFT ===\nL1: جميع الزهور جميلة مهما اختلَفَتْ.\nL2: الفصل الدراسي الأول    ٢٨\n"
                   "=== UNCERTAIN ===\nNONE",
            "claude": "=== HARAKAT CORRECTIONS ===\nL1 | اختلَفَتْ | اختلفَتْ | added | bare lam",
            "gemini": "ACCEPT the auditor.\n=== TRANSCRIPTION ===\nL1: جميع الزهور جميلة مهما اختلفَتْ.\n"
                      "L2: الفصل الدراسي الأول    ٢٨\n=== UNCERTAIN ===\nNONE\n=== CHANGES ===\nL1 by the auditor",
        }

        def runner(base):
            def run(_runner, _binp, _sel, _cwd, _rules, _prompt, _timeout, _draft, _att):
                return {"ok": True, "text": replies[base]}
            return run

        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake-page"
        st_up, _hu, up = self._raw_req("POST", "/api/upload", body=png,
                                       headers={"X-Token": self.token, "X-Filename": "page28%20scan.png"})
        self.assertEqual(st_up, 200)
        meta = json.loads(up.decode("utf-8"))
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, {b: runner(b) for b in ("gpt", "claude", "gemini")}):
            st_send, _hs, sent = self._post("/api/send", {"text": "Transcribe", "attachments": [meta["id"]]})
            self.assertEqual(st_send, 200, sent)
            self._wait_idle(timeout=10.0)

        saved = out_dir / "page28 scan.md"
        # Exactly the verifier's characters (labels dropped), spacing kept, nothing retyped.
        self.assertEqual(saved.read_text("utf-8"), "جميع الزهور جميلة مهما اختلفَتْ.\nالفصل الدراسي الأول    ٢٨\n")
        notes = [m["text"] for m in self.app.chat.messages if m["kind"] == "system"]
        note = next((n for n in notes if "final text to" in n), "")
        self.assertIn("page28 scan.md", note)
        self.assertIn("(2 lines, 0 [?])", note)
        self.assertIn("1 change(s) from Arabic Copyist (Astra 6.3)'s draft: L1: اختلَفَتْ. → اختلفَتْ.", note)

        # The setting survives a reload, and a preset without it clears it.
        self.app.set_current(chats_mod.Chat.load(self.app.chat.id))
        self.assertEqual(self.app.chat.panel.get("save_final", {}).get("seat"), "seat-gemini-ar-final")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st2, _h2, dep2 = self._post("/api/presets/deploy", {"id": "heavy-trio", "new_chat": False})
        self.assertEqual(st2, 200, dep2)
        self.assertNotIn("save_final", self.app.chat.panel)

    AR2_LINEUP = ["seat-gpt-ar-scribe", "seat-gemini-ar-auditor", "seat-claude-ar-judge"]
    AR2_MODELS = {
        "seat-gpt-ar-scribe": ("gpt-6.3-astra", "high"),
        "seat-gemini-ar-auditor": ("gemini-4-neon-xhigh", ""),
        "seat-claude-ar-judge": ("claude-opus-5-5", "high"),
    }

    def _ar2_turn(self, judge_replies, out_dir, failures=()):
        """Deploy the main Arabic preset, send one page and answer every round with fake CLIs.
        judge_replies[i] is the Judge's reply in round i + 1 (the last one repeats). Returns the calls."""
        app_mod = importlib.import_module("aigc.chat.app")
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st, _h, dep = self._post("/api/presets/deploy", {"id": "arabic-transcriber", "new_chat": True})
        self.assertEqual(st, 200, dep)
        self.app.chat.panel["save_final"]["dir"] = str(out_dir)   # never touch a real Downloads folder
        self.app.cfg["mode"] = "parallel"                         # the rounds must still run in turn
        drafts = ["=== DRAFT ===\nL1: مهما اختلَفَتْ.\n=== UNCERTAIN ===\nNONE",
                  "=== DRAFT ===\nL1: مهما اختلفَتْ.\n=== UNCERTAIN ===\nNONE"]
        audits = ["=== CORRECTIONS ===\nL1 | اختلَفَتْ | اختلفَتْ | added | bare lam",
                  "=== CORRECTIONS ===\nNO CORRECTIONS (1 word checked)"]
        calls = []
        lock = threading.Lock()

        def runner(base):
            def run(_runner, _binp, sel, _cwd, _rules, _prompt, _timeout, _draft, att):
                with lock:
                    calls.append((sel.get("aid"), sel.get("model"), bool(att.get("images") or att.get("dirs"))))
                    rnd = sum(1 for c in calls if c[0] == sel.get("aid"))
                if base == "gemini" and rnd in failures:
                    _draft.append("partial audit")
                    return {"ok": False, "timed_out": True, "error": "timeout"}
                pick = {"gpt": drafts, "gemini": audits, "claude": judge_replies}[base]
                return {"ok": True, "text": pick[min(rnd, len(pick)) - 1]}
            return run

        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake-page"
        st_up, _hu, up = self._raw_req("POST", "/api/upload", body=png,
                                       headers={"X-Token": self.token, "X-Filename": "page.png"})
        self.assertEqual(st_up, 200)
        meta = json.loads(up.decode("utf-8"))
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, {b: runner(b) for b in ("gpt", "claude", "gemini")}):
            st_send, _hs, sent = self._post("/api/send", {"text": "Transcribe", "attachments": [meta["id"]]})
            self.assertEqual(st_send, 200, sent)
            self._wait_idle(timeout=15.0)
        return calls

    def _notes(self):
        return [m["text"] for m in self.app.chat.messages if m["kind"] == "system"]

    def test_arabic_transcriber_is_gpt_then_gemini_then_claude_judge_with_rounds(self):
        app_mod = importlib.import_module("aigc.chat.app")
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st, _h, dep = self._post("/api/presets/deploy", {"id": "arabic-transcriber", "new_chat": True})
        self.assertEqual(st, 200, dep)
        self.assertEqual(dep["participants"], self.AR2_LINEUP)
        self.assertEqual((dep["leader"], dep["dispatch_mode"], dep["conversation_mode"]), ("", "all", "direct"))
        panel = self.app.chat.panel
        self.assertEqual(panel["repeat_until"], {"seat": "seat-claude-ar-judge", "max_extra_rounds": 2})
        self.assertEqual((panel["save_final"]["seat"], panel["save_final"]["draft_seat"]),
                         ("seat-claude-ar-judge", "seat-gpt-ar-scribe"))
        for step, sid in enumerate(self.AR2_LINEUP, start=1):
            ag = panel["agents"][sid]
            self.assertEqual((ag["model"], ag["effort"], ag["mode"], ag["web"]), (*self.AR2_MODELS[sid], "normal", False))
            self.assertTrue(self.app.cfg["seats"][sid]["role"].startswith(f"STEP {step} of 3"))
        self.assertIn("NEXT: ANOTHER ROUND", self.app.cfg["seats"]["seat-claude-ar-judge"]["role"])

    def test_arabic_timeout_retries_once_and_recovers(self):
        folder = self.tmp_path / "recovered"
        calls = self._ar2_turn(["=== TRANSCRIPTION ===\nL1: recovered\nNEXT: DONE"], folder, (1,))
        s, a, j = self.AR2_LINEUP
        self.assertEqual([c[0] for c in calls], [s, a, a, j])
        self.assertTrue((folder / "page.md").exists())
        self.assertTrue(any("partial audit" in m["text"] and m["kind"] == "error"
                            for m in self.app.chat.messages))

    def test_arabic_failed_second_round_blocks_stale_export(self):
        folder = self.tmp_path / "incomplete"
        calls = self._ar2_turn(["=== TRANSCRIPTION ===\nL1: old\nNEXT: ANOTHER ROUND"], folder, (2, 3))
        s, a, j = self.AR2_LINEUP
        self.assertEqual([c[0] for c in calls], [s, a, j, s, a, a])
        self.assertTrue(any("Audit incomplete" in n for n in self._notes()))
        self.assertFalse(list(folder.glob("*.md")))

    def test_arabic_judge_another_round_then_done_saves_once(self):
        out_dir = self.tmp_path / "dl"
        calls = self._ar2_turn([
            "ACCEPT.\n=== TRANSCRIPTION ===\nL1: مهما اختلفَتْ.\n=== UNCERTAIN ===\nNONE\n"
            "=== CHANGES ===\nL1 by the Auditor\nNEXT: ANOTHER ROUND",
            "=== TRANSCRIPTION ===\nL1: مهما اختلفَتْ.\n=== UNCERTAIN ===\nNONE\n=== CHANGES ===\nnone\nNEXT: DONE",
        ], out_dir)
        self.assertEqual([c[0] for c in calls], self.AR2_LINEUP * 2)
        self.assertTrue(all(c[2] for c in calls))                            # every seat got the page, both rounds
        self.assertEqual({c[0]: c[1] for c in calls}, {k: v[0] for k, v in self.AR2_MODELS.items()})
        notes = self._notes()
        self.assertIn("Arabic Judge (Opus 5.5) asked for another round: round 2 of up to 3.", notes)
        saves = [n for n in notes if "final text to" in n]
        self.assertEqual(len(saves), 1, notes)                               # saved once, after the last round
        self.assertIn("Identical to Arabic Scribe (Astra 6.3)'s draft: no changes.", saves[0])
        self.assertEqual(sorted(p.name for p in out_dir.iterdir()), ["page.md"])
        self.assertEqual((out_dir / "page.md").read_text("utf-8"), "مهما اختلفَتْ.\n")

    def test_arabic_judge_rounds_stop_at_the_cap_and_without_a_next_line(self):
        always_more = ("=== TRANSCRIPTION ===\nL1: مهما اختلفَتْ [?].\n=== UNCERTAIN ===\nL1 mark\n"
                       "=== CHANGES ===\nnone\nNEXT: ANOTHER ROUND")
        calls = self._ar2_turn([always_more], self.tmp_path / "cap")
        self.assertEqual([c[0] for c in calls], self.AR2_LINEUP * 3)            # 1 + 2 extra rounds, never more
        self.assertTrue(any(n.startswith("Stopped after 3 rounds, the cap") for n in self._notes()))
        self.assertEqual((self.tmp_path / "cap" / "page.md").read_text("utf-8"), "مهما اختلفَتْ [?].\n")

        no_next = "=== TRANSCRIPTION ===\nL1: مهما اختلفَتْ.\n=== UNCERTAIN ===\nNONE"
        calls = self._ar2_turn([no_next], self.tmp_path / "nonext")
        self.assertEqual([c[0] for c in calls], self.AR2_LINEUP)                # one round only
        self.assertIn("Stopped after round 1: Arabic Judge (Opus 5.5) gave no NEXT: line.", self._notes())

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

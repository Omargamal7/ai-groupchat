"""Mid-turn user message queuing, global Full Access/Network defaults, team workdir/full, and Activity trace capture."""
import importlib
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_http_e2e import _ServerTestBase


class QueueAndActivityTests(_ServerTestBase):
    def _post(self, path, payload):
        return self._api_post(path, payload, token=self.token)

    def _get(self, path):
        return self._api_get(path, token=self.token)

    def test_mid_turn_queued_message_injects_between_models_without_reordering(self):
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        app_mod = importlib.import_module("aigc.chat.app")
        # Enable GPT and Gemini in order
        self._post("/api/panel", {
            "agents": {
                "gpt": {"enabled": True},
                "gemini": {"enabled": True},
                "claude": {"enabled": False},
            }
        })
        gpt_started = threading.Event()
        release_gpt = threading.Event()
        seen = []

        def fake_gpt(_runner, _binp, _sel, _cwd, _rules, convo, _timeout, _draft, _att):
            seen.append(("gpt", convo))
            gpt_started.set()
            release_gpt.wait(5)
            return {"ok": True, "text": "GPT initial answer."}

        def fake_gemini(_runner, _binp, _sel, _cwd, _rules, convo, _timeout, _draft, _att):
            seen.append(("gemini", convo))
            return {"ok": True, "text": "Gemini reply seeing queued message."}

        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, {"gpt": fake_gpt, "gemini": fake_gemini}):
            st, _h, body = self._post("/api/send", {"text": "First prompt"})
            self.assertEqual(st, 200)
            self.assertFalse(body["queued"])
            self.assertTrue(gpt_started.wait(3))

            # Queue a mid-turn user message while GPT is still answering
            st_q, _hq, body_q = self._post("/api/send", {"text": "Also check X before Gemini answers", "queue": True})
            self.assertEqual(st_q, 200)
            self.assertTrue(body_q["queued"])

            release_gpt.set()
            self._wait_idle(timeout=10.0)

        self.assertEqual([s[0] for s in seen], ["gpt", "gemini"])
        self.assertIn("Also check X before Gemini answers", seen[1][1])
        roles = [(m["role"], m["text"]) for m in self.app.chat.messages]
        self.assertEqual(roles, [
            ("user", "First prompt"),
            ("gpt", "GPT initial answer."),
            ("user", "Also check X before Gemini answers"),
            ("gemini", "Gemini reply seeing queued message."),
        ])

    def test_clear_queued_message(self):
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        app_mod = importlib.import_module("aigc.chat.app")
        self._post("/api/panel", {"agents": {"gpt": {"enabled": True}, "gemini": {"enabled": False}, "claude": {"enabled": False}}})
        started = threading.Event()
        release = threading.Event()

        def fake_gpt(*_args):
            started.set()
            release.wait(5)
            return {"ok": True, "text": "Done."}

        with patch.object(app_mod, "resolve_bin", return_value="/fake/gpt"), \
             patch.dict(cat_mod.RUNNERS, {"gpt": fake_gpt}):
            self._post("/api/send", {"text": "Start"})
            self.assertTrue(started.wait(3))
            self._post("/api/send", {"text": "Cancel me", "queue": True})
            st_c, _hc, body_c = self._post("/api/queue/clear", {})
            self.assertEqual(st_c, 200)
            self.assertEqual(body_c["remaining"], 0)
            release.set()
            self._wait_idle(timeout=10.0)

        texts = [m["text"] for m in self.app.chat.messages]
        self.assertNotIn("Cancel me", texts)

    def test_global_full_defaults_apply_to_new_chats_and_presets(self):
        app_mod = importlib.import_module("aigc.chat.app")
        st, _h, _ = self._post("/api/config", {"default_full": True, "default_full_web": True})
        self.assertEqual(st, 200)
        self.assertTrue(self.app.chat.panel["full"])
        self.assertTrue(self.app.chat.panel["agents"]["gpt"]["full_web"])

        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"):
            st_p, _hp, _ = self._post("/api/presets/deploy", {"id": "heavy-trio", "new_chat": True})
        self.assertEqual(st_p, 200)
        self.assertTrue(self.app.chat.panel["full"])
        self.assertTrue(self.app.chat.panel["agents"]["gemini"]["full_web"])

    def test_orchestrated_team_honors_full_access_and_workdir(self):
        app_mod = importlib.import_module("aigc.chat.app")
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        repo_dir = str(Path(__file__).resolve().parents[1])

        captured = []

        def fake_gpt(_runner, _binp, sel, cwd, rules, prompt, _timeout, _draft, _att):
            if '"allowed_executors"' in prompt and '"tasks"' not in prompt:
                return {"ok": True, "text": '{"action":"delegate","tasks":["Inspect repo"]}'}
            if '"tasks"' in prompt and '"allowed_executors"' in prompt:
                return {"ok": True, "text": '{"assignments":[{"task":0,"agent":"claude"}]}'}
            return {"ok": True, "text": "Final answer"}

        def fake_claude(_runner, _binp, sel, cwd, rules, _prompt, _timeout, draft, _att):
            captured.append((sel, str(cwd), rules))
            draft.think("Checking files...")
            draft.step("using Read", "README.md", "done")
            return {"ok": True, "text": "Executor inspected repo"}

        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, {"gpt": fake_gpt, "claude": fake_claude}):
            st_cfg, _h, _ = self._post("/api/panel", {
                "conversation_mode": "team",
                "participants": ["gpt", "claude"],
                "team": {"orchestrator": "gpt", "coordinator": "gpt", "executors": ["claude"], "verifier": "", "policy": "always"},
            })
            self.assertEqual(st_cfg, 200)
            st_pan, _hp, _ = self._post("/api/panel", {
                "full": True,
                "workdir": repo_dir,
                "agents": {"claude": {"mode": "cli", "full_web": True}},
            })
            self.assertEqual(st_pan, 200)
            self._post("/api/send", {"text": "Analyse repo"})
            self._wait_idle(timeout=10.0)

        self.assertEqual(len(captured), 1)
        sel, cwd, rules = captured[0]
        self.assertTrue(sel["full"])
        self.assertTrue(sel["web"])
        self.assertEqual(sel["mode"], "cli")
        self.assertEqual(Path(cwd).resolve(), Path(repo_dir).resolve())
        self.assertNotIn("No tools, shell, web or file access.", rules)

    def test_draft_thinking_and_steps_saved_in_meta_not_text(self):
        app_mod = importlib.import_module("aigc.chat.app")
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        self._post("/api/panel", {"agents": {"gpt": {"enabled": True}, "gemini": {"enabled": False}, "claude": {"enabled": False}}})

        def fake_gpt(_runner, _binp, _sel, _cwd, _rules, _convo, _timeout, draft, _att):
            draft.think("Step 1 reasoning")
            draft.step("running a command", "git status", "done")
            return {"ok": True, "text": "Clean final answer."}

        with patch.object(app_mod, "resolve_bin", return_value="/fake/gpt"), \
             patch.dict(cat_mod.RUNNERS, {"gpt": fake_gpt}):
            self._post("/api/send", {"text": "Check status"})
            self._wait_idle(timeout=10.0)

        msg = self.app.chat.messages[-1]
        self.assertEqual(msg["text"], "Clean final answer.")
        self.assertIn("Step 1 reasoning", msg["meta"]["thinking"])
        self.assertEqual(msg["meta"]["steps"][0]["label"], "running a command")



    def test_skip_advances_to_next_agent_without_stopping_round(self):
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        app_mod = importlib.import_module("aigc.chat.app")
        self._post("/api/panel", {
            "agents": {"gpt": {"enabled": True}, "gemini": {"enabled": True}, "claude": {"enabled": False}}
        })
        gpt_started = threading.Event()
        release_gpt = threading.Event()

        def fake_gpt(_runner, _binp, _sel, _cwd, _rules, _convo, _timeout, _draft, _att):
            gpt_started.set()
            release_gpt.wait(5)
            return {"ok": False, "error": "skipped", "aborted": "skipped", "timed_out": False, "meta": {}}

        def fake_gemini(_runner, _binp, _sel, _cwd, _rules, _convo, _timeout, _draft, _att):
            return {"ok": True, "text": "Gemini stepped in after skip."}

        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"),              patch.dict(cat_mod.RUNNERS, {"gpt": fake_gpt, "gemini": fake_gemini}):
            st, _h, _ = self._post("/api/send", {"text": "Answer this"})
            self.assertEqual(st, 200)
            self.assertTrue(gpt_started.wait(3))
            st_sk, _hs, body_sk = self._post("/api/skip", {})
            self.assertEqual(st_sk, 200)
            self.assertTrue(body_sk["ok"])
            release_gpt.set()
            self._wait_idle(timeout=10.0)

        msgs = self.app.chat.messages
        self.assertEqual(msgs[1]["role"], "gpt")
        self.assertEqual(msgs[1]["kind"], "pass")
        self.assertTrue(msgs[1]["meta"].get("skipped"))
        self.assertEqual(msgs[2]["role"], "gemini")
        self.assertEqual(msgs[2]["text"], "Gemini stepped in after skip.")


if __name__ == "__main__":
    unittest.main()

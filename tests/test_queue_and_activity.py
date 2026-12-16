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

    def test_discuss_drains_queued_message_between_rounds(self):
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        app_mod = importlib.import_module("aigc.chat.app")
        self._post("/api/panel", {
            "agents": {"gpt": {"enabled": True}, "gemini": {"enabled": True}, "claude": {"enabled": False}}
        })
        # Seed initial conversation so discuss can run
        self.app.chat.add("user", "Initial topic")
        self.app.chat.add("gpt", "Initial GPT view")

        gem_round1_started = threading.Event()
        release_gem_round1 = threading.Event()
        calls = []

        def fake_gpt(_runner, _binp, _sel, _cwd, _rules, convo, _timeout, _draft, _att):
            calls.append(("gpt", convo))
            return {"ok": True, "text": f"GPT discuss #{len(calls)}"}

        def fake_gemini(_runner, _binp, _sel, _cwd, _rules, convo, _timeout, _draft, _att):
            calls.append(("gemini", convo))
            if len([c for c in calls if c[0] == "gemini"]) == 1:
                gem_round1_started.set()
                release_gem_round1.wait(5)
            return {"ok": True, "text": f"Gemini discuss #{len(calls)}"}

        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, {"gpt": fake_gpt, "gemini": fake_gemini}):
            st, _h, _ = self._post("/api/discuss", {"rounds": 2})
            self.assertEqual(st, 200)
            # Wait until the LAST agent of round 1 (gemini) is running, then queue a follow-up
            self.assertTrue(gem_round1_started.wait(3))
            st_q, _hq, body_q = self._post("/api/send", {"text": "Focus round 2 on latency", "queue": True})
            self.assertEqual(st_q, 200)
            self.assertTrue(body_q["queued"])
            release_gem_round1.set()
            self._wait_idle(timeout=10.0)

        self.assertEqual([c[0] for c in calls], ["gpt", "gemini", "gpt", "gemini"])
        # Round 2's first agent (gpt, index 2) must see the follow-up injected between rounds
        self.assertNotIn("Focus round 2 on latency", calls[0][1])
        self.assertNotIn("Focus round 2 on latency", calls[1][1])
        self.assertIn("Focus round 2 on latency", calls[2][1])
        roles = [(m["role"], m["text"]) for m in self.app.chat.messages]
        self.assertEqual(roles, [
            ("user", "Initial topic"),
            ("gpt", "Initial GPT view"),
            ("gpt", "GPT discuss #1"),
            ("gemini", "Gemini discuss #2"),
            ("user", "Focus round 2 on latency"),
            ("gpt", "GPT discuss #3"),
            ("gemini", "Gemini discuss #4"),
        ])

    def test_cli_resume_default_off_preserves_stateless_flags(self):
        claude_mod = importlib.import_module("aigc.adapters.claude")
        codex_mod = importlib.import_module("aigc.adapters.codex")
        gemini_mod = importlib.import_module("aigc.adapters.gemini")
        runner_mod = importlib.import_module("aigc.adapters.runner")

        seen_cmds = []

        class _CaptureRunner:
            def __init__(self, lines):
                self._lines = lines

            def call(self, _aid, cmd, _stdin, _timeout, _cwd, on_line):
                seen_cmds.append(list(cmd))
                for line in self._lines:
                    on_line(line)
                return {"rc": 0, "out": "", "err": "", "aborted": "", "timed_out": False}

        # Claude default off: keeps --no-session-persistence, omits --resume, does not set cli_session
        r_c = claude_mod.run_claude(
            _CaptureRunner([json.dumps({"type": "result", "session_id": "cl-sess-0001", "result": "Hi"})]),
            "/fake/claude",
            {"aid": "claude", "mode": "normal", "model": "", "effort": "", "full": False, "web": False},
            Path("."), "rules", "convo", 30, runner_mod.QuietDraft(), {"dirs": []},
        )
        self.assertTrue(r_c["ok"])
        self.assertIn("--no-session-persistence", seen_cmds[-1])
        self.assertNotIn("--resume", seen_cmds[-1])
        self.assertNotIn("cli_session", r_c["meta"])

        # Codex default off: keeps --ephemeral, omits resume, does not set cli_session
        r_g = codex_mod.run_gpt(
            _CaptureRunner([
                json.dumps({"type": "thread.started", "thread_id": "codex-thr-0001"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Hi GPT"}}),
            ]),
            "/fake/codex",
            {"aid": "gpt", "mode": "normal", "model": "", "effort": "", "full": False, "web": False},
            Path("."), "rules", "convo", 30, runner_mod.QuietDraft(), {"images": []},
        )
        self.assertTrue(r_g["ok"])
        self.assertIn("--ephemeral", seen_cmds[-1])
        self.assertNotIn("resume", seen_cmds[-1])
        self.assertNotIn("cli_session", r_g["meta"])

        # Gemini default off: omits --resume even if cli_session is present in sel
        r_m = gemini_mod.run_gemini(
            _CaptureRunner([
                json.dumps({"event": "init", "conversation_id": "gem-conv-12345678", "init": {"agent": "groupchat-normal"}}),
                json.dumps({"event": "result", "result": {"conversation_id": "gem-conv-12345678", "status": "SUCCESS", "response": "Hi Gem"}}),
            ]),
            "/fake/agy",
            {"aid": "gemini", "mode": "normal", "model": "", "effort": "", "full": False, "web": False,
             "cli_resume": False, "cli_session": "gem-conv-12345678"},
            Path("."), "rules", "convo", 30, runner_mod.QuietDraft(), {"dirs": []},
        )
        self.assertTrue(r_m["ok"])
        self.assertNotIn("--resume", seen_cmds[-1])

    def test_cli_resume_end_to_end_capture_reuse_seat_isolation_and_stale_retry(self):
        app_mod = importlib.import_module("aigc.chat.app")

        # Enable opt-in cli_resume via /api/config and verify persistence in public_cfg
        st_cfg, _hc, cfg_body = self._post("/api/config", {"cli_resume": True, "verify_policy": "manual", "memo_agent": "off"})
        self.assertEqual(st_cfg, 200)
        self.assertTrue(cfg_body["cli_resume"])

        # Add a custom claude seat to verify exact-aid session isolation (Invariant #3)
        st_seat, _hs, seat_body = self._post("/api/seats/add", {
            "base": "claude", "id": "seat-claude-rev", "name": "Claude Reviewer",
        })
        self.assertEqual(st_seat, 200)
        self.assertTrue(seat_body["ok"])

        self._post("/api/panel", {
            "agents": {
                "gpt": {"enabled": True},
                "gemini": {"enabled": True},
                "claude": {"enabled": True},
                "seat-claude-rev": {"enabled": True},
            }
        })

        recorded = []
        stale_triggered = {"claude": False}

        def fake_runner_call(aid, cmd, _stdin, _timeout, _cwd, on_line):
            recorded.append((aid, list(cmd)))
            if aid == "claude":
                if "--resume" in cmd:
                    idx = cmd.index("--resume")
                    if cmd[idx + 1] == "claude-sess-stale" and not stale_triggered["claude"]:
                        stale_triggered["claude"] = True
                        return {
                            "rc": 1, "out": "",
                            "err": "Error: No conversation found with session id: claude-sess-stale",
                            "aborted": "", "timed_out": False,
                        }
                    sid = cmd[idx + 1]
                    on_line(json.dumps({"type": "result", "session_id": sid, "result": f"Claude resumed {sid}"}))
                else:
                    new_sid = "claude-sess-fresh-2" if stale_triggered["claude"] else "claude-sess-1"
                    on_line(json.dumps({"type": "result", "session_id": new_sid, "result": f"Claude fresh {new_sid}"}))
                return {"rc": 0, "out": "", "err": "", "aborted": "", "timed_out": False}
            if aid == "seat-claude-rev":
                sid = cmd[cmd.index("--resume") + 1] if "--resume" in cmd else "seat-claude-sess-99"
                on_line(json.dumps({"type": "result", "session_id": sid, "result": f"Seat Claude {sid}"}))
                return {"rc": 0, "out": "", "err": "", "aborted": "", "timed_out": False}
            if aid == "gpt":
                tid = cmd[cmd.index("resume") + 1] if "resume" in cmd else "codex-thread-777"
                on_line(json.dumps({"type": "thread.started", "thread_id": tid}))
                on_line(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"GPT {tid}"}}))
                return {"rc": 0, "out": "", "err": "", "aborted": "", "timed_out": False}
            if aid == "gemini":
                cid = cmd[cmd.index("--resume") + 1] if "--resume" in cmd else "agy-conv-88888888"
                on_line(json.dumps({"event": "init", "conversation_id": cid, "init": {"agent": "groupchat-normal"}}))
                on_line(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": f"Gem {cid}"}}))
                return {"rc": 0, "out": "", "err": "", "aborted": "", "timed_out": False}
            raise AssertionError(f"Unexpected aid: {aid}")

        with patch.object(app_mod, "resolve_bin", side_effect=lambda base, cfg: f"/fake/{base}"), \
             patch.object(self.app.runner, "call", side_effect=fake_runner_call):
            # Turn 1: fresh calls capture sessions for all 4 distinct aids (including seat-claude-rev)
            st1, _h1, _ = self._post("/api/send", {"text": "Turn 1 hello"})
            self.assertEqual(st1, 200)
            self._wait_idle(timeout=10.0)

            self.assertEqual(self.app.chat.cli_sessions.get("gpt"), "codex-thread-777")
            self.assertEqual(self.app.chat.cli_sessions.get("gemini"), "agy-conv-88888888")
            self.assertEqual(self.app.chat.cli_sessions.get("claude"), "claude-sess-1")
            self.assertEqual(self.app.chat.cli_sessions.get("seat-claude-rev"), "seat-claude-sess-99")

            # Verify Turn 1 omitted stateless flags and had no --resume/resume
            turn1_by_aid = {aid: cmd for aid, cmd in recorded}
            self.assertNotIn("--ephemeral", turn1_by_aid["gpt"])
            self.assertNotIn("resume", turn1_by_aid["gpt"])
            self.assertNotIn("--no-session-persistence", turn1_by_aid["claude"])
            self.assertNotIn("--resume", turn1_by_aid["claude"])
            self.assertNotIn("--resume", turn1_by_aid["gemini"])
            self.assertNotIn("--no-session-persistence", turn1_by_aid["seat-claude-rev"])

            # Turn 2: reuses captured sessions per exact aid
            recorded.clear()
            st2, _h2, _ = self._post("/api/send", {"text": "Turn 2 follow-up"})
            self.assertEqual(st2, 200)
            self._wait_idle(timeout=10.0)

            turn2_by_aid = {aid: cmd for aid, cmd in recorded}
            self.assertEqual(turn2_by_aid["gpt"][-3:], ["resume", "codex-thread-777", "-"])
            self.assertIn("--resume", turn2_by_aid["gemini"])
            self.assertEqual(turn2_by_aid["gemini"][turn2_by_aid["gemini"].index("--resume") + 1], "agy-conv-88888888")
            self.assertEqual(turn2_by_aid["claude"][turn2_by_aid["claude"].index("--resume") + 1], "claude-sess-1")
            self.assertEqual(turn2_by_aid["seat-claude-rev"][turn2_by_aid["seat-claude-rev"].index("--resume") + 1], "seat-claude-sess-99")

            # Turn 3: stale session on claude triggers single fresh fallback retry without --resume
            self.app.chat.cli_sessions["claude"] = "claude-sess-stale"
            recorded.clear()
            st3, _h3, _ = self._post("/api/send", {"text": "@claude recover from stale session"})
            self.assertEqual(st3, 200)
            self._wait_idle(timeout=10.0)

        self.assertEqual(len(recorded), 2)
        self.assertIn("--resume", recorded[0][1])
        self.assertEqual(recorded[0][1][recorded[0][1].index("--resume") + 1], "claude-sess-stale")
        self.assertNotIn("--resume", recorded[1][1])
        self.assertNotIn("--no-session-persistence", recorded[1][1])
        self.assertEqual(self.app.chat.cli_sessions.get("claude"), "claude-sess-fresh-2")
        self.assertEqual(self.app.chat.messages[-1]["text"], "Claude fresh claude-sess-fresh-2")

        # Verify chat reload re-hydrates cli_sessions per exact aid from persisted messages
        cid = self.app.chat.id
        self.assertTrue(self.app.open_chat(cid))
        self.assertEqual(self.app.chat.cli_sessions.get("claude"), "claude-sess-fresh-2")
        self.assertEqual(self.app.chat.cli_sessions.get("seat-claude-rev"), "seat-claude-sess-99")
        self.assertEqual(self.app.chat.cli_sessions.get("gpt"), "codex-thread-777")
        self.assertEqual(self.app.chat.cli_sessions.get("gemini"), "agy-conv-88888888")

    def test_activity_steps_capture_agy_tool_info_and_claude_input_json(self):
        from aigc.adapters.gemini import run_gemini
        from aigc.adapters.claude import run_claude
        from aigc.adapters.codex import run_gpt

        class _RecDraft:
            def __init__(self):
                self.text = ""
                self.steps = []
                self.thinking = ""
            def append(self, t): self.text += t
            def replace(self, t): self.text = t
            def status(self, s): pass
            def think(self, t): self.thinking += t
            def step(self, label, detail="", state="running"):
                if self.steps and self.steps[-1]["label"] == label and self.steps[-1]["state"] == "running" and (
                    state in ("done", "failed") or (state == "running" and detail and not self.steps[-1]["detail"])
                ):
                    self.steps[-1] = {"label": label, "detail": detail or self.steps[-1]["detail"], "state": state}
                else:
                    self.steps.append({"label": label, "detail": detail, "state": state})

        class _FakeRunner:
            def __init__(self, lines):
                self._lines = lines
            def call(self, aid, cmd, stdin_text, timeout, cwd, on_line):
                for ln in self._lines:
                    on_line(ln)
                return {"rc": 0, "out": "", "err": "", "aborted": "", "timed_out": False}

        # 1. agy 1.5.31 tool_info.parameters + output + duration_seconds + thinking_tokens
        agy_lines = [
            json.dumps({"event": "init", "init": {"agent": "groupchat-cli", "model": "gemini-4-neon-low"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "DONE", "duration_seconds": 2.4, "usage": {"thinking_tokens": 120}}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "ACTIVE", "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": "/repo/tools/sync.py", "StartLine": 1, "EndLine": 50}}}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "state": "DONE", "tool_name": "read_file", "duration_seconds": 0.38, "tool_info": {"name": "read_file", "parameters": {"Path": "/repo/tools/sync.py", "StartLine": 1, "EndLine": 50}, "output": "50 lines, 1800 bytes"}}}),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Done"}}),
        ]
        d_agy = _RecDraft()
        res_agy = run_gemini(_FakeRunner(agy_lines), "agy", {"mode": "cli", "model": "", "effort": "", "web": False, "full": False}, "/repo", "rules", "convo", 30, d_agy, {"dirs": []})
        self.assertTrue(res_agy["ok"])
        self.assertEqual(len(d_agy.steps), 2)
        self.assertEqual(d_agy.steps[0]["label"], "thinking")
        self.assertIn("120 thinking tokens", d_agy.steps[0]["detail"])
        self.assertEqual(d_agy.steps[1]["label"], "using read_file")
        self.assertEqual(d_agy.steps[1]["state"], "done")
        self.assertIn("tools/sync.py:1-50", d_agy.steps[1]["detail"])
        self.assertIn("50 lines, 1800 bytes", d_agy.steps[1]["detail"])

        # 2. Claude input_json_delta + content_block_stop + tool_result
        claude_lines = [
            json.dumps({"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Read"}}}),
            json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "input_json_delta", "partial_json": '{"file_path": "/repo/README.md"}'}}}),
            json.dumps({"type": "stream_event", "event": {"type": "content_block_stop"}}),
            json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "is_error": False}]}}),
            json.dumps({"type": "result", "result": "OK", "is_error": False}),
        ]
        d_cl = _RecDraft()
        res_cl = run_claude(_FakeRunner(claude_lines), "claude", {"mode": "cli", "model": "", "effort": "", "web": False, "full": False}, "/repo", "rules", "convo", 30, d_cl, {"dirs": []})
        self.assertTrue(res_cl["ok"])
        self.assertEqual(len(d_cl.steps), 1)
        self.assertEqual(d_cl.steps[0]["label"], "using Read")
        self.assertEqual(d_cl.steps[0]["state"], "done")
        self.assertIn("README.md", d_cl.steps[0]["detail"])

        # 3. Codex file_change detail
        codex_lines = [
            json.dumps({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "aigc/adapters/gemini.py", "kind": "update"}]}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Updated"}}),
        ]
        d_cx = _RecDraft()
        res_cx = run_gpt(_FakeRunner(codex_lines), "codex", {"mode": "cli", "model": "", "effort": "", "web": False, "full": False}, "/repo", "rules", "convo", 30, d_cx, {"images": []})
        self.assertTrue(res_cx["ok"])
        self.assertTrue(any("aigc/adapters/gemini.py" in s["detail"] for s in d_cx.steps))


if __name__ == "__main__":
    unittest.main()

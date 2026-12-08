"""Multi-seat native CLI spawning and AionUI-style Team Leader selection."""
import json
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from aigc import config
from aigc.adapters.claude import run_claude
from aigc.adapters.codex import run_gpt
from aigc.adapters.gemini import run_gemini
from aigc.adapters.runner import QuietDraft
from aigc.chat.prompts import build_prompt
from aigc.core.contracts import ProviderCallRequest
from tests.test_http_e2e import _ServerTestBase

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_exec(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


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

    def test_provider_capabilities_gemini_seat_uses_exact_aid_mode(self):
        from aigc.adapters import capabilities as caps_mod

        with tempfile.TemporaryDirectory(prefix="aigc-seat-caps-") as td:
            root = Path(td)
            fake_agy = _write_exec(root / "fake-agy", "#!/bin/sh\nexit 0\n")
            agents_dir = root / "agy-agents"
            (agents_dir / "groupchat-normal").mkdir(parents=True)
            (agents_dir / "groupchat-normal" / "agent.md").write_text(
                "---\nname: groupchat-normal\ntools: [search_web, read_url_content, view_file]\n---\nNormal\n",
                encoding="utf-8",
            )
            (agents_dir / "groupchat-cli").mkdir(parents=True)
            (agents_dir / "groupchat-cli" / "agent.md").write_text(
                "---\nname: groupchat-cli\ntools: [bash]\n---\nUnsafe CLI\n",
                encoding="utf-8",
            )
            cfg = {"bins": {"gemini": str(fake_agy)}}
            with patch.object(caps_mod.config, "AGY_AGENTS_DIR", agents_dir):
                panel_a = {
                    "full": False,
                    "agents": {
                        "gemini": {"mode": "normal"},
                        "seat-gemini-1": {"mode": "cli"},
                    },
                }
                self.assertTrue(caps_mod.provider_capabilities("gemini", "worker", cfg, panel_a).read_only_enforced)
                seat_caps_a = caps_mod.provider_capabilities("seat-gemini-1", "worker", cfg, panel_a)
                self.assertTrue(seat_caps_a.installed)
                self.assertFalse(seat_caps_a.read_only_enforced)
                self.assertIn("groupchat-cli", seat_caps_a.reason)

                panel_b = {
                    "full": False,
                    "agents": {
                        "gemini": {"mode": "cli"},
                        "seat-gemini-1": {"mode": "normal"},
                    },
                }
                self.assertFalse(caps_mod.provider_capabilities("gemini", "worker", cfg, panel_b).read_only_enforced)
                seat_caps_b = caps_mod.provider_capabilities("seat-gemini-1", "worker", cfg, panel_b)
                self.assertTrue(seat_caps_b.read_only_enforced)

    def test_adapter_execution_backend_runs_custom_seats_via_base_bin_and_exact_aid(self):
        from aigc.adapters import capabilities as caps_mod

        with tempfile.TemporaryDirectory(prefix="aigc-seat-exec-") as td:
            root = Path(td)
            bins = {}
            for base in ("gpt", "claude", "gemini"):
                bins[base] = str(_write_exec(root / f"fake-{base}", "#!/bin/sh\nexit 0\n"))
            agents_dir = root / "agy-agents"
            (agents_dir / "groupchat-normal").mkdir(parents=True)
            (agents_dir / "groupchat-normal" / "agent.md").write_text(
                "---\nname: groupchat-normal\ntools: [search_web, read_url_content, view_file]\n---\nNormal\n",
                encoding="utf-8",
            )
            cfg = {"bins": bins}
            panel = {
                "full": False,
                "agents": {
                    "gpt": {"model": "base-gpt", "effort": "low", "mode": "normal"},
                    "seat-gpt-arch": {"model": "seat-gpt-model", "effort": "high", "mode": "cli"},
                    "claude": {"model": "base-claude", "effort": "low", "mode": "normal"},
                    "seat-claude-rev": {"model": "seat-claude-model", "effort": "medium", "mode": "normal"},
                    "gemini": {"model": "base-gemini", "effort": "low", "mode": "cli"},
                    "seat-gemini-lead": {"model": "seat-gemini-model", "effort": "high", "mode": "normal"},
                },
            }
            calls = []

            def make_spy(base_name):
                def _spy(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
                    calls.append((base_name, binp, dict(sel)))
                    return {"ok": True, "text": f"ok:{sel.get('aid')}", "meta": {"model": sel.get("model", "")}}
                return _spy

            with patch.object(caps_mod.config, "AGY_AGENTS_DIR", agents_dir), \
                 patch.dict(
                     caps_mod.catalog.RUNNERS,
                     {"gpt": make_spy("gpt"), "claude": make_spy("claude"), "gemini": make_spy("gemini")},
                 ):
                backend = caps_mod.AdapterExecutionBackend(cfg, panel, cwd=root)
                for seat_id, base, exp_model, exp_effort, exp_mode in (
                    ("seat-gpt-arch", "gpt", "seat-gpt-model", "high", "cli"),
                    ("seat-claude-rev", "claude", "seat-claude-model", "medium", "normal"),
                    ("seat-gemini-lead", "gemini", "seat-gemini-model", "high", "normal"),
                ):
                    res = backend.invoke(
                        ProviderCallRequest(
                            aid=seat_id,
                            role="worker",
                            prompt="ping",
                            mode="",
                            require_read_only=True,
                        )
                    )
                    self.assertTrue(res.ok, res.error)
                    self.assertEqual(res.text, f"ok:{seat_id}")
                    got_base, got_bin, got_sel = calls[-1]
                    self.assertEqual(got_base, base)
                    self.assertEqual(got_bin, bins[base])
                    self.assertEqual(got_sel["aid"], seat_id)
                    self.assertEqual(got_sel["model"], exp_model)
                    self.assertEqual(got_sel["effort"], exp_effort)
                    self.assertEqual(got_sel["mode"], exp_mode)

    def test_cli_adapters_register_runner_under_exact_aid_with_vendor_fallback(self):
        class SpyRunner:
            def __init__(self):
                self.aids = []

            def call(self, aid, cmd, stdin_text, timeout, cwd, on_line=None):
                self.aids.append(aid)
                return {"rc": 0, "out": "", "err": "", "timed_out": False, "aborted": ""}

        with tempfile.TemporaryDirectory(prefix="aigc-seat-runner-") as td:
            cwd = Path(td)
            att = {"images": [], "dirs": []}
            base_sel = {"model": "", "effort": "", "mode": "normal", "web": False}

            spy = SpyRunner()
            run_gpt(spy, "/bin/fake-codex", dict(base_sel, aid="seat-gpt-1"), cwd, "r", "c", 30, QuietDraft(), att)
            run_gpt(spy, "/bin/fake-codex", dict(base_sel), cwd, "r", "c", 30, QuietDraft(), att)
            self.assertEqual(spy.aids, ["seat-gpt-1", "gpt"])

            spy = SpyRunner()
            run_claude(spy, "/bin/fake-claude", dict(base_sel, aid="seat-claude-rev"), cwd, "r", "c", 30, QuietDraft(), att)
            run_claude(spy, "/bin/fake-claude", dict(base_sel), cwd, "r", "c", 30, QuietDraft(), att)
            self.assertEqual(spy.aids, ["seat-claude-rev", "claude"])

            spy = SpyRunner()
            run_gemini(spy, "/bin/fake-agy", dict(base_sel, aid="seat-gemini-lead"), cwd, "r", "c", 30, QuietDraft(), att)
            run_gemini(spy, "/bin/fake-agy", dict(base_sel), cwd, "r", "c", 30, QuietDraft(), att)
            self.assertEqual(spy.aids, ["seat-gemini-lead", "gemini"])

    def test_index_html_model_options_fallback_via_base_cli(self):
        html = (REPO_ROOT / "aigc/interfaces/web/index.html").read_text(encoding="utf-8")
        m = re.search(r"<script>(.*)</script>", html, re.S)
        self.assertIsNotNone(m)
        js = m.group(1)
        self.assertIn("MODELS[aid] || MODELS[baseCli(aid)]", js)

        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required to verify index.html JS helpers")

        def extract_fn(name: str) -> str:
            idx = js.index(f"function {name}(")
            depth = 0
            started = False
            for pos in range(idx, len(js)):
                ch = js[pos]
                if ch == "{":
                    depth += 1
                    started = True
                elif ch == "}":
                    depth -= 1
                    if started and depth == 0:
                        return js[idx : pos + 1]
            raise AssertionError(f"Unclosed function {name}")

        harness = "\n".join([
            extract_fn("esc"),
            extract_fn("baseCli"),
            extract_fn("modelLabel"),
            extract_fn("effortsFor"),
            extract_fn("modelOptions"),
            """
            const MODELS = {
              gpt: {
                models: [{ id: "gpt-6.2-astra", label: "GPT 6.2 Astra", efforts: ["low", "high"], default_effort: "high" }],
                efforts: ["low", "medium", "high"],
              },
              "seat-gpt-override": {
                models: [{ id: "seat-only-model", label: "Seat Only Model" }],
                efforts: ["medium"],
              },
            };
            const out = {
              fallback: modelOptions("seat-gpt-1", ""),
              withCurrent: modelOptions("seat-gpt-1", "custom-pinned"),
              exactWins: modelOptions("seat-gpt-override", ""),
              unknownAcp: modelOptions("acp-custom", "pinned-acp"),
              label: modelLabel("seat-gpt-1", "gpt-6.2-astra"),
              efforts: effortsFor("seat-gpt-1", "gpt-6.2-astra"),
            };
            process.stdout.write(JSON.stringify(out));
            """,
        ])
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout)
        self.assertIn('value="gpt-6.2-astra">GPT 6.2 Astra<', out["fallback"])
        self.assertIn('value="gpt-6.2-astra">GPT 6.2 Astra<', out["withCurrent"])
        self.assertIn('value="custom-pinned">custom-pinned<', out["withCurrent"])
        self.assertIn('value="seat-only-model">Seat Only Model<', out["exactWins"])
        self.assertNotIn("gpt-6.2-astra", out["exactWins"])
        self.assertIn('value="pinned-acp">pinned-acp<', out["unknownAcp"])
        self.assertEqual(out["label"], "GPT 6.2 Astra")
        self.assertEqual(out["efforts"], {"list": ["low", "high"], "def": "high"})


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
        seen_sel_aids = []
        def fake_run(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            seen_sel_aids.append(sel.get("aid"))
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
        self.assertEqual(seen_sel_aids, called_order)

        st_rm, _, rm = self._api_post("/api/seats/remove", {"id": sid2}, token=self.token)
        self.assertEqual(st_rm, 200, rm)
        self.assertNotIn(sid2, rm["panel"]["agents"])
        self.assertFalse(rm["panel"].get("leader"))
        self.assertTrue(any(m["role"] == sid2 for m in self.app.chat.messages))

    def test_skip_targets_exact_seat_without_killing_same_vendor_sibling(self):
        st1, _, s1 = self._api_post("/api/seats/add", {
            "base": "gpt", "name": "GPT Slow Seat", "model": "slow-seat-model",
        }, token=self.token)
        self.assertEqual(st1, 200, s1)
        sid = s1["seat"]["id"]
        self.assertEqual(sid, "seat-gpt-1")

        # Configure parallel mode with both `gpt` and `seat-gpt-1` enabled
        st_cfg, _, _ = self._api_post("/api/config", {"mode": "parallel"}, token=self.token)
        self.assertEqual(st_cfg, 200)
        st_pan, _, _ = self._api_post("/api/panel", {
            "agents": {
                "gpt": {"enabled": True, "model": "fast-sibling-model"},
                "gemini": {"enabled": False},
                "claude": {"enabled": False},
                sid: {"enabled": True, "model": "slow-seat-model"},
            },
        }, token=self.token)
        self.assertEqual(st_pan, 200)

        with tempfile.TemporaryDirectory(prefix="aigc-skip-seat-") as td:
            root = Path(td)
            release_flag = root / "release-sibling"
            fake_codex = _write_exec(
                root / "fake-codex",
                f"#!{sys.executable}\n"
                "import json, pathlib, sys, time\n"
                "args = sys.argv[1:]\n"
                "model = args[args.index('-m') + 1] if '-m' in args else ''\n"
                "out_path = args[args.index('-o') + 1] if '-o' in args else ''\n"
                "sys.stdin.read()\n"
                f"flag = pathlib.Path({str(release_flag)!r})\n"
                "if model == 'slow-seat-model':\n"
                "    time.sleep(15)\n"
                "else:\n"
                "    deadline = time.monotonic() + 10\n"
                "    while not flag.exists() and time.monotonic() < deadline:\n"
                "        time.sleep(0.02)\n"
                "    msg = 'sibling survived skip'\n"
                "    if out_path:\n"
                "        pathlib.Path(out_path).write_text(msg, encoding='utf-8')\n"
                "    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': msg}}), flush=True)\n",
            )
            with patch("aigc.chat.app.resolve_bin", return_value=str(fake_codex)):
                st_send, _, r = self._api_post("/api/send", {"text": "Run sibling seats"}, token=self.token)
                self.assertEqual(st_send, 200, r)

                # Wait until BOTH exact aids are simultaneously registered in Runner
                deadline = time.monotonic() + 8.0
                active_aids = set()
                while time.monotonic() < deadline:
                    with self.app.runner.lock:
                        active_aids = {meta.get("aid") for meta in self.app.runner.proc_meta.values()}
                    if {"gpt", sid}.issubset(active_aids):
                        break
                    time.sleep(0.02)
                self.assertTrue(
                    {"gpt", sid}.issubset(active_aids),
                    f"Expected both gpt and {sid} in runner.proc_meta, got {active_aids}",
                )

                # Skip ONLY the custom seat; release the sibling so it completes quickly
                st_skip, _, sk = self._api_post("/api/skip", {"aid": sid}, token=self.token)
                self.assertEqual(st_skip, 200, sk)
                self.assertTrue(sk["ok"])
                release_flag.write_text("go", encoding="utf-8")
                self._wait_idle(timeout=10.0)

        by_role = {m["role"]: m for m in self.app.chat.messages if m["role"] in ("gpt", sid)}
        self.assertEqual(by_role[sid]["kind"], "pass")
        self.assertTrue((by_role[sid].get("meta") or {}).get("skipped"))
        self.assertEqual(by_role["gpt"]["kind"], "msg")
        self.assertEqual(by_role["gpt"]["text"], "sibling survived skip")

    def test_team_turn_passes_exact_seat_aid_in_selection(self):
        st1, _, s1 = self._api_post("/api/seats/add", {
            "base": "gpt", "name": "GPT Executor", "model": "gpt-exec",
        }, token=self.token)
        self.assertEqual(st1, 200, s1)
        sid = s1["seat"]["id"]

        st_new, _, _ = self._api_post("/api/new", {
            "conversation_mode": "team",
            "participants": ["claude", sid],
            "leader": "claude",
            "team": {
                "orchestrator": "claude",
                "coordinator": "claude",
                "executors": [sid],
                "verifier": "",
                "policy": "always",
            },
        }, token=self.token)
        self.assertEqual(st_new, 200)

        seen_aids = []

        def fake_claude(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            seen_aids.append(sel.get("aid"))
            if '"action":"delegate"' in rules:
                return {
                    "ok": True,
                    "text": json.dumps({
                        "action": "delegate",
                        "tasks": ["Do work"],
                        "assignments": [{"task": 0, "agent": sid}],
                    }),
                    "meta": {},
                }
            return {"ok": True, "text": "Final synthesized answer", "meta": {}}

        def fake_gpt(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            seen_aids.append(sel.get("aid"))
            return {"ok": True, "text": "Executor output", "meta": {}}

        with patch("aigc.chat.app.resolve_bin", return_value="/usr/bin/fake"), \
             patch.dict("aigc.adapters.catalog.RUNNERS", {"claude": fake_claude, "gpt": fake_gpt}):
            st_send, _, r = self._api_post("/api/send", {"text": "Run team with custom seat"}, token=self.token)
            self.assertEqual(st_send, 200, r)
            self._wait_idle()

        self.assertEqual(seen_aids, ["claude", sid, "claude"])

    def test_add_seat_rejects_invalid_base(self):
        st, _, _ = self._api_post("/api/seats/add", {"base": "unknown"}, token=self.token)
        self.assertEqual(st, 400)

    def test_new_conversation_accepts_leader(self):
        st, _, res = self._api_post("/api/new", {
            "conversation_mode": "direct",
            "participants": ["gpt", "gemini"],
            "leader": "gemini",
        }, token=self.token)
        self.assertEqual(st, 200, res)
        self.assertEqual(self.app.chat.panel.get("leader"), "gemini")

    def test_leader_auto_compose_creates_specialist_team_and_new_chat(self):
        # Configure leader with high effort to verify auto_compose_team forces effort="low"
        st_pan, _, _ = self._api_post("/api/panel", {
            "agents": {"gemini": {"effort": "high"}},
        }, token=self.token)
        self.assertEqual(st_pan, 200)

        plan_json = (
            '{"rationale":"Split architecture and verification across GPT and Claude.",'
            '"seats":['
            '{"base":"gpt","name":"GPT Builder","role":"Write the Python pipeline"},'
            '{"base":"claude","name":"Claude Reviewer","role":"Review edge cases and tests"}'
            ']}'
        )
        seen_sel = []

        def fake_leader(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            seen_sel.append(dict(sel))
            return {"ok": True, "text": plan_json, "meta": {}}

        with patch("aigc.chat.app.resolve_bin", return_value="/usr/bin/fake"), \
             patch.dict("aigc.adapters.catalog.RUNNERS", {"gemini": fake_leader}):
            st, _, res = self._api_post("/api/team/auto-compose", {
                "leader": "gemini",
                "task": "Build and verify an Arabic OCR pipeline",
                "conversation_mode": "team",
            }, token=self.token)
        self.assertEqual(st, 200, res)
        self.assertTrue(res["ok"])
        self.assertEqual(res["leader"], "gemini")
        self.assertEqual(len(res["seats"]), 2)
        self.assertEqual(len(seen_sel), 1)
        self.assertEqual(seen_sel[0]["effort"], "low")
        self.assertEqual(self.app.chat.panel.get("leader"), "gemini")
        self.assertEqual(self.app.chat.panel.get("conversation_mode"), "team")
        self.assertEqual(self.app.chat.panel["team"]["orchestrator"], "gemini")
        self.assertIn("Arabic OCR pipeline", self.app.chat.goal)
        self.assertTrue(any(m["kind"] == "system" and "GPT Builder" in m["text"] for m in self.app.chat.messages))

    def test_leader_auto_compose_rejects_bad_json_without_mutating_seats(self):
        def bad_leader(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            return {"ok": True, "text": "not json at all", "meta": {}}

        before_seats = dict(self.app.cfg.get("seats") or {})
        before_chat = self.app.chat.id
        with patch("aigc.chat.app.resolve_bin", return_value="/usr/bin/fake"), \
             patch.dict("aigc.adapters.catalog.RUNNERS", {"gemini": bad_leader}):
            st, _, _ = self._api_post("/api/team/auto-compose", {
                "leader": "gemini",
                "task": "Build something",
            }, token=self.token)
        self.assertEqual(st, 400)
        self.assertEqual(self.app.cfg.get("seats") or {}, before_seats)
        self.assertEqual(self.app.chat.id, before_chat)

    def test_leader_auto_compose_async_mode_nonblocking_and_releases_job(self):
        import threading

        plan_json = (
            '{"rationale":"Async specialist split.",'
            '"seats":[{"base":"gpt","name":"Async Builder","role":"Implement features"}]}'
        )
        started = threading.Event()
        release = threading.Event()
        seen_efforts = []

        def slow_leader(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            seen_efforts.append(sel.get("effort"))
            started.set()
            release.wait(timeout=5.0)
            return {"ok": True, "text": plan_json, "meta": {}}

        old_chat = self.app.chat.id
        with patch("aigc.chat.app.resolve_bin", return_value="/usr/bin/fake"), \
             patch.dict("aigc.adapters.catalog.RUNNERS", {"gemini": slow_leader}):
            t0 = time.monotonic()
            st, _, res = self._api_post("/api/team/auto-compose", {
                "leader": "gemini",
                "task": "Build async service",
                "conversation_mode": "team",
                "async": True,
            }, token=self.token)
            elapsed = time.monotonic() - t0
            self.assertEqual(st, 202, res)
            self.assertTrue(res["ok"])
            self.assertTrue(res["accepted"])
            self.assertTrue(res["async"])
            self.assertTrue(res["busy"])
            self.assertIn("building team", res["job"])
            self.assertLess(elapsed, 2.0)
            self.assertTrue(started.wait(3.0))

            # Concurrent auto-compose while busy returns 409
            st_busy, _, _ = self._api_post("/api/team/auto-compose", {
                "leader": "gemini",
                "task": "Another task",
                "async": True,
            }, token=self.token)
            self.assertEqual(st_busy, 409)

            release.set()
            state = self._wait_idle(timeout=5.0)

        self.assertEqual(seen_efforts, ["low"])
        self.assertNotEqual(state["chat_id"], old_chat)
        self.assertEqual(self.app.chat.panel.get("conversation_mode"), "team")
        self.assertIn("Build async service", self.app.chat.goal)
        self.assertFalse(self.app.busy)

        # Also verify query ?async=1 triggers 202 and error releases busy cleanly
        def err_leader(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            return {"ok": True, "text": "invalid json", "meta": {}}

        before_chat = self.app.chat.id
        with patch("aigc.chat.app.resolve_bin", return_value="/usr/bin/fake"), \
             patch.dict("aigc.adapters.catalog.RUNNERS", {"gemini": err_leader}):
            st2, _, res2 = self._api_post("/api/team/auto-compose?async=1", {
                "leader": "gemini",
                "task": "Failing async task",
            }, token=self.token)
            self.assertEqual(st2, 202, res2)
            state2 = self._wait_idle(timeout=5.0)
        self.assertEqual(state2["chat_id"], before_chat)
        self.assertFalse(self.app.busy)
        self.assertTrue(any(m["kind"] == "system" and "Something went wrong" in m["text"] for m in self.app.chat.messages))

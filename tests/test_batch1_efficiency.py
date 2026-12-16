"""Regression tests for Batch 1 efficiency fixes:
- Team prompt budgeting & stage-scoped context (prevents 209 KB E2BIG launch crashes)
- Gemini `-p` UTF-8 byte ceiling guard (< 120 KiB)
- Skills parsed-record mtime/size/inode cache & invalidation
- Selective memo effort-retry classification & exponential batch backoff
- Android Gradle caching/parallel properties & dynamic versionCode invariants
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aigc.adapters.gemini import GEMINI_MAX_PROMPT_BYTES, bound_gemini_prompt, model_encodes_effort, run_gemini
from aigc.chat.memo_policy import MemoBackoffTracker, is_effort_rejected_error
from aigc.chat.team import (
    TEAM_STAGE_PAYLOAD_MAX_BYTES,
    TEAM_SYNTH_RESULTS_BUDGET,
    _build_stage_prompt,
    run_team,
)
from aigc.intelligence import skills as skills_mod

REPO_ROOT = Path(__file__).resolve().parents[1]


class TeamPromptCapTests(unittest.TestCase):
    def _team(self):
        return {
            "orchestrator": "claude",
            "coordinator": "claude",
            "executors": ["gpt", "gemini"],
            "verifier": "",
            "policy": "always",
            "instructions": {
                "orchestrator": "Plan and synthesize cleanly.",
                "coordinator": "Assign cleanly.",
                "executor": "Inspect cleanly.",
                "verifier": "Verify cleanly.",
            },
        }

    def test_six_task_synthesis_prompt_stays_under_budget_and_never_hits_e2big(self):
        # Reproduces the exact 6-task x 12k + 32k history scenario that previously hit 209 KB (E2BIG).
        big_history = [{"role": "user" if i % 2 == 0 else "gpt", "text": f"msg-{i} " + ("H" * 4000)} for i in range(8)]
        context = {
            "history": big_history,
            "goal": "Optimize cloud workflow",
            "active_skills": "SKILL_BODY " + ("S" * 4000),
            "agent_roles": {
                "claude": "Lead planner role",
                "gpt": "GPT backend analyst role",
                "gemini": "Gemini pipeline analyst role",
                "unused-seat": "SHOULD_NOT_APPEAR_ANYWHERE",
            },
        }
        results = [
            {
                "id": f"t{i}",
                "title": f"Task {i}",
                "task": f"Inspect area {i}",
                "agent": "gpt" if i % 2 else "gemini",
                "depends_on": [],
                "result": f"EVIDENCE_T{i}_" + ("E" * 11900),
            }
            for i in range(1, 7)
        ]
        sys_p, prompt = _build_stage_prompt(
            self._team(),
            "synthesis",
            "Synthesize the executor results.",
            "Audit everything",
            context,
            {"results": results},
            allow_tools=True,
            merged_plan=True,
            fence_seed="e2big-test",
            aid="claude",
        )
        total_bytes = len((sys_p + "\n\n" + prompt).encode("utf-8"))
        self.assertLessEqual(len(prompt.encode("utf-8")), TEAM_STAGE_PAYLOAD_MAX_BYTES)
        self.assertLess(total_bytes, 64 * 1024, f"Expected compact synthesis prompt, got {total_bytes} bytes")
        # Synthesis strips skills and unrelated agent roles.
        self.assertNotIn("SKILL_BODY", prompt)
        self.assertNotIn("SHOULD_NOT_APPEAR_ANYWHERE", prompt)
        self.assertNotIn("GPT backend analyst role", prompt)
        self.assertIn("Lead planner role", prompt)
        # All 6 task markers remain represented via fair-share budgeting.
        for i in range(1, 7):
            self.assertIn(f"EVIDENCE_T{i}_", prompt)

    def test_executor_stage_receives_only_its_own_role_and_bounded_dependencies(self):
        plan = {
            "action": "delegate",
            "tasks": [
                {"id": "t1", "title": "A", "desc": "Inspect A", "agent": "gpt", "depends_on": []},
                {"id": "t2", "title": "B", "desc": "Inspect B", "agent": "gemini", "depends_on": []},
                {"id": "t3", "title": "Merge", "desc": "Merge A and B", "agent": "gemini", "depends_on": ["t1", "t2"]},
            ],
        }
        seen_exec = {}

        def call(aid, role, system, prompt):
            if role == "orchestrator":
                return json.dumps(plan)
            if role == "synthesis":
                seen_exec["synthesis"] = prompt
                return "Final merged summary"
            if "Inspect A" in prompt:
                seen_exec["t1"] = prompt
                return "OUT_A_" + ("A" * 11500)
            if "Inspect B" in prompt:
                seen_exec["t2"] = prompt
                return "OUT_B_" + ("B" * 11500)
            if "Merge A and B" in prompt:
                seen_exec["t3"] = prompt
                return "MERGED_OUT"
            raise AssertionError("Unexpected prompt")

        ctx = {
            "chat_id": "scoped-1",
            "agent_roles": {
                "claude": "CLAUDE_LEAD_ROLE",
                "gpt": "GPT_ONLY_ROLE",
                "gemini": "GEMINI_ONLY_ROLE",
            },
        }
        res = run_team(self._team(), "Run audit", ctx, call, lambda: False, lambda *a: None, seed="scoped-1")
        self.assertEqual(res.answer, "Final merged summary")
        self.assertIn("GPT_ONLY_ROLE", seen_exec["t1"])
        self.assertNotIn("GEMINI_ONLY_ROLE", seen_exec["t1"])
        self.assertNotIn("CLAUDE_LEAD_ROLE", seen_exec["t1"])
        self.assertIn("GEMINI_ONLY_ROLE", seen_exec["t3"])
        self.assertNotIn("GPT_ONLY_ROLE", seen_exec["t3"])
        self.assertLessEqual(len(seen_exec["t3"].encode("utf-8")), TEAM_STAGE_PAYLOAD_MAX_BYTES)
        self.assertIn("OUT_A_", seen_exec["t3"])
        self.assertIn("OUT_B_", seen_exec["t3"])
        self.assertLessEqual(len(seen_exec["synthesis"].encode("utf-8")), TEAM_STAGE_PAYLOAD_MAX_BYTES)
        self.assertGreater(TEAM_SYNTH_RESULTS_BUDGET, 0)


class GeminiPromptCeilingTests(unittest.TestCase):
    def test_bound_gemini_prompt_passthrough_and_utf8_ceiling(self):
        self.assertEqual(bound_gemini_prompt("SYS", "USER"), "SYS\n\nUSER")

        # Multibyte Arabic + ASCII payload far exceeding 128 KiB Linux MAX_ARG_STRLEN.
        huge_rules = "SYSTEM_HEAD " + ("R" * 4000)
        huge_convo = "CONVO_HEAD " + ("عربي " * 30000) + " LATEST_USER_TAIL"
        bounded = bound_gemini_prompt(huge_rules, huge_convo)
        self.assertLessEqual(len(bounded.encode("utf-8")), GEMINI_MAX_PROMPT_BYTES)
        self.assertLess(len(bounded.encode("utf-8")), 120 * 1024)
        self.assertIn("SYSTEM_HEAD", bounded)
        self.assertIn("CONVO_HEAD", bounded)
        self.assertIn("LATEST_USER_TAIL", bounded)
        self.assertIn("OS argv limit", bounded)

    def test_run_gemini_bounds_p_argument_before_runner_call(self):
        captured_cmds = []

        class SpyRunner:
            def call(self, aid, cmd, stdin_text, timeout, cwd, on_line):
                captured_cmds.append(list(cmd))
                on_line(json.dumps({"event": "init", "init": {"agent": "groupchat-normal"}}))
                on_line(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}))
                return {"rc": 0, "out": "", "err": "", "aborted": "", "timed_out": False}

        class QuietDraft:
            def append(self, _t):
                pass

            def status(self, _s):
                pass

        res = run_gemini(
            SpyRunner(),
            "/fake/agy",
            {"mode": "normal", "model": "", "effort": "", "full": False, "web": False},
            Path("."),
            "rules",
            "HEAD " + ("X" * 220000) + " TAIL",
            30,
            QuietDraft(),
            {"dirs": []},
        )
        self.assertTrue(res["ok"], res)
        cmd = captured_cmds[0]
        p_val = cmd[cmd.index("-p") + 1]
        self.assertLessEqual(len(p_val.encode("utf-8")), GEMINI_MAX_PROMPT_BYTES)
        self.assertIn("TAIL", p_val)

    def test_run_gemini_omits_effort_when_model_id_already_encodes_effort(self):
        for m in ("gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-carbon-low", "gemini-4-neon-xhigh", "gemini-4-neon-max"):
            self.assertTrue(model_encodes_effort(m), m)
        for m in ("", "gemini-5-pro", "gemini-3-flash", "gemini-4-neon"):
            self.assertFalse(model_encodes_effort(m), m)

        captured_cmds = []

        class SpyRunner:
            def call(self, aid, cmd, stdin_text, timeout, cwd, on_line):
                captured_cmds.append(list(cmd))
                on_line(json.dumps({"event": "init", "init": {"agent": "groupchat-normal"}}))
                on_line(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}))
                return {"rc": 0, "out": "", "err": "", "aborted": "", "timed_out": False}

        class QuietDraft:
            def append(self, _t):
                pass

            def status(self, _s):
                pass

        # Suffixed model + effort -> --effort MUST be omitted to avoid agy conflict error.
        res1 = run_gemini(
            SpyRunner(),
            "/fake/agy",
            {"mode": "normal", "model": "gemini-4-neon-high", "effort": "medium", "full": False, "web": False},
            Path("."),
            "rules",
            "convo",
            30,
            QuietDraft(),
            {"dirs": []},
        )
        self.assertTrue(res1["ok"], res1)
        self.assertIn("--model", captured_cmds[0])
        self.assertNotIn("--effort", captured_cmds[0])
        self.assertNotIn("effort", res1["meta"])

        # Non-suffixed model + effort -> --effort MUST still be passed.
        res2 = run_gemini(
            SpyRunner(),
            "/fake/agy",
            {"mode": "normal", "model": "gemini-5-pro", "effort": "high", "full": False, "web": False},
            Path("."),
            "rules",
            "convo",
            30,
            QuietDraft(),
            {"dirs": []},
        )
        self.assertTrue(res2["ok"], res2)
        self.assertIn("--effort", captured_cmds[1])
        self.assertEqual(captured_cmds[1][captured_cmds[1].index("--effort") + 1], "high")
        self.assertEqual(res2["meta"].get("effort"), "high")

    def test_run_gemini_allows_agy15_read_file_and_update_steps_in_cli_mode(self):
        class StreamRunner:
            def __init__(self, tool_names):
                self.tool_names = tool_names

            def call(self, aid, cmd, stdin_text, timeout, cwd, on_line):
                aborted = on_line(json.dumps({"event": "init", "init": {"agent": "groupchat-cli"}}))
                if aborted:
                    return {"rc": 1, "out": "", "err": "", "aborted": aborted, "timed_out": False}
                for tn in self.tool_names:
                    aborted = on_line(json.dumps({"event": "step_update", "step_update": {"tool_name": tn, "state": "done"}}))
                    if aborted:
                        return {"rc": 1, "out": "", "err": "", "aborted": aborted, "timed_out": False}
                on_line(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "audited"}}))
                return {"rc": 0, "out": "", "err": "", "aborted": "", "timed_out": False}

        class QuietDraft:
            def append(self, _t):
                pass

            def status(self, _s):
                pass

        sel = {"mode": "cli", "model": "gemini-4-neon-high", "effort": "", "full": False, "web": True}
        from aigc import config as cfg_mod
        for _mode, (_name, tools) in cfg_mod.GEMINI_AGENTS.items():
            self.assertFalse(
                {"read_file", "view_file"}.issubset(set(tools)),
                f"{_mode} must not list both read_file and view_file (agy 1.5+ conflict)",
            )
        ok_res = run_gemini(StreamRunner(["read_file", "view_file", "update_steps", "search_web"]), "/fake/agy", sel, Path("."), "r", "c", 30, QuietDraft(), {"dirs": []})
        self.assertTrue(ok_res["ok"], ok_res)

        bad_res = run_gemini(StreamRunner(["write_file"]), "/fake/agy", sel, Path("."), "r", "c", 30, QuietDraft(), {"dirs": []})
        self.assertFalse(bad_res["ok"])
        self.assertIn("write_file", bad_res["error"])


class SkillsCacheTests(unittest.TestCase):
    def setUp(self):
        skills_mod.clear_skills_cache()

    def tearDown(self):
        skills_mod.clear_skills_cache()

    def test_skills_cache_avoids_reread_and_invalidates_on_change(self):
        with tempfile.TemporaryDirectory(prefix="aigc-skill-cache-") as tmp:
            sdir = Path(tmp)
            sf = sdir / "fast-audit.md"
            sf.write_text(
                "---\nname: Fast Audit\ndescription: v1\ntriggers: [audit]\n---\nBODY_V1\n",
                encoding="utf-8",
            )

            parse_calls = []
            real_parse = skills_mod.parse_frontmatter

            def spy_parse(text):
                parse_calls.append(len(text))
                return real_parse(text)

            with patch.object(skills_mod, "parse_frontmatter", side_effect=spy_parse):
                first = skills_mod.list_skills(sdir)
                second = skills_mod.list_skills(sdir)
                matched = skills_mod.match_skills("run audit now", sdir)
                loaded = skills_mod.load_skill("fast-audit", sdir)

                self.assertEqual(len(parse_calls), 1, "Unchanged skill should be parsed once")
                self.assertEqual(first[0]["description"], "v1")
                self.assertEqual(second[0]["description"], "v1")
                self.assertEqual(matched[0]["body"], "BODY_V1")
                self.assertEqual(loaded["body"], "BODY_V1")

                # Mutating returned record must not corrupt cached entry.
                first[0]["triggers"].append("mutated")
                self.assertEqual(skills_mod.list_skills(sdir)[0]["triggers"], ["audit"])

                # Updating file content + mtime invalidates cache automatically.
                sf.write_text(
                    "---\nname: Fast Audit\ndescription: v2-updated\ntriggers: [audit, perf]\n---\nBODY_V2_NEW\n",
                    encoding="utf-8",
                )
                st = sf.stat()
                os.utime(sf, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
                refreshed = skills_mod.load_skill("fast-audit", sdir)
                self.assertEqual(len(parse_calls), 2)
                self.assertEqual(refreshed["description"], "v2-updated")
                self.assertEqual(refreshed["body"], "BODY_V2_NEW")


class MemoPolicyTests(unittest.TestCase):
    def test_is_effort_rejected_error_only_matches_explicit_effort_rejection(self):
        for err in (
            "error: unknown option '--effort'",
            "Invalid value for --effort: low",
            "model_reasoning_effort is not supported for this model",
            "This model does not support reasoning effort",
            "Bad request: effort 'low' unsupported",
        ):
            self.assertTrue(is_effort_rejected_error(err), err)

        for err in (
            "",
            "Timed out after 300 s.",
            "HTTP 429 Too Many Requests: rate limit exceeded",
            "RESOURCE_EXHAUSTED: quota exceeded",
            "Authentication required; please log in",
            "Connection refused",
            "codex exited with code 1",
        ):
            self.assertFalse(is_effort_rejected_error(err), err)

        self.assertFalse(is_effort_rejected_error("unknown option --effort", timed_out=True))

    def test_memo_backoff_tracker_backs_off_same_batch_and_resets_on_new_batch_or_success(self):
        bt = MemoBackoffTracker(base_sec=60.0, factor=3.0, max_sec=1800.0)
        self.assertFalse(bt.should_skip("c1", 10, now=1000.0))

        d1 = bt.record_failure("c1", 10, now=1000.0)
        self.assertEqual(d1, 60.0)
        self.assertTrue(bt.should_skip("c1", 10, now=1059.0))
        self.assertFalse(bt.should_skip("c1", 10, now=1060.0))
        # A different batch (new upto_seq) is NOT blocked by the older failed batch.
        self.assertFalse(bt.should_skip("c1", 12, now=1010.0))

        # Second failure on same batch backs off 180s.
        d2 = bt.record_failure("c1", 10, now=1060.0)
        self.assertEqual(d2, 180.0)
        self.assertTrue(bt.should_skip("c1", 10, now=1200.0))

        # Success clears backoff immediately.
        bt.record_success("c1")
        self.assertFalse(bt.should_skip("c1", 10, now=1200.0))


class AndroidGradleConfigTests(unittest.TestCase):
    def test_android_gradle_caching_and_dynamic_version_code(self):
        props = (REPO_ROOT / "android/gradle.properties").read_text(encoding="utf-8")
        self.assertIn("org.gradle.caching=true", props)
        self.assertIn("org.gradle.parallel=true", props)

        gradle = (REPO_ROOT / "android/app/build.gradle").read_text(encoding="utf-8")
        self.assertIn("AIGC_VERSION_CODE", gradle)
        self.assertIn("AIGC_VERSION_NAME", gradle)


if __name__ == "__main__":
    unittest.main()

"""Tests for Phase B5 UsageStore telemetry wiring across App and GET /api/usage."""

import hashlib
import json
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.fakes import FakeRunners
from tests.test_http_e2e import _ServerTestBase


class UsageTelemetryTests(_ServerTestBase):
    def test_direct_turn_and_error_record_to_usage_path(self):
        from aigc import config

        st_pan, _, _ = self._api_post("/api/panel", {
            "agents": {
                "gpt": {"enabled": True, "model": "gpt-6.2-sol"},
                "gemini": {"enabled": True, "model": "gemini-4-neon"},
                "claude": {"enabled": False},
            },
        }, token=self.token)
        self.assertEqual(st_pan, 200)

        f = FakeRunners()
        f.set_reply("gpt", "Hello from GPT")
        f.set_sequence("gemini", [{"ok": False, "error": "rate limited 429", "meta": {}}])
        with f.patched(self.gc):
            st, _, r = self._api_post("/api/send", {"text": "Ping both"}, token=self.token)
            self.assertEqual(st, 200, r)
            self._wait_idle()

        usage_path = config.USAGE_PATH
        self.assertTrue(usage_path.is_file())
        self.assertEqual(stat.S_IMODE(usage_path.stat().st_mode), 0o600)

        data = self.app.get_usage(window_hours=24.0, limit=20)
        summary = data["summary"]
        recent = data["recent"]
        self.assertEqual(summary["total_calls"], 2)
        self.assertEqual(summary["ok_calls"], 1)
        self.assertEqual(summary["error_calls"], 1)
        self.assertEqual(summary["by_pool"]["subscription"]["calls"], 2)
        self.assertEqual(len(recent), 2)

        by_aid = {ev["aid"]: ev for ev in recent}
        self.assertEqual(by_aid["gpt"]["vendor"], "openai")
        self.assertEqual(by_aid["gpt"]["billing_pool"], "subscription")
        self.assertEqual(by_aid["gpt"]["chat_id"], self.app.chat.id)
        self.assertEqual(by_aid["gpt"]["stage"], "reply")
        self.assertEqual(by_aid["gpt"]["kind"], "reply")
        self.assertTrue(by_aid["gpt"]["ok"])
        self.assertGreater(by_aid["gpt"]["prompt_chars"], 0)
        self.assertEqual(by_aid["gpt"]["response_chars"], len("Hello from GPT"))
        self.assertEqual(by_aid["gpt"]["error"], "")

        self.assertEqual(by_aid["gemini"]["vendor"], "google")
        self.assertFalse(by_aid["gemini"]["ok"])
        self.assertIn("429", by_aid["gemini"]["error"])

    def test_team_memo_and_auto_compose_record_telemetry(self):
        # 1) Team turn (merged o==c -> 3 stages: orchestrator, executor, synthesis)
        st_pan, _, _ = self._api_post("/api/panel", {
            "conversation_mode": "team",
            "participants": ["gpt", "gemini"],
            "team": {
                "orchestrator": "gpt",
                "coordinator": "gpt",
                "executors": ["gemini"],
                "verifier": "",
                "policy": "always",
            },
        }, token=self.token)
        self.assertEqual(st_pan, 200)

        f = FakeRunners()
        f.set_sequence("gpt", [
            {"ok": True, "text": '{"action":"delegate","tasks":["Check"],"assignments":[{"task":0,"agent":"gemini"}]}'},
            {"ok": True, "text": "Synthesized answer"},
        ])
        f.set_reply("gemini", "Executor findings")
        with f.patched(self.gc):
            self.assertEqual(self._api_post("/api/send", {"text": "Run team"}, token=self.token)[0], 200)
            self._wait_idle()

        team_events = [ev for ev in self.app.usage.recent(limit=20) if ev["kind"] == "team"]
        self.assertEqual(len(team_events), 3)
        self.assertEqual({ev["stage"] for ev in team_events}, {"orchestrator", "executor", "synthesis"})
        self.assertTrue(all(ev["ok"] for ev in team_events))

        # 2) Background _memo call
        memo_calls = []

        def fake_memo_runner(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            memo_calls.append(dict(sel))
            return {"ok": True, "text": "Concise thread summary.", "meta": {"model": "haiku"}}

        with patch("aigc.chat.app.resolve_bin", return_value="/usr/bin/fake"), \
             patch.dict("aigc.adapters.catalog.RUNNERS", {"claude": fake_memo_runner}):
            self.app._memo(self.app.chat.id, "claude", [(1, "[Omar]\nOld context")])

        self.assertEqual(len(memo_calls), 1)
        memo_events = [ev for ev in self.app.usage.recent(limit=20) if ev["kind"] == "memo"]
        self.assertEqual(len(memo_events), 1)
        self.assertEqual(memo_events[0]["aid"], "claude")
        self.assertEqual(memo_events[0]["vendor"], "anthropic")
        self.assertEqual(memo_events[0]["model"], "haiku")
        self.assertEqual(memo_events[0]["stage"], "memo")
        self.assertEqual(memo_events[0]["response_chars"], len("Concise thread summary."))

        # 3) auto_compose_team call
        plan_json = (
            '{"rationale":"Need a specialist.","seats":'
            '[{"base":"gpt","name":"Spec Worker","role":"Handle tasks"}]}'
        )

        def fake_compose(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            return {"ok": True, "text": plan_json, "meta": {"model": "gemini-4-neon"}}

        with patch("aigc.chat.app.resolve_bin", return_value="/usr/bin/fake"), \
             patch.dict("aigc.adapters.catalog.RUNNERS", {"gemini": fake_compose}):
            st_ac, _, res_ac = self._api_post("/api/team/auto-compose", {
                "leader": "gemini",
                "task": "Build telemetry dashboard",
            }, token=self.token)
            self.assertEqual(st_ac, 200, res_ac)

        ac_events = [ev for ev in self.app.usage.recent(limit=20) if ev["kind"] == "auto_compose"]
        self.assertEqual(len(ac_events), 1)
        self.assertEqual(ac_events[0]["aid"], "gemini")
        self.assertEqual(ac_events[0]["model"], "gemini-4-neon")
        self.assertEqual(ac_events[0]["stage"], "auto_compose")
        self.assertTrue(ac_events[0]["ok"])

    def test_diff_review_records_telemetry_only_on_real_calls(self):
        with tempfile.TemporaryDirectory(prefix="aigc-usage-diff-") as repo_tmp:
            repo = Path(repo_tmp)
            subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")

            from aigc.verification.diff_review import capture_diff_snapshot
            snap = capture_diff_snapshot(repo)
            verdict_json = json.dumps({
                "schema_version": 1,
                "artifact_manifest_sha256": snap.sha256,
                "verdict": "approve",
                "findings": [],
                "checks": ["checked inline diff"],
            })
            self.fake_clis.set_scenario("claude", {"mode": "ok", "text": verdict_json})

            st, _, res = self._api_post("/api/review/diff", {
                "builder": "gpt",
                "repo_dir": str(repo),
                "task": "Verify change",
            }, token=self.token)
            self.assertEqual(st, 200, res)
            self._wait_idle(timeout=10.0)

            dr_events = [ev for ev in self.app.usage.recent(limit=20) if ev["kind"] == "diff_review"]
            self.assertEqual(len(dr_events), 1)
            self.assertEqual(dr_events[0]["aid"], "claude")
            self.assertEqual(dr_events[0]["vendor"], "anthropic")
            self.assertEqual(dr_events[0]["stage"], "diff_review")
            self.assertTrue(dr_events[0]["ok"])
            self.assertGreater(dr_events[0]["prompt_chars"], 0)
            self.assertGreater(dr_events[0]["response_chars"], 0)

            # Second identical review hits ReviewCache -> should NOT record an extra inference event
            st2, _, res2 = self._api_post("/api/review/diff", {
                "builder": "gpt",
                "repo_dir": str(repo),
                "task": "Verify change",
            }, token=self.token)
            self.assertEqual(st2, 200, res2)
            self._wait_idle(timeout=10.0)
            dr_events_after = [ev for ev in self.app.usage.recent(limit=20) if ev["kind"] == "diff_review"]
            self.assertEqual(len(dr_events_after), 1)

    def test_telemetry_failure_never_breaks_inference(self):
        st_pan, _, _ = self._api_post("/api/panel", {
            "agents": {"gpt": {"enabled": True}, "gemini": {"enabled": False}, "claude": {"enabled": False}},
        }, token=self.token)
        self.assertEqual(st_pan, 200)

        f = FakeRunners()
        f.set_reply("gpt", "Inference still succeeds")
        with f.patched(self.gc), patch.object(self.app.usage, "record", side_effect=OSError("disk full")):
            st, _, r = self._api_post("/api/send", {"text": "Resilience check"}, token=self.token)
            self.assertEqual(st, 200, r)
            state = self._wait_idle()

        self.assertEqual(state["messages"][-1]["kind"], "msg")
        self.assertEqual(state["messages"][-1]["text"], "Inference still succeeds")

    def test_http_usage_endpoint_auth_and_query_bounds(self):
        # Unauthenticated -> 401
        st_no_tok, _, _ = self._api_get("/api/usage")
        self.assertEqual(st_no_tok, 401)
        st_bad_tok, _, _ = self._api_get("/api/usage", token="wrong-token")
        self.assertEqual(st_bad_tok, 401)
        # Query token ?t= is not accepted for /api/usage -> 401
        st_q_tok, _, _ = self._api_get("/api/usage", token=self.token, use_header=False)
        self.assertEqual(st_q_tok, 401)
        # Untrusted Origin -> 403
        st_origin, _, _ = self._raw_req(
            "GET",
            "/api/usage",
            headers={"X-Token": self.token, "Origin": "http://evil.example"},
        )
        self.assertEqual(st_origin, 403)

        # Record two events directly via store (one recent, one 48h old)
        now = 1_800_000_000.0
        with patch("time.time", return_value=now):
            self.app.usage.record(
                aid="gpt", chat_id="c-1", vendor="openai", model="gpt-5",
                billing_pool="subscription", stage="reply", kind="reply",
                duration_ms=100, prompt_chars=50, response_chars=25, ok=True,
                timestamp=now - 48 * 3600,
            )
            self.app.usage.record(
                aid="claude", chat_id="c-2", vendor="anthropic", model="sonnet",
                billing_pool="subscription", stage="reply", kind="reply",
                duration_ms=200, prompt_chars=80, response_chars=40, ok=True,
                timestamp=now - 60,
            )

            st_ok, _, body = self._api_get("/api/usage", token=self.token)
            self.assertEqual(st_ok, 200, body)
            self.assertIn("summary", body)
            self.assertIn("recent", body)
            self.assertEqual(body["summary"]["window_hours"], 24.0)
            self.assertEqual(body["summary"]["total_calls"], 1)
            self.assertEqual(len(body["recent"]), 2)

            # window_hours=0 returns all-time summary; limit=1 caps recent
            st_all, _, body_all = self._api_get("/api/usage?window_hours=0&limit=1", token=self.token)
            self.assertEqual(st_all, 200, body_all)
            self.assertIsNone(body_all["summary"]["window_hours"])
            self.assertEqual(body_all["summary"]["total_calls"], 2)
            self.assertEqual(len(body_all["recent"]), 1)
            self.assertEqual(body_all["recent"][0]["aid"], "claude")

            # Invalid / extreme query params are safely clamped without errors
            for qs in (
                "?window_hours=abc&limit=xyz",
                "?window_hours=nan&limit=-10",
                "?window_hours=inf&limit=999999",
                "?window_hours=999999&limit=0",
            ):
                st_edge, _, b_edge = self._api_get("/api/usage" + qs, token=self.token)
                self.assertEqual(st_edge, 200, (qs, b_edge))
                self.assertIn("summary", b_edge)
                self.assertIn("recent", b_edge)


if __name__ == "__main__":
    unittest.main()

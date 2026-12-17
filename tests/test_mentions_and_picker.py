"""Backend mention-boundary routing and inline @ mention picker UI regressions."""
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from aigc import config
from aigc.chat.app import App
from aigc.chat.prompts import parse_targets


class MentionBoundaryTests(unittest.TestCase):
    def test_parse_targets_ignores_emails_and_preserves_submodel_tags(self):
        self.assertEqual(parse_targets("contact dev@google.com or ops@openai.com"), [])
        self.assertEqual(parse_targets("email@all.com should not trigger everyone"), [])
        self.assertEqual(parse_targets("ignore @@gpt double at"), [])
        self.assertEqual(parse_targets("try @claude-opus and @gpt-5"), ["claude", "gpt"])
        self.assertEqual(parse_targets("ask @gpt, @claude! and (@gemini)"), ["gpt", "claude", "gemini"])
        self.assertEqual(parse_targets("hey @all please review"), list(config.AGENT_IDS))

    def test_start_turn_respects_seat_all_and_disabled_native_rejection(self):
        app = App()
        app.chat.panel["conversation_mode"] = "direct"
        app.chat.panel["agents"]["seat-gpt-arch"] = {
            "enabled": True, "model": "", "effort": "", "mode": "normal", "web": False, "full_web": False,
        }
        if "seat-gpt-arch" not in app.chat.panel["order"]:
            app.chat.panel["order"].append("seat-gpt-arch")
        app.chat.panel["agents"]["gpt"]["enabled"] = True
        app.chat.panel["agents"]["gemini"]["enabled"] = False
        app.chat.panel["agents"]["claude"]["enabled"] = False

        captured = []
        with patch.object(app, "_spawn", side_effect=lambda chat, fn, responders, *a: captured.append(list(responders))):
            ok, err = app.start_turn("@seat-gpt-arch check this", "reply")
            self.assertTrue(ok, err)
            self.assertEqual(captured[-1], ["seat-gpt-arch"])
            app.busy = False

            # Email-like @all inside an address must not expand to everyone
            ok, err = app.start_turn("@seat-gpt-arch cc team@all.example", "reply")
            self.assertTrue(ok, err)
            self.assertEqual(captured[-1], ["seat-gpt-arch"])
            app.busy = False

            # Duplicate mentions deduplicate and preserve panel order (custom seat before native)
            app.chat.panel["order"] = ["seat-gpt-arch", "gpt", "gemini", "claude"]
            ok, err = app.start_turn("@gpt @seat-gpt-arch @gpt review", "reply")
            self.assertTrue(ok, err)
            self.assertEqual(captured[-1], ["seat-gpt-arch", "gpt"])
            app.busy = False
            app.chat.panel["order"] = ["gpt", "gemini", "claude", "seat-gpt-arch"]

            # Real @all expands to all enabled participants (including enabled custom seats)
            ok, err = app.start_turn("@all sync up", "reply")
            self.assertTrue(ok, err)
            self.assertEqual(captured[-1], ["gpt", "seat-gpt-arch"])
            app.busy = False

            # Mixed enabled + disabled native mention must reject rather than silently drop
            ok, err = app.start_turn("@gpt @claude compare this", "reply")
            self.assertFalse(ok)
            self.assertIn("switched off", err)

            # Explicit disabled native mention combined with @all must still reject
            ok, err = app.start_turn("@claude @all check this", "reply")
            self.assertFalse(ok)
            self.assertIn("switched off", err)

            # Disabled custom seat returns error and does not spawn
            app.chat.panel["agents"]["seat-gpt-arch"]["enabled"] = False
            ok, err = app.start_turn("@seat-gpt-arch are you on?", "reply")
            self.assertFalse(ok)
            self.assertIn("unavailable or switched off", err)

    def test_all_mention_puts_leader_first_preserving_remaining_order(self):
        app = App()
        app.chat.panel["conversation_mode"] = "direct"
        app.chat.panel["order"] = ["gpt", "gemini", "claude"]
        for aid in ("gpt", "gemini", "claude"):
            app.chat.panel["agents"][aid]["enabled"] = True
        app.chat.panel["leader"] = "claude"

        captured = []
        with patch.object(app, "_spawn", side_effect=lambda chat, fn, responders, *a: captured.append((list(responders), a))):
            # @all moves leader to index 0 while preserving gpt -> gemini relative order
            ok, err = app.start_turn("@all review this", "reply")
            self.assertTrue(ok, err)
            self.assertEqual(captured[-1][0], ["claude", "gpt", "gemini"])
            app.busy = False

            # @everyone also moves leader to index 0
            ok, err = app.start_turn("@everyone weigh in", "reply")
            self.assertTrue(ok, err)
            self.assertEqual(captured[-1][0], ["claude", "gpt", "gemini"])
            app.busy = False

            # Explicit user mentions keep panel order (not leader-reordered)
            ok, err = app.start_turn("@gpt @claude compare", "reply")
            self.assertTrue(ok, err)
            self.assertEqual(captured[-1][0], ["gpt", "claude"])
            app.busy = False

            # Custom seat as leader also moves to index 0 on @all
            app.chat.panel["agents"]["seat-gemini-lead"] = {
                "enabled": True, "model": "", "effort": "", "mode": "normal", "web": False, "full_web": False,
            }
            app.chat.panel["order"] = ["gpt", "gemini", "claude", "seat-gemini-lead"]
            app.chat.panel["leader"] = "seat-gemini-lead"
            ok, err = app.start_turn("@all kickoff", "reply")
            self.assertTrue(ok, err)
            self.assertEqual(captured[-1][0], ["seat-gemini-lead", "gpt", "gemini", "claude"])
            app.busy = False


class LeaderDirectedDispatchTests(unittest.TestCase):
    def _make_app(self):
        import importlib
        app_mod = importlib.import_module("aigc.chat.app")
        cat_mod = importlib.import_module("aigc.adapters.catalog")
        app = app_mod.App()
        app.new_chat()
        app.update_cfg({"verify_policy": "manual", "memo_agent": "off"})
        app.update_panel({
            "order": ["gpt", "gemini", "claude"],
            "agents": {
                "gpt": {"enabled": True},
                "gemini": {"enabled": True},
                "claude": {"enabled": True},
            },
            "leader": "claude",
            "dispatch_mode": "leader",
        })
        return app, app_mod, cat_mod

    def test_leader_solo_answer_skips_idle_peers(self):
        app, app_mod, cat_mod = self._make_app()
        called = []

        def fake_runner(name, text):
            def _run(_runner, _binp, sel, _cwd, _rules, _convo, _timeout, _draft, _att):
                called.append(sel.get("aid") or name)
                return {"ok": True, "text": text, "meta": {}}
            return _run

        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, {
                 "claude": fake_runner("claude", "I can answer this completely myself (contact dev@openai.com)."),
                 "gpt": fake_runner("gpt", "Should not be called"),
                 "gemini": fake_runner("gemini", "Should not be called"),
             }):
            ok, err = app.start_turn("What is 2 + 2?", "reply")
            self.assertTrue(ok, err)
            for _ in range(200):
                if not app.busy:
                    break
                import time
                time.sleep(0.01)
            self.assertFalse(app.busy)

        self.assertEqual(called, ["claude"])
        roles = [m["role"] for m in app.chat.messages if m["kind"] == "msg"]
        self.assertEqual(roles, ["user", "claude"])

    def test_leader_delegates_to_mentioned_peers_and_custom_seats_in_mention_order(self):
        import time
        app, app_mod, cat_mod = self._make_app()
        res_seat = app.add_seat({
            "base": "gpt",
            "id": "seat-gpt-arch",
            "name": "GPT Architect",
            "role": "System design",
        })
        self.assertTrue(res_seat["ok"])
        app.update_chat_settings({"leader": "claude", "dispatch_mode": "leader"})

        called = []

        def fake_claude(_runner, _binp, sel, _cwd, _rules, _convo, _timeout, _draft, _att):
            called.append(sel["aid"])
            return {
                "ok": True,
                "text": "@claude self-note: hand off to @gemini first, then @GPT Architect please review.",
                "meta": {},
            }

        def fake_gemini(_runner, _binp, sel, _cwd, _rules, _convo, _timeout, _draft, _att):
            called.append(sel["aid"])
            return {"ok": True, "text": "Gemini delegated analysis.", "meta": {}}

        def fake_gpt(_runner, _binp, sel, _cwd, _rules, _convo, _timeout, _draft, _att):
            called.append(sel["aid"])
            return {"ok": True, "text": f"Reply from {sel['aid']}.", "meta": {}}

        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, {"claude": fake_claude, "gemini": fake_gemini, "gpt": fake_gpt}):
            ok, err = app.start_turn("Design the new cache layer", "reply")
            self.assertTrue(ok, err)
            for _ in range(200):
                if not app.busy:
                    break
                time.sleep(0.01)
            self.assertFalse(app.busy)

        # Leader ran first, then ONLY gemini and seat-gpt-arch in mention order (base gpt was NOT called)
        self.assertEqual(called, ["claude", "gemini", "seat-gpt-arch"])

    def test_leader_delegate_directive_and_explicit_user_mentions_unaffected(self):
        import time
        app, app_mod, cat_mod = self._make_app()
        called = []

        def fake_claude(_runner, _binp, sel, _cwd, _rules, _convo, _timeout, _draft, _att):
            called.append(("turn", sel["aid"]))
            return {"ok": True, "text": "I'll delegate this.\nDELEGATE: gpt", "meta": {}}

        def fake_gpt(_runner, _binp, sel, _cwd, _rules, _convo, _timeout, _draft, _att):
            called.append(("turn", sel["aid"]))
            return {"ok": True, "text": "GPT handled delegated work.", "meta": {}}

        def fake_gemini(_runner, _binp, sel, _cwd, _rules, _convo, _timeout, _draft, _att):
            called.append(("turn", sel["aid"]))
            return {"ok": True, "text": "Gemini reply.", "meta": {}}

        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, {"claude": fake_claude, "gpt": fake_gpt, "gemini": fake_gemini}):
            # 1) Unmentioned turn with DELEGATE: gpt runs claude -> gpt only
            ok, err = app.start_turn("Solve X", "reply")
            self.assertTrue(ok, err)
            for _ in range(200):
                if not app.busy:
                    break
                time.sleep(0.01)
            self.assertEqual([c[1] for c in called], ["claude", "gpt"])

            # 2) Explicit user @gemini runs gemini directly (unaffected by dispatch_mode="leader")
            called.clear()
            ok, err = app.start_turn("@gemini quick check", "reply")
            self.assertTrue(ok, err)
            for _ in range(200):
                if not app.busy:
                    break
                time.sleep(0.01)
            self.assertEqual([c[1] for c in called], ["gemini"])

            # 3) Explicit @all runs everyone with leader first (unaffected by dispatch_mode="leader")
            called.clear()
            ok, err = app.start_turn("@all chime in", "reply")
            self.assertTrue(ok, err)
            for _ in range(200):
                if not app.busy:
                    break
                time.sleep(0.01)
            self.assertEqual([c[1] for c in called], ["claude", "gpt", "gemini"])

    def _run_until_idle(self, app):
        import time
        for _ in range(300):
            if not app.busy:
                break
            time.sleep(0.01)
        self.assertFalse(app.busy)

    def test_leader_is_told_to_mention_teammates_and_solo_stop_leaves_a_visible_note(self):
        app, app_mod, cat_mod = self._make_app()
        seen = {}

        def fake(name, text):
            def _run(_runner, _binp, sel, _cwd, _rules, convo, _timeout, _draft, _att):
                seen[sel.get("aid") or name] = convo
                return {"ok": True, "text": text, "meta": {}}
            return _run

        runners = {
            "claude": fake("claude", "**GPT**: draft it. **Gemini**: check it."),   # names without "@": no handoff
            "gpt": fake("gpt", "GPT reply."),
            "gemini": fake("gemini", "Gemini reply."),
        }
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, runners):
            ok, err = app.start_turn("Plan the release", "reply")
            self.assertTrue(ok, err)
            self._run_until_idle(app)
        self.assertEqual(list(seen), ["claude"])
        self.assertIn("only get a turn after you if your reply @mentions them", seen["claude"])
        self.assertIn("@GPT, @Gemini", seen["claude"])
        notes = [m["text"] for m in app.chat.messages if m["kind"] == "system"]
        self.assertTrue(any("@mentioned no one" in n for n in notes), notes)
        self.assertNotIn("system", config.HISTORY_KINDS)   # the note is for the user; assistants never see it

        # Dispatch to all: no handoff instruction for the leader, and everyone answers in turn.
        seen.clear()
        app.update_chat_settings({"leader": "claude", "dispatch_mode": "all"})
        with patch.object(app_mod, "resolve_bin", side_effect=lambda aid, cfg: f"/fake/{aid}"), \
             patch.dict(cat_mod.RUNNERS, runners):
            ok, err = app.start_turn("Plan the release again", "reply")
            self.assertTrue(ok, err)
            self._run_until_idle(app)
        panel = app.chat.panel   # seats saved by earlier tests in this data dir may also be enabled
        expected = ["claude"] + [a for a in panel["order"] if a != "claude" and panel["agents"][a]["enabled"]]
        self.assertEqual(list(seen), expected)
        self.assertEqual(expected[:3], ["claude", "gpt", "gemini"])
        self.assertNotIn("@mentions them", seen["claude"])

    def test_delegate_directive_accepts_full_seat_names_with_brackets_and_and(self):
        from aigc.chat.app import _parse_leader_delegations
        peers = ["seat-gpt-ar-copyist", "seat-claude-ux", "gpt", "gemini"]
        meta = {
            "seat-gpt-ar-copyist": {"name": "Arabic Copyist (Astra 6.3)"},
            "seat-claude-ux": {"name": "UX and Accessibility QA"},
            "gpt": {"name": "GPT"},
            "gemini": {"name": "Gemini"},
        }
        self.assertEqual(
            _parse_leader_delegations(
                "DELEGATE: UX and Accessibility QA, Arabic Copyist (Astra 6.3) and gemini", peers, meta),
            ["seat-claude-ux", "seat-gpt-ar-copyist", "gemini"],
        )
        self.assertEqual(_parse_leader_delegations("DELEGATE: gpt", peers, meta), ["gpt"])
        # Bold names alone are not a handoff; @names are, in mention order.
        self.assertEqual(_parse_leader_delegations("**Arabic Copyist (Astra 6.3)**: start.", peers, meta), [])
        self.assertEqual(
            _parse_leader_delegations("@Arabic Copyist (Astra 6.3) starts, then @GPT checks.", peers, meta),
            ["seat-gpt-ar-copyist", "gpt"],
        )


class MentionPickerUiTests(unittest.TestCase):
    def test_avatar_css_vars_and_mention_picker_hooks(self):
        html = (Path(__file__).resolve().parents[1] / "aigc/interfaces/web/index.html").read_text("utf-8")
        self.assertNotIn("var(--gem)", html)
        self.assertNotIn("var(--cla)", html)
        self.assertIn('.av[class*="seat-gemini"]{background:var(--gemini)}', html)
        self.assertIn('.av[class*="seat-claude"]{background:var(--claude)}', html)
        self.assertIn('id="mentionMenu"', html)
        self.assertIn("function mentionCandidates(", html)
        self.assertIn('PANEL.conversation_mode === "team"', html)
        self.assertIn("applyMention(", html)
        self.assertIn("closeMentionMenu()", html)
        self.assertIsNotNone(re.search(r"<script>(.*?)</script>", html, re.S))


if __name__ == "__main__":
    unittest.main()

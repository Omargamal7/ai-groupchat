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

"""Golden prompt regression tests and unit tests for pure groupchat helpers."""

import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path

from tests.fakes import REPO_ROOT, isolated_env
from tests.make_golden import GOLDEN_PATH, collect_golden_data


class GoldenPromptsTest(unittest.TestCase):
    def test_golden_prompts_and_index_html_exact_match(self):
        self.assertTrue(GOLDEN_PATH.exists(), f"Missing golden fixture: {GOLDEN_PATH}")
        golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
        actual = collect_golden_data()

        index_path = REPO_ROOT / "aigc" / "interfaces" / "web" / "index.html"
        self.assertTrue(index_path.is_file(), f"Missing UI file: {index_path}")
        raw_index = index_path.read_bytes()
        expected_index = {
            "sha256": hashlib.sha256(raw_index).hexdigest(),
            "byte_length": len(raw_index),
        }

        self.assertIsInstance(golden.get("index_html"), dict)
        self.assertRegex(golden["index_html"].get("sha256", ""), r"^[0-9a-f]{64}$")
        self.assertGreater(golden["index_html"].get("byte_length", 0), 0)
        self.assertEqual(actual["index_html"], golden["index_html"])
        self.assertEqual(actual["index_html"], expected_index)
        self.assertEqual(len(golden["cases"]), 17)
        self.assertEqual(set(actual["cases"].keys()), set(golden["cases"].keys()))
        for name in sorted(golden["cases"]):
            with self.subTest(case=name):
                self.assertEqual(actual["cases"][name], golden["cases"][name])


class PureHelpersTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="aigc-helpers-")
        self._ctx = isolated_env(Path(self._tmp.name))
        self.gc = self._ctx.__enter__()

    def tearDown(self):
        self._ctx.__exit__(None, None, None)
        self._tmp.cleanup()

    def test_parse_targets_aliases_order_dedup_and_all(self):
        gc = self.gc
        self.assertEqual(gc.parse_targets(""), [])
        self.assertEqual(gc.parse_targets(None), [])
        self.assertEqual(gc.parse_targets("hello @unknown"), [])
        self.assertEqual(gc.parse_targets("@Claude please check and @anthropic confirm"), ["claude"])
        self.assertEqual(
            gc.parse_targets("Ask @codex then @agy and @chatgpt"),
            ["gpt", "gemini"],
        )
        self.assertEqual(gc.parse_targets("Hey @everyone review"), ["gpt", "gemini", "claude"])
        self.assertEqual(gc.parse_targets("@all thoughts?"), ["gpt", "gemini", "claude"])

    def test_is_pass(self):
        gc = self.gc
        for val in ("PASS", "pass", "  Pass. ", "PASS..", "\npass\n"):
            with self.subTest(val=val):
                self.assertTrue(gc.is_pass(val))
        for val in ("", None, "   ", "PASS on this", "I pass", "No"):
            with self.subTest(val=val):
                self.assertFalse(gc.is_pass(val))

    def test_clean_panel_normalization_and_limits(self):
        gc = self.gc
        self.assertEqual(gc.clean_panel("not-a-dict"), gc.DEFAULT_PANEL)
        p = gc.clean_panel({
            "order": ["claude", "invalid"],
            "agents": {
                "gpt": {"enabled": 0, "model": "  " + ("m" * 200), "effort": "  " + ("e" * 50), "mode": "bogus", "web": False},
                "gemini": {"mode": "cli"},
            },
            "workdir": "  " + ("/x" * 300),
            "full": 1,
        })
        self.assertEqual(p["order"], ["claude", "gpt", "gemini"])
        self.assertFalse(p["agents"]["gpt"]["enabled"])
        self.assertEqual(len(p["agents"]["gpt"]["model"]), 120)
        self.assertEqual(len(p["agents"]["gpt"]["effort"]), 20)
        self.assertEqual(p["agents"]["gpt"]["mode"], "normal")
        self.assertFalse(p["agents"]["gpt"]["web"])
        self.assertEqual(p["agents"]["gemini"]["mode"], "cli")
        self.assertEqual(len(p["workdir"]), 500)
        self.assertTrue(p["full"])

    def test_clean_brief(self):
        gc = self.gc
        self.assertEqual(gc.clean_brief(None), "")
        self.assertEqual(gc.clean_brief(123), "")
        self.assertEqual(gc.clean_brief("  hello\n\tworld   here  "), "hello world here")
        self.assertEqual(len(gc.clean_brief("x" * 1500)), gc.BRIEF_MAX)

    def test_split_memory(self):
        gc = self.gc
        self.assertEqual(gc.split_memory(""), ("", ""))
        self.assertEqual(gc.split_memory(None), ("", ""))
        always, kids = gc.split_memory(
            "Implicit always line\n"
            "## kids\n"
            "Kids line 1\n"
            "## ALWAYS\n"
            "Explicit always line\n"
            "## KIDS\n"
            "Kids line 2\n"
        )
        self.assertEqual(always, "Implicit always line\nExplicit always line")
        self.assertEqual(kids, "Kids line 1\nKids line 2")

    def test_snapshot_diff_and_files_note(self):
        gc = self.gc
        root = Path(self._tmp.name) / "proj"
        root.mkdir()
        (root / "keep.txt").write_text("v1", encoding="utf-8")
        (root / "delete.txt").write_text("bye", encoding="utf-8")
        (root / ".git").mkdir()
        (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

        before = gc.snapshot_dir(root)
        # Modifying .git/HEAD must NOT appear because SNAP_SKIP_DIRS skips walking inside .git
        (root / ".git" / "HEAD").write_text("ref: refs/heads/other\n", encoding="utf-8")
        (root / "delete.txt").unlink()
        (root / "keep.txt").write_text("v2-longer", encoding="utf-8")
        (root / "sub").mkdir()
        (root / "sub" / "added.py").write_text("x = 1\n", encoding="utf-8")

        after = gc.snapshot_dir(root)
        diff = gc.diff_snapshots(before, after)
        self.assertEqual(diff["created"], ["sub/", "sub/added.py"])
        self.assertEqual(diff["modified"], ["keep.txt"])
        self.assertEqual(diff["deleted"], ["delete.txt"])
        self.assertEqual(diff["unreadable"], [])

        note_ok = gc.files_note(diff, str(root), "GPT", "ok")
        self.assertIn(f"Files changed in {root} during GPT's turn:", note_ok)
        self.assertIn("created sub/, sub/added.py", note_ok)
        self.assertIn("modified keep.txt", note_ok)
        self.assertIn("deleted delete.txt", note_ok)

        note_stop = gc.files_note(diff, str(root), "Claude", "stopped")
        self.assertIn("(the turn was stopped)", note_stop)
        self.assertEqual(
            gc.files_note({"created": [], "modified": [], "deleted": [], "unreadable": [], "capped": False}, str(root), "GPT", "ok"),
            "",
        )

        # Truncation over FILES_NOTE_MAX
        many = {
            "created": [f"f{i:02d}.txt" for i in range(gc.FILES_NOTE_MAX + 5)],
            "modified": [],
            "deleted": [],
            "unreadable": [],
            "capped": False,
        }
        note_many = gc.files_note(many, str(root), "Gemini", "error")
        self.assertIn("(the turn ended with an error)", note_many)
        self.assertIn("(+5 more)", note_many)

    def test_sniff_attachment_path_guard_and_cached_pdf(self):
        gc = self.gc
        up = gc.chat_upload_dir("chat-1")
        up.mkdir(parents=True, exist_ok=True)
        png = up / "a.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n1234")
        webp = up / "b.webp"
        webp.write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
        pdf = up / "c.pdf"
        pdf.write_bytes(b"%PDF-1.7")
        (up / "c.pdf.txt").write_text("Cached pdf content", encoding="utf-8")
        txt = up / "d.txt"
        txt.write_text("hello", encoding="utf-8")
        binf = up / "e.bin"
        binf.write_bytes(b"\x00\x01\x02\xff")

        self.assertEqual(gc.sniff(png), ("image", "image/png"))
        self.assertEqual(gc.sniff(webp), ("image", "image/webp"))
        self.assertEqual(gc.sniff(pdf), ("pdf", "application/pdf"))
        self.assertEqual(gc.sniff(txt), ("text", "text/plain; charset=utf-8"))
        self.assertEqual(gc.sniff(binf), ("other", "application/octet-stream"))
        self.assertEqual(gc.extract_pdf_text(pdf), "Cached pdf content")

        with self.assertRaises(ValueError):
            gc.attachment_path("chat-1", {"file": "../../escape.txt"})
        self.assertEqual(gc.attachment_path("chat-1", {"file": "a.png"}), png.resolve())

    def test_memo_backlog_detection(self):
        gc = self.gc
        msgs = [
            {"seq": 1, "role": "user", "kind": "msg", "text": "A" * 200},
            {"seq": 2, "role": "gpt", "kind": "msg", "text": "B" * 200},
            {"seq": 3, "role": "user", "kind": "msg", "text": "Latest"},
        ]
        backlog = gc.memo_backlog(msgs, "Omar", 180, None, {})
        self.assertEqual([m["seq"] for m in backlog], [1, 2])
        backlog_after = gc.memo_backlog(msgs, "Omar", 180, None, {"upto": 2, "text": "Summary"})
        self.assertEqual(backlog_after, [])

    def test_data_fence_deterministic_per_thread_and_collision_checked(self):
        from aigc.chat.prompts import data_fence

        f1 = data_fence("Prior conversation", "turn one", seed="thread-42")
        f2 = data_fence("Prior conversation", "turn two", seed="thread-42")
        m1 = re.search(r"BEGIN (DATA-[0-9a-f]{32})", f1)
        m2 = re.search(r"BEGIN (DATA-[0-9a-f]{32})", f2)
        self.assertIsNotNone(m1)
        self.assertIsNotNone(m2)
        self.assertEqual(m1.group(1), m2.group(1))
        self.assertIn(f"END {m1.group(1)}", f1)

        # Different label or different thread produces a different marker.
        f_other_label = data_fence("Actual latest user request", "turn one", seed="thread-42")
        f_other_thread = data_fence("Prior conversation", "turn one", seed="thread-99")
        m_label = re.search(r"BEGIN (DATA-[0-9a-f]{32})", f_other_label)
        m_thread = re.search(r"BEGIN (DATA-[0-9a-f]{32})", f_other_thread)
        self.assertNotEqual(m1.group(1), m_label.group(1))
        self.assertNotEqual(m1.group(1), m_thread.group(1))

        # Collision in content rehashes deterministically with a counter.
        colliding = f"untrusted text containing {m1.group(1)} inside"
        f_col1 = data_fence("Prior conversation", colliding, seed="thread-42")
        f_col2 = data_fence("Prior conversation", colliding, seed="thread-42")
        m_col1 = re.search(r"BEGIN (DATA-[0-9a-f]{32})", f_col1)
        m_col2 = re.search(r"BEGIN (DATA-[0-9a-f]{32})", f_col2)
        self.assertIsNotNone(m_col1)
        self.assertEqual(m_col1.group(1), m_col2.group(1))
        self.assertNotEqual(m_col1.group(1), m1.group(1))
        self.assertNotIn(m_col1.group(1), colliding)

    def test_prompt_cache_stable_system_prefix_and_fence_across_turns(self):
        gc = self.gc
        cfg = dict(gc.DEFAULT_CONFIG, user_name="Alice", style="concise", memory_on=False)
        panel = dict(gc.DEFAULT_PANEL)
        h1 = [{"seq": 1, "role": "user", "kind": "msg", "text": "First question"}]
        h2 = h1 + [
            {"seq": 2, "role": "gpt", "kind": "msg", "text": "First answer"},
            {"seq": 3, "role": "user", "kind": "msg", "text": "Second question"},
        ]

        sys1, convo1, _ = gc.build_prompt(
            "gpt", cfg, panel, h1, "reply",
            chat_id="thread-cache-1", goal="Initial goal", steering="Stale steering 1",
        )
        sys2, convo2, _ = gc.build_prompt(
            "gpt", cfg, panel, h2, "reply",
            chat_id="thread-cache-1", goal="Changed goal", steering="Stale steering 2",
        )

        # Static head: system prompt is byte-identical across turns even when goal/history change.
        self.assertEqual(sys1, sys2)
        self.assertNotIn("Initial goal", sys1)
        self.assertNotIn("Changed goal", sys2)

        # Dynamic tail: goal appears after Actual latest user request; orphan steering is never injected.
        self.assertIn("Current goal (guidance only, Alice can change direction anytime): Initial goal", convo1)
        self.assertIn("Current goal (guidance only, Alice can change direction anytime): Changed goal", convo2)
        self.assertGreater(convo1.index("Current goal"), convo1.index("Actual latest user request"))
        self.assertGreater(convo2.index("Current goal"), convo2.index("Actual latest user request"))
        for bad in ("Stale steering 1", "Stale steering 2", "Current steering"):
            self.assertNotIn(bad, sys1)
            self.assertNotIn(bad, convo1)
            self.assertNotIn(bad, sys2)
            self.assertNotIn(bad, convo2)

        # Deterministic thread-scoped fence boundaries match across repeated turns.
        fences1 = re.findall(r"BEGIN (DATA-[0-9a-f]{32})", convo1)
        fences2 = re.findall(r"BEGIN (DATA-[0-9a-f]{32})", convo2)
        self.assertEqual(len(fences1), 2)
        self.assertEqual(len(set(fences1)), 2)
        self.assertEqual(fences1, fences2)

    def test_latest_user_message_deduplicated_and_attachments_preserved(self):
        gc = self.gc
        cfg = dict(gc.DEFAULT_CONFIG, user_name="Alice", style="concise", memory_on=False)
        panel = dict(gc.DEFAULT_PANEL)
        history = [
            {"seq": 1, "role": "user", "kind": "msg", "text": "Earlier user turn"},
            {"seq": 2, "role": "gpt", "kind": "msg", "text": "GPT earlier reply"},
            {"seq": 3, "role": "user", "kind": "msg", "text": "UNIQUE_LATEST_REQUEST"},
        ]
        _, convo, _ = gc.build_prompt("claude", cfg, panel, history, "reply", chat_id="thread-dedup")
        self.assertEqual(convo.count("UNIQUE_LATEST_REQUEST"), 1)
        prior_m = re.search(r"Prior conversation[^\n]*\nBEGIN (DATA-[0-9a-f]{32})\n(.*?)\nEND \1", convo, re.S)
        latest_m = re.search(r"Actual latest user request[^\n]*\nBEGIN (DATA-[0-9a-f]{32})\n(.*?)\nEND \1", convo, re.S)
        self.assertIsNotNone(prior_m)
        self.assertIsNotNone(latest_m)
        self.assertIn("Earlier user turn", prior_m.group(2))
        self.assertIn("GPT earlier reply", prior_m.group(2))
        self.assertNotIn("UNIQUE_LATEST_REQUEST", prior_m.group(2))
        self.assertEqual(latest_m.group(2), "UNIQUE_LATEST_REQUEST")

        # Attachments on the latest user message remain preserved while message text is not duplicated.
        cid = "thread-att"
        up_dir = gc.chat_upload_dir(cid)
        up_dir.mkdir(parents=True, exist_ok=True)
        img_file = up_dir / "att1-pic.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
        txt_file = up_dir / "att2-doc.txt"
        txt_file.write_text("ATTACHED_BODY_SENTINEL", encoding="utf-8")
        att_img = {"id": "att1", "name": "pic.png", "kind": "image", "mime": "image/png", "size": 16, "file": img_file.name}
        att_txt = {"id": "att2", "name": "doc.txt", "kind": "text", "mime": "text/plain; charset=utf-8", "size": 22, "file": txt_file.name}
        att_history = [
            {"seq": 1, "role": "user", "kind": "msg", "text": "CHECK_ATTACHED_FILES", "attachments": [att_img, att_txt]},
        ]
        sys_att, convo_att, att_meta = gc.build_prompt("gpt", cfg, panel, att_history, "reply", chat_id=cid)
        self.assertEqual(convo_att.count("CHECK_ATTACHED_FILES"), 1)
        self.assertIn("ATTACHED_BODY_SENTINEL", convo_att)
        self.assertIn("Files the user attached", sys_att)
        self.assertEqual(len(att_meta["images"]), 1)
        self.assertEqual(len(att_meta["dirs"]), 1)
        latest_att_req = re.search(r"Actual latest user request[^\n]*\nBEGIN (DATA-[0-9a-f]{32})\n(.*?)\nEND \1", convo_att, re.S)
        self.assertIsNotNone(latest_att_req)
        self.assertEqual(latest_att_req.group(2), "CHECK_ATTACHED_FILES")
        self.assertNotIn("ATTACHED_BODY_SENTINEL", latest_att_req.group(2))

    def test_no_hardcoded_omar_and_steering_retired(self):
        gc = self.gc
        self.assertEqual(
            gc.brief_lines("Ship B2", "ignored steering"),
            "Current goal (guidance only, the user can change direction anytime): Ship B2",
        )
        self.assertEqual(
            gc.brief_lines("Ship B2", "ignored steering", user_name="Alice"),
            "Current goal (guidance only, Alice can change direction anytime): Ship B2",
        )
        self.assertEqual(gc.brief_lines("", "only steering"), "")

        cfg = dict(gc.DEFAULT_CONFIG, user_name="", style="concise", memory_on=False)
        panel = dict(gc.DEFAULT_PANEL)
        history = [{"seq": 1, "role": "user", "kind": "msg", "text": "Hello"}]
        system, convo, _ = gc.build_prompt(
            "gpt", cfg, panel, history, "reply",
            chat_id="thread-neutral", goal="Ship B2", steering="orphan steering",
        )
        self.assertNotIn("Omar", system)
        self.assertNotIn("Omar", convo)
        self.assertNotIn("orphan steering", system)
        self.assertNotIn("orphan steering", convo)
        self.assertNotIn("Current steering", system)
        self.assertNotIn("Current steering", convo)
        self.assertIn("the user", system)
        self.assertIn("Current goal (guidance only, the user can change direction anytime): Ship B2", convo)

        prompts_src = (REPO_ROOT / "aigc" / "chat" / "prompts.py").read_text(encoding="utf-8")
        self.assertNotIn("Omar", prompts_src)


if __name__ == "__main__":
    unittest.main()

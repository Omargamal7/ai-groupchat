"""Final-output saving: exact section extraction, label stripping, word-level diff, no-overwrite saves."""
import tempfile
import unittest
from pathlib import Path

from aigc.chat import final_output as fo

REPLY = """Verified against the page:
- ACCEPT the auditor's fix on L2.
=== TRANSCRIPTION ===

L1: أ هاتِ من الفِقْرة:
L2: ١ جميع الزهور جميلة مهما اختلفَتْ. ( )
L3: تَبَايَنَ الذَّوْقُ *** لَوْلَا اخْتِلَافُهُمُ

=== UNCERTAIN ===
NONE
=== CHANGES ===
L2 found by the auditor.
"""


class ExtractSectionTests(unittest.TestCase):
    def test_extracts_only_the_named_section_and_strips_labels(self):
        lines = fo.extract_section(REPLY, "TRANSCRIPTION")
        self.assertEqual(len(lines), 3)
        self.assertEqual(fo.strip_line_labels(lines), [
            "أ هاتِ من الفِقْرة:",
            "١ جميع الزهور جميلة مهما اختلفَتْ. ( )",
            "تَبَايَنَ الذَّوْقُ *** لَوْلَا اخْتِلَافُهُمُ",
        ])
        self.assertEqual(fo.extract_section(REPLY, "uncertain"), ["NONE"])

    def test_missing_or_empty_section_is_none(self):
        self.assertIsNone(fo.extract_section(REPLY, "DRAFT"))
        self.assertIsNone(fo.extract_section("=== TRANSCRIPTION ===\n\n=== UNCERTAIN ===\nNONE", "TRANSCRIPTION"))
        self.assertIsNone(fo.extract_section("", "TRANSCRIPTION"))
        # An inline mention is not a header.
        self.assertIsNone(fo.extract_section("I will write the === TRANSCRIPTION === next.", "TRANSCRIPTION"))

    def test_bold_header_and_code_fence_are_tolerated(self):
        text = "**=== TRANSCRIPTION ===**\n```\nL1: سطر\n```\n=== CHANGES ===\nnone"
        self.assertEqual(fo.extract_section(text, "TRANSCRIPTION"), ["L1: سطر"])


class LineChangesTests(unittest.TestCase):
    def test_reports_changed_words_with_final_line_numbers(self):
        draft = ["أ هاتِ من الفِقْرة:", "١ جميع الزهور جميلة مهما اختلَفَتْ. ( )"]
        final = ["أ هاتِ من الفِقْرة:", "١ جميع الزهور جميلة مهما اختلفَتْ. ( )"]
        self.assertEqual(fo.line_changes(draft, final), ["L2: اختلَفَتْ. → اختلفَتْ."])
        self.assertEqual(fo.line_changes(final, final), [])

    def test_same_marks_in_another_storage_order_are_not_a_change(self):
        shadda_then_fatha = "\u0639\u064e\u0644\u0651\u064e\u0645\u064e"   # lam + shadda + fatha
        fatha_then_shadda = "\u0639\u064e\u0644\u064e\u0651\u0645\u064e"   # lam + fatha + shadda
        self.assertNotEqual(shadda_then_fatha, fatha_then_shadda)
        self.assertEqual(fo.line_changes([shadda_then_fatha], [fatha_then_shadda]), [])

    def test_added_and_dropped_lines(self):
        self.assertEqual(fo.line_changes(["a", "b"], ["a", "b", "c"]), ["L3: added line"])
        self.assertEqual(fo.line_changes(["a", "b", "c"], ["a", "c"]), ["L2: draft line 2 dropped"])


class SaveAndSettingsTests(unittest.TestCase):
    def test_save_never_overwrites_a_different_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "Downloads"
            p1, w1 = fo.save_lines(folder, "page28", ["سطر ١", "سطر ٢"])
            self.assertTrue(w1)
            self.assertEqual(p1.read_text("utf-8"), "سطر ١\nسطر ٢\n")
            p2, w2 = fo.save_lines(folder, "page28", ["سطر ١", "سطر ٢"])
            self.assertEqual((p2, w2), (p1, False))           # identical: reuse, no new file
            p3, w3 = fo.save_lines(folder, "page28", ["سطر آخر"])
            self.assertTrue(w3)
            self.assertEqual(p3.name, "page28-2.md")
            self.assertEqual(p1.read_text("utf-8"), "سطر ١\nسطر ٢\n")   # first file untouched

    def test_clean_save_final_and_safe_stem(self):
        self.assertEqual(fo.clean_save_final({"seat": "not-a-seat", "section": "X"}), {})
        self.assertEqual(fo.clean_save_final({"seat": "seat-gemini-ar-final"}), {})
        self.assertEqual(
            fo.clean_save_final({"seat": "seat-gemini-ar-final", "section": "transcription!",
                                 "draft_seat": "seat-gpt-ar-copyist", "draft_section": "draft"}),
            {"seat": "seat-gemini-ar-final", "section": "TRANSCRIPTION", "dir": "~/Downloads",
             "draft_seat": "seat-gpt-ar-copyist", "draft_section": "DRAFT"},
        )
        self.assertEqual(fo.safe_stem("arabic-ocr-challenge-p28.png"), "arabic-ocr-challenge-p28")
        self.assertEqual(fo.safe_stem("../a/b?c*.png"), "b-c")
        self.assertEqual(fo.safe_stem(""), "transcription")


class RoundDecisionTests(unittest.TestCase):
    def test_parse_next_reads_the_last_next_line_only(self):
        self.assertEqual(fo.parse_next("text\nNEXT: DONE"), "DONE")
        self.assertEqual(fo.parse_next("**NEXT: ANOTHER ROUND**"), "ANOTHER ROUND")
        self.assertEqual(fo.parse_next("NEXT: ANOTHER ROUND\nwait, rechecked\nnext: done"), "DONE")
        self.assertEqual(fo.parse_next("I will write NEXT: DONE at the end"), "")   # not a line of its own
        self.assertEqual(fo.parse_next(""), "")

    def test_repeat_until_is_capped_and_validated(self):
        self.assertEqual(fo.clean_repeat_until({"seat": "seat-claude-ar-judge", "max_extra_rounds": 2}),
                         {"seat": "seat-claude-ar-judge", "max_extra_rounds": 2})
        self.assertEqual(fo.clean_repeat_until({"seat": "seat-claude-ar-judge", "max_extra_rounds": 99}),
                         {"seat": "seat-claude-ar-judge", "max_extra_rounds": fo.MAX_EXTRA_ROUNDS})
        self.assertEqual(fo.clean_repeat_until({"seat": "seat-claude-ar-judge", "max_extra_rounds": 0}), {})
        self.assertEqual(fo.clean_repeat_until({"seat": "nobody", "max_extra_rounds": 2}), {})
        self.assertEqual(fo.clean_repeat_until({"seat": "seat-claude-ar-judge", "max_extra_rounds": "x"}), {})

    def test_next_line_is_never_part_of_the_saved_text(self):
        self.assertEqual(fo.extract_section("=== TRANSCRIPTION ===\nL1: سطر\nNEXT: DONE", "TRANSCRIPTION"),
                         ["L1: سطر"])


if __name__ == "__main__":
    unittest.main()

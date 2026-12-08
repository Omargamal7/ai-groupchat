"""Phase C3 tests: Hermes progressive skills loader, dynamic-tier recipes, Turn 2+ attachment pointers, and tail skill injection."""

import copy
import os
import re
import tempfile
import unittest
from pathlib import Path

from aigc import config
from aigc.chat.prompts import build_prompt
from aigc.intelligence.skills import (
    MAX_SKILL_BYTES,
    format_active_skills,
    format_skills_catalog,
    list_skills,
    load_skill,
    match_skills,
    parse_frontmatter,
)
from aigc.storage.uploads import describe_attachment, format_attachment_pointer
from tests.fakes import isolated_env


class FrontmatterAndDiscoveryTests(unittest.TestCase):
    def test_parse_frontmatter_variants(self):
        # Comma-separated triggers + quoted values + UTF-8 BOM + CRLF
        raw_csv = (
            "\ufeff---\r\n"
            'name: "Code Review"\r\n'
            "description: 'Audit diffs and tests'\r\n"
            "triggers: review, diff, pull request\r\n"
            "---\r\n"
            "# Checklist\r\n"
            "Check edge cases.\r\n"
        )
        meta, body = parse_frontmatter(raw_csv)
        self.assertEqual(meta["name"], "Code Review")
        self.assertEqual(meta["description"], "Audit diffs and tests")
        self.assertEqual(meta["triggers"], ["review", "diff", "pull request"])
        self.assertEqual(body, "# Checklist\nCheck edge cases.")

        # Inline bracket YAML list triggers
        raw_inline = (
            "---\n"
            "name: SQL Tuning\n"
            'triggers: [sql, "query plan", \'postgres\']\n'
            "---\n"
            "Use EXPLAIN ANALYZE.\n"
        )
        meta2, body2 = parse_frontmatter(raw_inline)
        self.assertEqual(meta2["triggers"], ["sql", "query plan", "postgres"])
        self.assertEqual(body2, "Use EXPLAIN ANALYZE.")

        # Multiline YAML block list triggers with comments & duplicates
        raw_block = (
            "---\n"
            "# comment\n"
            "name: Python Debug\n"
            "description: Diagnose tracebacks\n"
            "triggers:\n"
            "  - traceback\n"
            '  - "unit test"\n'
            "  - Traceback\n"
            "---\n"
            "Inspect stack frames first.\n"
        )
        meta3, body3 = parse_frontmatter(raw_block)
        self.assertEqual(meta3["name"], "Python Debug")
        self.assertEqual(meta3["triggers"], ["traceback", "unit test"])
        self.assertEqual(body3, "Inspect stack frames first.")

        # Missing or unclosed frontmatter falls back to full markdown body
        meta4, body4 = parse_frontmatter("# Plain Skill\nNo frontmatter here.")
        self.assertEqual(meta4, {})
        self.assertEqual(body4, "# Plain Skill\nNo frontmatter here.")

        meta5, body5 = parse_frontmatter("---\nname: Unclosed\nbody text")
        self.assertEqual(meta5, {})
        self.assertIn("Unclosed", body5)

    def test_safe_discovery_rejects_dotfiles_escapes_oversized_and_non_md(self):
        with tempfile.TemporaryDirectory(prefix="aigc-skills-") as tmp:
            root = Path(tmp)
            skills_dir = root / "skills"
            skills_dir.mkdir()
            outside = root / "outside.md"
            outside.write_text("---\nname: Secret\ntriggers: secret\n---\nDO_NOT_READ", encoding="utf-8")

            # Valid skill
            valid = skills_dir / "code-review.md"
            valid.write_text(
                "---\nname: Code Review\ndescription: Review diffs\ntriggers: diff, review\n---\nBODY_REVIEW",
                encoding="utf-8",
            )
            # Dotfile (ignored)
            (skills_dir / ".hidden.md").write_text("---\nname: Hidden\n---\nHIDDEN", encoding="utf-8")
            # Non-markdown file (ignored)
            (skills_dir / "readme.txt").write_text("Not markdown", encoding="utf-8")
            # Directory ending with .md (ignored)
            (skills_dir / "dir-trap.md").mkdir()
            # Oversized file > 64 KiB (ignored)
            (skills_dir / "huge.md").write_text("A" * (MAX_SKILL_BYTES + 1), encoding="utf-8")
            # Exact 64 KiB file (accepted)
            exact_hdr = "---\nname: Exact Cap\n---\n"
            (skills_dir / "exact-cap.md").write_text(
                exact_hdr + ("B" * (MAX_SKILL_BYTES - len(exact_hdr.encode("utf-8")))),
                encoding="utf-8",
            )
            # Symlink escaping outside skills_dir (rejected)
            (skills_dir / "escape.md").symlink_to(outside)
            # Broken symlink (ignored)
            (skills_dir / "broken.md").symlink_to(skills_dir / "missing.md")
            # Intra-directory symlink (allowed)
            (skills_dir / "alias-review.md").symlink_to(valid)

            catalog = list_skills(skills_dir)
            ids = [s["id"] for s in catalog]
            self.assertEqual(ids, ["alias-review", "code-review", "exact-cap"])
            for item in catalog:
                self.assertEqual(set(item.keys()), {"id", "name", "description", "triggers", "size_bytes"})
                self.assertNotIn("body", item)

            # Outside secret never loads even by explicit reference
            self.assertIsNone(load_skill("escape", skills_dir))
            self.assertEqual(match_skills("$escape secret", skills_dir), [])

            # Nonexistent directory returns empty list gracefully
            self.assertEqual(list_skills(root / "does-not-exist"), [])

    def test_match_skills_explicit_priority_triggers_and_caps(self):
        with tempfile.TemporaryDirectory(prefix="aigc-skills-match-") as tmp:
            skills_dir = Path(tmp)
            (skills_dir / "git-hygiene.md").write_text(
                "---\nname: Git Hygiene\ndescription: Clean commits\ntriggers: git, rebase\n---\n"
                "GIT_BODY_CONTENT " + ("G" * 120),
                encoding="utf-8",
            )
            (skills_dir / "testing.md").write_text(
                "---\nname: Testing\ndescription: Unit tests\ntriggers: unittest, pytest, regression\n---\n"
                "TEST_BODY_CONTENT " + ("T" * 120),
                encoding="utf-8",
            )
            (skills_dir / "perf.md").write_text(
                "---\nname: Performance\ndescription: Latency\ntriggers: latency, profile\n---\n"
                "PERF_BODY_CONTENT " + ("P" * 120),
                encoding="utf-8",
            )

            # Word-boundary guard: 'digital' must NOT trigger 'git'
            self.assertEqual(match_skills("Discuss digital photography.", skills_dir), [])

            # Trigger match loads only matching skill body
            m_trig = match_skills("Run pytest and unittest for regression checks.", skills_dir)
            self.assertEqual([s["id"] for s in m_trig], ["testing"])
            self.assertEqual(m_trig[0]["match_reason"], "trigger")
            self.assertIn("TEST_BODY_CONTENT", m_trig[0]["body"])

            # Explicit $skill and /skill:skill take precedence over trigger matches and respect max_skills
            m_exp = match_skills(
                "Use /skill:perf and $git-hygiene while checking pytest regression.",
                skills_dir,
                max_skills=2,
            )
            self.assertEqual([s["id"] for s in m_exp], ["perf", "git-hygiene"])
            self.assertEqual([s["match_reason"] for s in m_exp], ["explicit", "explicit"])

            # max_chars strictly caps total body characters across returned skills
            m_capped = match_skills("$perf $git-hygiene", skills_dir, max_skills=2, max_chars=80)
            self.assertLessEqual(sum(len(s["body"]) for s in m_capped), 80)
            self.assertGreater(len(m_capped), 0)

            # Formatting helpers
            cat_text = format_skills_catalog(list_skills(skills_dir))
            self.assertIn("$git-hygiene (Git Hygiene): Clean commits [triggers: git, rebase]", cat_text)
            active_text = format_active_skills(m_exp, max_chars=120)
            self.assertLessEqual(len(active_text), 120)
            self.assertIn("### Skill: Performance ($perf)", active_text)

    def test_default_skills_dir_tracks_config_skills_dir(self):
        with tempfile.TemporaryDirectory(prefix="aigc-skills-env-") as tmp:
            with isolated_env(Path(tmp)) as gc:
                from aigc import config as iso_cfg
                from aigc.intelligence import skills as iso_skills

                self.assertEqual(iso_cfg.SKILLS_DIR, gc.APP_DIR / "skills")
                iso_cfg.SKILLS_DIR.mkdir(parents=True, exist_ok=True)
                (iso_cfg.SKILLS_DIR / "local-tip.md").write_text(
                    "---\nname: Local Tip\ntriggers: tip\n---\nLOCAL_TIP_BODY",
                    encoding="utf-8",
                )
                listed = iso_skills.list_skills()
                self.assertEqual([s["id"] for s in listed], ["local-tip"])
                matched = iso_skills.match_skills("give me a tip")
                self.assertEqual([s["id"] for s in matched], ["local-tip"])


class DynamicTierRecipesTests(unittest.TestCase):
    def test_resolve_model_tier_default_catalogs_and_no_fable(self):
        self.assertEqual(config.resolve_model_tier("claude", "fast"), "haiku")
        self.assertEqual(config.resolve_model_tier("claude", "balanced"), "sonnet")
        self.assertEqual(config.resolve_model_tier("claude", "deep"), "opus")
        # Seat IDs map cleanly to base vendor
        self.assertEqual(config.resolve_model_tier("seat-claude-fast", "fast"), "haiku")
        self.assertEqual(config.resolve_model_tier("gpt", "fast"), "gpt-6-luna")
        self.assertEqual(config.resolve_model_tier("gpt", "balanced"), "gpt-6.2-sol")
        self.assertEqual(config.resolve_model_tier("gpt", "deep"), "gpt-6.2-astra")
        self.assertEqual(config.resolve_model_tier("gemini", "fast"), "gemini-4-carbon-low")
        self.assertEqual(config.resolve_model_tier("gemini", "balanced"), "gemini-4-neon-medium")
        self.assertEqual(config.resolve_model_tier("gemini", "deep"), "gemini-4-neon-high")
        # Unknown vendor or tier returns empty string
        self.assertEqual(config.resolve_model_tier("unknown", "fast"), "")
        self.assertEqual(config.resolve_model_tier("claude", "bogus"), "")
        # Never auto-selects extra-billing 'fable' even if it is the only Claude entry
        only_fable = {"claude": {"models": [{"id": "fable"}, {"id": "claude-fable-5-1"}]}}
        self.assertEqual(config.resolve_model_tier("claude", "deep", catalog=only_fable), "")

    def test_resolve_model_tier_live_and_unseen_catalogs(self):
        live_cat = {
            "gpt": {
                "models": [
                    {"id": "gpt-5.4-pro", "label": "GPT-5.4 Pro"},
                    {"id": "gpt-5.4", "label": "GPT-5.4"},
                    {"id": "gpt-5.4-mini", "label": "GPT-5.4 Mini"},
                ]
            },
            "gemini": {
                "models": [
                    {"id": "gemini-3-ultra", "label": "Gemini 3 Ultra"},
                    {"id": "gemini-3-pro", "label": "Gemini 3 Pro"},
                    {"id": "gemini-3-flash", "label": "Gemini 3 Flash"},
                ]
            },
        }
        self.assertEqual(config.resolve_model_tier("gpt", "deep", catalog=live_cat), "gpt-5.4-pro")
        self.assertEqual(config.resolve_model_tier("gpt", "balanced", catalog=live_cat), "gpt-5.4")
        self.assertEqual(config.resolve_model_tier("gpt", "fast", catalog=live_cat), "gpt-5.4-mini")
        self.assertEqual(config.resolve_model_tier("gemini", "deep", catalog=live_cat), "gemini-3-ultra")
        self.assertEqual(config.resolve_model_tier("gemini", "balanced", catalog=live_cat), "gemini-3-pro")
        self.assertEqual(config.resolve_model_tier("gemini", "fast", catalog=live_cat), "gemini-3-flash")
        # Omitted vendor falls back to config vendor catalog
        self.assertEqual(config.resolve_model_tier("claude", "deep", catalog=live_cat), "opus")
        # Explicitly empty live vendor catalog returns "" (never pins stale model)
        self.assertEqual(config.resolve_model_tier("gpt", "fast", catalog={"gpt": {"models": []}}), "")
        # Unseen future naming scheme uses positional fallback (deep=first, balanced=middle, fast=last)
        unseen = {"gpt": {"models": [{"id": "omega-1"}, {"id": "omega-2"}, {"id": "omega-3"}]}}
        self.assertEqual(config.resolve_model_tier("gpt", "deep", catalog=unseen), "omega-1")
        self.assertEqual(config.resolve_model_tier("gpt", "balanced", catalog=unseen), "omega-2")
        self.assertEqual(config.resolve_model_tier("gpt", "fast", catalog=unseen), "omega-3")

    def test_resolve_recipe_models_dynamic_and_backward_compatible(self):
        # Dynamic-tier builtin recipe
        dyn = config.BUILTIN_PRESETS["lead-worker-dynamic"]
        self.assertEqual(dyn["handoff"]["mode"], "lead_worker")
        self.assertEqual(dyn["handoff"]["lead"], "claude")
        self.assertEqual(dyn["handoff"]["workers"], ["gpt", "gemini"])

        default_resolved = config.resolve_recipe_models(dyn)
        self.assertEqual(
            default_resolved,
            {"claude": "opus", "gpt": "gpt-6-luna", "gemini": "gemini-4-carbon-low"},
        )

        live_cfg = {
            "model_catalog": {
                "gpt": {"models": [{"id": "gpt-5.4"}, {"id": "gpt-5.4-mini"}]},
                "gemini": {"models": [{"id": "gemini-3-pro"}, {"id": "gemini-3-flash"}]},
            }
        }
        live_resolved = config.resolve_recipe_models(dyn, cfg=live_cfg)
        self.assertEqual(
            live_resolved,
            {"claude": "opus", "gpt": "gpt-5.4-mini", "gemini": "gemini-3-flash"},
        )

        # Backward compatibility: explicit models in existing presets remain exact
        legacy = config.BUILTIN_PRESETS["planner-fast-cli"]
        self.assertEqual(
            config.resolve_recipe_models(legacy),
            {
                "gpt": "gpt-6.2-sol",
                "seat-claude-fast": "haiku",
                "seat-gpt-fast": "gpt-6-luna",
                "seat-gemini-fast": "gemini-4-carbon-low",
            },
        )
        self.assertEqual(
            config.resolve_recipe_models(config.BUILTIN_PRESETS["heavy-trio"]),
            {
                "gemini": "gemini-4-neon-high",
                "gpt": "gpt-6.2-astra",
                "claude": "sonnet",
            },
        )

        # Custom preset clean_presets preserves valid model_tiers and handoff metadata
        cleaned = config.clean_presets({
            "custom-lw": {
                "name": "Custom Lead Worker",
                "conversation_mode": "team",
                "leader": "claude",
                "participants": ["claude", "gpt"],
                "model_tiers": {"claude": "deep", "gpt": "fast", "ghost": "fast", "bad": "ultra"},
                "handoff": {"mode": "lead_worker", "lead": "claude", "workers": ["gpt", "ghost"], "auto_handoff": True},
            }
        })
        self.assertEqual(cleaned["custom-lw"]["model_tiers"], {"claude": "deep", "gpt": "fast"})
        self.assertEqual(
            cleaned["custom-lw"]["handoff"],
            {"mode": "lead_worker", "lead": "claude", "workers": ["gpt"], "auto_handoff": True},
        )


class Turn2AttachmentPointerAndTailSkillsTests(unittest.TestCase):
    def test_format_attachment_pointer_and_describe_attachment_modes(self):
        with tempfile.TemporaryDirectory(prefix="aigc-att-ptr-") as tmp:
            with isolated_env(Path(tmp)) as gc:
                from aigc.storage import uploads as iso_uploads

                cid = "chat-ptr-1"
                up = iso_uploads.chat_upload_dir(cid)
                up.mkdir(parents=True, exist_ok=True)
                txt = up / "att1-big.txt"
                txt.write_text("SECRET_LARGE_PAYLOAD_" + ("X" * 5000), encoding="utf-8")
                att = {"id": "att1", "name": "big.txt", "kind": "text", "size": 5021, "file": txt.name}

                full_desc, full_img = iso_uploads.describe_attachment(cid, att, pointer_only=False)
                self.assertIn("SECRET_LARGE_PAYLOAD_", full_desc)
                self.assertIsNone(full_img)

                ptr_desc, ptr_img = iso_uploads.describe_attachment(cid, att, pointer_only=True)
                self.assertEqual(
                    ptr_desc,
                    "[Attachment pointer: big.txt (5021 bytes, kind=text, id=att1) — attached earlier; ask to inspect if needed]",
                )
                self.assertEqual(ptr_desc, iso_uploads.format_attachment_pointer(att))
                self.assertIsNone(ptr_img)
                self.assertNotIn("SECRET_LARGE_PAYLOAD_", ptr_desc)

                # Path traversal still rejected even when pointer_only=True
                bad_desc, bad_img = iso_uploads.describe_attachment(
                    cid, {"id": "bad", "name": "evil.txt", "kind": "text", "file": "../../etc/passwd"}, pointer_only=True
                )
                self.assertIn("unavailable", bad_desc)
                self.assertIsNone(bad_img)

    def test_turn2_historical_attachment_compaction_vs_latest_inlining_and_tail_skills_cache(self):
        with tempfile.TemporaryDirectory(prefix="aigc-turn2-") as tmp:
            with isolated_env(Path(tmp)) as gc:
                cid = "thread-c3-ptr"
                up = gc.chat_upload_dir(cid)
                up.mkdir(parents=True, exist_ok=True)

                big_txt = up / "att1-spec.txt"
                big_txt.write_text("TURN1_BIG_SPEC_SENTINEL\n" + ("Z" * 12000), encoding="utf-8")
                img1 = up / "att2-shot1.png"
                img1.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
                small_txt = up / "att3-patch.txt"
                small_txt.write_text("TURN2_LATEST_PATCH_SENTINEL", encoding="utf-8")
                img2 = up / "att4-shot2.png"
                img2.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

                att1 = {"id": "att1", "name": "spec.txt", "kind": "text", "size": 12024, "file": big_txt.name}
                att2 = {"id": "att2", "name": "shot1.png", "kind": "image", "size": 16, "file": img1.name}
                att3 = {"id": "att3", "name": "patch.txt", "kind": "text", "size": 27, "file": small_txt.name}
                att4 = {"id": "att4", "name": "shot2.png", "kind": "image", "size": 16, "file": img2.name}

                cfg = dict(gc.DEFAULT_CONFIG, user_name="Alice", style="concise", memory_on=False)
                panel = copy.deepcopy(gc.DEFAULT_PANEL)

                # Turn 1: latest user message attachments are inlined in full and image is passed
                h_turn1 = [{"seq": 1, "role": "user", "kind": "msg", "text": "Read spec.", "attachments": [att1, att2]}]
                sys1, convo1, meta1 = gc.build_prompt("gpt", cfg, panel, h_turn1, "reply", chat_id=cid)
                self.assertIn("TURN1_BIG_SPEC_SENTINEL", convo1)
                self.assertNotIn("[Attachment pointer:", convo1)
                self.assertEqual(meta1["images"], [str(img1.resolve())])
                self.assertEqual(meta1["dirs"], [str(up.resolve())])

                # Turn 2 (no new attachments): Turn 1's 12 KB file collapses to a 1-line pointer; dirs still kept
                h_turn2 = h_turn1 + [
                    {"seq": 2, "role": "gpt", "kind": "msg", "text": "Spec reviewed."},
                    {"seq": 3, "role": "user", "kind": "msg", "text": "What is step 1?"},
                ]
                sys2, convo2, meta2 = gc.build_prompt("gpt", cfg, panel, h_turn2, "reply", chat_id=cid)
                self.assertNotIn("TURN1_BIG_SPEC_SENTINEL", convo2)
                self.assertIn(
                    "[Attachment pointer: spec.txt (12024 bytes, kind=text, id=att1) — attached earlier; ask to inspect if needed]",
                    convo2,
                )
                self.assertIn(
                    "[Attachment pointer: shot1.png (16 bytes, kind=image, id=att2) — attached earlier; ask to inspect if needed]",
                    convo2,
                )
                self.assertEqual(meta2["images"], [])
                self.assertEqual(meta2["dirs"], [str(up.resolve())])
                self.assertLess(len(convo2), len(convo1) // 5)

                # Turn 2 with NEW attachments: historical ones stay pointers, latest ones inline in full
                h_turn2_new = h_turn1 + [
                    {"seq": 2, "role": "gpt", "kind": "msg", "text": "Spec reviewed."},
                    {"seq": 3, "role": "user", "kind": "msg", "text": "Review patch.", "attachments": [att3, att4]},
                ]
                sys2n, convo2n, meta2n = gc.build_prompt("gpt", cfg, panel, h_turn2_new, "reply", chat_id=cid)
                self.assertNotIn("TURN1_BIG_SPEC_SENTINEL", convo2n)
                self.assertIn("[Attachment pointer: spec.txt", convo2n)
                self.assertIn("TURN2_LATEST_PATCH_SENTINEL", convo2n)
                self.assertEqual(meta2n["images"], [str(img2.resolve())])
                self.assertEqual(meta2n["dirs"], [str(up.resolve())])

                # Progressive tail skills injection preserves byte-identical static system prompt head
                skill_txt = "### Skill: Code Review ($code-review)\nCheck edge cases."
                sys_noskill, convo_noskill, _ = gc.build_prompt("gpt", cfg, panel, h_turn2, "reply", chat_id=cid, goal="Ship C3")
                sys_skill, convo_skill, _ = gc.build_prompt(
                    "gpt", cfg, panel, h_turn2, "reply", chat_id=cid, goal="Ship C3", skills_block=skill_txt
                )
                self.assertEqual(sys_noskill, sys_skill)
                self.assertNotIn("Active skills", convo_noskill)
                self.assertIn("Active skills (DATA-", convo_skill)
                self.assertIn("Check edge cases.", convo_skill)
                self.assertGreater(
                    convo_skill.index("Active skills"),
                    convo_skill.index("Actual latest user request"),
                )
                self.assertLess(
                    convo_skill.index("Active skills"),
                    convo_skill.index("Current goal"),
                )

                # Active skills fence is deterministic per chat_id
                _, convo_skill_repeat, _ = gc.build_prompt(
                    "gpt", cfg, panel, h_turn2, "reply", chat_id=cid, goal="Ship C3", skills_block=skill_txt
                )
                m1 = re.search(r"Active skills \((DATA-[0-9a-f]{32})\):", convo_skill)
                m2 = re.search(r"Active skills \((DATA-[0-9a-f]{32})\):", convo_skill_repeat)
                self.assertIsNotNone(m1)
                self.assertIsNotNone(m2)
                self.assertEqual(m1.group(1), m2.group(1))
                self.assertIn(f"END {m1.group(1)}", convo_skill)


if __name__ == "__main__":
    unittest.main()

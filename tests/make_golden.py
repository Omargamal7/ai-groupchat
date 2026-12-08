#!/usr/bin/env python3
"""Deterministic golden fixture generator for prompt construction and INDEX_HTML."""

import copy
import hashlib
import json
import re
import tempfile
from pathlib import Path

from tests.fakes import isolated_env

GOLDEN_PATH = Path(__file__).resolve().parent / "golden" / "prompts.json"


def _normalize(value, replacements):
    if isinstance(value, str):
        out = value
        for src, dst in replacements:
            if src:
                out = out.replace(src, dst)
        return re.sub(r"DATA-[0-9a-f]{32}", "DATA-<NONCE>", out)
    if isinstance(value, list):
        return [_normalize(v, replacements) for v in value]
    if isinstance(value, dict):
        return {k: _normalize(v, replacements) for k, v in value.items()}
    return value


def collect_golden_data():
    """Build deterministic golden outputs inside an isolated temporary directory."""
    with tempfile.TemporaryDirectory(prefix="aigc-golden-") as tmp:
        tmp_path = Path(tmp)
        cwd = tmp_path / "workspace"
        cwd.mkdir(parents=True, exist_ok=True)
        (cwd / "src.py").write_text("print('hello')\n", encoding="utf-8")

        with isolated_env(tmp_path) as gc:
            app_dir_str = str(gc.APP_DIR)
            app_dir_res = str(gc.APP_DIR.resolve())
            cwd_str = str(cwd)
            cwd_res = str(cwd.resolve())
            replacements = sorted(
                [
                    (app_dir_res, "<APP_DIR>"),
                    (app_dir_str, "<APP_DIR>"),
                    (cwd_res, "<CWD>"),
                    (cwd_str, "<CWD>"),
                ],
                key=lambda x: len(x[0]),
                reverse=True,
            )

            html_bytes = gc.INDEX_HTML.encode("utf-8")
            index_info = {
                "sha256": hashlib.sha256(html_bytes).hexdigest(),
                "byte_length": len(html_bytes),
            }

            chat_id = "20260101-120000-abcdef"
            up_dir = gc.chat_upload_dir(chat_id)
            up_dir.mkdir(parents=True, exist_ok=True)

            # Deterministic attachment fixtures (image, text, cached .txt PDF)
            img_file = up_dir / "att111-diagram.png"
            img_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            txt_file = up_dir / "att222-notes.txt"
            txt_file.write_text("Line 1: alpha\nLine 2: beta\n", encoding="utf-8")
            pdf_file = up_dir / "att333-report.pdf"
            pdf_file.write_bytes(b"%PDF-1.4\n%fake\n")
            (up_dir / "att333-report.pdf.txt").write_text("Cached PDF page 1\nSummary figure: 42", encoding="utf-8")

            att_img = {"id": "att111", "name": "diagram.png", "kind": "image", "mime": "image/png", "size": 16, "file": img_file.name}
            att_txt = {"id": "att222", "name": "notes.txt", "kind": "text", "mime": "text/plain; charset=utf-8", "size": 28, "file": txt_file.name}
            att_pdf = {"id": "att333", "name": "report.pdf", "kind": "pdf", "mime": "application/pdf", "size": 15, "file": pdf_file.name}

            gc.MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
            gc.MEMORY_PATH.write_text(
                "General preference: concise answers.\n\n"
                "## ALWAYS\n"
                "Primary OS: Android Termux.\n\n"
                "## KIDS\n"
                "Murad is in grade 5; Gamal is in grade 3.\n",
                encoding="utf-8",
            )

            base_cfg = copy.deepcopy(gc.DEFAULT_CONFIG)
            base_cfg["user_name"] = "Omar"
            base_cfg["style"] = "concise"
            base_cfg["history_chars"] = 16000
            base_cfg["memory_on"] = True

            def make_panel(mode="normal", full=False, workdir=""):
                p = copy.deepcopy(gc.DEFAULT_PANEL)
                p["full"] = full
                p["workdir"] = workdir
                for a in gc.AGENT_IDS:
                    p["agents"][a]["mode"] = mode
                return p

            basic_history = [
                {"seq": 1, "role": "user", "kind": "msg", "text": "How should we structure the module?"},
                {"seq": 2, "role": "gpt", "kind": "msg", "text": "Start with clean dataclasses."},
                {"seq": 3, "role": "gemini", "kind": "msg", "text": "Keep adapters isolated from core."},
            ]

            cases = {}

            def record_case(name, aid, cfg, panel, history, kind, case_cwd=None, cid=None, memo=None, goal="", steering="", kids="auto", skills_block=""):
                gc.MEM_STATE["kids"] = kids
                try:
                    system, convo, att = gc.build_prompt(
                        aid, cfg, panel, history, kind,
                        cwd=case_cwd, chat_id=cid, memo=memo, goal=goal, steering=steering,
                        skills_block=skills_block,
                    )
                finally:
                    gc.MEM_STATE["kids"] = "auto"
                cases[name] = _normalize(
                    {"system": system, "convo": convo, "att": att},
                    replacements,
                )

            # 1. Provider x mode x full x kind matrix + goal/steering
            record_case(
                "gpt_normal_readonly_reply",
                "gpt", base_cfg, make_panel("normal", False),
                basic_history, "reply",
                case_cwd=gc.WORK_DIR,
                goal="Build v1.8 kernel",
                steering="Be direct and skip fluff",
            )
            record_case(
                "gemini_cli_readonly_reply",
                "gemini", base_cfg, make_panel("cli", False, workdir=cwd_str),
                basic_history, "reply",
                case_cwd=cwd,
                goal="Inspect repo layout",
            )
            record_case(
                "claude_normal_full_discuss",
                "claude", base_cfg, make_panel("normal", True, workdir=cwd_str),
                basic_history, "discuss",
                case_cwd=cwd,
                steering="Focus on blockers only",
            )
            record_case(
                "claude_summary",
                "claude", base_cfg, make_panel("normal", False),
                basic_history, "summary",
                case_cwd=gc.WORK_DIR,
            )

            # 2. Attachments (image, text, cached .txt PDF) for GPT vs Gemini/Claude
            att_history = [
                {
                    "seq": 1,
                    "role": "user",
                    "kind": "msg",
                    "text": "Review these attached files.",
                    "attachments": [att_img, att_txt, att_pdf],
                },
            ]
            record_case(
                "gpt_cli_attachments_all",
                "gpt", base_cfg, make_panel("cli", False, workdir=cwd_str),
                att_history, "reply",
                case_cwd=cwd, cid=chat_id,
            )
            record_case(
                "gemini_normal_attachments_all",
                "gemini", base_cfg, make_panel("normal", False),
                att_history, "reply",
                case_cwd=gc.WORK_DIR, cid=chat_id,
            )
            record_case(
                "claude_cli_attachments_all",
                "claude", base_cfg, make_panel("cli", False, workdir=cwd_str),
                att_history, "reply",
                case_cwd=cwd, cid=chat_id,
            )

            # 3. Memory gating (ALWAYS / KIDS / MEM_STATE)
            kids_history = [
                {"seq": 1, "role": "user", "kind": "msg", "text": "Need a homework schedule for Murad."},
            ]
            plain_history = [
                {"seq": 1, "role": "user", "kind": "msg", "text": "Explain TCP congestion control."},
            ]
            record_case(
                "memory_kids_auto_trigger",
                "gpt", base_cfg, make_panel("normal", False),
                kids_history, "reply", case_cwd=gc.WORK_DIR, kids="auto",
            )
            record_case(
                "memory_kids_auto_nontrigger",
                "gpt", base_cfg, make_panel("normal", False),
                plain_history, "reply", case_cwd=gc.WORK_DIR, kids="auto",
            )
            record_case(
                "memory_kids_forced_on",
                "gpt", base_cfg, make_panel("normal", False),
                plain_history, "reply", case_cwd=gc.WORK_DIR, kids="on",
            )
            record_case(
                "memory_kids_forced_off",
                "gpt", base_cfg, make_panel("normal", False),
                kids_history, "reply", case_cwd=gc.WORK_DIR, kids="off",
            )

            # 4. render_history truncation + memo substitution
            long_history = [
                {"seq": 1, "role": "user", "kind": "msg", "text": "Old question " + ("A" * 180)},
                {"seq": 2, "role": "gpt", "kind": "msg", "text": "Old answer " + ("B" * 180)},
                {"seq": 3, "role": "user", "kind": "msg", "text": "Middle question " + ("C" * 180)},
                {"seq": 4, "role": "claude", "kind": "msg", "text": "Middle answer " + ("D" * 180)},
                {"seq": 5, "role": "user", "kind": "msg", "text": "Latest question: what next?"},
            ]
            short_cfg = copy.deepcopy(base_cfg)
            short_cfg["history_chars"] = 320
            record_case(
                "history_truncated_no_memo",
                "gpt", short_cfg, make_panel("normal", False),
                long_history, "reply", case_cwd=gc.WORK_DIR, memo=None,
            )
            record_case(
                "history_truncated_with_memo",
                "gpt", short_cfg, make_panel("normal", False),
                long_history, "reply", case_cwd=gc.WORK_DIR,
                memo={"upto": 2, "text": "User asked A; GPT answered B."},
            )

            # 5. compare (history_text) and files notes in history
            special_history = [
                {"seq": 1, "role": "user", "kind": "msg", "text": "Compare two solutions."},
                {
                    "seq": 2,
                    "role": "claude",
                    "kind": "compare",
                    "text": "",
                    "meta": {
                        "vote": 1,
                        "variants": [
                            {"label": "A", "ok": True, "text": "Variant A answer"},
                            {"label": "B", "ok": True, "text": "Variant B winning answer"},
                        ],
                    },
                },
                {
                    "seq": 3,
                    "role": "gpt",
                    "kind": "compare",
                    "text": "",
                    "meta": {
                        "vote": None,
                        "variants": [
                            {"label": "A", "ok": False, "text": "Error text"},
                            {"label": "B", "ok": True, "text": "First ok fallback answer"},
                        ],
                    },
                },
                {
                    "seq": 4,
                    "role": "system",
                    "kind": "files",
                    "text": f"Files changed in {cwd_str} during GPT's turn: created src.py.",
                },
                {"seq": 5, "role": "system", "kind": "error", "text": "Should be excluded from HISTORY_KINDS"},
                {"seq": 6, "role": "gemini", "kind": "pass", "text": ""},
                {"seq": 7, "role": "user", "kind": "msg", "text": "Proceed with the winning option."},
            ]
            record_case(
                "compare_and_files_history",
                "gemini", base_cfg, make_panel("normal", False),
                special_history, "reply", case_cwd=gc.WORK_DIR,
            )

            # 6. memo_prompt
            m_rules, m_convo = gc.memo_prompt("Omar", "Previous summary.", "[Omar]\nOld msg")
            cases["memo_prompt_sample"] = _normalize({"system": m_rules, "convo": m_convo, "att": {"images": [], "dirs": []}}, replacements)

            # 7. Turn 2+ historical attachment pointers & progressive tail skill injection (Phase C3)
            turn2_att_history = [
                {
                    "seq": 1,
                    "role": "user",
                    "kind": "msg",
                    "text": "Review these attached files.",
                    "attachments": [att_img, att_txt, att_pdf],
                },
                {"seq": 2, "role": "gpt", "kind": "msg", "text": "Reviewed all three files."},
                {"seq": 3, "role": "user", "kind": "msg", "text": "Now summarize the main takeaway."},
            ]
            record_case(
                "turn2_historical_attachment_pointers",
                "gpt", base_cfg, make_panel("cli", False, workdir=cwd_str),
                turn2_att_history, "reply",
                case_cwd=cwd, cid=chat_id,
            )
            record_case(
                "tail_active_skills_injection",
                "gpt", base_cfg, make_panel("normal", False),
                basic_history, "reply",
                case_cwd=gc.WORK_DIR, cid=chat_id,
                goal="Build v1.8 kernel",
                skills_block="### Skill: Code Review ($code-review)\nCheck edge cases and tests.",
            )

            return {
                "version": 1,
                "index_html": index_info,
                "cases": cases,
            }


def main():
    data = collect_golden_data()
    GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Wrote {GOLDEN_PATH} ({len(data['cases'])} cases, INDEX_HTML sha256={data['index_html']['sha256']})")


if __name__ == "__main__":
    main()

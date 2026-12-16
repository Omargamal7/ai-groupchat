"""OpenAI Codex CLI adapter."""

import json
import os
import re
import tempfile
from pathlib import Path

from aigc import config
from aigc.adapters.runner import _json_line, gpt_instructions_file, tail

_SAFE_CODEX_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _extract_session_id(raw) -> str:
    if isinstance(raw, dict):
        raw = raw.get("id")
    sid = str(raw or "").strip()
    return sid if sid and _SAFE_CODEX_SESSION_RE.fullmatch(sid) else ""


def run_gpt(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
    config.TMP_DIR.mkdir(parents=True, exist_ok=True)
    fd, last_path = tempfile.mkstemp(dir=str(config.TMP_DIR), prefix="codex-last-", suffix=".txt")
    os.close(fd)
    schema_path = None
    if isinstance(sel.get("output_schema"), dict):
        sfd, schema_path = tempfile.mkstemp(dir=str(config.TMP_DIR), prefix="codex-schema-", suffix=".json")
        with os.fdopen(sfd, "w", encoding="utf-8") as sf:
            json.dump(sel["output_schema"], sf)
    cli_resume = bool(sel.get("cli_resume"))
    resume_id = _extract_session_id(sel.get("cli_session")) if cli_resume else ""
    cmd = [binp, "exec"]
    for img in att["images"]:
        cmd += ["-i", img]          # each value is followed by a flag, so `-i`'s multi-value parsing stops there
    cmd += ["--json", "--skip-git-repo-check"]
    if not cli_resume:
        cmd.append("--ephemeral")
    cmd += (
        ["--dangerously-bypass-approvals-and-sandbox"] if sel.get("full") else ["--sandbox", "read-only"]
    ) + ["--color", "never", "-C", str(cwd), "-o", last_path]
    if schema_path:
        cmd += ["--output-schema", schema_path]
    if sel["model"]:
        cmd += ["-m", sel["model"]]
    if sel["effort"]:
        cmd += ["-c", f'model_reasoning_effort="{sel["effort"]}"']
    cmd += ["-c", 'web_search="live"' if sel["web"] else 'web_search="disabled"']
    if sel["mode"] == "normal" and not sel.get("full"):
        # replace Codex's built-in coding-agent instructions with a plain chat-assistant prompt
        cmd += ["-c", "model_instructions_file=" + json.dumps(gpt_instructions_file(sel["web"]))]
    if cli_resume and resume_id:
        cmd += ["resume", resume_id]
    cmd.append("-")  # prompt comes from stdin
    errors = []
    usage = {}
    model_info = {"model_version": ""}
    session_info = {"session_id": ""}

    def on_line(line):
        ev = _json_line(line)
        if not ev:
            return None
        raw_sid = ev.get("thread_id") or ev.get("session_id")
        if not raw_sid and isinstance(ev.get("thread"), dict):
            raw_sid = ev["thread"].get("id")
        sid = _extract_session_id(raw_sid)
        if sid:
            session_info["session_id"] = sid
        t = ev.get("type", "")
        item = ev.get("item") or {}
        if ev.get("model") and not model_info["model_version"]:
            model_info["model_version"] = str(ev["model"])
        elif isinstance(ev.get("thread"), dict) and ev["thread"].get("model") and not model_info["model_version"]:
            model_info["model_version"] = str(ev["thread"]["model"])
        itype = item.get("type", "")
        def _codex_detail(it):
            d = str(it.get("command") or it.get("query") or it.get("name") or it.get("path") or it.get("file_path") or "").strip()
            if not d and isinstance(it.get("changes"), list):
                paths = [str(c.get("path") or "").strip() for c in it["changes"][:5] if isinstance(c, dict) and c.get("path")]
                if paths:
                    d = ", ".join(paths)
            return d[:320]

        if t == "item.started" and itype in config.CODEX_STATUS:
            detail = _codex_detail(item)
            if hasattr(draft, "step"):
                draft.step(config.CODEX_STATUS[itype], detail, "running")
            else:
                draft.status(config.CODEX_STATUS[itype])
        elif t == "item.completed":
            if itype == "agent_message" and item.get("text"):
                draft.replace(item["text"])     # Codex sends whole messages, not token deltas
            elif itype == "reasoning" and item.get("text") and hasattr(draft, "think"):
                draft.think(str(item["text"]) + "\n")
            elif itype in config.CODEX_STATUS and hasattr(draft, "step"):
                detail = _codex_detail(item)
                out_snip = str(item.get("aggregated_output") or "").strip()[:300]
                if out_snip:
                    detail = (detail + "\n→ " + out_snip).strip()
                st_label = "failed" if item.get("exit_code") not in (None, 0) else "done"
                draft.step(config.CODEX_STATUS[itype], detail, st_label)
        elif t == "turn.completed" and isinstance(ev.get("usage"), dict):
            usage.update(ev["usage"])
        elif t == "turn.failed":
            errors.append(str((ev.get("error") or {}).get("message") or ev))
        elif t == "error":
            errors.append(str(ev.get("message") or ev))
        return None

    runner_aid = str(sel.get("aid") or "").strip() or "gpt"
    r = runner.call(runner_aid, cmd, rules + "\n\n" + convo, timeout, cwd, on_line)
    try:
        text = Path(last_path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        text = ""
    finally:
        for p_rm in (last_path, schema_path):
            if p_rm:
                try:
                    os.remove(p_rm)
                except OSError:
                    pass
    text = text or draft.text.strip()
    meta = {k: sel[k] for k in ("model", "effort") if sel[k]}
    if usage:
        meta["usage"] = dict(usage)
    model_ver = model_info["model_version"] or sel.get("model") or ""
    if model_ver:
        meta["model_version"] = model_ver
    if cli_resume and session_info["session_id"]:
        meta["cli_session"] = {"cli": "codex", "id": session_info["session_id"]}
    if r["aborted"]:
        return {"ok": False, "error": r["aborted"], "aborted": r["aborted"], "timed_out": False, "meta": meta}
    if r["rc"] == 0 and text:
        return {"ok": True, "text": text, "meta": meta}
    errs = errors or [l.strip() for l in r["err"].splitlines() if "ERROR" in l]
    detail = errs[-1] if errs else tail(r["err"] or r["out"])
    if "Not logged in" in (r["err"] + r["out"]) or "401" in detail:
        detail += "\n→ Sign in once:  codex   (choose “Sign in with ChatGPT”)"
    return {"ok": False, "error": detail or f"codex exited with code {r['rc']}", "timed_out": r["timed_out"], "meta": meta}

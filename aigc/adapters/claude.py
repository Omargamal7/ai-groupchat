"""Anthropic Claude Code CLI adapter."""

import re

from aigc import config
from aigc.adapters.runner import _json_line, tail

_SAFE_CLAUDE_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _extract_session_id(raw) -> str:
    if isinstance(raw, dict):
        raw = raw.get("id")
    sid = str(raw or "").strip()
    return sid if sid and _SAFE_CLAUDE_SESSION_RE.fullmatch(sid) else ""


def run_claude(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
    tools = ["Read", "Grep", "Glob"] if sel["mode"] == "cli" else []
    if att["dirs"] and "Read" not in tools:
        tools.append("Read")             # lets Claude open attached images/PDFs (Read shows images, reads PDFs)
    web = ["WebSearch", "WebFetch"] if sel["web"] else []
    cli_resume = bool(sel.get("cli_resume"))
    resume_id = _extract_session_id(sel.get("cli_session")) if cli_resume else ""
    cmd = [binp, "-p"]
    for d in att["dirs"]:
        cmd += ["--add-dir", d]          # variadic flag: always followed by another flag below
    cmd += ["--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--strict-mcp-config"]
    if not cli_resume:
        cmd.append("--no-session-persistence")
    elif resume_id:
        cmd += ["--resume", resume_id]
    if sel.get("full"):
        cmd += ["--permission-mode", "bypassPermissions"]
        if not sel["web"]:
            cmd += ["--disallowedTools", "WebSearch,WebFetch"]
    else:
        cmd += [
            "--permission-mode",
            "dontAsk",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--disable-slash-commands",
            "--tools",
            ",".join(tools + web),
        ]   # strict read-only whitelist
    if web:
        cmd += ["--allowedTools", ",".join(web)]       # web tools need approval; nothing else is pre-approved
    if sel["mode"] == "normal" and not sel.get("full"):
        system = (
            f"{config.NORMAL_BASE['claude']}\n{config.NORMAL_COMMON}\n"
            f"{config.WEB_ON if sel['web'] else config.WEB_OFF}\n\n{rules}"
        )
        cmd += ["--system-prompt", system]
    else:
        cmd += ["--append-system-prompt", rules]
    if sel["model"]:
        cmd += ["--model", sel["model"]]
    if sel["effort"]:
        cmd += ["--effort", sel["effort"]]
    result = {}
    session_info = {"session_id": ""}

    def on_line(line):
        ev = _json_line(line)
        if not ev:
            return None
        sid = _extract_session_id(ev.get("session_id"))
        if sid:
            session_info["session_id"] = sid
        t = ev.get("type")
        if t == "stream_event":
            e = ev.get("event") or {}
            et = e.get("type")
            if et == "content_block_delta":
                d = e.get("delta") or {}
                dt = d.get("type")
                if dt == "text_delta":
                    draft.append(d.get("text", ""))
                elif dt == "thinking_delta" and hasattr(draft, "think"):
                    draft.think(d.get("thinking", ""))
            elif et == "content_block_start":
                cb = e.get("content_block") or {}
                cbt = cb.get("type")
                if cbt in ("tool_use", "server_tool_use"):
                    tname = str(cb.get("name", "a tool"))
                    if hasattr(draft, "step"):
                        draft.step("using " + tname, "", "running")
                    else:
                        draft.status("using " + tname)
                elif cbt == "thinking" and hasattr(draft, "step"):
                    draft.step("thinking", "", "running")
        elif t == "result":
            result.update(ev)
        return None

    runner_aid = str(sel.get("aid") or "").strip() or "claude"
    r = runner.call(runner_aid, cmd, convo, timeout, cwd, on_line)
    meta = {"effort": sel["effort"]} if sel["effort"] else {}
    captured_sid = _extract_session_id(result.get("session_id") or session_info["session_id"])
    if cli_resume and captured_sid:
        meta["cli_session"] = {"cli": "claude", "id": captured_sid}
    if r["aborted"]:
        return {"ok": False, "error": r["aborted"], "aborted": r["aborted"], "timed_out": False, "meta": meta}
    if result:
        text = (result.get("result") or "").strip()
        usage = result.get("usage")
        if isinstance(usage, dict) and usage:
            meta["usage"] = dict(usage)
        model_usage = result.get("modelUsage") or {}
        models = list(model_usage.keys())
        if models:
            meta["model"] = models[0]
            first_mu = model_usage.get(models[0]) or {}
            meta["model_version"] = str(first_mu.get("canonicalModel") or models[0])
        elif sel["model"]:
            meta["model"] = sel["model"]
            meta["model_version"] = sel["model"]
        if not result.get("is_error") and text:
            return {"ok": True, "text": text, "meta": meta}
        detail = text or tail(r["err"]) or "Claude returned an error."
        if any(s in detail.lower() for s in ("authentication", "not logged in", "/login")):
            detail += "\n→ Sign in once:  claude auth login   (use the Claude account that has your plan)"
        return {"ok": False, "error": detail, "timed_out": r["timed_out"], "meta": meta}
    return {"ok": False, "error": tail(r["err"] or r["out"]) or f"claude exited with code {r['rc']}",
            "timed_out": r["timed_out"], "meta": meta}

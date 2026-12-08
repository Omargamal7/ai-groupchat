"""Google Antigravity (agy) CLI adapter."""

import re
import subprocess

from aigc import config
from aigc.adapters.runner import _json_line, tail

_SAFE_AGY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$")


def delete_agy_conversations(session_ids, binp=None, timeout=30):
    """Delete specific saved Antigravity (agy) CLI conversations by ID."""
    valid = []
    seen = set()
    for raw in session_ids or ():
        sid = str(raw or "").strip()
        if sid and sid not in seen and _SAFE_AGY_ID_RE.fullmatch(sid):
            seen.add(sid)
            valid.append(sid)
    if not valid:
        return {"attempted": 0, "deleted": 0, "ok": True, "error": "", "ids": []}
    if not binp:
        return {"attempted": len(valid), "deleted": 0, "ok": False, "error": "agy CLI not found", "ids": valid}
    try:
        proc = subprocess.run(
            [str(binp), "conversations", "clean", "--yes", *valid],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"attempted": len(valid), "deleted": 0, "ok": False, "error": str(exc), "ids": valid}
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    m = re.search(r"Deleted\s+(\d+)\s+conversation", out, re.I)
    deleted = int(m.group(1)) if m else (len(valid) if proc.returncode == 0 else 0)
    ok = proc.returncode == 0
    return {
        "attempted": len(valid),
        "deleted": deleted,
        "ok": ok,
        "error": "" if ok else (tail(out) or f"agy exited with code {proc.returncode}"),
        "ids": valid,
    }


def _extract_agy_session_id(raw) -> str:
    if isinstance(raw, dict):
        raw = raw.get("id")
    sid = str(raw or "").strip()
    return sid if sid and _SAFE_AGY_ID_RE.fullmatch(sid) else ""


def run_gemini(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
    agent, allowed = config.GEMINI_AGENTS[sel["mode"]]
    ok_tools = set(allowed) | config.GEMINI_BENIGN_TOOLS
    full = sel.get("full")
    cli_resume = bool(sel.get("cli_resume"))
    resume_id = _extract_agy_session_id(sel.get("cli_session")) if cli_resume else ""
    cmd = [binp, "--output-format", "stream-json"] + (["--dangerously-skip-permissions"] if full else ["--agent", agent])
    if resume_id:
        cmd += ["--resume", resume_id]
    for d in att["dirs"]:
        cmd += ["--add-dir", d]
    if sel["model"]:
        cmd += ["--model", sel["model"]]
    if sel["effort"]:
        cmd += ["--effort", sel["effort"]]
    cmd += ["-p", rules + "\n\n" + convo]   # agy takes the prompt from -p; stdin stays closed
    result = {}
    init_meta = {}

    def on_line(line):
        ev = _json_line(line)
        if not ev:
            return None
        kind = ev.get("event")
        if kind == "init":
            init_data = ev.get("init") or {}
            init_meta.update(init_data)
            if ev.get("conversation_id") and not init_meta.get("conversation_id"):
                init_meta["conversation_id"] = ev.get("conversation_id")
            got = init_data.get("agent")
            if not full and got != agent:   # never run Antigravity's unrestricted default agent
                return f"Antigravity started agent {got!r} instead of the read-only {agent!r}; stopped for safety."
        elif kind == "step_update":
            st = ev.get("step_update") or {}
            tool = st.get("tool_name")
            if tool in ("search_web", "read_url_content") and full and not sel["web"]:
                return "Gemini attempted web access without explicit Full-access web permission; stopped."
            if tool and not full and tool not in ok_tools:
                return f"Gemini tried to use `{tool}`, which isn't on the read-only whitelist; stopped for safety."
            if tool:
                st_state = str(st.get("state") or "").lower()
                st_status = "done" if st_state == "done" else ("failed" if st_state in ("error", "failed") else "running")
                if hasattr(draft, "step"):
                    draft.step(f"using {tool}", str(st.get("tool_input") or "")[:240], st_status)
                else:
                    draft.status(f"using {tool}")
            if st.get("thought") and hasattr(draft, "think"):
                draft.think(str(st["thought"]))
            if st.get("thinking_delta") and hasattr(draft, "think"):
                draft.think(str(st["thinking_delta"]))
            if st.get("step_type") == "thought" and st.get("text_delta") and hasattr(draft, "think"):
                draft.think(str(st["text_delta"]))
            if st.get("step_type") == "agent_response" and st.get("text_delta"):
                draft.append(st["text_delta"])
        elif kind == "result":
            result.update(ev.get("result") or {})
        return None

    runner_aid = str(sel.get("aid") or "").strip() or "gemini"
    r = runner.call(runner_aid, cmd, None, timeout, cwd, on_line)
    meta = {k: sel[k] for k in ("model", "effort") if sel[k]}
    usage = result.get("stats") or result.get("usage")
    if isinstance(usage, dict) and usage:
        meta["usage"] = dict(usage)
    model_ver = init_meta.get("model") or result.get("model") or sel.get("model") or ""
    if model_ver:
        meta["model_version"] = str(model_ver)
    conv_id = str(result.get("conversation_id") or init_meta.get("conversation_id") or "").strip()
    if conv_id and _SAFE_AGY_ID_RE.fullmatch(conv_id):
        meta["cli_session"] = {"cli": "agy", "id": conv_id}
    if r["aborted"]:
        return {"ok": False, "error": r["aborted"], "aborted": r["aborted"], "timed_out": False, "meta": meta}
    text = (result.get("response") or "").strip()
    if r["rc"] == 0 and str(result.get("status", "")).upper() == "SUCCESS" and text and not result.get("finished_reason"):
        return {"ok": True, "text": text, "meta": meta}
    detail = result.get("error") or result.get("finished_reason") or tail(r["err"] or r["out"]) or f"agy exited with code {r['rc']}"
    low = (str(detail) + r["err"]).lower()
    if "authentication required" in low:
        detail = f"{detail}\n→ Sign in once:  cd {config.WORK_DIR} && agy   (sign in with your Google AI Pro account)"
    elif "agent" in low and ("not found" in low or "available agents" in low):
        detail = f"{detail}\n→ This agy build didn't load {config.AGY_AGENTS_DIR / agent / 'agent.md'}; update agy (`agy update`)."
    if text and str(result.get("status", "")).upper() != "SUCCESS":
        detail = f"{detail}\n(partial reply: {text[:300]})"
    return {"ok": False, "error": str(detail), "timed_out": r["timed_out"], "meta": meta}

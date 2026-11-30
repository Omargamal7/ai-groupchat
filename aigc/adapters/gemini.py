"""Google Antigravity (agy) CLI adapter."""

from aigc import config
from aigc.adapters.runner import _json_line, tail


def run_gemini(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
    agent, allowed = config.GEMINI_AGENTS[sel["mode"]]
    ok_tools = set(allowed) | config.GEMINI_BENIGN_TOOLS
    full = sel.get("full")
    cmd = [binp, "--output-format", "stream-json"] + (["--dangerously-skip-permissions"] if full else ["--agent", agent])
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
                draft.status(f"using {tool}")
            if st.get("step_type") == "agent_response" and st.get("text_delta"):
                draft.append(st["text_delta"])
        elif kind == "result":
            result.update(ev.get("result") or {})
        return None

    r = runner.call("gemini", cmd, None, timeout, cwd, on_line)
    meta = {k: sel[k] for k in ("model", "effort") if sel[k]}
    usage = result.get("stats") or result.get("usage")
    if isinstance(usage, dict) and usage:
        meta["usage"] = dict(usage)
    model_ver = init_meta.get("model") or result.get("model") or sel.get("model") or ""
    if model_ver:
        meta["model_version"] = str(model_ver)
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

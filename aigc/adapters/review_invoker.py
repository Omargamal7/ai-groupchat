"""Read-only CLI invoker for cross-vendor diff review (adapter layer; keeps verification kernel-pure)."""

import os
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from aigc import config
from aigc.adapters.runner import Runner, _json_line, resolve_bin

# Keep CLI argv strings safely below Linux/Android 128 KiB MAX_ARG_STRLEN.
MAX_ARGV_PROMPT_BYTES = 118_000


def _cap_argv_prompt(prompt: str, max_bytes: int = MAX_ARGV_PROMPT_BYTES) -> str:
    """Ensure a prompt passed via `-p` stays strictly below MAX_ARG_STRLEN while preserving framing."""
    raw = (prompt or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return prompt
    notice = f"\n... [PROMPT TRUNCATED FOR CLI ARG LIMIT: <= {max_bytes} of {len(raw)} bytes] ...\n"
    notice_b = notice.encode("utf-8")
    # Preserve the closing END-DIFF-<nonce> line if present so the fence remains balanced.
    tail_line = ""
    lines = prompt.splitlines()
    if lines and lines[-1].startswith("END-DIFF-"):
        tail_line = "\n" + lines[-1] + "\n"
    tail_b = tail_line.encode("utf-8")
    budget = max(256, max_bytes - len(notice_b) - len(tail_b))
    head = raw[:budget].decode("utf-8", errors="ignore").rstrip()
    return head + notice + tail_line.lstrip("\n")


def _reviewer_selection(panel: Optional[Mapping[str, Any]], reviewer_aid: str) -> Tuple[str, str]:
    agents = (panel or {}).get("agents") if isinstance(panel, Mapping) else None
    ag = agents.get(reviewer_aid) if isinstance(agents, Mapping) else None
    if not isinstance(ag, Mapping):
        return "", ""
    model = str(ag.get("model") or "").strip()[:120]
    effort = str(ag.get("effort") or "").strip()[:20]
    return model, effort


def default_cli_invoker(
    cfg: Dict[str, Any],
    runner: Runner,
    cwd: Path,
    panel: Optional[Mapping[str, Any]] = None,
) -> Callable[[str, str, float], Tuple[bool, str, str]]:
    """Build a hardened read-only CLI invoker bound to `runner` so Stop cancels the reviewer subtree."""

    def invoke(reviewer_aid: str, prompt: str, timeout_sec: float) -> Tuple[bool, str, str]:
        base = config.base_cli(reviewer_aid) or reviewer_aid
        binp = resolve_bin(base, cfg)
        if not binp:
            return False, "", f"{reviewer_aid} CLI not found"
        model, effort = _reviewer_selection(panel, reviewer_aid)
        if not model and not effort and base != reviewer_aid:
            model, effort = _reviewer_selection(panel, base)

        if base == "gpt":
            config.TMP_DIR.mkdir(parents=True, exist_ok=True)
            fd, last_path = tempfile.mkstemp(dir=str(config.TMP_DIR), prefix="codex-review-", suffix=".txt")
            os.close(fd)
            cmd = [
                binp, "exec", "--json", "-s", "read-only", "--ephemeral",
                "--skip-git-repo-check", "--color", "never",
                "-C", str(cwd), "-o", last_path,
                "-c", 'web_search="disabled"',
            ]
            if model:
                cmd += ["-m", model]
            if effort:
                cmd += ["-c", f'model_reasoning_effort="{effort}"']
            cmd.append("-")
            streamed = []

            def on_gpt_line(line: str):
                ev = _json_line(line)
                if not ev:
                    return None
                if ev.get("type") == "item.completed":
                    item = ev.get("item") or {}
                    if item.get("type") == "agent_message" and item.get("text"):
                        streamed.append(str(item["text"]))
                return None

            res = runner.call(reviewer_aid, cmd, prompt, timeout_sec, cwd, on_gpt_line)
            try:
                file_text = Path(last_path).read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                file_text = ""
            finally:
                try:
                    os.remove(last_path)
                except OSError:
                    pass
            extracted = file_text or (streamed[-1].strip() if streamed else "")

        elif base == "claude":
            cmd = [
                binp, "-p",
                "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                "--tools", "", "--permission-mode", "dontAsk",
                "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--disable-slash-commands", "--no-session-persistence",
            ]
            if model:
                cmd += ["--model", model]
            if effort:
                cmd += ["--effort", effort]
            result_env: Dict[str, Any] = {}

            def on_claude_line(line: str):
                ev = _json_line(line)
                if ev and ev.get("type") == "result":
                    result_env.update(ev)
                return None

            res = runner.call(reviewer_aid, cmd, prompt, timeout_sec, cwd, on_claude_line)
            if result_env:
                if result_env.get("is_error"):
                    err_txt = str(result_env.get("result") or res.get("err") or "Claude returned an error.").strip()
                    return False, "", err_txt[:500]
                extracted = str(result_env.get("result") or "").strip()
            else:
                extracted = ""

        elif base == "gemini":
            agent_name = config.GEMINI_AGENTS["normal"][0]
            benign = set(config.GEMINI_BENIGN_TOOLS)
            safe_prompt = _cap_argv_prompt(prompt)
            cmd = [binp, "--output-format", "stream-json", "--agent", agent_name]
            if model:
                cmd += ["--model", model]
            if effort:
                cmd += ["--effort", effort]
            cmd += ["-p", safe_prompt]
            result_env = {}

            def on_gemini_line(line: str):
                ev = _json_line(line)
                if not ev:
                    return None
                kind = ev.get("event")
                if kind == "init":
                    got = (ev.get("init") or {}).get("agent")
                    if got != agent_name:
                        return f"Antigravity started agent {got!r} instead of read-only {agent_name!r}; stopped for safety."
                elif kind == "step_update":
                    tool = (ev.get("step_update") or {}).get("tool_name")
                    if tool and tool not in benign:
                        return f"Gemini diff reviewer attempted tool `{tool}`; stopped for safety."
                elif kind == "result":
                    result_env.update(ev.get("result") or {})
                return None

            res = runner.call(reviewer_aid, cmd, None, timeout_sec, cwd, on_gemini_line)
            if result_env:
                status = str(result_env.get("status") or "").upper()
                if status and status != "SUCCESS":
                    err_txt = str(result_env.get("error") or result_env.get("finished_reason") or f"status {status}").strip()
                    return False, "", err_txt[:500]
                extracted = str(result_env.get("response") or "").strip()
            else:
                extracted = ""
        else:
            return False, "", f"unsupported reviewer {reviewer_aid}"

        if res.get("aborted") == "cancelled":
            return False, "", "cancelled"
        if res.get("aborted"):
            return False, "", str(res["aborted"])[:500]
        if res.get("timed_out"):
            return False, "", f"timed out after {int(timeout_sec)}s"
        if res.get("rc") != 0:
            err = (res.get("err") or res.get("out") or f"exit {res.get('rc')}").strip()
            return False, "", err[:500]
        out_text = extracted or (res.get("out") or "").strip()
        return True, out_text, ""

    return invoke

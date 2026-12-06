"""Read-only CLI invoker for cross-vendor diff review (adapter layer; keeps verification kernel-pure)."""

from pathlib import Path
from typing import Any, Callable, Dict, Tuple

from aigc.adapters.runner import Runner, resolve_bin


def default_cli_invoker(
    cfg: Dict[str, Any],
    runner: Runner,
    cwd: Path,
) -> Callable[[str, str, float], Tuple[bool, str, str]]:
    """Build a read-only CLI invoker bound to `runner` so Stop cancels the reviewer subprocess tree."""

    def invoke(reviewer_aid: str, prompt: str, timeout_sec: float) -> Tuple[bool, str, str]:
        binp = resolve_bin(reviewer_aid, cfg)
        if not binp:
            return False, "", f"{reviewer_aid} CLI not found"
        if reviewer_aid == "gpt":
            cmd = [binp, "exec", "-s", "read-only", "--ephemeral", "--skip-git-repo-check", "-"]
            res = runner.call("gpt", cmd, prompt, timeout_sec, cwd)
        elif reviewer_aid == "claude":
            cmd = [binp, "-p", "--tools", "", "--permission-mode", "dontAsk", "--output-format", "text"]
            res = runner.call("claude", cmd, prompt, timeout_sec, cwd)
        elif reviewer_aid == "gemini":
            t_flag = f"{max(15, int(timeout_sec))}s"
            cmd = [binp, "--output-format", "text", "--print-timeout", t_flag, "-p", prompt]
            res = runner.call("gemini", cmd, None, timeout_sec, cwd)
        else:
            return False, "", f"unsupported reviewer {reviewer_aid}"

        if res.get("aborted") == "cancelled":
            return False, "", "cancelled"
        if res.get("timed_out"):
            return False, "", f"timed out after {int(timeout_sec)}s"
        if res.get("rc") != 0:
            err = (res.get("err") or res.get("out") or f"exit {res.get('rc')}").strip()
            return False, "", err[:500]
        return True, (res.get("out") or "").strip(), ""

    return invoke

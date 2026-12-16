"""Real provider capability inspection and read-only execution enforcement."""

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from aigc import config
from aigc.adapters import catalog
from aigc.adapters.runner import QuietDraft, Runner, resolve_bin
from aigc.core.budget import Blocked, Cancelled
from aigc.core.contracts import ProviderCallRequest, ProviderCallResult, ProviderCapabilities


READ_ONLY_GEMINI_TOOLS = (
    frozenset(
        tool
        for _name, tools in config.GEMINI_AGENTS.values()
        for tool in tools
    )
    | frozenset(config.GEMINI_BENIGN_TOOLS)
    | frozenset(config.GEMINI_LEGACY_READONLY_ALIASES)
)

_FORBIDDEN_GEMINI_TOOLS = frozenset(
    (
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "run_command",
        "command_status",
        "send_command_input",
        "edit_file",
        "write_file",
        "delete_file",
        "bash",
        "shell",
        "*",
        "all",
    )
)


def parse_agent_frontmatter_tools(agent_md_path: Path) -> Optional[List[str]]:
    """Strictly parse YAML frontmatter `tools:` from an Antigravity agent.md file."""
    try:
        if not agent_md_path.is_file() or agent_md_path.is_symlink():
            return None
        text = agent_md_path.read_text(encoding="utf-8")
    except OSError:
        return None

    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return None

    fm_lines = lines[1:end_idx]
    for i, raw in enumerate(fm_lines):
        m = re.match(r"^\s*tools\s*:\s*(.*)$", raw)
        if not m:
            continue
        rest = m.group(1).strip()
        if rest.startswith("[") and rest.endswith("]"):
            inner = rest[1:-1].strip()
            if not inner:
                return []
            items = [part.strip().strip("\"'") for part in inner.split(",")]
            return [it for it in items if it]
        if rest == "":
            items = []
            for sub in fm_lines[i + 1 :]:
                if re.match(r"^\s*-\s+", sub):
                    val = re.sub(r"^\s*-\s+", "", sub).strip().strip("\"'")
                    if val:
                        items.append(val)
                elif sub.strip() == "" or sub.lstrip().startswith("#"):
                    continue
                else:
                    break
            return items
        # Single scalar string or invalid format
        val = rest.strip("\"'")
        return [val] if val else None
    return None


def _is_read_only_gemini_tools(tools: Optional[List[str]]) -> bool:
    if tools is None or not tools:
        return False
    for tool in tools:
        low = tool.strip().lower()
        if not low or low in _FORBIDDEN_GEMINI_TOOLS or tool not in READ_ONLY_GEMINI_TOOLS:
            return False
    return True


def provider_capabilities(
    aid: str,
    role: str,
    cfg: Mapping[str, Any],
    panel: Optional[Mapping[str, Any]] = None,
    stream_guard_active: Optional[bool] = None,
) -> ProviderCapabilities:
    base = config.base_cli(aid)
    if not base:
        return ProviderCapabilities(aid=aid, installed=False, read_only_enforced=False,
                                    enforcement_method="none", reason="not a native provider")
    cfg_dict = dict(cfg or {})
    binp = resolve_bin(base, cfg_dict)
    if not binp:
        return ProviderCapabilities(
            aid=aid,
            installed=False,
            read_only_enforced=False,
            enforcement_method="none",
            supports_schema=(base == "gpt"),
            supports_tools_disable=(base == "claude"),
            reason=f"{aid} binary not found",
        )

    full = bool((panel or {}).get("full", False))
    if full:
        return ProviderCapabilities(
            aid=aid,
            installed=True,
            read_only_enforced=False,
            enforcement_method="none",
            supports_schema=(base == "gpt"),
            supports_tools_disable=(base == "claude"),
            reason="full access enabled",
        )

    if base == "gpt":
        return ProviderCapabilities(
            aid=aid,
            installed=True,
            read_only_enforced=True,
            enforcement_method="codex-sandbox-read-only",
            supports_schema=True,
            supports_tools_disable=False,
            reason="",
        )

    if base == "claude":
        return ProviderCapabilities(
            aid=aid,
            installed=True,
            read_only_enforced=True,
            enforcement_method="claude-dontask-tools-whitelist",
            supports_schema=False,
            supports_tools_disable=True,
            reason="",
        )

    if base == "gemini":
        guard_ok = (
            bool(stream_guard_active)
            if stream_guard_active is not None
            else bool(cfg_dict.get("gemini_stream_guard", True))
        )
        if not guard_ok:
            return ProviderCapabilities(
                aid=aid,
                installed=True,
                read_only_enforced=False,
                enforcement_method="none",
                reason="gemini stream guard inactive",
            )
        agent_cfg = ((panel or {}).get("agents") or {}).get(aid) or {}
        mode = "normal" if role == "reviewer" else str(agent_cfg.get("mode") or "normal")
        if mode not in config.GEMINI_AGENTS:
            mode = "normal"
        agent_name = config.GEMINI_AGENTS[mode][0]
        agent_md = config.AGY_AGENTS_DIR / agent_name / "agent.md"
        tools = parse_agent_frontmatter_tools(agent_md)
        if tools is None:
            return ProviderCapabilities(
                aid=aid,
                installed=True,
                read_only_enforced=False,
                enforcement_method="none",
                reason=f"missing or invalid {agent_name}/agent.md",
            )
        if not _is_read_only_gemini_tools(tools):
            return ProviderCapabilities(
                aid=aid,
                installed=True,
                read_only_enforced=False,
                enforcement_method="none",
                reason=f"non-read-only tools in {agent_name}/agent.md",
            )
        return ProviderCapabilities(
            aid=aid,
            installed=True,
            read_only_enforced=True,
            enforcement_method="agy-agent-frontmatter-stream-guard",
            supports_schema=False,
            supports_tools_disable=False,
            reason="",
        )

    return ProviderCapabilities(
        aid=aid,
        installed=False,
        read_only_enforced=False,
        enforcement_method="none",
        reason=f"unknown provider {aid}",
    )


def all_capabilities(
    role: str,
    cfg: Mapping[str, Any],
    panel: Optional[Mapping[str, Any]] = None,
) -> Dict[str, ProviderCapabilities]:
    return {aid: provider_capabilities(aid, role, cfg, panel) for aid in config.AGENT_IDS}


class AdapterExecutionBackend:
    """ExecutionBackend backed by aigc.adapters.catalog.RUNNERS with strict read-only checks."""

    def __init__(
        self,
        cfg: Mapping[str, Any],
        panel: Optional[Mapping[str, Any]] = None,
        runner: Optional[Runner] = None,
        cwd: Optional[Path] = None,
    ) -> None:
        self.cfg = dict(cfg or {})
        self.panel = dict(panel or {})
        self.runner = runner if runner is not None else Runner()
        self.cwd = Path(cwd) if cwd else None

    def capabilities(self, aid: str, role: str) -> ProviderCapabilities:
        return provider_capabilities(aid, role, self.cfg, self.panel)

    def invoke(self, request: ProviderCallRequest) -> ProviderCallResult:
        if self.runner.cancel.is_set():
            raise Cancelled("cancelled")
        caps = self.capabilities(request.aid, request.role)
        if not caps.installed:
            raise Blocked(caps.reason or f"{request.aid} is not installed")
        if request.require_read_only and not caps.read_only_enforced:
            raise Blocked(
                f"read-only execution required for {request.aid}: {caps.reason or 'not enforced'}"
            )

        base = config.base_cli(request.aid)
        runner_fn = catalog.RUNNERS.get(base)
        if runner_fn is None:
            raise Blocked(f"no runner registered for {request.aid}")
        binp = resolve_bin(base, self.cfg)
        if not binp:
            raise Blocked(f"{request.aid} binary not found")

        agent_panel = ((self.panel.get("agents") or {}).get(request.aid) or {})
        mode = "normal" if request.role == "reviewer" else (request.mode or agent_panel.get("mode") or "normal")
        if mode not in config.MODES:
            mode = "normal"
        sel: Dict[str, Any] = {
            "aid": request.aid,
            "model": request.model or agent_panel.get("model") or "",
            "effort": request.effort or agent_panel.get("effort") or "",
            "mode": mode,
            "web": bool(request.web) if request.role != "reviewer" else False,
            "full": False if request.require_read_only else bool(self.panel.get("full", False)),
        }
        if request.output_schema is not None:
            sel["output_schema"] = request.output_schema

        cwd = Path(request.cwd) if request.cwd else (self.cwd if self.cwd is not None else config.WORK_DIR)
        att = dict(request.attachments or {"images": [], "dirs": []})
        att.setdefault("images", [])
        att.setdefault("dirs", [])

        t0 = time.monotonic()
        raw = runner_fn(
            self.runner,
            binp,
            sel,
            cwd,
            request.system_prompt or "",
            request.prompt,
            float(request.timeout_sec),
            QuietDraft(),
            att,
        )
        if self.runner.cancel.is_set():
            raise Cancelled("cancelled")
        latency = round(time.monotonic() - t0, 3)
        meta = dict(raw.get("meta") or {})
        usage = dict(meta.get("usage") or {}) if isinstance(meta.get("usage"), Mapping) else {}
        model_version = str(meta.get("model_version") or meta.get("model") or sel.get("model") or "")
        return ProviderCallResult(
            ok=bool(raw.get("ok")),
            text=str(raw.get("text") or ""),
            error=str(raw.get("error") or ""),
            timed_out=bool(raw.get("timed_out", False)),
            aborted=str(raw.get("aborted") or ""),
            latency_sec=latency,
            model_version=model_version,
            usage=usage,
            meta=meta,
        )

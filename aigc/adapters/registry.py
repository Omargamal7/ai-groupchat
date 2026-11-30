"""Local agent inventory and opt-in ACP reviewer registration.

Discovery is passive: it never starts an executable or reads provider credentials.
Activation is a local operator decision, not an HTTP configuration operation.
"""
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Tuple

from aigc.adapters import free_pool
from aigc.adapters.acp import ANY_PROVIDER, AcpExecutionBackend, CompositeExecutionBackend, resolve_binary


@dataclass(frozen=True)
class AgentProfile:
    id: str
    name: str
    command: Tuple[str, ...]
    transport: str
    family: str = ""
    restricted_mode: str = ""
    pool: str = "subscription"


# Family identifies the existing native identity, not the executable name.
# Unknown/multi-provider identities remain discovery-only in this first stage.
PROFILES = (
    AgentProfile("acp-codex", "Codex ACP", ("codex-acp",), "acp", "gpt", "read-only"),
    AgentProfile("acp-claude", "Claude Agent ACP", ("claude-agent-acp",), "acp", "claude", "plan"),
    AgentProfile("acp-agy", "Antigravity ACP", ("agy", "acp"), "acp", "gemini", "plan"),
    AgentProfile("acp-gemini", "Gemini CLI ACP", ("gemini", "--acp"), "acp", "gemini", "plan"),
    AgentProfile("acp-goose", "Goose", ("goose", "acp"), "acp", "", "chat"),
    AgentProfile("acp-opencode", "OpenCode", ("opencode", "acp"), "acp", "", "plan"),
    AgentProfile("acp-opencode-free", "OpenCode · OpenRouter Free", ("opencode", "acp"), "acp", "", "plan", "free"),
    AgentProfile("acp-opencode-deepseek", "OpenCode · DeepSeek API", ("opencode", "acp"), "acp", "", "plan", "deepseek"),
    AgentProfile("acp-opencode-openrouter", "OpenCode · OpenRouter API", ("opencode", "acp"), "acp", "", "plan", "openrouter"),
    AgentProfile("acp-ori-free", "ORI · OpenRouter Free", ("ori", "opencode"), "acp", "", "plan", "free"),
    AgentProfile("acp-ori-openrouter", "ORI · OpenRouter API", ("ori", "opencode"), "acp", "", "plan", "openrouter"),
    AgentProfile("acp-kimi", "Kimi Code", ("kimi", "acp"), "acp", "", "plan"),
    AgentProfile("acp-kilo", "Kilo Code", ("kilo", "acp"), "acp", "", "plan"),
    AgentProfile("rpc-codex", "Codex app-server", ("codex", "app-server"), "rpc", "gpt"),
    AgentProfile("rpc-pi", "Pi", ("pi", "--mode", "rpc"), "rpc"),
    AgentProfile("cli-ori", "ORI", ("ori",), "cli"),
    AgentProfile("cli-openrouter", "OpenRouter CLI", ("openrouter",), "cli"),
    AgentProfile("cli-dsh", "DeepSeek Harness", ("dsh",), "cli"),
    AgentProfile("cli-hermes", "Hermes", ("hermes",), "cli"),
    AgentProfile("cli-gemini-api", "Gemini API", ("gemini-api",), "cli"),
)


class AgentRegistry:
    def __init__(self, config_path: Path, profiles=PROFILES):
        self.profiles = {p.id: p for p in profiles}
        self.approved = {}
        self.chat_approved = set()
        self.error = ""
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            self.error = "Agent registry could not be read; all optional reviewers disabled."
            return
        if not isinstance(raw, dict) or not isinstance(raw.get("reviewers"), dict):
            self.error = "Invalid agent registry; all optional reviewers disabled."
            return
        for aid, value in raw["reviewers"].items():
            profile = self.profiles.get(aid)
            if (profile is None or profile.transport != "acp" or (not profile.family and profile.pool not in ("free", "deepseek", "openrouter"))
                    or not isinstance(value, dict)):
                continue
            model = value.get("model")
            if profile.pool == "free" and not free_pool.valid_id(model):
                continue
            if profile.pool == "deepseek" and not free_pool.valid_deepseek(model):
                continue
            if profile.pool == "openrouter" and (not isinstance(model, str) or not re.fullmatch(
                    r"openrouter/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", model)):
                continue
            if profile.pool != "subscription" and value.get("pool") != profile.pool:
                continue
            if (value.get("enabled") is True and value.get("trust_local_mode") is True
                    and value.get("billing_confirmed") is True
                    and isinstance(model, str) and model.strip() and len(model) <= 200):
                self.approved[aid] = model.strip()
                if value.get("chat_enabled") is True:
                    self.chat_approved.add(aid)

    def executable(self, profile: AgentProfile) -> str:
        return resolve_binary(profile.command[0], extra_dirs=("~/.local/bin",))

    def inventory(self) -> list:
        return [{"id": p.id, "name": p.name, "transport": p.transport,
                 "found": bool(self.executable(p)), "family": p.family,
                 "reviewer_enabled": p.id in self.reviewer_ids(), "pool": p.pool,
                 "chat_enabled": p.id in self.chat_approved,
                 "model": self.approved.get(p.id, "")}
                for p in self.profiles.values()]

    def reviewer_ids(self) -> list:
        return [aid for aid in self.approved if self.profiles[aid].family]

    def reviewer_family(self, aid: str) -> str:
        p = self.profiles.get(aid)
        return p.family if p is not None else ""

    def chat_ids(self):
        return [aid for aid in self.profiles if aid in self.chat_approved and aid in self.approved]

    def backend(self, aid: str, cancel, on_chunk=None):
        if aid not in self.approved:
            raise ValueError("ACP reviewer not enabled by the local operator")
        p = self.profiles[aid]
        executable = self.executable(p) or p.command[0]
        # Explicit operator trust in a known single-family local agent's restricted mode.
        # This is not an OS sandbox, nor proof of its actual billing account.
        command = [executable, *p.command[1:]]
        if p.id in ("acp-ori-free", "acp-ori-openrouter"):
            command += ["--model", self.approved[aid][len("openrouter/"):], "--", "acp"]
        return AcpExecutionBackend(aid, command,
                                      read_only_mode=p.restricted_mode,
                                      trusted_providers=(ANY_PROVIDER,),
                                      expected_model=self.approved[aid], cancel=cancel, on_chunk=on_chunk,
                                      select_model=p.pool in ("free", "deepseek", "openrouter"),
                                      pre_prompt=free_pool.check_free_model if p.pool == "free" else None,
                                      on_failure=free_pool.record_failure if p.pool == "free" else None)

    def compose(self, default, aid: str, cancel):
        if aid not in self.reviewer_ids():
            raise ValueError("Reviewer identity is not approved")
        return CompositeExecutionBackend({aid: self.backend(aid, cancel)}, default=default)

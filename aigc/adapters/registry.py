"""Local agent inventory and opt-in ACP reviewer registration.

Discovery is passive: it never starts an executable or reads provider credentials.
Activation is a local operator decision, not an HTTP configuration operation.
"""
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Tuple

from aigc.adapters.acp import ANY_PROVIDER, AcpExecutionBackend, CompositeExecutionBackend, resolve_binary


@dataclass(frozen=True)
class AgentProfile:
    id: str
    name: str
    command: Tuple[str, ...]
    transport: str
    family: str = ""
    restricted_mode: str = ""


# Family identifies the existing native identity, not the executable name.
# Unknown/multi-provider identities remain discovery-only in this first stage.
PROFILES = (
    AgentProfile("acp-codex", "Codex ACP", ("codex-acp",), "acp", "gpt", "read-only"),
    AgentProfile("acp-claude", "Claude Agent ACP", ("claude-agent-acp",), "acp", "claude", "plan"),
    AgentProfile("acp-agy", "Antigravity ACP", ("agy", "acp"), "acp", "gemini", "plan"),
    AgentProfile("acp-gemini", "Gemini CLI ACP", ("gemini", "--acp"), "acp", "gemini", "plan"),
    AgentProfile("acp-goose", "Goose", ("goose", "acp"), "acp", "", "chat"),
    AgentProfile("acp-opencode", "OpenCode", ("opencode", "acp"), "acp", "", "plan"),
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
            if (profile is None or profile.transport != "acp" or not profile.family
                    or not isinstance(value, dict)):
                continue
            model = value.get("model")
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
                 "reviewer_enabled": p.id in self.approved,
                 "chat_enabled": p.id in self.chat_approved,
                 "model": self.approved.get(p.id, "")}
                for p in self.profiles.values()]

    def reviewer_ids(self) -> list:
        return list(self.approved)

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
        return AcpExecutionBackend(aid, [executable, *p.command[1:]],
                                      read_only_mode=p.restricted_mode,
                                      trusted_providers=(ANY_PROVIDER,),
                                      expected_model=self.approved[aid], cancel=cancel, on_chunk=on_chunk)

    def compose(self, default, aid: str, cancel):
        return CompositeExecutionBackend({aid: self.backend(aid, cancel)}, default=default)

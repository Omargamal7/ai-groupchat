"""Local agent inventory and opt-in ACP reviewer registration.

Discovery is passive: it never starts an executable or reads provider credentials.
Activation is a local operator decision, not an HTTP configuration operation.
"""
import json
import subprocess
import threading
import os
import tempfile
import signal
import re
from dataclasses import dataclass, replace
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
    AgentProfile("acp-opencode-free", "NVIDIA Nemotron 3.5 Lightning", ("opencode", "acp"), "acp", "", "plan", "free"),
    AgentProfile("acp-opencode-deepseek", "OpenCode · DeepSeek API", ("opencode", "acp"), "acp", "", "plan", "deepseek"),
    AgentProfile("acp-opencode-openrouter", "OpenCode · OpenRouter API", ("opencode", "acp"), "acp", "", "plan", "openrouter"),
    AgentProfile("acp-ori-free", "ORI · OpenRouter Free", ("ori", "opencode"), "acp", "", "plan", "free"),
    AgentProfile("acp-ori-openrouter", "ORI · OpenRouter API", ("ori", "opencode"), "acp", "", "plan", "openrouter"),
    AgentProfile("acp-kimi", "Kimi Code", ("kimi", "acp"), "acp", "", "plan"),
    AgentProfile("acp-kilo", "Kilo Code", ("kilo", "acp"), "acp", "", "plan"),
    AgentProfile("rpc-codex", "Codex app-server", ("codex", "app-server"), "rpc", "gpt"),
    AgentProfile("rpc-pi", "Pi", ("pi", "--mode", "rpc"), "rpc"),
    AgentProfile("cli-kiro", "Kiro CLI", ("kiro-cli",), "cli"),
    AgentProfile("cli-ori", "ORI", ("ori",), "cli"),
    AgentProfile("cli-openrouter", "OpenRouter CLI", ("openrouter",), "cli"),
    AgentProfile("cli-dsh", "DeepSeek Harness", ("dsh",), "cli"),
    AgentProfile("cli-hermes", "Hermes", ("hermes",), "cli"),
    AgentProfile("cli-gemini-api", "Gemini API", ("gemini-api",), "cli"),
)


# Stable IDs; retain the original free route ID for the pinned Lightning model
# so existing thread selections and historical authors remain valid.
OPENROUTER_FREE_MODELS = (
    ("acp-opencode-free", "NVIDIA Nemotron 3.5 Lightning", "nvidia/nemotron-3.5-lightning:free"),
    ("acp-or-nemotron-super-vl", "NVIDIA Nemotron 3.5 Super VL", "nvidia/nemotron-3.5-super-vl:free"),
    ("acp-or-nemotron-ultra", "NVIDIA Nemotron 3 Ultra 550B", "nvidia/nemotron-3-ultra-550b-a55b:free"),
    ("acp-or-nemotron-nano", "NVIDIA Nemotron 3 Nano Omni", "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free"),
    ("acp-or-ernie-flash", "Baidu ERNIE 5.5 Flash Preview", "baidu/ernie-5.5-flash-preview:free"),
    ("acp-or-gemma-31b", "Google Gemma 4 31B", "google/gemma-4-31b-it:free"),
    ("acp-or-gemma-26b", "Google Gemma 4 26B A4B", "google/gemma-4-26b-a4b-it:free"),
    ("acp-or-lfm3", "LiquidAI LFM3 1.7B", "liquid/lfm-3-1.7b:free"),
    ("acp-or-particle", "Particle AI Particle-1", "particle-ai/particle-1:free"),
    ("acp-or-flint", "Recursive Flint v1.0", "recursive/flint-v1.0:free"),
)
FREE_PINS = {aid: "openrouter/"+model for aid, _, model in OPENROUTER_FREE_MODELS}
FREE_NAMES = {aid: name for aid, name, _ in OPENROUTER_FREE_MODELS}
PROFILES += tuple(AgentProfile(aid, name, ("opencode", "acp"), "acp", "", "plan", "free")
                  for aid, name, _ in OPENROUTER_FREE_MODELS if aid != "acp-opencode-free")


class AgentRegistry:
    def __init__(self, config_path: Path, profiles=PROFILES):
        self.profiles = {p.id: p for p in profiles}
        self.approved = {}
        self.chat_approved = set()
        self.error = ""
        self.scan_lock = threading.Lock()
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
            if aid in FREE_PINS and aid != "acp-opencode-free" and model != FREE_PINS[aid]:
                continue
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
                if aid == "acp-opencode-free":
                    # Older installations may have pinned a different model.
                    name = next((label for key,label,_ in OPENROUTER_FREE_MODELS
                                 if FREE_PINS[key] == model), model.removeprefix("openrouter/").removesuffix(":free"))
                    self.profiles[aid] = replace(profile, name=name)
                if value.get("chat_enabled") is True:
                    self.chat_approved.add(aid)

    def executable(self, profile: AgentProfile) -> str:
        return resolve_binary(profile.command[0], extra_dirs=("~/.local/bin",))

    def inventory(self) -> list:
        return [{"id": p.id, "name": p.name, "transport": p.transport,
                 "found": bool(self.executable(p)), "family": p.family,
                 "reviewer_enabled": p.id in self.reviewer_ids(), "pool": p.pool,
                 "chat_enabled": p.id in self.chat_approved,
                 "provider": "OpenRouter" if p.pool in ("free","openrouter") else "DeepSeek" if p.pool == "deepseek" else "",
                 "model": self.approved.get(p.id, FREE_PINS.get(p.id,"")),
                 "can_scan": p.id=="rpc-pi" or (p.transport=="acp" and not p.id.startswith("acp-ori-") and p.pool=="subscription")}
                for p in self.profiles.values()]

    def discover_models(self, aid):
        """Explicit handshake/catalog inspection, not execution or credential validation."""
        if not isinstance(aid,str) or aid not in self.profiles:
            raise ValueError("Unknown agent.")
        p=self.profiles[aid]
        exe=self.executable(p)
        if not exe:
            raise ValueError("Executable not found on this device.")
        if not self.scan_lock.acquire(blocking=False):
            raise ValueError("Another catalog scan is in progress.")
        try:
            if aid=="rpc-pi":
                with tempfile.TemporaryDirectory(prefix="aigc-pi-catalog-") as cwd:
                    env=AcpExecutionBackend(aid,[exe])._env()
                    proc=subprocess.Popen([exe,"--list-models"],cwd=cwd,env=env,stdin=subprocess.DEVNULL,
                                          stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True)
                    try:
                        out,_=proc.communicate(timeout=10)
                        if proc.returncode or len(out)>2_000_000:
                            raise ValueError("Pi model catalog unavailable.")
                    finally:
                        try:os.killpg(proc.pid,signal.SIGKILL)
                        except ProcessLookupError:pass
                        proc.wait()
                rows=[]
                for line in out.decode("utf-8","replace").splitlines()[1:]:
                    cols=line.split()
                    if len(cols)>=2 and all(re.fullmatch(r"[A-Za-z0-9_.:/@~+-]{1,200}",v) for v in cols[:2]):
                        rows.append({"id":cols[0]+"/"+cols[1],"name":cols[1],"provider":cols[0]})
                data={"models":rows[:600],"current":"","modes":[]}
            elif p.transport=="acp" and not aid.startswith("acp-ori-"):
                b=AcpExecutionBackend(aid,[exe,*p.command[1:]],read_only_mode=p.restricted_mode,probe_timeout_sec=12)
                data=b.discover_models()
            else:
                raise ValueError("Model discovery for this transport is not implemented.")
            try:
                free_ids=free_pool.fetch_free_ids() if any(row["id"].startswith("openrouter/") for row in data["models"]) else set()
            except Exception:
                free_ids=set()
            for row in data["models"]:
                row.setdefault("provider",row["id"].split("/",1)[0] if "/" in row["id"] else p.name)
                if row["provider"].lower()=="openrouter":
                    row["provider"]="OpenRouter"
                row["free"]=row["id"] in free_ids
                row["routes"]=[key for key in self.chat_ids() if self.approved[key]==row["id"]]
            data.update(agent=aid, name=p.name, transport=p.transport)
            return data
        except (OSError,subprocess.TimeoutExpired) as exc:
            raise ValueError("Local model scan failed or timed out.") from exc
        finally:
            self.scan_lock.release()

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

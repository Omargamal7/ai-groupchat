"""Local agent inventory, discovery, and opt-in route management.

Discovery is passive: it never starts an executable or reads provider credentials.
Explicit scans inspect advertised models without sending inference prompts.
Route approval and revocation persist atomically in agents.json.
"""
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Tuple

from aigc import config
from aigc.adapters import free_pool
from aigc.adapters.acp import ANY_PROVIDER, AcpExecutionBackend, CompositeExecutionBackend, resolve_binary
from aigc.adapters.codex_rpc import CodexRpcExecutionBackend
from aigc.adapters.pi_rpc import PiRpcExecutionBackend


@dataclass(frozen=True)
class AgentProfile:
    id: str
    name: str
    command: Tuple[str, ...]
    transport: str
    family: str = ""
    restricted_mode: str = ""
    pool: str = "subscription"


ROUTE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
RESERVED_ROUTE_IDS = frozenset({"gpt", "gemini", "claude", "user", "system"})
OPENROUTER_MODEL_RE = re.compile(r"^openrouter/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.:-]+$")
VALID_POOLS = frozenset({"free", "deepseek", "openrouter", "subscription"})
ORI_HARNESSES = frozenset({"acp-ori-free", "acp-ori-openrouter"})
APPROVABLE_HARNESSES = frozenset({
    "acp-codex", "acp-claude", "acp-agy", "acp-gemini",
    "acp-goose", "acp-kilo",
    "acp-opencode", "acp-opencode-free", "acp-opencode-deepseek", "acp-opencode-openrouter",
    "acp-ori-free", "acp-ori-openrouter",
    "rpc-codex", "rpc-pi",
})


# Family identifies the existing native identity, not the executable name.
# Unknown/multi-provider identities remain discovery-only unless explicitly approved.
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
    ("acp-or-flint-11", "Recursive Flint 1.1", "recursive/flint-v1.1:free"),
)
# One role per free route, matched to what each model's OpenRouter card says it is built for.
FREE_ROLES = {
    "acp-or-nemotron-ultra": (
        "Team lead and planner: split the request into at most three concrete tasks, give each to the right "
        "specialist, then merge their results into one answer."),
    "acp-or-nemotron-super-vl": (
        "Vision and document specialist: read screenshots, images, PDFs, GUI captures and video, and report exactly "
        "what they show. Take any task that needs eyes on a file or screen."),
    "acp-opencode-free": (
        "Fast coordinator and quick executor: send each task to the best-suited specialist, and handle short "
        "shell, lookup and formatting jobs yourself. Keep answers brief."),
    "acp-or-flint-11": (
        "Coding specialist: investigate the codebase, fix bugs, implement features and write tests. Return exact "
        "file changes plus the command that proves they work."),
    "acp-or-ernie-flash": (
        "Long-context researcher: read large files, logs and docs, compare sources and summarize findings "
        "with exact file, line or URL references."),
    "acp-or-particle": (
        "Terminal and data-engineering executor: multi-step shell workflows, scripts and data transforms using "
        "as few tool calls as possible. Take careful jobs, not quick replies."),
    "acp-or-lfm3": (
        "Quick helper for tiny jobs only: titles, one-line summaries, classification and JSON reshaping. "
        "Do not make code changes or decisions."),
}
FREE_PINS = {aid: "openrouter/" + model for aid, _, model in OPENROUTER_FREE_MODELS}
FREE_NAMES = {aid: name for aid, name, _ in OPENROUTER_FREE_MODELS}
PROFILES += tuple(
    AgentProfile(aid, name, ("opencode", "acp"), "acp", "", "plan", "free")
    for aid, name, _ in OPENROUTER_FREE_MODELS if aid != "acp-opencode-free"
)


def _price_class(pool: str) -> str:
    if pool == "free":
        return "free"
    if pool in ("deepseek", "openrouter"):
        return "api"
    return "subscription"


def _provider_label(pool: str, model: str = "") -> str:
    if pool in ("free", "openrouter"):
        return "OpenRouter"
    if pool == "deepseek":
        return "DeepSeek"
    if "/" in model:
        prefix = model.split("/", 1)[0]
        return "OpenRouter" if prefix.lower() == "openrouter" else prefix
    return ""


def _validate_model_for_pool(aid: str, pool: str, model: str) -> str:
    if not isinstance(model, str) or not model.strip() or len(model.strip()) > 200:
        raise ValueError("Model ID must be a non-empty string up to 200 characters.")
    clean = model.strip()
    if aid in FREE_PINS and aid != "acp-opencode-free" and clean != FREE_PINS[aid]:
        raise ValueError("Built-in free route model does not match its pinned model ID.")
    if pool == "free" and not free_pool.valid_id(clean):
        raise ValueError("Free pool requires an exact openrouter/<org>/<model>:free ID.")
    if pool == "deepseek" and not free_pool.valid_deepseek(clean):
        raise ValueError("DeepSeek pool requires a valid deepseek/<model> ID.")
    if pool == "openrouter" and not OPENROUTER_MODEL_RE.fullmatch(clean):
        raise ValueError("OpenRouter pool requires an openrouter/<org>/<model> ID.")
    return clean


class AgentRegistry:
    def __init__(self, config_path: Path, profiles=PROFILES):
        self.config_path = Path(config_path)
        self._base_profiles = tuple(profiles)
        self._lock = threading.RLock()
        self.scan_lock = threading.Lock()
        self.last_probe = {}
        self.discovered_counts = {}
        self.versions = {}
        self.profiles = {}
        self.approved = {}
        self.chat_approved = set()
        self.reviewer_approved = set()
        self.custom_ids = set()
        self.harness_of = {}
        self.error = ""
        self.reload()

    def _approvable_base_harnesses(self) -> dict:
        base = {p.id: p for p in self._base_profiles}
        return {
            pid: p for pid, p in base.items()
            if p.transport in ("acp", "rpc") and (p.family or pid in APPROVABLE_HARNESSES)
        }

    def reload(self) -> None:
        with self._lock:
            self.profiles = {p.id: p for p in self._base_profiles}
            self.approved = {}
            self.chat_approved = set()
            self.reviewer_approved = set()
            self.custom_ids = set()
            self.harness_of = {p.id: p.id for p in self._base_profiles}
            self.error = ""
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return
            except (OSError, ValueError):
                self.error = "Agent registry could not be read; all optional reviewers disabled."
                return
            if not isinstance(raw, dict) or not isinstance(raw.get("reviewers"), dict):
                self.error = "Invalid agent registry; all optional reviewers disabled."
                return
            approvable = self._approvable_base_harnesses()
            for aid, value in raw["reviewers"].items():
                if not isinstance(aid, str) or not isinstance(value, dict):
                    continue
                profile = self.profiles.get(aid)
                harness_id = aid
                is_custom = False
                if profile is None:
                    harness_id = value.get("harness")
                    if (not isinstance(harness_id, str) or harness_id not in approvable
                            or aid in RESERVED_ROUTE_IDS or not ROUTE_ID_RE.fullmatch(aid)):
                        continue
                    base = approvable[harness_id]
                    pool = value.get("pool") or base.pool
                    if pool not in VALID_POOLS:
                        continue
                    if harness_id in ORI_HARNESSES and pool not in ("free", "openrouter"):
                        continue
                    if not base.family and pool not in ("free", "deepseek", "openrouter"):
                        continue
                    label = str(value.get("name") or "").strip()[:120] or aid
                    profile = AgentProfile(aid, label, base.command, base.transport,
                                           base.family, base.restricted_mode, pool)
                    is_custom = True
                else:
                    if (profile.transport not in ("acp", "rpc")
                            or (profile.transport == "rpc" and profile.id not in APPROVABLE_HARNESSES)
                            or (not profile.family and profile.pool not in ("free", "deepseek", "openrouter"))):
                        continue
                    if profile.pool != "subscription" and value.get("pool") != profile.pool:
                        continue
                model = value.get("model")
                try:
                    clean_model = _validate_model_for_pool(aid, profile.pool, model)
                except ValueError:
                    continue
                if (value.get("enabled") is True and value.get("trust_local_mode") is True
                        and value.get("billing_confirmed") is True):
                    if is_custom:
                        self.profiles[aid] = profile
                        self.custom_ids.add(aid)
                        self.harness_of[aid] = harness_id
                    self.approved[aid] = clean_model
                    if aid == "acp-opencode-free":
                        # Older installations may have pinned a different model.
                        name = next(
                            (label for key, label, _ in OPENROUTER_FREE_MODELS if FREE_PINS[key] == clean_model),
                            clean_model.removeprefix("openrouter/").removesuffix(":free"),
                        )
                        self.profiles[aid] = replace(profile, name=name)
                    if value.get("chat_enabled") is True:
                        self.chat_approved.add(aid)
                    rev_flag = value.get("reviewer_enabled")
                    # Preserve legacy single-family configs where reviewer_enabled was omitted.
                    if profile.family and (rev_flag is True or rev_flag is None):
                        self.reviewer_approved.add(aid)

    def executable(self, profile: AgentProfile) -> str:
        return resolve_binary(profile.command[0], extra_dirs=("~/.local/bin",))

    def _can_scan(self, p: AgentProfile) -> bool:
        return p.id in ("rpc-pi", "rpc-codex") or (
            p.transport == "acp"
            and not p.id.startswith("acp-ori-")
            and p.pool == "subscription"
            and p.id not in self.custom_ids
        )

    def _entry(self, p: AgentProfile) -> dict:
        found = bool(self.executable(p))
        rev = p.id in self.reviewer_approved
        chat = p.id in self.chat_approved
        approved = p.id in self.approved
        can_scan = self._can_scan(p)
        model = self.approved.get(p.id, FREE_PINS.get(p.id, ""))
        probe_ts = self.last_probe.get(p.id)
        disc_count = self.discovered_counts.get(p.id)
        if not found:
            status = "missing"
        elif approved:
            status = "approved"
        elif probe_ts is not None:
            status = "discovered"
        else:
            status = "found"
        return {
            "id": p.id,
            "route_id": p.id,
            "name": p.name,
            "version": self.versions.get(p.id, ""),
            "harness": self.harness_of.get(p.id, p.id),
            "executable": p.command[0],
            "transport": p.transport,
            "found": found,
            "family": p.family,
            "reviewer_enabled": rev,
            "pool": p.pool,
            "price_class": _price_class(p.pool),
            "chat_enabled": chat,
            "provider": _provider_label(p.pool, model),
            "model": model,
            "host": "local",
            "status": status,
            "auth_status": "unverified",
            "inference_tested": False,
            "health": "ok" if found else "missing",
            "last_probe_at": probe_ts,
            "discovered_count": disc_count,
            "can_scan": can_scan,
            "custom": p.id in self.custom_ids,
            "capabilities": {"chat": chat, "reviewer": rev, "discovery": can_scan},
        }

    def inventory(self) -> list:
        with self._lock:
            return [self._entry(p) for p in self.profiles.values()]

    def _read_raw_config(self) -> dict:
        if not self.config_path.exists():
            return {"reviewers": {}}
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError("Existing agents.json is malformed; fix or remove it before saving.") from exc
        if not isinstance(raw, dict):
            raise ValueError("Existing agents.json must be a JSON object.")
        reviewers = raw.get("reviewers")
        if reviewers is None:
            raw["reviewers"] = {}
        elif not isinstance(reviewers, dict):
            raise ValueError("Existing agents.json 'reviewers' field must be an object.")
        return raw

    def approve_route(self, route_id: str, *, harness: str = "", name: str = "",
                      model: str = "", pool: str = "", chat_enabled: bool = True,
                      reviewer_enabled: bool = False) -> dict:
        with self._lock:
            if not isinstance(route_id, str) or not ROUTE_ID_RE.fullmatch(route_id) or route_id in RESERVED_ROUTE_IDS:
                raise ValueError("Invalid route_id (use 2-64 lowercase letters, digits, ., _, -).")
            if not isinstance(chat_enabled, bool) or not isinstance(reviewer_enabled, bool):
                raise ValueError("chat_enabled and reviewer_enabled must be booleans.")
            if not chat_enabled and not reviewer_enabled:
                raise ValueError("Enable chat_enabled or reviewer_enabled when approving a route.")
            base_map = {p.id: p for p in self._base_profiles}
            approvable = self._approvable_base_harnesses()
            if route_id in base_map:
                profile = base_map[route_id]
                if (profile.transport not in ("acp", "rpc")
                        or (profile.transport == "rpc" and profile.id not in APPROVABLE_HARNESSES)
                        or (not profile.family and profile.pool not in ("free", "deepseek", "openrouter"))):
                    raise ValueError("This built-in profile is discovery-only and cannot be approved for execution yet.")
                eff_pool = profile.pool
                if pool and pool != eff_pool:
                    raise ValueError(f"Built-in route {route_id} requires pool '{eff_pool}'.")
                if reviewer_enabled and not profile.family:
                    raise ValueError("Multi-provider routes cannot be enabled as independent reviewers.")
                clean_model = _validate_model_for_pool(route_id, eff_pool, model or FREE_PINS.get(route_id, ""))
                entry = {
                    "enabled": True,
                    "trust_local_mode": True,
                    "billing_confirmed": True,
                    "model": clean_model,
                    "chat_enabled": chat_enabled,
                    "reviewer_enabled": reviewer_enabled,
                }
                if eff_pool != "subscription":
                    entry["pool"] = eff_pool
            else:
                if not isinstance(harness, str) or harness not in approvable:
                    raise ValueError("Unknown or unsupported harness for custom route approval.")
                base = approvable[harness]
                eff_pool = pool or base.pool
                if eff_pool not in VALID_POOLS:
                    raise ValueError("Invalid pool (choose free, deepseek, openrouter, or subscription).")
                if harness in ORI_HARNESSES and eff_pool not in ("free", "openrouter"):
                    raise ValueError("ORI harnesses support only free or openrouter pools.")
                if not base.family and eff_pool not in ("free", "deepseek", "openrouter"):
                    raise ValueError("Multi-provider harness requires pool free, deepseek, or openrouter.")
                if reviewer_enabled and not base.family:
                    raise ValueError("Multi-provider routes cannot be enabled as independent reviewers.")
                clean_model = _validate_model_for_pool(route_id, eff_pool, model)
                clean_name = str(name or "").strip()[:120] or clean_model.split("/")[-1]
                entry = {
                    "enabled": True,
                    "trust_local_mode": True,
                    "billing_confirmed": True,
                    "harness": harness,
                    "name": clean_name,
                    "pool": eff_pool,
                    "model": clean_model,
                    "chat_enabled": chat_enabled,
                    "reviewer_enabled": reviewer_enabled,
                }
            raw = self._read_raw_config()
            raw["reviewers"][route_id] = entry
            config.atomic_write_json(self.config_path, raw)
            self.reload()
            return self._entry(self.profiles[route_id])

    def revoke_route(self, route_id: str) -> bool:
        with self._lock:
            if not isinstance(route_id, str) or not route_id.strip():
                raise ValueError("route_id is required.")
            route_id = route_id.strip()
            raw = self._read_raw_config()
            if route_id not in raw["reviewers"] and route_id not in self.approved:
                raise ValueError("Route is not currently registered.")
            raw["reviewers"].pop(route_id, None)
            config.atomic_write_json(self.config_path, raw)
            self.reload()
            return True

    def discover_models(self, aid):
        """Explicit handshake/catalog inspection, not execution or credential validation."""
        with self._lock:
            if not isinstance(aid, str) or aid not in self.profiles:
                raise ValueError("Unknown agent.")
            p = self.profiles[aid]
            approvable = self._approvable_base_harnesses()
            can_approve_harness = aid in approvable
        exe = self.executable(p)
        if not exe:
            raise ValueError("Executable not found on this device.")
        if not self.scan_lock.acquire(blocking=False):
            raise ValueError("Another catalog scan is in progress.")
        try:
            if aid == "rpc-pi":
                with tempfile.TemporaryDirectory(prefix="aigc-pi-catalog-") as cwd:
                    env = AcpExecutionBackend(aid, [exe])._env()
                    proc = subprocess.Popen(
                        [exe, "--list-models"], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                    )
                    try:
                        out, _ = proc.communicate(timeout=10)
                        if proc.returncode or len(out) > 2_000_000:
                            raise ValueError("Pi model catalog unavailable.")
                    finally:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.wait()
                rows = []
                for line in out.decode("utf-8", "replace").splitlines()[1:]:
                    cols = line.split()
                    if len(cols) >= 2 and all(re.fullmatch(r"[A-Za-z0-9_.:/@~+-]{1,200}", v) for v in cols[:2]):
                        rows.append({"id": cols[0] + "/" + cols[1], "name": cols[1], "provider": cols[0]})
                data = {"models": rows[:600], "current": "", "modes": []}
            elif aid == "rpc-codex":
                data = CodexRpcExecutionBackend(aid, exe, probe_timeout_sec=12).discover_models()
            elif p.transport == "acp" and not aid.startswith("acp-ori-"):
                b = AcpExecutionBackend(aid, [exe, *p.command[1:]], read_only_mode=p.restricted_mode, probe_timeout_sec=12)
                data = b.discover_models()
            else:
                raise ValueError("Model discovery for this transport is not implemented.")
            try:
                free_ids = free_pool.fetch_free_ids() if any(row["id"].startswith("openrouter/") for row in data["models"]) else set()
            except Exception:
                free_ids = set()
            with self._lock:
                approved_chat = {k: self.approved[k] for k in self.chat_approved if k in self.approved}
            for row in data["models"]:
                row.setdefault("provider", row["id"].split("/", 1)[0] if "/" in row["id"] else p.name)
                if row["provider"].lower() == "openrouter":
                    row["provider"] = "OpenRouter"
                row["free"] = row["id"] in free_ids
                row["routes"] = [key for key, mod in approved_chat.items() if mod == row["id"]]
                if row["free"]:
                    row["pool_hint"] = "free"
                elif row["id"].endswith(":free"):
                    # Fail-closed: never downgrade an unverified :free model into a paid API pool.
                    row["pool_hint"] = ""
                elif row["id"].startswith("openrouter/"):
                    row["pool_hint"] = "openrouter"
                elif row["id"].startswith("deepseek/"):
                    row["pool_hint"] = "deepseek"
                else:
                    row["pool_hint"] = "subscription" if p.family else ""
                row["can_approve"] = bool(can_approve_harness and row["pool_hint"])
            now = time.time()
            with self._lock:
                self.last_probe[aid] = now
                self.discovered_counts[aid] = len(data["models"])
            data.update(agent=aid, name=p.name, transport=p.transport, can_approve=can_approve_harness,
                        probed_at=now)
            return data
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError("Local model scan failed or timed out.") from exc
        finally:
            self.scan_lock.release()

    def reviewer_ids(self) -> list:
        with self._lock:
            return [aid for aid in self.approved if aid in self.reviewer_approved and aid in self.profiles and self.profiles[aid].family]

    def reviewer_family(self, aid: str) -> str:
        with self._lock:
            p = self.profiles.get(aid)
            return p.family if p is not None else ""

    def chat_ids(self):
        with self._lock:
            return [aid for aid in self.profiles if aid in self.chat_approved and aid in self.approved]

    @staticmethod
    def _free_failure_handler(model: str):
        def _on_failure(error):
            free_pool.record_failure(error, model=model)
        return _on_failure

    def backend(self, aid: str, cancel, on_chunk=None):
        with self._lock:
            if aid not in self.approved:
                raise ValueError("ACP reviewer not enabled by the local operator")
            p = self.profiles[aid]
            model = self.approved[aid]
            harness = self.harness_of.get(aid, aid)
        executable = self.executable(p) or p.command[0]
        command = [executable, *p.command[1:]]
        on_failure = self._free_failure_handler(model) if p.pool == "free" else None
        if p.transport == "rpc" and harness == "rpc-codex":
            return CodexRpcExecutionBackend(
                aid, executable,
                expected_model=model, cancel=cancel, on_chunk=on_chunk,
            )
        if p.transport == "rpc" and harness == "rpc-pi":
            return PiRpcExecutionBackend(
                aid, executable,
                expected_model=model, cancel=cancel, on_chunk=on_chunk,
                pre_prompt=free_pool.check_free_model if p.pool == "free" else None,
                on_failure=on_failure,
            )
        if harness in ORI_HARNESSES:
            command += ["--model", model.removeprefix("openrouter/"), "--", "acp"]
        return AcpExecutionBackend(
            aid, command,
            read_only_mode=p.restricted_mode,
            trusted_providers=(ANY_PROVIDER,),
            expected_model=model, cancel=cancel, on_chunk=on_chunk,
            select_model=p.pool in ("free", "deepseek", "openrouter"),
            pre_prompt=free_pool.check_free_model if p.pool == "free" else None,
            on_failure=on_failure,
        )

    def compose(self, default, aid: str, cancel):
        if aid not in self.reviewer_ids():
            raise ValueError("Reviewer identity is not approved")
        return CompositeExecutionBackend({aid: self.backend(aid, cancel)}, default=default)

"""ExecutionBackend for Agent Client Protocol (ACP) agents over stdio, with a Goose preset.

This module only implements the `ExecutionBackend` extension point from `aigc.core.contracts`; it
does not touch the kernel. It is a text-in / text-out backend: tool use is never granted.

Each `invoke()` starts one agent subprocess and runs `initialize`, `session/new`, `session/set_mode`
(the read-only mode), `session/prompt`, then deletes the session and stops the process.

Read-only is **not assumed**. The kernel requires `read_only_enforced` for every worker and reviewer,
so this backend reports it only when all of these hold:
  * the operator vouched for the agent's underlying provider (`trusted_providers`),
  * the live agent advertises the read-only mode (`read_only_mode`, "chat" for Goose), and
  * the mode switch is confirmed at runtime.
A runtime guard backs that up: every permission request is rejected, `fs/*` and `terminal/*` requests
are refused, and the first tool call the agent reports aborts the run. An agent that delegates to a
tool-using agent of its own (Goose with an `*-acp` provider) is not confined by Goose's chat mode, so
the default `trusted_providers=()` leaves read-only unclaimed.
"""

import itertools
import json
import os
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from aigc.core.budget import Blocked, Cancelled
from aigc.adapters.runner import child_env
from aigc.core.contracts import ExecutionBackend, ProviderCallRequest, ProviderCallResult, ProviderCapabilities

ACP_PROTOCOL_VERSION = 1
ANY_PROVIDER = "*"
PROBE_TTL_SEC = 300.0
_PROBE_CACHE_MAX = 256
_PROBE_CACHE_LOCK = threading.Lock()
_PROBE_CACHE: Dict[Tuple[Any, ...], Tuple[float, ProviderCapabilities, Dict[str, Any]]] = {}
_RPC_METHOD_NOT_FOUND = -32601
_REJECT_KINDS = ("reject_once", "reject_always")


def clear_probe_cache() -> None:
    """Clear the shared module-level ACP probe cache."""
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()



class AcpProtocolError(Exception):
    """The agent broke the protocol, exited, or answered a request with an error."""


class _Timeout(Exception):
    pass


class _Violation(Exception):
    """The agent tried to use a tool while the read-only guard was active."""


class _AcpConnection:
    """One agent subprocess speaking newline-delimited JSON-RPC 2.0 on stdin/stdout."""

    def __init__(self, argv: Sequence[str], cwd: str, env: Mapping[str, str], cancel=None) -> None:
        self.cancel = cancel
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled")
        self.proc = subprocess.Popen(
            list(argv),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        self._inbox: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self._ids = itertools.count(1)
        self.stderr_tail: "deque[str]" = deque(maxlen=20)
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    self._inbox.put(("msg", json.loads(line)))
                except ValueError:
                    self._inbox.put(("bad", line[:200]))
        except (OSError, ValueError):
            pass
        finally:
            self._inbox.put(("eof", None))

    def _read_stderr(self) -> None:
        # Drained continuously: a full stderr pipe would stall the agent.
        try:
            for raw in iter(self.proc.stderr.readline, b""):
                self.stderr_tail.append(raw.decode("utf-8", "replace").rstrip()[:300])
        except (OSError, ValueError):
            pass

    def stderr_hint(self) -> str:
        return " | ".join(list(self.stderr_tail)[-3:])

    def send(self, obj: Mapping[str, Any]) -> None:
        data = (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.flush()
        except (OSError, ValueError) as e:
            raise AcpProtocolError(f"agent closed its input: {e}")

    def notify(self, method: str, params: Mapping[str, Any]) -> None:
        try:
            self.send({"jsonrpc": "2.0", "method": method, "params": dict(params)})
        except AcpProtocolError:
            pass

    def request(self, method: str, params: Mapping[str, Any], deadline: float, handler: Any) -> Dict[str, Any]:
        rid = next(self._ids)
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": dict(params)})
        while True:
            if self.cancel is not None and self.cancel.is_set():
                raise Cancelled("cancelled")
            left = deadline - time.monotonic()
            if left <= 0:
                raise _Timeout()
            try:
                kind, payload = self._inbox.get(timeout=min(left, 0.1) if self.cancel is not None else left)
            except queue.Empty:
                continue
            if kind == "eof":
                hint = self.stderr_hint()
                raise AcpProtocolError("agent exited" + (f" ({hint})" if hint else ""))
            if kind == "bad":
                raise AcpProtocolError(f"malformed output from agent: {payload!r}")
            if not isinstance(payload, dict):
                raise AcpProtocolError("agent sent a non-object message")
            if "method" in payload:
                handler(payload)
            elif payload.get("id") == rid:
                err = payload.get("error")
                if err:
                    msg = err.get("message") if isinstance(err, dict) else err
                    data = err.get("data") if isinstance(err, dict) else None
                    raise AcpProtocolError(f"{method} failed: {msg}" + (f" ({data})" if data else ""))
                result = payload.get("result")
                return result if isinstance(result, dict) else {}

    def terminate(self, grace: float = 2.0) -> None:
        """Stop the agent: close stdin and give it `grace` seconds, then kill its whole process group."""
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        if grace > 0:
            try:
                self.proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
        self.kill()

    def kill(self) -> None:
        if self.proc.pid > 1:
            try:
                if self.proc.pid > 1:
                    os.killpg(self.proc.pid, signal.SIGKILL)  # start_new_session: pgid == pid
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    self.proc.kill()
                except OSError:
                    pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass


class _Guard:
    """Collects the reply and enforces the text-only profile on everything the agent sends us."""

    def __init__(self, conn: _AcpConnection) -> None:
        self.conn = conn
        self.chunks: List[str] = []
        self.denials = 0
        self.mode = ""
        self.on_chunk = None
        self.expected_mode = ""
        self.expected_model = ""

    def __call__(self, msg: Mapping[str, Any]) -> None:
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        mid = msg.get("id")
        if mid is not None:
            self._answer_request(mid, method, params)
        elif method == "session/update":
            self._on_update(params.get("update") if isinstance(params.get("update"), dict) else {})

    def _answer_request(self, mid: Any, method: Any, params: Mapping[str, Any]) -> None:
        if method == "session/request_permission":
            self.denials += 1
            options = params.get("options") if isinstance(params.get("options"), list) else []
            pick = next(
                (o.get("optionId") for o in options if isinstance(o, dict) and o.get("kind") in _REJECT_KINDS and o.get("optionId")),
                None,
            )
            outcome = {"outcome": "selected", "optionId": pick} if pick else {"outcome": "cancelled"}
            self.conn.send({"jsonrpc": "2.0", "id": mid, "result": {"outcome": outcome}})
            return
        # fs/* and terminal/* were not offered in clientCapabilities; answer everything else so the
        # agent never blocks waiting on us.
        self.conn.send(
            {"jsonrpc": "2.0", "id": mid, "error": {"code": _RPC_METHOD_NOT_FOUND, "message": f"unsupported: {method}"}}
        )

    def _on_update(self, update: Mapping[str, Any]) -> None:
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            content = update.get("content")
            if isinstance(content, dict) and content.get("type") == "text":
                text = str(content.get("text") or "")
                self.chunks.append(text)
                if self.on_chunk is not None:
                    self.on_chunk(text)
        elif kind in ("tool_call", "tool_call_update"):
            raise _Violation(f"agent attempted a tool call ({update.get('title') or update.get('toolCallId') or kind})")
        elif kind == "current_mode_update":
            self.mode = str(update.get("currentModeId") or "")
            if self.expected_mode and self.mode != self.expected_mode:
                raise _Violation("agent changed its restricted mode during execution")
        elif kind == "config_option_update":
            options = update.get("configOptions")
            for option in options if isinstance(options, list) else []:
                if not isinstance(option, dict) or "currentValue" not in option:
                    continue
                if self.expected_mode and (option.get("category") == "mode" or option.get("id") == "mode") and option["currentValue"] != self.expected_mode:
                    raise _Violation("agent changed its restricted mode during execution")
                if self.expected_model and (option.get("category") == "model" or option.get("id") == "model") and option["currentValue"] != self.expected_model:
                    raise _Violation("agent changed its pinned model during execution")


def _option_value(config_options: Any, option_id: str) -> str:
    if isinstance(config_options, list):
        for opt in config_options:
            if isinstance(opt, dict) and opt.get("id") == option_id:
                return str(opt.get("currentValue") or "")
    return ""


def _mode_option(new_result: Mapping[str, Any]) -> Mapping[str, Any]:
    return next((o for o in (new_result.get("configOptions") or [])
                 if isinstance(o, dict) and o.get("category") == "mode" and o.get("id")), {})


def _advertised_modes(new_result: Mapping[str, Any]) -> List[str]:
    modes = new_result.get("modes")
    avail = modes.get("availableModes") if isinstance(modes, dict) else None
    if isinstance(avail, list) and avail:
        return [str(m["id"]) for m in avail if isinstance(m, dict) and m.get("id")]
    return [str(m["value"]) for m in _mode_option(new_result).get("options", [])
            if isinstance(m, dict) and m.get("value")]


def _model_value(new_result: Mapping[str, Any]) -> str:
    model = _option_value(new_result.get("configOptions"), "model")
    if model:
        return model
    models = new_result.get("models") or {}
    return str(models.get("currentModelId") or "") if isinstance(models, dict) else ""


def resolve_binary(name: str, override: str = "", extra_dirs: Iterable[str] = ()) -> str:
    """Absolute path of `name`: explicit override, then PATH, then `extra_dirs` (never a shell function)."""
    if override:
        p = Path(override).expanduser()
        return str(p) if p.is_file() and os.access(str(p), os.X_OK) else ""
    found = shutil.which(name)
    if found:
        return found
    for d in extra_dirs:
        p = Path(d).expanduser() / name
        if p.is_file() and os.access(str(p), os.X_OK):
            return str(p)
    return ""


class AcpExecutionBackend:
    """ExecutionBackend for one ACP agent, served under a single `aid`."""

    def __init__(
        self,
        aid: str,
        command: Sequence[str],
        read_only_mode: str = "chat",
        trusted_providers: Iterable[str] = (),
        provider_option: str = "provider",
        extra_env: Optional[Mapping[str, str]] = None,
        probe_timeout_sec: float = 20.0,
        probe_ttl_sec: float = PROBE_TTL_SEC,
        cancel=None,
        expected_model: str = "",
        on_chunk=None,
        select_model=False,
        pre_prompt=None,
        on_failure=None,
        cwd: str = "",
    ) -> None:
        if not command or not str(command[0]):
            raise ValueError("command must name the agent executable")
        self.aid = aid
        self.cancel = cancel
        self.expected_model = expected_model
        self.on_chunk = on_chunk
        self.select_model = select_model
        self.pre_prompt = pre_prompt
        self.on_failure = on_failure
        self.cwd = str(cwd or "")
        self.command = [str(c) for c in command]
        self.read_only_mode = read_only_mode
        self.trusted_providers = frozenset(str(p) for p in trusted_providers)
        self.provider_option = provider_option
        self.extra_env = dict(extra_env or {})
        self.probe_timeout_sec = float(probe_timeout_sec)
        self.probe_ttl_sec = float(probe_ttl_sec)
        self._probe_lock = threading.Lock()
        self._probe_cache: Optional[Tuple[float, ProviderCapabilities, Dict[str, Any]]] = None

    # -- helpers

    def _env(self) -> Dict[str, str]:
        env = child_env(self.aid)
        for key in list(env):
            if key.endswith(("_API_KEY", "_AUTH_TOKEN", "_ACCESS_TOKEN")):
                env.pop(key, None)
        env.update(self.extra_env)
        return env

    def _select_model(self, conn, guard, new, deadline):
        if not self.select_model or _model_value(new) == self.expected_model:
            return new
        opt = next((o for o in new.get("configOptions", []) if isinstance(o, dict)
                    and o.get("id") == "model" and o.get("category") == "model"), {})
        if not self.expected_model or not any(isinstance(x, dict) and x.get("value") == self.expected_model
                                              for x in opt.get("options", [])):
            raise AcpProtocolError("pinned model not advertised by ACP agent")
        changed = conn.request("session/set_config_option", {"sessionId": new["sessionId"],
                               "configId": opt["id"], "value": self.expected_model}, deadline, guard)
        if _model_value(changed) != self.expected_model:
            raise AcpProtocolError("ACP model selection was not confirmed")
        # Retain advertised mode options when an agent sends a partial response.
        options = {o["id"]: o for o in new.get("configOptions", []) if isinstance(o, dict) and o.get("id")}
        for o in changed["configOptions"]:
            if isinstance(o, dict) and o.get("id"):
                options[o["id"]] = dict(options.get(o["id"], {}), **o)
        return dict(new, configOptions=list(options.values()))

    def _assess(self, new_result: Mapping[str, Any]) -> Tuple[bool, str]:
        """Whether the live session lets us claim read-only, and why not when it doesn't."""
        provider = _option_value(new_result.get("configOptions"), self.provider_option)
        if self.expected_model and _model_value(new_result) != self.expected_model:
            return False, "configured model does not match the live ACP session"
        if not self.trusted_providers:
            return False, "read-only not claimed: no trusted_providers configured for this agent"
        if ANY_PROVIDER not in self.trusted_providers and provider not in self.trusted_providers:
            return False, f"read-only not claimed: provider {provider or '(unknown)'!r} is not trusted to confine tools"
        if self.read_only_mode not in _advertised_modes(new_result):
            return False, f"agent does not advertise a {self.read_only_mode!r} mode"
        return True, ""

    def _open(self, cwd: str, deadline: float, guard_holder: List[_Guard]) -> Tuple[_AcpConnection, _Guard, Dict[str, Any], Dict[str, Any]]:
        conn = _AcpConnection(self.command, cwd, self._env(), self.cancel)
        guard = _Guard(conn)
        guard_holder.append(guard)
        try:
            init = conn.request(
                "initialize",
                {
                    "protocolVersion": ACP_PROTOCOL_VERSION,
                    "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                    "clientInfo": {"name": "ai-groupchat", "version": "1"},
                },
                deadline,
                guard,
            )
            if init.get("protocolVersion") != ACP_PROTOCOL_VERSION:
                raise AcpProtocolError("unsupported ACP protocol version")
            new = conn.request("session/new", {"cwd": cwd, "mcpServers": []}, deadline, guard)
            if not new.get("sessionId"):
                raise AcpProtocolError("agent did not return a session ID")
        except BaseException:
            conn.kill()
            raise
        return conn, guard, init, new

    def _delete_session(self, conn: _AcpConnection, guard: _Guard, init: Mapping[str, Any], sid: str) -> None:
        caps = init.get("agentCapabilities") if isinstance(init.get("agentCapabilities"), dict) else {}
        sess = caps.get("sessionCapabilities") if isinstance(caps.get("sessionCapabilities"), dict) else {}
        for method in ("session/delete", "session/close"):
            if method.split("/")[1] in sess:
                try:
                    conn.request(method, {"sessionId": sid}, time.monotonic() + 3.0, guard)
                except (AcpProtocolError, _Timeout, _Violation):
                    pass
                return

    def discover_models(self):
        """Handshake only; do not select a model or submit a prompt."""
        import re
        with tempfile.TemporaryDirectory(prefix="aigc-acp-catalog-") as scratch:
            conn = None
            try:
                conn, guard, init, new = self._open(scratch, time.monotonic()+self.probe_timeout_sec, [])
                rows = []
                for option in new.get("configOptions") or []:
                    if not isinstance(option, dict) or option.get("category") != "model":
                        continue
                    for item in option.get("options") or []:
                        if not isinstance(item, dict):
                            continue
                        value=item.get("value")
                        if isinstance(value,str):
                            rows.append((value,item.get("name",value)))
                for item in (new.get("models") or {}).get("availableModels", []):
                    if isinstance(item,dict):
                        rows.append((item.get("modelId"),item.get("name")))
                result={}
                for value,label in rows:
                    if isinstance(value,str) and re.fullmatch(r"[A-Za-z0-9_.:/@~+-]{1,200}",value):
                        result[value]={"id":value,"name":str(label or value)[:160]}
                current=_model_value(new)
                if not result and isinstance(current,str) and re.fullmatch(r"[A-Za-z0-9_.:/@~+-]{1,200}",current):
                    result[current]={"id":current,"name":current}
                self._delete_session(conn,guard,init,new["sessionId"])
                return {"models":list(result.values())[:600],"current":current if current in result else "",
                        "modes":_advertised_modes(new)}
            finally:
                if conn is not None:conn.terminate()

    # -- probing

    def _probe_cache_key(self, cwd: Optional[str] = None) -> Tuple[Any, ...]:
        exe = resolve_binary(self.command[0]) if not os.path.isabs(self.command[0]) else self.command[0]
        eff_cwd = self.cwd if cwd is None else str(cwd or "")
        return (
            self.aid,
            exe or self.command[0],
            tuple(self.command),
            eff_cwd,
            self.read_only_mode,
            tuple(sorted(self.trusted_providers)),
            self.provider_option,
            self.expected_model,
            bool(self.select_model),
            tuple(sorted(self.extra_env.items())),
        )

    def _get_cached_probe(self, now: Optional[float] = None) -> Optional[Tuple[ProviderCapabilities, Dict[str, Any]]]:
        t = time.monotonic() if now is None else now
        if self._probe_cache is not None and (t - self._probe_cache[0]) < self.probe_ttl_sec:
            return self._probe_cache[1], dict(self._probe_cache[2])
        key = self._probe_cache_key()
        with _PROBE_CACHE_LOCK:
            entry = _PROBE_CACHE.get(key)
        if entry is not None and (t - entry[0]) < self.probe_ttl_sec:
            return entry[1], dict(entry[2])
        return None

    def _store_cached_probe(
        self,
        caps: ProviderCapabilities,
        info: Dict[str, Any],
        now: Optional[float] = None,
    ) -> None:
        t = time.monotonic() if now is None else now
        entry = (t, caps, dict(info))
        self._probe_cache = entry
        key = self._probe_cache_key()
        with _PROBE_CACHE_LOCK:
            if len(_PROBE_CACHE) >= _PROBE_CACHE_MAX and key not in _PROBE_CACHE:
                expired = [k for k, v in _PROBE_CACHE.items() if (t - v[0]) >= self.probe_ttl_sec]
                for k in expired:
                    _PROBE_CACHE.pop(k, None)
                if len(_PROBE_CACHE) >= _PROBE_CACHE_MAX:
                    oldest_key = min(_PROBE_CACHE, key=lambda k: _PROBE_CACHE[k][0])
                    _PROBE_CACHE.pop(oldest_key, None)
            _PROBE_CACHE[key] = entry

    def probe(self, force: bool = False) -> Tuple[ProviderCapabilities, Dict[str, Any]]:
        """Handshake (no model call): capabilities plus what the agent reported. Shared TTL cache."""
        with self._probe_lock:
            if self.cancel is not None and self.cancel.is_set():
                raise Cancelled("cancelled")
            now = time.monotonic()
            if not force:
                cached = self._get_cached_probe(now)
                if cached is not None:
                    return cached
            caps, info = self._probe_uncached()
            self._store_cached_probe(caps, info, time.monotonic())
            return caps, dict(info)

    def _probe_uncached(self) -> Tuple[ProviderCapabilities, Dict[str, Any]]:
        exe = resolve_binary(self.command[0]) if not os.path.isabs(self.command[0]) else self.command[0]
        if not exe or not os.path.isfile(exe):
            return (
                ProviderCapabilities(
                    aid=self.aid,
                    installed=False,
                    read_only_enforced=False,
                    enforcement_method="none",
                    reason=f"{self.command[0]} binary not found",
                ),
                {},
            )
        scratch = tempfile.mkdtemp(prefix="aigc-acp-probe-")
        guard_holder: List[_Guard] = []
        conn: Optional[_AcpConnection] = None
        try:
            deadline = time.monotonic() + self.probe_timeout_sec
            conn, guard, init, new = self._open(scratch, deadline, guard_holder)
            sid = str(new.get("sessionId") or "")
            new = self._select_model(conn, guard, new, deadline)
            enforced, why = self._assess(new)
            agent = init.get("agentInfo") if isinstance(init.get("agentInfo"), dict) else {}
            info = {
                "agent": f"{agent.get('name', '')} {agent.get('version', '')}".strip(),
                "modes": _advertised_modes(new),
                "provider": _option_value(new.get("configOptions"), self.provider_option),
            }
            if sid:
                self._delete_session(conn, guard, init, sid)
            conn.terminate()
            conn = None
            return (
                ProviderCapabilities(
                    aid=self.aid,
                    installed=True,
                    read_only_enforced=enforced,
                    enforcement_method=f"acp-{self.read_only_mode}-mode-guard" if enforced else "none",
                    supports_schema=False,
                    supports_tools_disable=False,
                    reason=why,
                ),
                info,
            )
        except (AcpProtocolError, _Timeout, _Violation, OSError) as e:
            detail = "handshake timed out" if isinstance(e, _Timeout) else str(e)
            return (
                ProviderCapabilities(
                    aid=self.aid,
                    installed=True,
                    read_only_enforced=False,
                    enforcement_method="none",
                    reason=f"ACP handshake failed: {detail}",
                ),
                {},
            )
        finally:
            if conn is not None:
                conn.kill()
            shutil.rmtree(scratch, ignore_errors=True)

    # -- ExecutionBackend

    def capabilities(self, aid: str, role: str) -> ProviderCapabilities:
        if aid != self.aid:
            return ProviderCapabilities(
                aid=aid,
                installed=False,
                read_only_enforced=False,
                enforcement_method="none",
                reason=f"{aid} is not served by the {self.aid} ACP backend",
            )
        return self.probe()[0]

    def invoke(self, request: ProviderCallRequest) -> ProviderCallResult:
        if request.aid != self.aid:
            raise Blocked(f"{request.aid} is not served by the {self.aid} ACP backend")

        cached = self._get_cached_probe()
        if cached is not None:
            caps = cached[0]
            if not caps.installed:
                raise Blocked(caps.reason or f"{request.aid} is not installed")
            if request.require_read_only and not caps.read_only_enforced:
                raise Blocked(f"read-only execution required for {request.aid}: {caps.reason or 'not enforced'}")
        else:
            # Verify static preconditions without spawning a separate pre-probe subprocess;
            # live capabilities and read-only enforcement are verified on the turn's session below.
            exe = resolve_binary(self.command[0]) if not os.path.isabs(self.command[0]) else self.command[0]
            if not exe or not os.path.isfile(exe):
                raise Blocked(f"{self.command[0]} binary not found")
            if request.require_read_only and not self.trusted_providers:
                raise Blocked(
                    f"read-only execution required for {request.aid}: "
                    "read-only not claimed: no trusted_providers configured for this agent"
                )

        t0 = time.monotonic()
        deadline = t0 + max(1.0, float(request.timeout_sec))
        req_cwd = request.cwd or self.cwd
        own_cwd = not req_cwd
        cwd = req_cwd or tempfile.mkdtemp(prefix="aigc-acp-")
        guard_holder: List[_Guard] = []
        conn: Optional[_AcpConnection] = None
        meta: Dict[str, Any] = {"backend": "acp"}
        sid = ""

        def result(ok: bool, **kw: Any) -> ProviderCallResult:
            if not ok and self.on_failure:
                self.on_failure(kw.get("error", ""))
            guard = guard_holder[0] if guard_holder else None
            if guard is not None:
                meta["permission_denials"] = guard.denials
            return ProviderCallResult(
                ok=ok, latency_sec=round(time.monotonic() - t0, 3), meta=meta, model_version=meta.get("model_version", ""), **kw
            )

        try:
            conn, guard, init, new = self._open(cwd, deadline, guard_holder)
            sid = str(new.get("sessionId") or "")
            new = self._select_model(conn, guard, new, deadline)
            agent = init.get("agentInfo") if isinstance(init.get("agentInfo"), dict) else {}
            meta.update(
                session_id=sid,
                agent=f"{agent.get('name', '')} {agent.get('version', '')}".strip(),
                provider=_option_value(new.get("configOptions"), self.provider_option),
            )
            model = _model_value(new)
            meta["model_version"] = model or meta["agent"]

            enforced, why = self._assess(new)
            self._store_cached_probe(
                ProviderCapabilities(
                    aid=self.aid,
                    installed=True,
                    read_only_enforced=enforced,
                    enforcement_method=f"acp-{self.read_only_mode}-mode-guard" if enforced else "none",
                    supports_schema=False,
                    supports_tools_disable=False,
                    reason=why,
                ),
                {
                    "agent": meta["agent"],
                    "modes": _advertised_modes(new),
                    "provider": meta["provider"],
                },
            )

            if request.model and model != request.model:
                raise Blocked("requested model does not match the live ACP session")
            if request.effort:
                raise Blocked("ACP effort overrides are not supported yet")
            if request.require_read_only and not enforced:
                raise Blocked(f"read-only execution required for {request.aid}: {why}")
            guard.expected_model = self.expected_model or request.model
            if self.read_only_mode in _advertised_modes(new):
                modes = new.get("modes") or {}
                legacy = isinstance(modes, dict) and any(
                    isinstance(m, dict) and m.get("id") == self.read_only_mode
                    for m in modes.get("availableModes", []))
                if legacy:
                    conn.request("session/set_mode", {"sessionId": sid, "modeId": self.read_only_mode}, deadline, guard)
                else:
                    option = _mode_option(new)
                    changed = conn.request("session/set_config_option",
                                           {"sessionId": sid, "configId": option["id"],
                                            "value": self.read_only_mode}, deadline, guard)
                    if _option_value(changed.get("configOptions"), option["id"]) != self.read_only_mode:
                        raise AcpProtocolError("ACP mode configuration was not confirmed")
                    changed_model = _model_value(changed)
                    if guard.expected_model and changed_model and changed_model != guard.expected_model:
                        raise _Violation("agent changed its pinned model during mode negotiation")
                if guard.mode and guard.mode != self.read_only_mode:
                    raise AcpProtocolError(f"agent switched to mode {guard.mode!r}, not {self.read_only_mode!r}")
                meta["mode"] = self.read_only_mode
            elif request.require_read_only:
                raise Blocked(f"read-only execution required for {request.aid}: agent has no {self.read_only_mode!r} mode")

            guard.expected_mode = self.read_only_mode
            guard.expected_model = self.expected_model or request.model
            guard.on_chunk = self.on_chunk
            if self.pre_prompt:
                self.pre_prompt(self.expected_model)
            if self.cancel is not None and self.cancel.is_set():
                raise Cancelled("cancelled")
            if time.monotonic() >= deadline:
                raise _Timeout()
            blocks = []
            if request.system_prompt:
                blocks.append({"type": "text", "text": request.system_prompt})
            blocks.append({"type": "text", "text": request.prompt})
            try:
                done = conn.request("session/prompt", {"sessionId": sid, "prompt": blocks}, deadline, guard)
            except _Timeout:
                conn.notify("session/cancel", {"sessionId": sid})
                conn.kill()
                return result(False, error=f"timed out after {float(request.timeout_sec):g}s", timed_out=True)
            except _Violation as v:
                conn.notify("session/cancel", {"sessionId": sid})
                conn.kill()
                return result(False, aborted=str(v), error=str(v))

            stop = str(done.get("stopReason") or "")
            meta["stop_reason"] = stop
            text = "".join(guard.chunks)
            self._delete_session(conn, guard, init, sid)
            if stop == "end_turn":
                return result(True, text=text)
            return result(False, text=text, error=f"agent stopped with stopReason={stop or 'missing'}")
        except _Timeout:
            return result(False, error=f"timed out after {float(request.timeout_sec):g}s", timed_out=True)
        except _Violation as v:
            return result(False, aborted=str(v), error=str(v))
        except AcpProtocolError as e:
            return result(False, error=f"ACP error: {e}")
        except OSError as e:
            return result(False, error=f"could not run {self.command[0]}: {e}")
        finally:
            if conn is not None:
                if self.cancel is not None and self.cancel.is_set():
                    conn.kill()
                else:
                    conn.terminate(grace=2.0)
            if own_cwd:
                shutil.rmtree(cwd, ignore_errors=True)


def goose_acp_backend(
    aid: str = "goose",
    binary: str = "",
    trusted_providers: Iterable[str] = (),
    **kwargs: Any,
) -> AcpExecutionBackend:
    """Backend for `goose acp`. `trusted_providers` names Goose providers that call a model API directly
    (and so are confined by Goose's chat mode); leave it empty to never claim read-only."""
    exe = resolve_binary("goose", override=binary, extra_dirs=("~/.local/bin",)) or (binary or "goose")
    return AcpExecutionBackend(
        aid=aid,
        command=[exe, "acp"],
        read_only_mode="chat",
        trusted_providers=trusted_providers,
        provider_option="provider",
        **kwargs,
    )


class CompositeExecutionBackend:
    """Route each `aid` to its own ExecutionBackend, so ACP agents can sit beside the CLI adapters."""

    def __init__(self, backends: Mapping[str, ExecutionBackend], default: Optional[ExecutionBackend] = None) -> None:
        self.backends = dict(backends)
        self.default = default

    def _for(self, aid: str) -> Optional[ExecutionBackend]:
        return self.backends.get(aid, self.default)

    def capabilities(self, aid: str, role: str) -> ProviderCapabilities:
        backend = self._for(aid)
        if backend is None:
            return ProviderCapabilities(
                aid=aid, installed=False, read_only_enforced=False, enforcement_method="none", reason=f"no backend for {aid}"
            )
        return backend.capabilities(aid, role)

    def invoke(self, request: ProviderCallRequest) -> ProviderCallResult:
        backend = self._for(request.aid)
        if backend is None:
            raise Blocked(f"no backend registered for {request.aid}")
        return backend.invoke(request)

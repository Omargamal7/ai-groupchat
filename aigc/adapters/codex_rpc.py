"""Codex app-server JSON-RPC execution backend (`codex app-server --stdio`).

Uses Python 3.9+ stdlib only. Performs `initialize` -> `initialized`, supports
zero-inference `model/list` discovery, runs ephemeral read-only threads via
`thread/start` + `turn/start`, streams `item/agentMessage/delta`, and enforces
process-group cancellation on Stop.
"""
from collections import deque
import json
import os
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Callable, Dict, Mapping, Optional

from aigc import config
from aigc.adapters.runner import child_env
from aigc.core.budget import Cancelled
from aigc.core.contracts import ProviderCallRequest, ProviderCallResult, ProviderCapabilities

_READ_CHUNK_BYTES = 4096
_MAX_LINE_BYTES = 4_000_000
_STDERR_TAIL_MAXLEN = 20
_SECRET_ENV_SUFFIXES = ("_API_KEY", "_AUTH_TOKEN", "_ACCESS_TOKEN")


def _drain_stderr(stream, tail_buf: deque, lock: threading.Lock) -> None:
    """Continuously drain child stderr into a bounded deque to avoid pipe stalls."""
    try:
        for raw in iter(lambda: stream.readline(_READ_CHUNK_BYTES), b""):
            line = raw.decode("utf-8", "replace").strip()[:300]
            if line:
                with lock:
                    tail_buf.append(line)
    except (OSError, ValueError):
        pass


class CodexRpcExecutionBackend:
    """Bounded, read-only Codex app-server RPC backend implementing ExecutionBackend."""

    def __init__(
        self,
        aid: str,
        executable: str,
        *,
        expected_model: str = "",
        cancel=None,
        on_chunk: Optional[Callable[[str], None]] = None,
        extra_env: Optional[Mapping[str, str]] = None,
        probe_timeout_sec: float = 12.0,
    ):
        self.aid = aid
        self.executable = executable
        self.expected_model = expected_model.strip()
        self.cancel = cancel
        self.on_chunk = on_chunk
        self.extra_env = dict(extra_env or {})
        self.probe_timeout_sec = probe_timeout_sec
        self._next_id = 0
        self._streams_lock = threading.Lock()
        self._streams: Dict[object, dict] = {}
        self.last_stderr_tail: deque = deque(maxlen=_STDERR_TAIL_MAXLEN)

    def _next_req_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _env(self) -> Dict[str, str]:
        env = child_env(self.aid)
        for key in list(env):
            if key.upper().endswith(_SECRET_ENV_SUFFIXES):
                env.pop(key, None)
        env.update(self.extra_env)
        return env

    def _stderr_hint(self, proc, wait: bool = False) -> str:
        if proc is None:
            return ""
        with self._streams_lock:
            state = self._streams.get(proc)
        if not state:
            return ""
        if wait:
            state["stderr_thread"].join(timeout=0.5)
        elif proc.poll() is not None:
            state["stderr_thread"].join(timeout=0.1)
        with state["stderr_lock"]:
            lines = list(state["stderr_tail"])[-5:]
        return " | ".join(lines)

    def _with_stderr(self, proc, message: str, wait: bool = False) -> str:
        if "(stderr:" in message:
            return message
        hint = self._stderr_hint(proc, wait=wait)
        return f"{message} (stderr: {hint})" if hint else message

    def _kill_proc(self, proc) -> None:
        if proc is None:
            return
        with self._streams_lock:
            state = self._streams.pop(proc, None)
        if proc.pid and proc.pid > 1:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
        else:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        stderr_thread = state["stderr_thread"] if state else None
        if stderr_thread is not None:
            stderr_thread.join(timeout=1.0)
        for pipe, still_reading in (
            (proc.stdin, False),
            (proc.stdout, False),
            (proc.stderr, stderr_thread is not None and stderr_thread.is_alive()),
        ):
            if pipe is not None and not still_reading:
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass

    def _spawn(self, cwd: str):
        proc = subprocess.Popen(
            [self.executable, "app-server", "--stdio"],
            cwd=cwd,
            env=self._env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        stderr_tail: deque = deque(maxlen=_STDERR_TAIL_MAXLEN)
        stderr_lock = threading.Lock()
        stderr_thread = threading.Thread(
            target=_drain_stderr,
            args=(proc.stderr, stderr_tail, stderr_lock),
            daemon=True,
        )
        stderr_thread.start()
        with self._streams_lock:
            self._streams[proc] = {
                "buf": bytearray(),
                "stderr_tail": stderr_tail,
                "stderr_lock": stderr_lock,
                "stderr_thread": stderr_thread,
            }
            self.last_stderr_tail = stderr_tail
        return proc

    def _send(self, proc, payload: dict) -> None:
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(raw)
        proc.stdin.flush()

    def _read_line(self, proc, deadline: float):
        fd = proc.stdout.fileno()
        with self._streams_lock:
            state = self._streams.get(proc)
        buf = state["buf"] if state is not None else bytearray()
        while True:
            if self.cancel is not None and self.cancel.is_set():
                raise Cancelled("Cancelled by user")
            nl = buf.find(b"\n")
            if nl != -1:
                if nl > _MAX_LINE_BYTES:
                    raise ValueError("Codex RPC response line exceeded 4 MB limit")
                line = bytes(buf[:nl])
                del buf[:nl + 1]
                return line.decode("utf-8", "replace")
            if len(buf) > _MAX_LINE_BYTES:
                raise ValueError("Codex RPC response line exceeded 4 MB limit")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex app-server RPC timed out")
            ready, _, _ = select.select([fd], [], [], min(0.05, remaining))
            if not ready:
                if proc.poll() is not None:
                    ready, _, _ = select.select([fd], [], [], 0)
                    if not ready:
                        if buf:
                            line = bytes(buf).decode("utf-8", "replace")
                            buf.clear()
                            return line
                        return None
                else:
                    continue
            chunk = os.read(fd, _READ_CHUNK_BYTES)
            if not chunk:
                if buf:
                    line = bytes(buf).decode("utf-8", "replace")
                    buf.clear()
                    return line
                return None
            buf.extend(chunk)

    def _decline_server_request(self, proc, msg: dict) -> None:
        if "id" in msg and "method" in msg:
            try:
                self._send(proc, {
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32000, "message": "Interactive approvals are disabled in read-only RPC mode."},
                })
            except OSError:
                pass

    def _rpc(self, proc, method: str, params: dict, deadline: float, on_event=None) -> dict:
        rid = self._next_req_id()
        self._send(proc, {"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            line = self._read_line(proc, deadline)
            if line is None:
                raise ValueError(
                    self._with_stderr(proc, f"Codex app-server closed before responding to {method}.", wait=True)
                )
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == rid and ("result" in msg or "error" in msg):
                if msg.get("error") is not None:
                    err = msg["error"]
                    detail = err.get("message") if isinstance(err, dict) else str(err)
                    raise ValueError(self._with_stderr(proc, f"Codex {method} failed: {detail}"))
                res = msg.get("result")
                return res if isinstance(res, dict) else {}
            if "id" in msg and "method" in msg:
                self._decline_server_request(proc, msg)
            elif on_event is not None and "method" in msg:
                on_event(msg)

    def _handshake(self, proc, deadline: float) -> dict:
        res = self._rpc(
            proc,
            "initialize",
            {"clientInfo": {"name": "aigc", "version": config.VERSION}},
            deadline,
        )
        self._send(proc, {"jsonrpc": "2.0", "method": "initialized", "params": {}})
        return res

    def discover_models(self) -> dict:
        deadline = time.monotonic() + self.probe_timeout_sec
        scratch = tempfile.mkdtemp(prefix="aigc-codex-rpc-catalog-")
        proc = None
        try:
            proc = self._spawn(scratch)
            self._handshake(proc, deadline)
            res = self._rpc(proc, "model/list", {}, deadline)
            items = res.get("data") if isinstance(res.get("data"), list) else []
            models = []
            for item in items:
                if not isinstance(item, dict) or item.get("hidden") is True:
                    continue
                mid = str(item.get("model") or item.get("id") or "").strip()
                if not mid:
                    continue
                name = str(item.get("displayName") or mid).strip()
                models.append({"id": mid, "name": name, "provider": "OpenAI"})
            return {"models": models[:200], "current": "", "modes": ["read-only"]}
        finally:
            self._kill_proc(proc)
            shutil.rmtree(scratch, ignore_errors=True)

    def capabilities(self, aid: str, role: str) -> ProviderCapabilities:
        installed = bool(self.executable and (os.path.isfile(self.executable) or shutil.which(self.executable)))
        if not installed:
            return ProviderCapabilities(
                aid=aid, installed=False, read_only_enforced=False,
                enforcement_method="none", reason="Codex executable not found.",
            )
        return ProviderCapabilities(
            aid=aid,
            installed=True,
            read_only_enforced=True,
            enforcement_method="codex-app-server-read-only",
            supports_schema=True,
            supports_tools_disable=False,
        )

    def invoke(self, request: ProviderCallRequest) -> ProviderCallResult:
        t0 = time.monotonic()
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled("Cancelled by user")
        if request.model and self.expected_model and request.model != self.expected_model:
            return ProviderCallResult(
                ok=False,
                error=f"Pinned model mismatch: requested {request.model}, approved {self.expected_model}.",
                latency_sec=time.monotonic() - t0,
            )
        timeout_sec = max(1.0, float(request.timeout_sec or 180.0))
        deadline = t0 + timeout_sec
        probe_deadline = min(deadline, t0 + self.probe_timeout_sec)
        scratch = tempfile.mkdtemp(prefix="aigc-codex-rpc-")
        proc = None
        thread_id = ""
        turn_id = ""
        chunks = []
        final_text = ""
        completed = False
        turn_error = ""
        target_model = self.expected_model or (request.model or "").strip()
        model_version = target_model

        def handle_event(msg: dict) -> None:
            nonlocal final_text, completed, turn_error
            method = msg.get("method")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if method == "item/agentMessage/delta":
                delta = params.get("delta")
                if isinstance(delta, str) and delta:
                    chunks.append(delta)
                    if self.on_chunk:
                        self.on_chunk(delta)
            elif method == "item/completed":
                item = params.get("item") if isinstance(params.get("item"), dict) else {}
                if item.get("type") == "agentMessage" and isinstance(item.get("text"), str) and item["text"]:
                    final_text = item["text"]
            elif method == "turn/completed":
                turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                status = str(turn.get("status") or "completed").lower()
                if status == "completed":
                    completed = True
                else:
                    err_obj = turn.get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        turn_error = str(err_obj["message"])
                    else:
                        turn_error = f"Codex turn ended with status '{status}'."
                    completed = True

        try:
            proc = self._spawn(scratch)
            self._handshake(proc, probe_deadline)
            thread_params = {
                "cwd": scratch,
                "ephemeral": True,
                "approvalPolicy": "never",
                "sandbox": "read-only",
            }
            if target_model:
                thread_params["model"] = target_model
            if request.system_prompt:
                thread_params["developerInstructions"] = request.system_prompt
            t_res = self._rpc(proc, "thread/start", thread_params, probe_deadline, on_event=handle_event)
            t_obj = t_res.get("thread") if isinstance(t_res.get("thread"), dict) else {}
            thread_id = str(t_obj.get("id") or t_res.get("threadId") or "").strip()
            if not thread_id:
                return ProviderCallResult(
                    ok=False,
                    error=self._with_stderr(proc, "Codex thread/start did not return a threadId."),
                    latency_sec=time.monotonic() - t0,
                )
            actual_model = str(t_res.get("model") or t_obj.get("model") or "").strip()
            if target_model and actual_model and actual_model != target_model:
                return ProviderCallResult(
                    ok=False,
                    error=f"Model mismatch: expected {target_model}, Codex reported {actual_model}.",
                    model_version=actual_model,
                    latency_sec=time.monotonic() - t0,
                )
            model_version = actual_model or target_model

            turn_params = {
                "threadId": thread_id,
                "input": [{"type": "text", "text": request.prompt}],
                "approvalPolicy": "never",
            }
            if target_model:
                turn_params["model"] = target_model
            if request.effort:
                turn_params["effort"] = request.effort
            if request.output_schema is not None:
                turn_params["outputSchema"] = request.output_schema
            turn_res = self._rpc(proc, "turn/start", turn_params, probe_deadline, on_event=handle_event)
            turn_obj = turn_res.get("turn") if isinstance(turn_res.get("turn"), dict) else {}
            turn_id = str(turn_obj.get("id") or turn_res.get("turnId") or "").strip()

            while not completed:
                line = self._read_line(proc, deadline)
                if line is None:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and "method" in msg:
                    self._decline_server_request(proc, msg)
                elif "method" in msg:
                    handle_event(msg)

            if not completed:
                return ProviderCallResult(
                    ok=False,
                    error=self._with_stderr(
                        proc,
                        "Codex app-server exited prematurely before turn/completed.",
                        wait=True,
                    ),
                    model_version=model_version,
                    latency_sec=time.monotonic() - t0,
                )
            if turn_error:
                return ProviderCallResult(
                    ok=False,
                    error=self._with_stderr(proc, turn_error),
                    model_version=model_version,
                    latency_sec=time.monotonic() - t0,
                )
            streamed = "".join(chunks)
            text = streamed if streamed.strip() else final_text
            if not text.strip():
                return ProviderCallResult(
                    ok=False,
                    error=self._with_stderr(proc, "Codex app-server returned an empty response."),
                    model_version=model_version,
                    latency_sec=time.monotonic() - t0,
                )
            return ProviderCallResult(
                ok=True,
                text=text,
                model_version=model_version,
                latency_sec=time.monotonic() - t0,
            )
        except Cancelled:
            if proc is not None and proc.poll() is None and thread_id and turn_id:
                try:
                    self._send(proc, {
                        "jsonrpc": "2.0",
                        "id": self._next_req_id(),
                        "method": "turn/interrupt",
                        "params": {"threadId": thread_id, "turnId": turn_id},
                    })
                except OSError:
                    pass
            raise
        except TimeoutError as exc:
            return ProviderCallResult(
                ok=False, error=self._with_stderr(proc, str(exc)), timed_out=True,
                model_version=model_version, latency_sec=time.monotonic() - t0,
            )
        except (OSError, ValueError) as exc:
            return ProviderCallResult(
                ok=False,
                error=self._with_stderr(proc, str(exc), wait=proc is not None and proc.poll() is not None),
                model_version=model_version, latency_sec=time.monotonic() - t0,
            )
        finally:
            self._kill_proc(proc)
            shutil.rmtree(scratch, ignore_errors=True)

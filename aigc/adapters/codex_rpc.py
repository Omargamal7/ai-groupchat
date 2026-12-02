"""Codex app-server JSON-RPC execution backend (`codex app-server --stdio`).

Uses Python 3.9+ stdlib only. Performs `initialize` -> `initialized`, supports
zero-inference `model/list` discovery, runs ephemeral read-only threads via
`thread/start` + `turn/start`, streams `item/agentMessage/delta`, and enforces
process-group cancellation on Stop.
"""
import json
import os
import select
import shutil
import signal
import subprocess
import tempfile
import time
from typing import Callable, Optional

from aigc import config
from aigc.core.budget import Cancelled
from aigc.core.contracts import ProviderCallRequest, ProviderCallResult, ProviderCapabilities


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
        probe_timeout_sec: float = 12.0,
    ):
        self.aid = aid
        self.executable = executable
        self.expected_model = expected_model.strip()
        self.cancel = cancel
        self.on_chunk = on_chunk
        self.probe_timeout_sec = probe_timeout_sec
        self._next_id = 0

    def _next_req_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _kill_proc(self, proc) -> None:
        if proc is None:
            return
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    def _spawn(self, cwd: str):
        return subprocess.Popen(
            [self.executable, "app-server", "--stdio"],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _send(self, proc, payload: dict) -> None:
        raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(raw)
        proc.stdin.flush()

    def _read_line(self, proc, deadline: float):
        fd = proc.stdout.fileno()
        buf = bytearray()
        while True:
            if self.cancel is not None and self.cancel.is_set():
                raise Cancelled("Cancelled by user")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex app-server RPC timed out")
            ready, _, _ = select.select([fd], [], [], min(0.05, remaining))
            if not ready:
                if proc.poll() is not None and not buf:
                    return None
                continue
            ch = os.read(fd, 1)
            if not ch:
                return buf.decode("utf-8", "replace") if buf else None
            if ch == b"\n":
                return buf.decode("utf-8", "replace")
            buf.extend(ch)
            if len(buf) > 4_000_000:
                raise ValueError("Codex RPC response line exceeded 4 MB limit")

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
                raise ValueError(f"Codex app-server closed before responding to {method}.")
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
                    raise ValueError(f"Codex {method} failed: {detail}")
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
                return ProviderCallResult(ok=False, error="Codex thread/start did not return a threadId.",
                                          latency_sec=time.monotonic() - t0)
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
                    error="Codex app-server exited prematurely before turn/completed.",
                    model_version=model_version,
                    latency_sec=time.monotonic() - t0,
                )
            if turn_error:
                return ProviderCallResult(
                    ok=False,
                    error=turn_error,
                    model_version=model_version,
                    latency_sec=time.monotonic() - t0,
                )
            streamed = "".join(chunks)
            text = streamed if streamed.strip() else final_text
            if not text.strip():
                return ProviderCallResult(
                    ok=False,
                    error="Codex app-server returned an empty response.",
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
                ok=False, error=str(exc), timed_out=True,
                model_version=model_version, latency_sec=time.monotonic() - t0,
            )
        except (OSError, ValueError) as exc:
            return ProviderCallResult(
                ok=False, error=str(exc),
                model_version=model_version, latency_sec=time.monotonic() - t0,
            )
        finally:
            self._kill_proc(proc)
            shutil.rmtree(scratch, ignore_errors=True)

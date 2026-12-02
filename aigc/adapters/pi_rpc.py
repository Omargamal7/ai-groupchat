"""Pi JSON-RPC execution backend (`pi --mode rpc --no-tools --no-session`).

Uses Python 3.9+ stdlib only. Confirms exact provider/model via `get_state`
before sending any prompt, streams `text_delta` updates, enforces process-group
cancellation on Stop, and never falls back to another model.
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

from aigc.core.budget import Cancelled
from aigc.core.contracts import ProviderCallRequest, ProviderCallResult, ProviderCapabilities


def _split_provider_model(expected_model: str):
    model = (expected_model or "").strip()
    if "/" in model:
        prov, mid = model.split("/", 1)
        return prov.strip(), mid.strip()
    return "", model


def _model_matches(expected_model: str, state_model: dict) -> bool:
    if not isinstance(state_model, dict):
        return False
    actual_id = str(state_model.get("id") or "").strip()
    actual_prov = str(state_model.get("provider") or "").strip()
    if not actual_id:
        return False
    exp_prov, exp_id = _split_provider_model(expected_model)
    if exp_prov:
        return actual_prov.lower() == exp_prov.lower() and actual_id == exp_id
    return actual_id == exp_id


def _extract_assistant_text(msg: dict) -> str:
    if not isinstance(msg, dict) or msg.get("role") != "assistant":
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "".join(parts)
    return ""


class PiRpcExecutionBackend:
    """Bounded, tools-disabled Pi RPC backend implementing ExecutionBackend."""

    def __init__(
        self,
        aid: str,
        executable: str,
        *,
        expected_model: str = "",
        cancel=None,
        on_chunk: Optional[Callable[[str], None]] = None,
        pre_prompt: Optional[Callable[[str], None]] = None,
        on_failure: Optional[Callable[[str, str], None]] = None,
        probe_timeout_sec: float = 12.0,
    ):
        self.aid = aid
        self.executable = executable
        self.expected_model = expected_model.strip()
        self.cancel = cancel
        self.on_chunk = on_chunk
        self.pre_prompt = pre_prompt
        self.on_failure = on_failure
        self.probe_timeout_sec = probe_timeout_sec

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

    def _spawn(self, cwd: str, system_prompt: str = ""):
        cmd = [self.executable, "--mode", "rpc", "--no-tools", "--no-session"]
        prov, mid = _split_provider_model(self.expected_model)
        if prov and mid:
            cmd += ["--provider", prov, "--model", mid]
        elif mid:
            cmd += ["--model", mid]
        if system_prompt:
            cmd += ["--system-prompt", system_prompt]
        return subprocess.Popen(
            cmd,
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
                raise TimeoutError("Pi RPC timed out")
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
                raise ValueError("Pi RPC response line exceeded 4 MB limit")

    def _confirm_model(self, proc, deadline: float) -> tuple:
        self._send(proc, {"id": "state-1", "type": "get_state"})
        while True:
            line = self._read_line(proc, deadline)
            if line is None:
                return False, "", "Pi RPC closed before returning state."
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("type") == "response" and msg.get("id") == "state-1":
                if not msg.get("success"):
                    return False, "", str(msg.get("error") or "Pi get_state failed.")
                data = msg.get("data") or {}
                model = data.get("model") or {}
                actual_prov = str(model.get("provider") or "").strip()
                actual_id = str(model.get("id") or "").strip()
                actual = f"{actual_prov}/{actual_id}" if actual_prov and actual_id else actual_id
                if self.expected_model and not _model_matches(self.expected_model, model):
                    return False, actual, f"Model mismatch: expected {self.expected_model}, Pi reported {actual or 'none'}."
                return True, actual, ""

    def capabilities(self, aid: str, role: str) -> ProviderCapabilities:
        installed = bool(self.executable and (os.path.isfile(self.executable) or shutil.which(self.executable)))
        if not installed:
            return ProviderCapabilities(aid=aid, installed=False, read_only_enforced=False,
                                        enforcement_method="none", reason="Pi executable not found.")
        return ProviderCapabilities(
            aid=aid,
            installed=True,
            read_only_enforced=True,
            enforcement_method="pi-rpc-no-tools",
            supports_schema=False,
            supports_tools_disable=True,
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
        if self.pre_prompt is not None:
            try:
                self.pre_prompt(self.expected_model)
            except Exception as exc:
                return ProviderCallResult(ok=False, error=str(exc), latency_sec=time.monotonic() - t0)

        timeout_sec = max(1.0, float(request.timeout_sec or 180.0))
        deadline = t0 + timeout_sec
        probe_deadline = min(deadline, t0 + self.probe_timeout_sec)
        proc = None
        scratch = tempfile.mkdtemp(prefix="aigc-pi-rpc-")
        chunks = []
        final_text = ""
        completed = False
        model_version = self.expected_model
        try:
            proc = self._spawn(scratch, request.system_prompt or "")
            ok, actual, err = self._confirm_model(proc, probe_deadline)
            if not ok:
                return ProviderCallResult(ok=False, error=err, model_version=actual, latency_sec=time.monotonic() - t0)
            model_version = actual or self.expected_model

            self._send(proc, {"id": "prompt-1", "type": "prompt", "message": request.prompt})
            while True:
                line = self._read_line(proc, deadline)
                if line is None:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                ev_type = ev.get("type")
                if ev_type == "response" and ev.get("id") == "prompt-1":
                    if not ev.get("success"):
                        err = str(ev.get("error") or "Pi prompt rejected.")
                        if self.on_failure:
                            self.on_failure(self.expected_model, err)
                        return ProviderCallResult(ok=False, error=err, model_version=model_version,
                                                  latency_sec=time.monotonic() - t0)
                elif ev_type == "message_update":
                    ame = ev.get("assistantMessageEvent") or {}
                    if ame.get("type") == "text_delta" and isinstance(ame.get("delta"), str):
                        delta = ame["delta"]
                        chunks.append(delta)
                        if self.on_chunk:
                            self.on_chunk(delta)
                    elif ame.get("type") == "error":
                        err_obj = ame.get("error") or {}
                        err = str(err_obj.get("errorMessage") or ame.get("reason") or "Pi inference error.")
                        if self.on_failure:
                            self.on_failure(self.expected_model, err)
                        return ProviderCallResult(ok=False, error=err, model_version=model_version,
                                                  latency_sec=time.monotonic() - t0)
                elif ev_type == "message_end":
                    msg = ev.get("message") or {}
                    if msg.get("role") == "assistant":
                        if msg.get("stopReason") == "error":
                            err = str(msg.get("errorMessage") or "Pi model returned an error.")
                            if self.on_failure:
                                self.on_failure(self.expected_model, err)
                            return ProviderCallResult(ok=False, error=err, model_version=model_version,
                                                      latency_sec=time.monotonic() - t0)
                        txt = _extract_assistant_text(msg)
                        if txt:
                            final_text = txt
                elif ev_type == "agent_end":
                    msgs = ev.get("messages") or []
                    for msg in reversed(msgs):
                        if isinstance(msg, dict) and msg.get("role") == "assistant":
                            if msg.get("stopReason") == "error":
                                err = str(msg.get("errorMessage") or "Pi model returned an error.")
                                if self.on_failure:
                                    self.on_failure(self.expected_model, err)
                                return ProviderCallResult(ok=False, error=err, model_version=model_version,
                                                          latency_sec=time.monotonic() - t0)
                            txt = _extract_assistant_text(msg)
                            if txt and not final_text:
                                final_text = txt
                            break
                    completed = True
                    break
            if not completed:
                err = "Pi RPC exited prematurely before completing response."
                if self.on_failure:
                    self.on_failure(self.expected_model, err)
                return ProviderCallResult(ok=False, error=err, model_version=model_version,
                                          latency_sec=time.monotonic() - t0)
            text = "".join(chunks) or final_text
            if not text.strip():
                err = "Pi returned an empty response."
                if self.on_failure:
                    self.on_failure(self.expected_model, err)
                return ProviderCallResult(ok=False, error=err, model_version=model_version,
                                          latency_sec=time.monotonic() - t0)
            return ProviderCallResult(ok=True, text=text, model_version=model_version,
                                      latency_sec=time.monotonic() - t0)
        except Cancelled:
            if proc is not None and proc.poll() is None:
                try:
                    self._send(proc, {"id": "abort-1", "type": "abort"})
                except OSError:
                    pass
            raise
        except TimeoutError as exc:
            if self.on_failure:
                self.on_failure(self.expected_model, str(exc))
            return ProviderCallResult(ok=False, error=str(exc), timed_out=True,
                                      model_version=model_version, latency_sec=time.monotonic() - t0)
        except (OSError, ValueError) as exc:
            if self.on_failure:
                self.on_failure(self.expected_model, str(exc))
            return ProviderCallResult(ok=False, error=str(exc), model_version=model_version,
                                      latency_sec=time.monotonic() - t0)
        finally:
            self._kill_proc(proc)
            shutil.rmtree(scratch, ignore_errors=True)

"""P2 Local Execution Adapters: Pi RPC backend and Goose/Kilo ACP unlock."""
import importlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aigc.adapters.pi_rpc import PiRpcExecutionBackend
from aigc.core.budget import Cancelled
from aigc.core.contracts import ProviderCallRequest
from tests.test_acp_backend import pid_gone
from tests.test_http_e2e import _ServerTestBase


FAKE_PI_SCRIPT = r"""import json, os, sys, time
scenario = json.loads(open(os.environ["FAKE_PI_SCENARIO"]).read())
with open(scenario["log"], "a") as lf:
    lf.write(json.dumps({"hello": True, "pid": os.getpid(), "argv": sys.argv[1:]}) + "\n")
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    cmd = json.loads(raw)
    with open(scenario["log"], "a") as lf:
        lf.write(json.dumps(cmd) + "\n")
    t = cmd.get("type")
    if t == "get_state":
        model = scenario.get("state_model", {"provider": "openrouter", "id": "acme/demo:free"})
        sys.stdout.write(json.dumps({"id": cmd.get("id"), "type": "response", "command": "get_state",
                                     "success": True, "data": {"model": model}}) + "\n")
        sys.stdout.flush()
    elif t == "prompt":
        sys.stdout.write(json.dumps({"id": cmd.get("id"), "type": "response", "command": "prompt", "success": True}) + "\n")
        sys.stdout.flush()
        behavior = scenario.get("behavior", "ok")
        if behavior == "hang":
            time.sleep(30)
        elif behavior == "premature_eof":
            sys.stdout.write("42\n[1, 2]\n")
            sys.stdout.write(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "partial..."}}) + "\n")
            sys.stdout.flush()
            sys.exit(1)
        elif behavior == "error":
            sys.stdout.write(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "quota exceeded"}}) + "\n")
            sys.stdout.write(json.dumps({"type": "agent_end", "messages": []}) + "\n")
            sys.stdout.flush()
        else:
            for chunk in scenario.get("chunks", ["Hello ", "from Pi!"]):
                sys.stdout.write(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": chunk}}) + "\n")
                sys.stdout.flush()
            sys.stdout.write(json.dumps({"type": "agent_end", "messages": [{"role": "assistant", "content": [{"type": "text", "text": "".join(scenario.get("chunks", ["Hello ", "from Pi!"]))}]}]}) + "\n")
            sys.stdout.flush()
    elif t == "abort":
        sys.exit(0)
"""


def _make_fake_pi(tmp: Path, scenario: dict) -> Path:
    sc_path = tmp / "scenario.json"
    sc_path.write_text(json.dumps(scenario), encoding="utf-8")
    wrapper = tmp / "pi-fake"
    wrapper.write_text(
        f"#!{sys.executable}\nimport os\nos.environ['FAKE_PI_SCENARIO'] = {str(sc_path)!r}\n" + FAKE_PI_SCRIPT,
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


class PiRpcBackendTests(unittest.TestCase):
    def test_streaming_exact_model_and_no_tools_flag(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi.log"
            exe = _make_fake_pi(tmp, {"log": str(log), "state_model": {"provider": "openrouter", "id": "acme/demo:free"}})
            chunks = []
            b = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free", on_chunk=chunks.append)
            res = b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Say hi", system_prompt="Be concise"))
            self.assertTrue(res.ok, res.error)
            self.assertEqual(res.text, "Hello from Pi!")
            self.assertEqual(chunks, ["Hello ", "from Pi!"])
            self.assertEqual(res.model_version, "openrouter/acme/demo:free")
            recs = [json.loads(line) for line in log.read_text().splitlines()]
            argv = recs[0]["argv"]
            self.assertIn("--no-tools", argv)
            self.assertIn("--no-session", argv)
            self.assertIn("--mode", argv)
            self.assertIn("rpc", argv)

    def test_model_mismatch_blocks_prompt_with_no_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi.log"
            exe = _make_fake_pi(tmp, {"log": str(log), "state_model": {"provider": "openrouter", "id": "acme/other-paid"}})
            b = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free")
            res = b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Should not send"))
            self.assertFalse(res.ok)
            self.assertIn("mismatch", res.error.lower())
            recs = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertFalse(any(r.get("type") == "prompt" for r in recs))

    def test_free_pool_gate_blocks_before_spawn(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi.log"
            exe = _make_fake_pi(tmp, {"log": str(log)})
            def fail_gate(_model):
                raise ValueError("Model is no longer free")
            b = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free", pre_prompt=fail_gate)
            res = b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Hi"))
            self.assertFalse(res.ok)
            self.assertIn("no longer free", res.error)
            self.assertFalse(log.exists())

    def test_cancellation_kills_pi_process_group(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi.log"
            exe = _make_fake_pi(tmp, {"log": str(log), "behavior": "hang"})
            cancel = threading.Event()
            b = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free", cancel=cancel)
            errors = []
            def run():
                try:
                    b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Hang", timeout_sec=30))
                except BaseException as exc:
                    errors.append(exc)
            t = threading.Thread(target=run, daemon=True)
            t.start()
            end = time.monotonic() + 8
            while time.monotonic() < end and not (log.exists() and "prompt" in log.read_text()):
                time.sleep(0.03)
            cancel.set()
            t.join(5)
            self.assertFalse(t.is_alive())
            self.assertIsInstance(errors[0], Cancelled)
            recs = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertTrue(pid_gone(recs[0]["pid"]))

    def test_error_stop_reason_calls_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi.log"
            exe = _make_fake_pi(tmp, {"log": str(log), "behavior": "error"})
            failures = []
            b = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free",
                                      on_failure=lambda m, e: failures.append((m, e)))
            res = b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Fail"))
            self.assertFalse(res.ok)
            self.assertEqual(len(failures), 1)
            self.assertIn("quota", failures[0][1])

    def test_premature_eof_after_partial_chunks_returns_error_and_ignores_non_dict_json(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi.log"
            exe = _make_fake_pi(tmp, {"log": str(log), "behavior": "premature_eof"})
            failures = []
            b = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free",
                                      on_failure=lambda m, e: failures.append((m, e)))
            res = b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Crash mid-stream"))
            self.assertFalse(res.ok)
            self.assertIn("prematurely", res.error.lower())
            self.assertEqual(len(failures), 1)

    def test_timeout_kills_process_and_calls_on_failure(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi.log"
            exe = _make_fake_pi(tmp, {"log": str(log), "behavior": "hang"})
            failures = []
            b = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free",
                                      on_failure=lambda m, e: failures.append((m, e)))
            res = b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Hang", timeout_sec=1.0))
            self.assertFalse(res.ok)
            self.assertTrue(res.timed_out)
            self.assertEqual(len(failures), 1)
            recs = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertTrue(pid_gone(recs[0]["pid"]))

    def test_rpc_mention_strips_trailing_sentence_period(self):
        import re
        pat = r"(?<!\w)@((?:acp|rpc)-[a-z0-9._-]*[a-z0-9_-])(?![\w-])"
        self.assertEqual(re.findall(pat, "Ask @rpc-pi-demo. And @acp-codex!", re.I), ["rpc-pi-demo", "acp-codex"])


class P2RegistryAndHttpTests(_ServerTestBase):
    def test_approve_pi_rpc_goose_and_kilo_routes_via_http(self):
        for route_id, harness, model, pool in [
            ("rpc-pi-demo-free", "rpc-pi", "openrouter/acme/demo:free", "free"),
            ("acp-goose-free", "acp-goose", "openrouter/acme/demo:free", "free"),
            ("acp-kilo-free", "acp-kilo", "openrouter/acme/demo:free", "free"),
        ]:
            status, _, res = self._api_post("/api/agents/approve", {
                "id": route_id,
                "harness": harness,
                "name": route_id,
                "model": model,
                "pool": pool,
                "chat_enabled": True,
            }, token=self.token)
            self.assertEqual(status, 200, (route_id, res))
            self.assertIn(route_id, res["panel"]["agents"])
            backend = self.app.agent_registry.backend(route_id, None)
            if harness == "rpc-pi":
                pi_mod = importlib.import_module("aigc.adapters.pi_rpc")
                self.assertIsInstance(backend, pi_mod.PiRpcExecutionBackend)
            else:
                acp_mod = importlib.import_module("aigc.adapters.acp")
                self.assertIsInstance(backend, acp_mod.AcpExecutionBackend)

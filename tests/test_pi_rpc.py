"""P2 Local Execution Adapters: Pi RPC backend and Goose/Kilo ACP unlock."""
from collections import deque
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

from aigc.adapters import free_pool
from aigc.adapters.pi_rpc import PiRpcExecutionBackend
from aigc.core.budget import Cancelled
from aigc.core.contracts import ProviderCallRequest
from tests.test_acp_backend import pid_gone
from tests.test_http_e2e import _ServerTestBase


FAKE_PI_SCRIPT = r"""import json, os, sys, time
scenario = json.loads(open(os.environ["FAKE_PI_SCENARIO"]).read())
env_capture = {k: os.environ.get(k) for k in scenario.get("capture_env", [])}
with open(scenario["log"], "a") as lf:
    lf.write(json.dumps({"hello": True, "pid": os.getpid(), "argv": sys.argv[1:], "env": env_capture}) + "\n")
if scenario.get("behavior") == "early_stderr_crash":
    for line in scenario.get("stderr_lines", []):
        sys.stderr.write(line + "\n")
    sys.stderr.flush()
    sys.exit(2)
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
        behavior = scenario.get("behavior", "ok")
        if behavior == "burst_large":
            lines = [
                json.dumps({"id": cmd.get("id"), "type": "response", "command": "prompt", "success": True}),
            ]
            chunks = scenario.get("chunks", ["Hello ", "from Pi!"])
            for chunk in chunks:
                lines.append(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": chunk}}))
            lines.append(json.dumps({"type": "agent_end", "messages": [{"role": "assistant", "content": [{"type": "text", "text": "".join(chunks)}]}]}))
            sys.stdout.write("\n".join(lines) + "\n")
            sys.stdout.flush()
            continue
        sys.stdout.write(json.dumps({"id": cmd.get("id"), "type": "response", "command": "prompt", "success": True}) + "\n")
        sys.stdout.flush()
        if behavior == "hang":
            time.sleep(30)
        elif behavior == "premature_eof":
            for line in scenario.get("stderr_lines", []):
                sys.stderr.write(line + "\n")
            sys.stderr.flush()
            sys.stdout.write("42\n[1, 2]\n")
            sys.stdout.write(json.dumps({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "partial..."}}) + "\n")
            sys.stdout.flush()
            sys.exit(1)
        elif behavior == "error":
            for line in scenario.get("stderr_lines", []):
                sys.stderr.write(line + "\n")
            sys.stderr.flush()
            sys.stdout.write(json.dumps({"type": "message_end", "message": {"role": "assistant", "stopReason": "error", "errorMessage": "429 quota exceeded"}}) + "\n")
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

    def test_error_stop_reason_calls_1arg_on_failure_and_matches_free_pool(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi.log"
            exe = _make_fake_pi(tmp, {"log": str(log), "behavior": "error"})
            failures = []
            b = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free",
                                      on_failure=lambda e: failures.append(e))
            res = b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Fail"))
            self.assertFalse(res.ok)
            self.assertEqual(len(failures), 1)
            self.assertIn("quota", failures[0])

            # Direct integration with 1-arg free_pool.record_failure(error) must not raise TypeError.
            with free_pool.LOCK:
                prev_cooldown = free_pool.cooldown
                free_pool.cooldown = 0.0
            try:
                b2 = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free",
                                           on_failure=free_pool.record_failure)
                res2 = b2.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Fail"))
                self.assertFalse(res2.ok)
                with free_pool.LOCK:
                    self.assertGreater(free_pool.cooldown, time.monotonic())
            finally:
                with free_pool.LOCK:
                    free_pool.cooldown = prev_cooldown

    def test_premature_eof_after_partial_chunks_returns_error_and_ignores_non_dict_json(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi.log"
            exe = _make_fake_pi(tmp, {"log": str(log), "behavior": "premature_eof"})
            failures = []
            b = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free",
                                      on_failure=lambda e: failures.append(e))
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
                                      on_failure=lambda e: failures.append(e))
            res = b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Hang", timeout_sec=1.0))
            self.assertFalse(res.ok)
            self.assertTrue(res.timed_out)
            self.assertEqual(len(failures), 1)
            recs = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertTrue(pid_gone(recs[0]["pid"]))

    def test_env_scrubs_api_keys_and_tokens_and_supports_extra_env(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi.log"
            watched = [
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "GEMINI_API_KEY",
                "CUSTOM_API_KEY",
                "MY_AUTH_TOKEN",
                "CLOUD_ACCESS_TOKEN",
                "NO_COLOR",
                "SCOPED_OPT_IN_API_KEY",
            ]
            exe = _make_fake_pi(tmp, {"log": str(log), "capture_env": watched})
            poisoned = {
                "OPENAI_API_KEY": "sk-openai-secret",
                "ANTHROPIC_API_KEY": "sk-ant-secret",
                "GEMINI_API_KEY": "gm-secret",
                "CUSTOM_API_KEY": "custom-secret",
                "MY_AUTH_TOKEN": "auth-secret",
                "CLOUD_ACCESS_TOKEN": "access-secret",
            }
            with patch.dict(os.environ, poisoned, clear=False):
                b = PiRpcExecutionBackend(
                    "rpc-pi-demo",
                    str(exe),
                    expected_model="openrouter/acme/demo:free",
                    extra_env={"SCOPED_OPT_IN_API_KEY": "explicit-only"},
                )
                res = b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Env check"))
            self.assertTrue(res.ok, res.error)
            recs = [json.loads(line) for line in log.read_text().splitlines()]
            seen_env = recs[0]["env"]
            for secret_key in poisoned:
                self.assertIsNone(seen_env[secret_key], f"{secret_key} leaked into Pi RPC child env")
            self.assertEqual(seen_env["NO_COLOR"], "1")
            self.assertEqual(seen_env["SCOPED_OPT_IN_API_KEY"], "explicit-only")

    def test_bounded_stderr_capture_on_premature_exit_and_early_crash(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            stderr_lines = [f"pi-err-line-{i}" for i in range(30)]
            log1 = tmp / "pi_premature.log"
            exe1 = _make_fake_pi(tmp, {"log": str(log1), "behavior": "premature_eof", "stderr_lines": stderr_lines})
            failures = []
            b1 = PiRpcExecutionBackend("rpc-pi-demo", str(exe1), expected_model="openrouter/acme/demo:free",
                                       on_failure=failures.append)
            res1 = b1.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Crash with stderr"))
            self.assertFalse(res1.ok)
            self.assertIn("prematurely", res1.error.lower())
            self.assertIn("pi-err-line-29", res1.error)
            self.assertNotIn("pi-err-line-0", res1.error)
            self.assertIsInstance(b1.last_stderr_tail, deque)
            self.assertEqual(b1.last_stderr_tail.maxlen, 20)
            self.assertEqual(len(b1.last_stderr_tail), 20)
            self.assertEqual(b1.last_stderr_tail[0], "pi-err-line-10")
            self.assertEqual(b1.last_stderr_tail[-1], "pi-err-line-29")
            self.assertEqual(len(failures), 1)
            self.assertIn("pi-err-line-29", failures[0])

            log2 = tmp / "pi_early.log"
            exe2 = _make_fake_pi(tmp, {"log": str(log2), "behavior": "early_stderr_crash", "stderr_lines": ["boot failed: missing binary"]})
            b2 = PiRpcExecutionBackend("rpc-pi-demo", str(exe2), expected_model="openrouter/acme/demo:free")
            res2 = b2.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Early crash"))
            self.assertFalse(res2.ok)
            self.assertIn("boot failed: missing binary", res2.error)

    def test_buffered_4096_reads_handle_large_multichunk_and_multiline_burst(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "pi_large.log"
            big_chunk = "A" * 10000 + "B" * 10000
            chunks_in = ["head-", big_chunk, "-mid-", "tail-end"]
            exe = _make_fake_pi(tmp, {"log": str(log), "behavior": "burst_large", "chunks": chunks_in})
            got = []
            b = PiRpcExecutionBackend("rpc-pi-demo", str(exe), expected_model="openrouter/acme/demo:free", on_chunk=got.append)
            res = b.invoke(ProviderCallRequest(aid="rpc-pi-demo", role="worker", prompt="Large burst"))
            self.assertTrue(res.ok, res.error)
            self.assertEqual(got, chunks_in)
            self.assertEqual(res.text, "".join(chunks_in))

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

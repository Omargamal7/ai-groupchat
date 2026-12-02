"""P2 Slice 2.3: Codex app-server JSON-RPC backend and registry integration."""
import importlib
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from aigc.adapters.codex_rpc import CodexRpcExecutionBackend
from aigc.core.budget import Cancelled
from aigc.core.contracts import ProviderCallRequest
from tests.test_acp_backend import pid_gone
from tests.test_http_e2e import _ServerTestBase


FAKE_CODEX_SCRIPT = r"""import json, os, sys, time
scenario = json.loads(open(os.environ["FAKE_CODEX_SCENARIO"]).read())
with open(scenario["log"], "a") as lf:
    lf.write(json.dumps({"hello": True, "pid": os.getpid(), "argv": sys.argv[1:]}) + "\n")
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    with open(scenario["log"], "a") as lf:
        lf.write(json.dumps(msg) + "\n")
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        sys.stdout.write(json.dumps({"id": rid, "result": {"userAgent": "fake-codex/1.0"}}) + "\n")
        sys.stdout.flush()
    elif method == "model/list":
        models = scenario.get("models", [
            {"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "displayName": "GPT-6.2-Sol", "hidden": False},
            {"id": "gpt-hidden", "model": "gpt-hidden", "displayName": "Hidden", "hidden": True},
        ])
        sys.stdout.write(json.dumps({"id": rid, "result": {"data": models}}) + "\n")
        sys.stdout.flush()
    elif method == "thread/start":
        reported = scenario.get("thread_model", msg.get("params", {}).get("model", "gpt-6.2-sol"))
        sys.stdout.write(json.dumps({"id": rid, "result": {"thread": {"id": "thr-1", "model": reported}, "model": reported}}) + "\n")
        sys.stdout.flush()
    elif method == "turn/start":
        sys.stdout.write(json.dumps({"id": rid, "result": {"turn": {"id": "turn-1", "status": "inProgress"}}}) + "\n")
        sys.stdout.flush()
        behavior = scenario.get("behavior", "ok")
        if behavior == "hang":
            time.sleep(30)
        elif behavior == "premature_eof":
            sys.stdout.write("123\n[1,2]\n")
            sys.stdout.write(json.dumps({"method": "item/agentMessage/delta", "params": {"threadId": "thr-1", "turnId": "turn-1", "itemId": "it-1", "delta": "partial"}}) + "\n")
            sys.stdout.flush()
            sys.exit(1)
        elif behavior == "approval_then_ok":
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": 99, "method": "item/commandExecution/requestApproval", "params": {}}) + "\n")
            sys.stdout.flush()
            # Wait for client to decline, then finish turn
            resp = sys.stdin.readline()
            with open(scenario["log"], "a") as lf:
                lf.write(json.dumps({"approval_reply": json.loads(resp)}) + "\n")
            sys.stdout.write(json.dumps({"method": "item/agentMessage/delta", "params": {"threadId": "thr-1", "turnId": "turn-1", "itemId": "it-1", "delta": "Declined safely."}}) + "\n")
            sys.stdout.write(json.dumps({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "completed"}}}) + "\n")
            sys.stdout.flush()
        elif behavior == "failed":
            sys.stdout.write(json.dumps({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "failed", "error": {"message": "rate limit"}}}}) + "\n")
            sys.stdout.flush()
        else:
            for chunk in scenario.get("chunks", ["Hello ", "from Codex RPC!"]):
                sys.stdout.write(json.dumps({"method": "item/agentMessage/delta", "params": {"threadId": "thr-1", "turnId": "turn-1", "itemId": "it-1", "delta": chunk}}) + "\n")
                sys.stdout.flush()
            sys.stdout.write(json.dumps({"method": "turn/completed", "params": {"threadId": "thr-1", "turn": {"id": "turn-1", "status": "completed"}}}) + "\n")
            sys.stdout.flush()
    elif method == "turn/interrupt":
        sys.exit(0)
"""


def _make_fake_codex(tmp: Path, scenario: dict) -> Path:
    sc_path = tmp / "scenario.json"
    sc_path.write_text(json.dumps(scenario), encoding="utf-8")
    wrapper = tmp / "codex-fake"
    wrapper.write_text(
        f"#!{sys.executable}\nimport os\nos.environ['FAKE_CODEX_SCENARIO'] = {str(sc_path)!r}\n" + FAKE_CODEX_SCRIPT,
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


class CodexRpcBackendTests(unittest.TestCase):
    def test_discover_models_filters_hidden(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "codex.log"
            exe = _make_fake_codex(tmp, {"log": str(log)})
            b = CodexRpcExecutionBackend("rpc-codex", str(exe))
            data = b.discover_models()
            self.assertEqual([m["id"] for m in data["models"]], ["gpt-6.2-sol"])
            self.assertEqual(data["models"][0]["provider"], "OpenAI")

    def test_streaming_read_only_ephemeral_thread_and_output_schema(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "codex.log"
            exe = _make_fake_codex(tmp, {"log": str(log)})
            chunks = []
            b = CodexRpcExecutionBackend("rpc-codex", str(exe), expected_model="gpt-6.2-sol", on_chunk=chunks.append)
            res = b.invoke(ProviderCallRequest(
                aid="rpc-codex", role="worker", prompt="Hi", system_prompt="Be concise",
                effort="low", output_schema={"type": "object"},
            ))
            self.assertTrue(res.ok, res.error)
            self.assertEqual(res.text, "Hello from Codex RPC!")
            self.assertEqual(chunks, ["Hello ", "from Codex RPC!"])
            recs = [json.loads(line) for line in log.read_text().splitlines()]
            t_start = next(r for r in recs if r.get("method") == "thread/start")
            self.assertEqual(t_start["params"]["sandbox"], "read-only")
            self.assertEqual(t_start["params"]["approvalPolicy"], "never")
            self.assertTrue(t_start["params"]["ephemeral"])

    def test_model_mismatch_blocks_turn_start(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "codex.log"
            exe = _make_fake_codex(tmp, {"log": str(log), "thread_model": "gpt-other"})
            b = CodexRpcExecutionBackend("rpc-codex", str(exe), expected_model="gpt-6.2-sol")
            res = b.invoke(ProviderCallRequest(aid="rpc-codex", role="worker", prompt="Should not send"))
            self.assertFalse(res.ok)
            self.assertIn("mismatch", res.error.lower())
            recs = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertFalse(any(r.get("method") == "turn/start" for r in recs))

    def test_server_approval_request_is_declined_without_hanging(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "codex.log"
            exe = _make_fake_codex(tmp, {"log": str(log), "behavior": "approval_then_ok"})
            b = CodexRpcExecutionBackend("rpc-codex", str(exe), expected_model="gpt-6.2-sol")
            res = b.invoke(ProviderCallRequest(aid="rpc-codex", role="worker", prompt="Test approval"))
            self.assertTrue(res.ok, res.error)
            self.assertEqual(res.text, "Declined safely.")

    def test_premature_eof_and_failed_turn_return_errors(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log1 = tmp / "codex1.log"
            exe1 = _make_fake_codex(tmp, {"log": str(log1), "behavior": "premature_eof"})
            res1 = CodexRpcExecutionBackend("rpc-codex", str(exe1), expected_model="gpt-6.2-sol").invoke(
                ProviderCallRequest(aid="rpc-codex", role="worker", prompt="Crash")
            )
            self.assertFalse(res1.ok)
            self.assertIn("prematurely", res1.error.lower())

            log2 = tmp / "codex2.log"
            exe2 = _make_fake_codex(tmp, {"log": str(log2), "behavior": "failed"})
            res2 = CodexRpcExecutionBackend("rpc-codex", str(exe2), expected_model="gpt-6.2-sol").invoke(
                ProviderCallRequest(aid="rpc-codex", role="worker", prompt="Fail")
            )
            self.assertFalse(res2.ok)
            self.assertIn("rate limit", res2.error.lower())

    def test_cancellation_and_timeout_kill_process(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            log = tmp / "codex.log"
            exe = _make_fake_codex(tmp, {"log": str(log), "behavior": "hang"})
            cancel = threading.Event()
            b = CodexRpcExecutionBackend("rpc-codex", str(exe), expected_model="gpt-6.2-sol", cancel=cancel)
            errors = []
            def run():
                try:
                    b.invoke(ProviderCallRequest(aid="rpc-codex", role="worker", prompt="Hang", timeout_sec=30))
                except BaseException as exc:
                    errors.append(exc)
            t = threading.Thread(target=run, daemon=True)
            t.start()
            end = time.monotonic() + 8
            while time.monotonic() < end and not (log.exists() and "turn/start" in log.read_text()):
                time.sleep(0.03)
            cancel.set()
            t.join(5)
            self.assertFalse(t.is_alive())
            self.assertIsInstance(errors[0], Cancelled)
            recs = [json.loads(line) for line in log.read_text().splitlines()]
            self.assertTrue(pid_gone(recs[0]["pid"]))

            log2 = tmp / "codex_to.log"
            exe2 = _make_fake_codex(tmp, {"log": str(log2), "behavior": "hang"})
            res = CodexRpcExecutionBackend("rpc-codex", str(exe2), expected_model="gpt-6.2-sol").invoke(
                ProviderCallRequest(aid="rpc-codex", role="worker", prompt="Hang", timeout_sec=1.0)
            )
            self.assertFalse(res.ok)
            self.assertTrue(res.timed_out)
            recs2 = [json.loads(line) for line in log2.read_text().splitlines()]
            self.assertTrue(pid_gone(recs2[0]["pid"]))


class CodexRpcRegistryHttpTests(_ServerTestBase):
    def test_approve_builtin_and_custom_codex_rpc_routes(self):
        codex_mod = importlib.import_module("aigc.adapters.codex_rpc")
        status, _, res = self._api_post("/api/agents/approve", {
            "id": "rpc-codex",
            "model": "gpt-6.2-sol",
            "chat_enabled": True,
            "reviewer_enabled": True,
        }, token=self.token)
        self.assertEqual(status, 200, res)
        self.assertIn("rpc-codex", res["panel"]["agents"])
        self.assertIn("rpc-codex", self.app.agent_registry.reviewer_ids())
        self.assertIsInstance(self.app.agent_registry.backend("rpc-codex", None), codex_mod.CodexRpcExecutionBackend)
        status2, _, res2 = self._api_post("/api/agents/approve", {
            "id": "rpc-codex-sol",
            "harness": "rpc-codex",
            "name": "Codex Sol RPC",
            "model": "gpt-6.2-sol",
            "chat_enabled": True,
            "reviewer_enabled": False,
        }, token=self.token)
        self.assertEqual(status2, 200, res2)
        self.assertIn("rpc-codex-sol", res2["panel"]["agents"])
        self.assertNotIn("rpc-codex-sol", self.app.agent_registry.reviewer_ids())
        self.assertIsInstance(self.app.agent_registry.backend("rpc-codex-sol", None), codex_mod.CodexRpcExecutionBackend)

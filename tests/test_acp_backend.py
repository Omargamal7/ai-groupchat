"""Tests for aigc.adapters.acp: the ACP ExecutionBackend, its read-only guard, and the Goose preset."""

import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aigc.core.budget import Blocked
from aigc.core.contracts import ExecutionBackend, ProviderCallRequest
from aigc.adapters import acp
from aigc.adapters.acp import (
    ANY_PROVIDER,
    AcpExecutionBackend,
    CompositeExecutionBackend,
    goose_acp_backend,
    resolve_binary,
)
from aigc.core.experience import Experience
from aigc.core.orchestrator import Orchestrator
from aigc.core.router import Router
from aigc.core.trace import TraceStore

FAKE_AGENT = str(Path(__file__).resolve().parent / "fake_acp_agent.py")


def pid_gone(pid, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        time.sleep(0.05)
    return False


class AcpBackendCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="aigc-acp-test-")
        self.tmp = Path(self._tmp.name)
        self.log = self.tmp / "agent.log"

    def tearDown(self):
        self._tmp.cleanup()

    def backend(self, aid="fake", trusted=(ANY_PROVIDER,), **scenario):
        scenario.setdefault("log", str(self.log))
        path = self.tmp / f"scenario-{len(list(self.tmp.glob('scenario-*')))}.json"
        path.write_text(json.dumps(scenario), encoding="utf-8")
        return AcpExecutionBackend(
            aid=aid, command=[sys.executable, FAKE_AGENT, str(path)], trusted_providers=trusted, probe_timeout_sec=10
        )

    def records(self):
        if not self.log.exists():
            return []
        return [json.loads(ln) for ln in self.log.read_text(encoding="utf-8").splitlines()]

    def received(self, method):
        return [r["recv"] for r in self.records() if r.get("recv", {}).get("method") == method]

    def request(self, aid="fake", **kw):
        kw.setdefault("role", "worker")
        kw.setdefault("prompt", "Say hi")
        kw.setdefault("timeout_sec", 20.0)
        return ProviderCallRequest(aid=aid, **kw)


class ProtocolAndResultTests(AcpBackendCase):
    def test_satisfies_the_execution_backend_contract(self):
        self.assertIsInstance(self.backend(), ExecutionBackend)
        self.assertIsInstance(CompositeExecutionBackend({}), ExecutionBackend)

    def test_normal_reply_and_clean_shutdown(self):
        b = self.backend()
        res = b.invoke(self.request(system_prompt="Be brief.", prompt="Say hi"))
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.text, "fake reply")
        self.assertEqual(res.meta["stop_reason"], "end_turn")
        self.assertEqual(res.meta["mode"], "chat")
        self.assertEqual(res.meta["agent"], "fake-acp 9.9")
        self.assertEqual(res.meta["provider"], "fake-llm")
        self.assertEqual(res.model_version, "fake-model-1")
        self.assertEqual(res.meta["permission_denials"], 0)

        # initialize declared no fs/terminal capabilities; the prompt carried both text blocks
        init = self.received("initialize")[0]["params"]
        self.assertEqual(init["protocolVersion"], 1)
        self.assertEqual(init["clientCapabilities"], {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False})
        self.assertEqual(self.received("session/new")[0]["params"]["mcpServers"], [])
        self.assertEqual(self.received("session/set_mode")[0]["params"]["modeId"], "chat")
        prompt = self.received("session/prompt")[0]["params"]["prompt"]
        self.assertEqual([p["text"] for p in prompt], ["Be brief.", "Say hi"])
        # the session was deleted and the process is gone, and the scratch cwd was removed
        self.assertTrue(self.received("session/delete"))
        hello = [r for r in self.records() if r.get("hello")][0]
        self.assertTrue(pid_gone(hello["pid"]))
        self.assertFalse(os.path.exists(hello["cwd"]))

    def test_explicit_cwd_is_used_and_kept(self):
        work = self.tmp / "work"
        work.mkdir()
        res = self.backend().invoke(self.request(cwd=str(work)))
        self.assertTrue(res.ok, res.error)
        # the first session/new is the capability probe (scratch dir); the last is the real call
        self.assertEqual(self.received("session/new")[-1]["params"]["cwd"], str(work))
        self.assertTrue(work.is_dir())

    def test_non_end_turn_stop_reason_is_not_ok(self):
        res = self.backend(stop="max_tokens").invoke(self.request())
        self.assertFalse(res.ok)
        self.assertEqual(res.text, "fake reply")
        self.assertIn("max_tokens", res.error)


class CapabilityTests(AcpBackendCase):
    def test_read_only_claimed_only_when_everything_lines_up(self):
        caps = self.backend().capabilities("fake", "reviewer")
        self.assertTrue(caps.installed)
        self.assertTrue(caps.read_only_enforced)
        self.assertEqual(caps.enforcement_method, "acp-chat-mode-guard")
        self.assertFalse(caps.supports_schema)

        trusted = self.backend(trusted=("fake-llm",)).capabilities("fake", "worker")
        self.assertTrue(trusted.read_only_enforced)

    def test_default_never_claims_read_only(self):
        caps = self.backend(trusted=()).capabilities("fake", "worker")
        self.assertTrue(caps.installed)
        self.assertFalse(caps.read_only_enforced)
        self.assertIn("no trusted_providers", caps.reason)

    def test_untrusted_provider_or_missing_mode_is_not_enforced(self):
        caps = self.backend(trusted=("some-other",), provider="claude-acp").capabilities("fake", "worker")
        self.assertFalse(caps.read_only_enforced)
        self.assertIn("claude-acp", caps.reason)

        no_chat = self.backend(modes=["auto", "approve"]).capabilities("fake", "worker")
        self.assertFalse(no_chat.read_only_enforced)
        self.assertIn("'chat'", no_chat.reason)

        no_modes = self.backend(modes=None).capabilities("fake", "worker")
        self.assertFalse(no_modes.read_only_enforced)

    def test_other_aids_and_missing_binary(self):
        other = self.backend().capabilities("gpt", "worker")
        self.assertFalse(other.installed)
        self.assertIn("not served", other.reason)

        missing = AcpExecutionBackend(aid="fake", command=["/nonexistent/agent-binary"])
        caps = missing.capabilities("fake", "worker")
        self.assertFalse(caps.installed)
        self.assertIn("not found", caps.reason)
        with self.assertRaises(Blocked):
            missing.invoke(self.request())

    def test_failed_handshake_is_installed_but_unusable(self):
        caps = self.backend(behavior="exit_in_init").capabilities("fake", "worker")
        self.assertTrue(caps.installed)
        self.assertFalse(caps.read_only_enforced)
        self.assertIn("handshake failed", caps.reason)
        self.assertIn("no provider configured", caps.reason)

    def test_probe_is_cached_and_cleans_up(self):
        b = self.backend()
        b.capabilities("fake", "worker")
        b.capabilities("fake", "reviewer")
        self.assertEqual(len([r for r in self.records() if r.get("hello")]), 1)
        self.assertTrue(self.received("session/delete"))
        b.probe(force=True)
        self.assertEqual(len([r for r in self.records() if r.get("hello")]), 2)
        for r in self.records():
            if r.get("hello"):
                self.assertTrue(pid_gone(r["pid"]))
                self.assertFalse(os.path.exists(r["cwd"]))

    def test_probe_reports_what_the_agent_said(self):
        _caps, info = self.backend(provider="p1").probe()
        self.assertEqual(info, {"agent": "fake-acp 9.9", "modes": ["auto", "chat"], "provider": "p1"})

    def test_invoke_spawns_single_subprocess(self):
        acp.clear_probe_cache()
        b = self.backend()
        res = b.invoke(self.request(prompt="Single spawn check"))
        self.assertTrue(res.ok, res.error)
        spawns = [r for r in self.records() if r.get("hello")]
        self.assertEqual(len(spawns), 1, f"expected 1 subprocess spawn, got {len(spawns)}")
        # Subsequent capabilities() call reuses the live session's cached probe with 0 extra spawns.
        caps = b.capabilities("fake", "worker")
        self.assertTrue(caps.read_only_enforced)
        self.assertEqual(len([r for r in self.records() if r.get("hello")]), 1)

    def test_shared_probe_cache_across_instances(self):
        acp.clear_probe_cache()
        scenario = self.tmp / "shared-scenario.json"
        scenario.write_text(json.dumps({"log": str(self.log)}), encoding="utf-8")
        cmd = [sys.executable, FAKE_AGENT, str(scenario)]
        b1 = AcpExecutionBackend(aid="fake", command=cmd, trusted_providers=(ANY_PROVIDER,), probe_timeout_sec=10)
        b2 = AcpExecutionBackend(aid="fake", command=cmd, trusted_providers=(ANY_PROVIDER,), probe_timeout_sec=10)
        b3 = AcpExecutionBackend(
            aid="fake", command=cmd, trusted_providers=(ANY_PROVIDER,), probe_timeout_sec=10, cwd=str(self.tmp)
        )

        self.assertTrue(b1.capabilities("fake", "worker").read_only_enforced)
        self.assertEqual(len([r for r in self.records() if r.get("hello")]), 1)
        # Fresh instance with identical config reuses the module-level shared probe cache.
        self.assertTrue(b2.capabilities("fake", "worker").read_only_enforced)
        self.assertEqual(len([r for r in self.records() if r.get("hello")]), 1)
        # Invoking b2 spawns exactly 1 live session (no extra pre-probe).
        res = b2.invoke(self.request())
        self.assertTrue(res.ok, res.error)
        self.assertEqual(len([r for r in self.records() if r.get("hello")]), 2)
        # Different cwd has a distinct cache key and probes independently.
        self.assertTrue(b3.capabilities("fake", "worker").read_only_enforced)
        self.assertEqual(len([r for r in self.records() if r.get("hello")]), 3)


class ReadOnlyGuardTests(AcpBackendCase):
    def test_blocked_when_read_only_required_but_not_enforced(self):
        b = self.backend(trusted=())
        with self.assertRaises(Blocked) as cm:
            b.invoke(self.request(require_read_only=True))
        self.assertIn("read-only execution required", str(cm.exception))
        # nothing but the (cached) probe ran: no prompt was ever sent
        self.assertEqual(self.received("session/prompt"), [])

    def test_still_text_only_when_read_only_is_not_required(self):
        b = self.backend(trusted=())
        res = b.invoke(self.request(require_read_only=False))
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.meta["mode"], "chat")  # the guard profile is applied regardless

    def test_runtime_recheck_blocks_if_the_live_session_is_not_trusted(self):
        b = self.backend(trusted=("fake-llm",))
        self.assertTrue(b.capabilities("fake", "worker").read_only_enforced)
        # The agent now reports a different provider than the one that was probed and cached.
        scenario = Path(b.command[-1])
        data = json.loads(scenario.read_text(encoding="utf-8"))
        data["provider"] = "claude-acp"
        scenario.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(Blocked) as cm:
            b.invoke(self.request(require_read_only=True))
        self.assertIn("claude-acp", str(cm.exception))
        self.assertEqual(self.received("session/prompt"), [])

    def test_permission_requests_are_rejected(self):
        res = self.backend(behavior="permission").invoke(self.request())
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.meta["permission_denials"], 1)
        answers = [r["recv"] for r in self.records() if r.get("recv", {}).get("id") == 9001]
        self.assertEqual(answers[0]["result"], {"outcome": {"outcome": "selected", "optionId": "deny"}})

    def test_permission_without_a_reject_option_is_cancelled(self):
        res = self.backend(behavior="permission_no_reject").invoke(self.request())
        self.assertTrue(res.ok, res.error)
        answers = [r["recv"] for r in self.records() if r.get("recv", {}).get("id") == 9001]
        self.assertEqual(answers[0]["result"], {"outcome": {"outcome": "cancelled"}})

    def test_fs_and_other_agent_requests_get_method_not_found(self):
        res = self.backend(behavior="unknown_request").invoke(self.request())
        self.assertTrue(res.ok, res.error)  # the agent was not left hanging
        answers = [r["recv"] for r in self.records() if r.get("recv", {}).get("id") == 9002]
        self.assertEqual(answers[0]["error"]["code"], -32601)

    def test_tool_call_aborts_and_kills_the_agent(self):
        res = self.backend(behavior="tool_call").invoke(self.request())
        self.assertFalse(res.ok)
        self.assertIn("tool call", res.aborted)
        self.assertEqual(res.text, "")  # nothing from an aborted run reaches the kernel
        hello = [r for r in self.records() if r.get("hello")][0]
        self.assertTrue(pid_gone(hello["pid"]))

    def test_mode_switch_failure_is_an_error(self):
        res = self.backend(behavior="bad_mode").invoke(self.request())
        self.assertFalse(res.ok)
        self.assertIn("session/set_mode failed", res.error)
        self.assertEqual(self.received("session/prompt"), [])


class FailureModeTests(AcpBackendCase):
    def test_timeout_cancels_and_kills_a_hung_agent(self):
        t0 = time.monotonic()
        res = self.backend(behavior="hang").invoke(self.request(timeout_sec=2.5))
        self.assertFalse(res.ok)
        self.assertTrue(res.timed_out)
        self.assertLess(time.monotonic() - t0, 15)
        hello = [r for r in self.records() if r.get("hello")][0]
        self.assertTrue(pid_gone(hello["pid"]), "hung agent was left running")
        self.assertFalse(os.path.exists(hello["cwd"]))

    def test_malformed_output_is_an_error_not_a_hang(self):
        for behavior in ("malformed_init", "malformed_prompt"):
            with self.subTest(behavior=behavior):
                res = self.backend(trusted=(ANY_PROVIDER,), behavior=behavior).invoke(self.request(require_read_only=False))
                self.assertFalse(res.ok)
                self.assertIn("malformed", res.error)

    def test_agent_exiting_early_reports_its_stderr(self):
        res = self.backend(behavior="exit_in_init").invoke(self.request(require_read_only=False))
        self.assertFalse(res.ok)
        self.assertIn("agent exited", res.error)
        self.assertIn("no provider configured", res.error)

    def test_unrunnable_command_is_an_error(self):
        b = AcpExecutionBackend(aid="fake", command=["/nonexistent/agent-binary"], trusted_providers=(ANY_PROVIDER,))
        b._probe_cache = (time.monotonic(), self.backend().capabilities("fake", "worker"), {})
        res = b.invoke(self.request())
        self.assertFalse(res.ok)
        self.assertIn("could not run", res.error)

    def test_constructor_validation(self):
        with self.assertRaises(ValueError):
            AcpExecutionBackend(aid="x", command=[])


class PresetAndCompositeTests(AcpBackendCase):
    def test_resolve_binary(self):
        exe = self.tmp / "agent-bin"
        exe.write_text("#!/bin/sh\n", encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        self.assertEqual(resolve_binary("agent-bin", override=str(exe)), str(exe))
        self.assertEqual(resolve_binary("agent-bin", extra_dirs=[str(self.tmp)]), str(exe))
        self.assertEqual(resolve_binary("agent-bin", override=str(self.tmp / "missing")), "")
        self.assertEqual(resolve_binary("definitely-not-a-real-binary-xyz"), "")

    def test_goose_preset_shape(self):
        b = goose_acp_backend(binary="/opt/goose")
        self.assertEqual(b.aid, "goose")
        self.assertEqual(b.read_only_mode, "chat")
        self.assertEqual(b.provider_option, "provider")
        self.assertEqual(b.trusted_providers, frozenset())  # read-only is never claimed by default
        # no usable override: falls back to the bare name so capabilities() reports "not found"
        self.assertEqual(b.command, ["/opt/goose", "acp"])
        trusted = goose_acp_backend(trusted_providers=["anthropic"])
        self.assertEqual(trusted.trusted_providers, frozenset({"anthropic"}))
        self.assertEqual(trusted.command[1:], ["acp"])
        self.assertFalse(goose_acp_backend(binary="/nonexistent/goose").capabilities("goose", "worker").installed)

    def test_composite_routes_by_aid(self):
        a = self.backend(aid="alpha", reply=["from alpha"])
        c = CompositeExecutionBackend({"alpha": a})
        self.assertTrue(c.capabilities("alpha", "worker").read_only_enforced)
        self.assertEqual(c.invoke(self.request(aid="alpha")).text, "from alpha")

        self.assertFalse(c.capabilities("beta", "worker").installed)
        with self.assertRaises(Blocked):
            c.invoke(self.request(aid="beta"))

        fallback = CompositeExecutionBackend({}, default=a)
        self.assertEqual(fallback.capabilities("alpha", "worker").aid, "alpha")


class UnchangedKernelTests(AcpBackendCase):
    """The kernel (Router + Orchestrator) is used as-is with the ACP backend plugged in."""

    def make_orch(self, backend):
        exp = Experience(self.tmp / "exp.jsonl")
        traces = TraceStore(self.tmp / "traces")
        return Orchestrator(backend, Router(experience=exp), exp, traces, max_calls=4, total_timeout=60.0)

    def test_orchestrator_delivers_through_an_acp_agent(self):
        backend = CompositeExecutionBackend({"goose": self.backend(aid="goose", reply=["Paris."])})
        res = self.make_orch(backend).run("What is the capital of France?", enabled=["goose"])
        self.assertEqual(res["status"], "delivered_unreviewed", res)
        self.assertEqual(res["calls"], 1)
        self.assertIn("Paris.", json.dumps(res))

    def test_router_excludes_an_agent_that_cannot_prove_read_only(self):
        backend = CompositeExecutionBackend({"goose": self.backend(aid="goose", trusted=())})
        res = self.make_orch(backend).run("What is the capital of France?", enabled=["goose"])
        self.assertNotEqual(res["status"], "delivered_unreviewed", res)
        self.assertEqual(self.received("session/prompt"), [])  # never reached the model


@unittest.skipUnless(
    os.environ.get("AIGC_LIVE_ACP") == "1" and resolve_binary("goose", extra_dirs=["~/.local/bin"]),
    "set AIGC_LIVE_ACP=1 with goose installed to run the live handshake",
)
class LiveGooseHandshakeTests(unittest.TestCase):
    def test_handshake_only_no_model_call(self):
        b = goose_acp_backend()
        caps, info = b.probe(force=True)
        self.assertTrue(caps.installed, caps.reason)
        self.assertTrue(info["agent"].startswith("goose"), info)
        self.assertIn("chat", info["modes"])
        self.assertFalse(caps.read_only_enforced)  # nothing is trusted by default


if __name__ == "__main__":
    unittest.main()

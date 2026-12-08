"""Unit tests for aigc.core kernel, adapters read-only capabilities, and upstream.lock."""

import ast
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aigc import config
from aigc.adapters import (
    AdapterExecutionBackend,
    all_capabilities,
    provider_capabilities,
)
from aigc.adapters.capabilities import parse_agent_frontmatter_tools
from aigc.adapters.claude import run_claude
from aigc.adapters.codex import run_gpt
from aigc.adapters.gemini import run_gemini
from aigc.adapters.runner import QuietDraft
from aigc.core import contracts
from aigc.core.budget import Blocked, Budget
from aigc.core.experience import EXPERIENCE_FIELDS, Experience
from aigc.core.orchestrator import Orchestrator
from aigc.core.router import (
    RISK_RE,
    Router,
    assess,
    assess_uncertainty,
    classify,
    healthy,
    mark_unhealthy,
)
from aigc.core.state_machine import STATES, TERMINAL_STATES, InvalidTransition, StateMachine
from aigc.core.trace import ExecutionTrace, TraceStore, redact_text
from aigc.verification.manifests import sha


REPO_ROOT = Path(__file__).resolve().parent.parent


class KernelIsolationAndPy39Tests(unittest.TestCase):
    def test_kernel_and_verification_have_zero_forbidden_imports_and_are_py39_compatible(self):
        forbidden_prefixes = (
            "aigc.chat",
            "aigc.interfaces",
            "aigc.adapters",
            "aigc.storage",
            "aigc.config",
        )
        target_dirs = [REPO_ROOT / "aigc" / "core", REPO_ROOT / "aigc" / "verification"]
        checked_files = 0
        for d in target_dirs:
            for py_file in sorted(d.glob("*.py")):
                checked_files += 1
                src = py_file.read_text(encoding="utf-8")
                tree = ast.parse(src, filename=str(py_file))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            self.assertFalse(
                                alias.name.startswith(forbidden_prefixes),
                                f"Forbidden import {alias.name} in {py_file}",
                            )
                    elif isinstance(node, ast.ImportFrom):
                        mod = node.module or ""
                        self.assertFalse(
                            mod.startswith(forbidden_prefixes),
                            f"Forbidden import from {mod} in {py_file}",
                        )
                        self.assertNotEqual(
                            (mod, [a.name for a in node.names]),
                            ("datetime", ["UTC"]),
                            f"datetime.UTC is Python 3.11+ only in {py_file}",
                        )
                    elif isinstance(node, ast.Call):
                        # Reject dataclass(slots=True) (Python 3.10+)
                        fn = node.func
                        if isinstance(fn, ast.Name) and fn.id == "dataclass":
                            for kw in node.keywords:
                                self.assertNotEqual(kw.arg, "slots", f"slots=True in {py_file}")
                    elif hasattr(ast, "Match") and isinstance(node, ast.Match):
                        self.fail(f"match/case is Python 3.10+ only in {py_file}")
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.AnnAssign)):
                        # Reject runtime X | Y union syntax in annotations
                        ann_nodes = []
                        if isinstance(node, ast.AnnAssign) and node.annotation is not None:
                            ann_nodes.append(node.annotation)
                        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            if node.returns is not None:
                                ann_nodes.append(node.returns)
                            for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                                if arg.annotation is not None:
                                    ann_nodes.append(arg.annotation)
                        for an in ann_nodes:
                            for sub in ast.walk(an):
                                if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                                    self.fail(f"Runtime X | Y annotation in {py_file}")
        self.assertGreaterEqual(checked_files, 13)

    def test_all_16_contracts_present_and_artifact_before_verification_check(self):
        expected = [
            "ProviderCapabilities",
            "ProviderCallRequest",
            "ProviderCallResult",
            "ProviderAdapter",
            "TaskAssessment",
            "CandidateScore",
            "RouteDecision",
            "RouterContract",
            "CheckResult",
            "DeterministicReport",
            "VerificationCheck",
            "Artifact",
            "ReviewVerdict",
            "ReviewerContract",
            "ExperienceStore",
            "ExecutionBackend",
        ]
        for name in expected:
            self.assertTrue(hasattr(contracts, name), f"Missing contract {name}")
        src = (REPO_ROOT / "aigc" / "core" / "contracts.py").read_text(encoding="utf-8")
        self.assertLess(src.index("class Artifact:"), src.index("class VerificationCheck("))


class BudgetAndStateMachineTests(unittest.TestCase):
    def test_budget_limits_can_afford_and_expiry(self):
        b = Budget(max_calls=4, total_timeout=900.0)
        self.assertEqual(b.calls_left(), 4)
        self.assertTrue(b.can_afford(4))
        self.assertFalse(b.can_afford(5))
        self.assertEqual(b.reserve("step1"), 1)
        self.assertEqual(b.reserve("step2"), 2)
        self.assertTrue(b.can_afford(2))
        self.assertEqual(b.reserve("step3"), 3)
        self.assertFalse(b.can_afford(2))
        self.assertEqual(b.reserve("step4"), 4)
        with self.assertRaisesRegex(Blocked, "budget exhausted"):
            b.reserve("step5")

        expired = Budget(max_calls=4, total_timeout=0.001)
        expired.deadline = expired.started_monotonic - 1.0
        self.assertFalse(expired.can_afford(1))
        with self.assertRaisesRegex(Blocked, "deadline exhausted"):
            expired.remaining()

    def test_state_machine_strict_transitions_and_terminal_immutability(self):
        self.assertEqual(len(STATES), 10)
        sm = StateMachine("queued")
        for nxt in ("assessing", "drafting", "checking", "reviewing", "correcting", "checking", "rereviewing", "delivered"):
            sm.transition(nxt, f"to {nxt}")
        self.assertTrue(sm.is_terminal())
        for t in STATES:
            with self.assertRaises(InvalidTransition):
                sm.transition(t)

        sm2 = StateMachine("queued")
        with self.assertRaises(InvalidTransition):
            sm2.transition("delivered")

        for term in TERMINAL_STATES:
            t_sm = StateMachine(term)
            self.assertTrue(t_sm.is_terminal())
            with self.assertRaises(InvalidTransition):
                t_sm.transition("assessing")


class RouterAndHealthTests(unittest.TestCase):
    def test_classify_risk_uncertainty_and_cooldown_parsing(self):
        self.assertEqual(classify("Debug Python kernel script"), "development")
        self.assertEqual(classify("Check Toddle homework grade"), "education")
        self.assertEqual(classify("Compare headphone prices on Amazon"), "shopping")
        self.assertEqual(classify("Tell me a short joke"), "general")

        self.assertTrue(RISK_RE.search("please wipe and factory reset"))
        low_a = assess("What is the capital of France?")
        self.assertFalse(low_a.needs_review)

        high_a = assess("Run sudo rm -rf /tmp/foo and deploy auth migration")
        self.assertEqual(high_a.risk, "high")
        self.assertTrue(high_a.needs_review)

        unc, _ = assess_uncertainty("Maybe check latest prices", "unverified guess")
        self.assertIn(unc, ("medium", "high"))

        cd = {}
        mark_unhealthy("gemini", "Resets in 2h1m10s", state=cd, now=1000.0)
        self.assertFalse(healthy("gemini", state=cd, now=1000.0))
        self.assertFalse(healthy("gemini", state=cd, now=1000.0 + 7329.0))
        self.assertTrue(healthy("gemini", state=cd, now=1000.0 + 7331.0))

        mark_unhealthy("claude", "RESOURCE_EXHAUSTED quota exceeded", state=cd, now=100.0)
        self.assertEqual(cd["claude"]["until"], 100.0 + 12 * 3600)

    def test_choose_filters_by_read_only_and_enforces_reviewer_ne_worker(self):
        caps = {
            "gemini": contracts.ProviderCapabilities("gemini", True, False, "none", reason="missing frontmatter"),
            "claude": contracts.ProviderCapabilities("claude", True, True, "claude-dontask-tools-whitelist"),
            "gpt": contracts.ProviderCapabilities("gpt", True, True, "codex-sandbox-read-only", supports_schema=True),
        }
        router = Router()
        decision = router.choose(
            "Implement and verify auth migration",
            enabled=["gemini", "claude", "gpt"],
            capabilities=caps,
        )
        self.assertEqual(decision.excluded.get("gemini"), "missing frontmatter")
        self.assertIn(decision.worker, ("claude", "gpt"))
        self.assertIn(decision.reviewer, ("claude", "gpt"))
        self.assertNotEqual(decision.worker, decision.reviewer)

        # Single eligible provider -> reviewer must be None (never equal to worker)
        single = router.choose(
            "Implement auth migration",
            enabled=["claude"],
            capabilities=caps,
            explicit_verify=True,
        )
        self.assertEqual(single.worker, "claude")
        self.assertIsNone(single.reviewer)


class ExperienceAndTraceTests(unittest.TestCase):
    def test_experience_23_fields_permissions_feedback_and_lcb_scoring(self):
        with tempfile.TemporaryDirectory() as tmp:
            exp_path = Path(tmp) / "priv" / "experience.jsonl"
            exp = Experience(exp_path)

            # 5 unreviewed entries must be excluded from quality ratios -> keeps score neutral 0.50
            for i in range(5):
                exp.record(
                    {
                        "trace_id": f"unrev-{i}",
                        "category": "development",
                        "worker": "gemini",
                        "status": "delivered_unreviewed",
                        "deterministic_passed": True,
                    }
                )
            scores_unrev = exp.score_candidates("development", ["gemini", "claude"], role="worker")
            self.assertEqual(scores_unrev["gemini"].samples, 0)
            self.assertEqual(scores_unrev["gemini"].lcb, 0.50)

            # < 3 reviewed samples stay neutral at 0.50
            for i in range(2):
                exp.record(
                    {
                        "trace_id": f"few-{i}",
                        "category": "development",
                        "worker": "gemini",
                        "reviewer": "gpt",
                        "status": "delivered",
                        "first_verdict": "approve",
                        "final_verdict": "approve",
                        "deterministic_passed": True,
                    }
                )
            scores_few = exp.score_candidates("development", ["gemini"], role="worker")
            self.assertEqual(scores_few["gemini"].samples, 2)
            self.assertEqual(scores_few["gemini"].lcb, 0.50)

            # 3rd sample activates Beta-Binomial shrinkage + LCB; claude fails 4 times
            exp.record(
                {
                    "trace_id": "few-2",
                    "category": "development",
                    "worker": "gemini",
                    "reviewer": "gpt",
                    "status": "delivered",
                    "first_verdict": "approve",
                    "final_verdict": "approve",
                    "deterministic_passed": True,
                }
            )
            for i in range(4):
                exp.record(
                    {
                        "trace_id": f"fail-{i}",
                        "category": "development",
                        "worker": "claude",
                        "reviewer": "gpt",
                        "status": "escalated",
                        "failed": True,
                        "deterministic_passed": False,
                    }
                )

            scores = exp.score_candidates("development", ["gemini", "claude"], role="worker")
            self.assertGreater(scores["gemini"].lcb, 0.50)
            self.assertLess(scores["claude"].lcb, 0.50)

            # Feedback update & 23 fields & 0o600/0o700 permissions
            self.assertTrue(exp.record_feedback("few-2", "down"))
            self.assertFalse(exp.record_feedback("missing-id", "up"))

            self.assertEqual(stat.S_IMODE(exp_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(exp_path.parent.stat().st_mode), 0o700)
            lines = [json.loads(ln) for ln in exp_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(set(lines[0].keys()), set(EXPERIENCE_FIELDS))
            few2_row = [r for r in lines if r["trace_id"] == "few-2"][0]
            self.assertEqual(few2_row["user_feedback"], "down")

            summ = exp.summary()
            self.assertEqual(summ["unreviewed_excluded"], 5)
            self.assertEqual(summ["feedback"]["down"], 1)

    def test_trace_redaction_no_raw_bodies_permissions_and_pruning(self):
        secret_text = (
            "Authorization: Bearer abcdefgh12345678\n"
            "https://127.0.0.1:8765/?t=mySecretTok123&x=1\n"
            "sk-ant-api03-1234567890abcdef1234\n"
            "AIzaSyD-1234567890abcdef1234\n"
            "ghp_1234567890abcdefghijklmnop\n"
            "xoxb-1234567890-abcdef\n"
            "OPENAI_API_KEY=sk-proj-verysecret123456\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
        )
        red = redact_text(secret_text)
        for leak in ("abcdefgh12345678", "mySecretTok123", "sk-ant-", "AIzaSyD", "ghp_123", "xoxb-123", "verysecret123456", "MIIEowIBAAKCAQEA"):
            self.assertNotIn(leak, red)
        self.assertIn("[REDACTED]", red)
        self.assertIn("[REDACTED_PEM_KEY]", red)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "traces"
            store = TraceStore(tdir, max_traces=3)
            self.assertEqual(stat.S_IMODE(tdir.stat().st_mode), 0o700)

            for i in range(5):
                tr = ExecutionTrace(
                    trace_id=f"tr-{i}",
                    ts="2026-11-28T00:00:00Z",
                    task_sha256=sha(f"secret prompt body {i}"),
                    category="general",
                    escalation_reasons=[f"token=sk-1234567890abcdef1234 reason {i}"],
                    final_status="delivered",
                    budget_calls=2,
                    latency_sec=0.5,
                )
                p = store.save(tr)
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
                os.utime(p, (1000 + i, 1000 + i))

            saved_files = [p.name for p in tdir.iterdir() if p.suffix == ".json"]
            self.assertEqual(len(saved_files), 3)
            self.assertEqual(sorted(saved_files), ["tr-2.json", "tr-3.json", "tr-4.json"])

            loaded = store.get("tr-4")
            self.assertIsNotNone(loaded)
            self.assertNotIn("sk-1234567890abcdef1234", json.dumps(loaded))
            self.assertNotIn("prompt", loaded)
            self.assertNotIn("draft", loaded)
            self.assertIsNone(store.get("../evil"))


class _OrchestratorStubBackend:
    def __init__(self, caps, handler):
        self.caps = caps
        self.handler = handler
        self.calls = []

    def capabilities(self, aid: str, role: str) -> contracts.ProviderCapabilities:
        return self.caps[aid]

    def invoke(self, request: contracts.ProviderCallRequest) -> contracts.ProviderCallResult:
        self.calls.append(request)
        return self.handler(request)


class OrchestratorWorkflowTests(unittest.TestCase):
    def _make_orch(self, tmp, handler, max_calls=4):
        caps = {
            "gemini": contracts.ProviderCapabilities("gemini", True, True, "agy-agent-frontmatter-stream-guard"),
            "claude": contracts.ProviderCapabilities("claude", True, True, "claude-dontask-tools-whitelist"),
            "gpt": contracts.ProviderCapabilities("gpt", True, True, "codex-sandbox-read-only", supports_schema=True),
        }
        backend = _OrchestratorStubBackend(caps, handler)
        exp = Experience(Path(tmp) / "exp.jsonl")
        traces = TraceStore(Path(tmp) / "traces")
        router = Router(experience=exp)
        orch = Orchestrator(backend, router, exp, traces, max_calls=max_calls, total_timeout=900.0)
        return orch, backend, exp, traces

    def test_auto_mode_low_risk_delivers_unreviewed_and_excluded_from_quality(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(req):
                return contracts.ProviderCallResult(ok=True, text="Paris is the capital.", model_version="gemini-3")

            orch, backend, exp, _ = self._make_orch(tmp, handler)
            res = orch.run("What is the capital of France?", enabled=["gemini", "claude", "gpt"])
            self.assertEqual(res["status"], "delivered_unreviewed")
            self.assertEqual(res["calls"], 1)
            self.assertEqual(len(backend.calls), 1)
            self.assertEqual(exp.summary()["unreviewed_excluded"], 1)

    def test_correction_and_rereview_within_4_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(req):
                if req.role == "worker":
                    return contracts.ProviderCallResult(ok=True, text="Initial flawed draft", model_version="gemini-3")
                if req.role == "corrector":
                    return contracts.ProviderCallResult(ok=True, text="Corrected complete draft", model_version="gemini-3")
                # reviewer: extract manifest hash from prompt
                import re
                mhash = re.search(r'"artifact_manifest_sha256":"([a-f0-9]{64})"', req.prompt).group(1)
                if "Initial flawed draft" in req.prompt:
                    return contracts.ProviderCallResult(
                        ok=True,
                        model_version="gpt-5.4",
                        text=json.dumps({
                            "schema_version": 1,
                            "artifact_manifest_sha256": mhash,
                            "verdict": "request_changes",
                            "findings": [{"severity": "blocking", "location": "draft", "issue": "Incomplete", "fix": "Add fix"}],
                            "checks": ["Checked completeness"],
                        }),
                    )
                return contracts.ProviderCallResult(
                    ok=True,
                    model_version="gpt-5.4",
                    text=json.dumps({
                        "schema_version": 1,
                        "artifact_manifest_sha256": mhash,
                        "verdict": "approve",
                        "findings": [],
                        "checks": ["Re-checked corrected draft"],
                    }),
                )

            orch, backend, exp, traces = self._make_orch(tmp, handler, max_calls=4)
            res = orch.run(
                "Implement and verify production auth migration script",
                enabled=["gemini", "claude", "gpt"],
            )
            self.assertEqual(res["status"], "delivered")
            self.assertEqual(res["rounds"], 2)
            self.assertEqual(res["calls"], 4)
            self.assertEqual(res["first_verdict"], "request_changes")
            self.assertEqual(res["final_verdict"], "approve")
            self.assertNotEqual(res["worker"], res["reviewer"])
            self.assertIsNotNone(traces.get(res["trace_id"]))

    def test_2_call_rereview_reserve_blocks_unreviewable_correction(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(req):
                if req.role == "worker":
                    return contracts.ProviderCallResult(ok=True, text="Initial draft")
                if req.role == "corrector":
                    raise AssertionError("Corrector must NOT be invoked when <2 calls remain!")
                import re
                mhash = re.search(r'"artifact_manifest_sha256":"([a-f0-9]{64})"', req.prompt).group(1)
                return contracts.ProviderCallResult(
                    ok=True,
                    text=json.dumps({
                        "schema_version": 1,
                        "artifact_manifest_sha256": mhash,
                        "verdict": "request_changes",
                        "findings": [{"severity": "blocking", "location": "draft", "issue": "Needs work", "fix": "Fix it"}],
                        "checks": ["Checked draft"],
                    }),
                )

            # max_calls=3: 1 draft + 1 review = 2 used, only 1 left (< 2 needed for correct + rereview)
            orch, backend, _, _ = self._make_orch(tmp, handler, max_calls=3)
            res = orch.run("Deploy sudo auth script", enabled=["gemini", "gpt"])
            self.assertEqual(res["status"], "escalated")
            self.assertEqual(res["calls"], 2)
            self.assertTrue(any("insufficient budget" in r for r in res["escalation_reasons"]))

            # Also verify model_classifier consumes global budget
            orch4, _, _, _ = self._make_orch(tmp, handler, max_calls=4)
            res2 = orch4.run(
                "Deploy sudo auth script",
                enabled=["gemini", "gpt"],
                model_classifier=lambda _t: {"uncertain": True},
            )
            # 1 classify + 1 draft + 1 review = 3 used, only 1 left -> escalated without wasting correction!
            self.assertEqual(res2["status"], "escalated")
            self.assertEqual(res2["calls"], 3)

    def test_explicit_verify_enforces_independent_reviewer_and_no_raw_body_in_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            def handler(req):
                import re
                mhash = re.search(r'"artifact_manifest_sha256":"([a-f0-9]{64})"', req.prompt).group(1)
                return contracts.ProviderCallResult(
                    ok=True,
                    model_version="claude-sonnet-5-5",
                    usage={"input_tokens": 100, "output_tokens": 50},
                    text=json.dumps({
                        "schema_version": 1,
                        "artifact_manifest_sha256": mhash,
                        "verdict": "approve",
                        "findings": [],
                        "checks": ["Verified existing draft"],
                    }),
                )

            orch, backend, _, traces = self._make_orch(tmp, handler)
            res = orch.run(
                "Secret prompt sk-ant-1234567890abcdef1234",
                enabled=["gpt", "claude"],
                explicit_verify=True,
                draft="Existing answer body",
                preferred_worker="gpt",
            )
            self.assertEqual(res["status"], "delivered")
            self.assertEqual(res["worker"], "gpt")
            self.assertEqual(res["reviewer"], "claude")
            self.assertEqual(res["calls"], 1)
            self.assertEqual(res["usage"]["input_tokens"], 100)
            tr = traces.get(res["trace_id"])
            self.assertNotIn("Existing answer body", json.dumps(tr))
            self.assertNotIn("sk-ant-", json.dumps(tr))


class AdapterCapabilitiesAndMetadataTests(unittest.TestCase):
    def test_provider_capabilities_and_gemini_frontmatter_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            for name in ("codex", "agy", "claude"):
                p = fake_bin / name
                p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                p.chmod(0o700)

            cfg = {
                "bins": {
                    "gpt": str(fake_bin / "codex"),
                    "gemini": str(fake_bin / "agy"),
                    "claude": str(fake_bin / "claude"),
                }
            }
            agy_dir = root / "agy_agents"
            normal_dir = agy_dir / "groupchat-normal"
            normal_dir.mkdir(parents=True)
            agent_md = normal_dir / "agent.md"
            agent_md.write_text(
                "---\nname: groupchat-normal\ntools: [search_web, read_url_content, view_file]\n---\nBody\n",
                encoding="utf-8",
            )

            with patch.object(config, "AGY_AGENTS_DIR", agy_dir):
                caps = all_capabilities("reviewer", cfg, {"full": False})
                self.assertTrue(caps["gpt"].read_only_enforced)
                self.assertTrue(caps["claude"].read_only_enforced)
                self.assertTrue(caps["gemini"].read_only_enforced)

                # full=True disables read_only_enforced for all
                full_caps = all_capabilities("reviewer", cfg, {"full": True})
                for aid in ("gpt", "claude", "gemini"):
                    self.assertFalse(full_caps[aid].read_only_enforced)

                # Write tool in agent.md disables Gemini read_only_enforced
                agent_md.write_text(
                    "---\nname: groupchat-normal\ntools: [view_file, write_to_file]\n---\nBody\n",
                    encoding="utf-8",
                )
                self.assertEqual(parse_agent_frontmatter_tools(agent_md), ["view_file", "write_to_file"])
                bad_gem = provider_capabilities("gemini", "reviewer", cfg, {"full": False})
                self.assertFalse(bad_gem.read_only_enforced)

                # Stream guard inactive disables Gemini read_only_enforced
                agent_md.write_text(
                    "---\nname: groupchat-normal\ntools: [view_file]\n---\nBody\n",
                    encoding="utf-8",
                )
                self.assertFalse(
                    provider_capabilities("gemini", "reviewer", cfg, {"full": False}, stream_guard_active=False).read_only_enforced
                )

                # Missing agent.md disables Gemini read_only_enforced
                agent_md.unlink()
                self.assertFalse(provider_capabilities("gemini", "reviewer", cfg, {"full": False}).read_only_enforced)

                # AdapterExecutionBackend MUST raise Blocked when require_read_only=True and not enforced
                backend = AdapterExecutionBackend(cfg, {"full": False})
                with self.assertRaisesRegex(Blocked, "read-only"):
                    backend.invoke(
                        contracts.ProviderCallRequest(
                            aid="gemini",
                            role="reviewer",
                            prompt="hello",
                            require_read_only=True,
                        )
                    )

                # full=True also blocks any require_read_only=True call
                full_backend = AdapterExecutionBackend(cfg, {"full": True}, cwd=root)
                with self.assertRaisesRegex(Blocked, "read-only"):
                    full_backend.invoke(
                        contracts.ProviderCallRequest(
                            aid="gpt",
                            role="reviewer",
                            prompt="hello",
                            require_read_only=True,
                        )
                    )

    def test_claude_flags_and_usage_model_version_extraction_across_adapters(self):
        class _FakeRunner:
            def __init__(self, payload):
                self.payload = payload
                self.last_cmd = None

            def call(self, aid, cmd, stdin_text, timeout, cwd, on_line=None):
                self.last_cmd = list(cmd)
                for line in self.payload["out"].splitlines():
                    if on_line:
                        on_line(line)
                return self.payload

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with patch.object(config, "TMP_DIR", tmp_path):
                # 1. Claude flags + usage + canonicalModel
                claude_out = "\n".join([
                    json.dumps({
                        "type": "result",
                        "is_error": False,
                        "result": "Claude verified",
                        "usage": {"input_tokens": 11, "output_tokens": 22},
                        "modelUsage": {"claude-sonnet-5-5": {"canonicalModel": "claude-sonnet-5-5-20260101"}},
                    })
                ])
                r_cl = _FakeRunner({"rc": 0, "out": claude_out, "err": "", "timed_out": False, "aborted": ""})
                res_cl = run_claude(
                    r_cl,
                    "claude",
                    {"model": "sonnet", "effort": "low", "mode": "normal", "web": False, "full": False},
                    tmp_path,
                    "rules",
                    "convo",
                    30,
                    QuietDraft(),
                    {"images": [], "dirs": []},
                )
                self.assertTrue(res_cl["ok"])
                self.assertIn("--mcp-config", r_cl.last_cmd)
                self.assertIn('{"mcpServers":{}}', r_cl.last_cmd)
                self.assertIn("--disable-slash-commands", r_cl.last_cmd)
                self.assertIn("--strict-mcp-config", r_cl.last_cmd)
                self.assertEqual(res_cl["meta"]["usage"], {"input_tokens": 11, "output_tokens": 22})
                self.assertEqual(res_cl["meta"]["model"], "claude-sonnet-5-5")
                self.assertEqual(res_cl["meta"]["model_version"], "claude-sonnet-5-5-20260101")

                # 2. Codex usage + model_version + output_schema flag
                gpt_out = "\n".join([
                    json.dumps({"type": "thread.started", "model": "gpt-5.4-2026"}),
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "GPT ok"}}),
                    json.dumps({"type": "turn.completed", "usage": {"input_tokens": 30, "output_tokens": 15}}),
                ])
                r_gpt = _FakeRunner({"rc": 0, "out": gpt_out, "err": "", "timed_out": False, "aborted": ""})
                res_gpt = run_gpt(
                    r_gpt,
                    "codex",
                    {"model": "gpt-5.4", "effort": "medium", "mode": "normal", "web": False, "full": False, "output_schema": {"type": "object"}},
                    tmp_path,
                    "rules",
                    "convo",
                    30,
                    QuietDraft(),
                    {"images": [], "dirs": []},
                )
                self.assertTrue(res_gpt["ok"])
                self.assertIn("--sandbox", r_gpt.last_cmd)
                self.assertIn("read-only", r_gpt.last_cmd)
                self.assertIn("--output-schema", r_gpt.last_cmd)
                self.assertEqual(res_gpt["meta"]["usage"], {"input_tokens": 30, "output_tokens": 15})
                self.assertEqual(res_gpt["meta"]["model_version"], "gpt-5.4-2026")

                # 3. Gemini usage + model_version
                gem_out = "\n".join([
                    json.dumps({"event": "init", "init": {"agent": "groupchat-normal", "model": "gemini-3.8-flash"}}),
                    json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "Gem ok", "stats": {"input_tokens": 40, "output_tokens": 12}}}),
                ])
                r_gem = _FakeRunner({"rc": 0, "out": gem_out, "err": "", "timed_out": False, "aborted": ""})
                res_gem = run_gemini(
                    r_gem,
                    "agy",
                    {"model": "", "effort": "", "mode": "normal", "web": True, "full": False},
                    tmp_path,
                    "rules",
                    "convo",
                    30,
                    QuietDraft(),
                    {"images": [], "dirs": []},
                )
                self.assertTrue(res_gem["ok"])
                self.assertEqual(res_gem["meta"]["usage"], {"input_tokens": 40, "output_tokens": 12})
                self.assertEqual(res_gem["meta"]["model_version"], "gemini-3.8-flash")


class UpstreamLockTests(unittest.TestCase):
    def test_upstream_lock_records_provenance_and_hashes(self):
        lock_path = REPO_ROOT / "upstream.lock"
        self.assertTrue(lock_path.is_file())
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        self.assertEqual(
            data["local_upstreams"]["arena-plurilog"]["files"]["ctl.py"]["sha256"],
            "f3b2ddfeaff70832d462e49b467b9f865a11dbe7daae400dd741e36b5e9b092c",
        )
        self.assertEqual(
            data["local_upstreams"]["orchestrator"]["files"]["orctl.py"]["sha256"],
            "691e4d4de30d3ea198cdf0a4868abdfc0ab179334d8b056e9f74b20a9bc8c012",
        )
        self.assertEqual(
            set(data["submodules"].keys()),
            {
                "imports/AionUi",
                "imports/goose",
                "imports/hermes-agent",
                "imports/orchestration-research",
            },
        )
        for sub in data["submodules"].values():
            self.assertIn("commit", sub)
            self.assertIn("url", sub)
            self.assertIn("license", sub)


class PhaseA5AndB1CoreTests(unittest.TestCase):
    def test_cooldown_state_thread_safe_and_persistent_0600(self):
        import threading
        from aigc.core import router as router_mod

        with tempfile.TemporaryDirectory() as tmp:
            cd_path = Path(tmp) / "cooldowns.json"
            state = router_mod.CooldownState(path=cd_path)
            errors = []

            def worker(idx):
                try:
                    aid = f"agent-{idx}"
                    for step in range(10):
                        router_mod.mark_unhealthy(aid, f"429 rate limit step {step}", state=state, now=1000.0 + step)
                        _ = router_mod.healthy(aid, state=state, now=1000.0 + step)
                        _ = state.snapshot()
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            self.assertTrue(cd_path.is_file())
            self.assertEqual(stat.S_IMODE(cd_path.stat().st_mode), 0o600)

            # Shared instance across separate Routers + reload from disk across restarts
            r1 = router_mod.Router(cooldowns=state)
            r2 = router_mod.Router(cooldowns=state)
            r1.mark_unhealthy("claude", "RESOURCE_EXHAUSTED quota", now=5000.0)
            self.assertFalse(r2.healthy("claude", now=5001.0))

            reloaded = router_mod.CooldownState(path=cd_path)
            self.assertFalse(router_mod.healthy("claude", state=reloaded, now=5001.0))
            for i in range(6):
                self.assertFalse(router_mod.healthy(f"agent-{i}", state=reloaded, now=1010.0))

    def test_orchestrator_single_ai_non_escalation_and_det_short_circuit(self):
        from aigc.core import contracts as c_mod
        from aigc.core.experience import Experience as ExpCls
        from aigc.core.orchestrator import Orchestrator as OrchCls
        from aigc.core.router import Router as RouterCls
        from aigc.core.trace import TraceStore as TraceCls

        caps = {
            "gemini": c_mod.ProviderCapabilities("gemini", True, True, "agy-agent-frontmatter-stream-guard"),
            "claude": c_mod.ProviderCapabilities("claude", True, True, "claude-dontask-tools-whitelist"),
            "gpt": c_mod.ProviderCapabilities("gpt", True, True, "codex-sandbox-read-only", supports_schema=True),
        }
        with tempfile.TemporaryDirectory() as tmp:
            reviewer_calls = []

            def handler(req):
                if req.role == "reviewer":
                    reviewer_calls.append(req)
                    raise AssertionError("Reviewer should not have been called")
                return c_mod.ProviderCallResult(ok=True, text="Safe answer body.", model_version="gpt-6")

            backend = _OrchestratorStubBackend(caps, handler)
            exp = ExpCls(Path(tmp) / "exp.jsonl")
            traces = TraceCls(Path(tmp) / "traces")
            router = RouterCls(experience=exp)
            orch = OrchCls(backend, router, exp, traces)

            # 1. Single-AI auto review (explicit_verify=False) delivers unreviewed instead of escalating
            res_auto = orch.run(
                "Explain the security implications of deleting a database.",
                enabled=["gpt"],
                explicit_verify=False,
            )
            self.assertEqual(res_auto["status"], "delivered_unreviewed")
            self.assertEqual(res_auto["calls"], 1)
            self.assertEqual(reviewer_calls, [])

            # 2. Explicit verify (explicit_verify=True) with only 1 AI still escalates fail-closed
            res_exp = orch.run(
                "Explain the security implications of deleting a database.",
                enabled=["gpt"],
                explicit_verify=True,
                draft="Safe answer body.",
                preferred_worker="gpt",
            )
            self.assertEqual(res_exp["status"], "escalated")
            self.assertIn("no eligible independent reviewer available", res_exp["escalation_reasons"])

            # 3. Deterministic failure short-circuits BEFORE any AI reviewer call (even with 2 AIs + explicit_verify)
            res_det = orch.run(
                "Explain the security implications of deleting a database.",
                enabled=["gpt", "claude"],
                explicit_verify=True,
                draft="PASS",
                preferred_worker="gpt",
            )
            self.assertEqual(res_det["status"], "escalated")
            self.assertFalse(res_det["deterministic_report"]["passed"])
            self.assertEqual(res_det["calls"], 0)
            self.assertEqual(reviewer_calls, [])

    def test_child_env_scrubs_generic_secret_suffixes_and_allows_scoped_extra_env(self):
        from aigc.adapters.runner import child_env

        injected = {
            "OPENAI_API_KEY": "sk-openai-secret",
            "CUSTOM_VENDOR_API_KEY": "sk-custom-secret",
            "lower_case_api_key": "sk-lower-secret",
            "MY_SERVICE_AUTH_TOKEN": "tok-auth-secret",
            "GITHUB_ACCESS_TOKEN": "tok-access-secret",
            "SAFE_NON_SECRET_VAR": "keep-me",
        }
        with patch.dict(os.environ, injected, clear=False):
            cleaned = child_env("gpt")
            for k in (
                "OPENAI_API_KEY",
                "CUSTOM_VENDOR_API_KEY",
                "lower_case_api_key",
                "MY_SERVICE_AUTH_TOKEN",
                "GITHUB_ACCESS_TOKEN",
            ):
                self.assertNotIn(k, cleaned)
            self.assertEqual(cleaned.get("SAFE_NON_SECRET_VAR"), "keep-me")

            scoped = child_env("acp-free", extra_env={"OPENROUTER_API_KEY": "or-free-only-key"})
            self.assertEqual(scoped.get("OPENROUTER_API_KEY"), "or-free-only-key")
            self.assertNotIn("CUSTOM_VENDOR_API_KEY", scoped)
            self.assertNotIn("MY_SERVICE_AUTH_TOKEN", scoped)

    def test_config_paths_team_rules_and_memo_model_wiring(self):
        from aigc import config as cfg_mod
        from aigc.adapters import catalog
        from aigc.chat.app import App

        self.assertEqual(cfg_mod.COOLDOWNS_PATH, cfg_mod.APP_DIR / "cooldowns.json")
        self.assertEqual(cfg_mod.USAGE_PATH, cfg_mod.APP_DIR / "usage.json")
        self.assertNotIn("Omar", cfg_mod.TEAM_RULES)
        self.assertIn("the user", cfg_mod.TEAM_RULES)
        self.assertEqual(cfg_mod.DEFAULT_CONFIG["verify_policy"], "manual")
        self.assertEqual(cfg_mod.DEFAULT_CONFIG["memo_model"], "")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_claude = root / "claude"
            fake_claude.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_claude.chmod(0o700)

            captured = []

            def fake_runner(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
                captured.append(dict(sel))
                return {"ok": True, "text": "Compact thread memo.", "meta": {}}

            with (
                patch.object(cfg_mod, "APP_DIR", root),
                patch.object(cfg_mod, "CHATS_DIR", root / "chats"),
                patch.object(cfg_mod, "WORK_DIR", root / "workdir"),
                patch.object(cfg_mod, "TMP_DIR", root / "tmp"),
                patch.object(cfg_mod, "UPLOADS_DIR", root / "uploads"),
                patch.object(cfg_mod, "CONFIG_PATH", root / "config.json"),
                patch.object(cfg_mod, "COOLDOWNS_PATH", root / "cooldowns.json"),
                patch.object(cfg_mod, "AGY_AGENTS_DIR", root / "agy"),
                patch.dict(catalog.RUNNERS, {"claude": fake_runner}),
            ):
                app = App()
                self.assertEqual(app.cooldowns.path, root / "cooldowns.json")
                orch1 = app._build_orchestrator(app.chat.panel, root / "workdir")
                orch2 = app._build_orchestrator(app.chat.panel, root / "workdir")
                self.assertIs(orch1.router.cooldowns, app.cooldowns)
                self.assertIs(orch2.router.cooldowns, app.cooldowns)

                app.update_cfg({"bins": {"claude": str(fake_claude)}, "memo_model": "haiku"})
                self.assertEqual(app.cfg["memo_model"], "haiku")
                app.chat.panel["agents"]["claude"]["model"] = "opus"
                app.chat.save()

                app._memo(app.chat.id, "claude", [(1, "[User]\nOld context")])
                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0]["model"], "haiku")
                self.assertEqual(captured[0]["effort"], "low")
                self.assertEqual((app.chat.memo or {}).get("text"), "Compact thread memo.")

                # Clearing memo_model falls back to thread's configured model with effort="low"
                app.update_cfg({"memo_model": ""})
                app._memo(app.chat.id, "claude", [(2, "[User]\nMore context")])
                self.assertEqual(len(captured), 2)
                self.assertEqual(captured[1]["model"], "opus")
                self.assertEqual(captured[1]["effort"], "low")


if __name__ == "__main__":
    unittest.main()

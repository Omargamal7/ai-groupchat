"""Unit tests for aigc.verification (verdicts, validators, manifests, reviewers)."""

import json
import tempfile
import unittest
from pathlib import Path

from aigc.core.budget import Blocked, Budget
from aigc.core.contracts import (
    Artifact,
    ProviderCallRequest,
    ProviderCallResult,
    ProviderCapabilities,
)
from aigc.verification.manifests import (
    ARTIFACT_LIMIT,
    artifact_manifest,
    build_manifest,
    canonical,
    sha,
    verify_artifact_binding,
)
from aigc.verification.reviewers import IndependentReviewer, review_prompt
from aigc.verification.validators import (
    balanced_code_fences,
    max_length,
    non_empty,
    not_pass,
    run_deterministic_checks,
)
from aigc.verification.verdicts import VERDICTS, parse_verdict, verdict_schema


def _valid_verdict(manifest_key="a" * 64, verdict="approve"):
    return {
        "schema_version": 1,
        "artifact_manifest_sha256": manifest_key,
        "verdict": verdict,
        "findings": []
        if verdict == "approve"
        else [
            {
                "severity": "blocking",
                "location": "answer.json",
                "issue": "Wrong sum",
                "fix": "Set sum to 42",
            }
        ],
        "checks": ["Inspected answer.json against criteria"],
    }


class VerdictParsingTests(unittest.TestCase):
    def test_verdict_constants_and_schema(self):
        self.assertEqual(VERDICTS, frozenset(("approve", "request_changes", "escalate")))
        schema = verdict_schema("deadbeef")
        self.assertEqual(schema["properties"]["schema_version"]["enum"], [1])
        self.assertEqual(schema["properties"]["artifact_manifest_sha256"]["enum"], ["deadbeef"])

    def test_parses_verdict_inside_noisy_markdown(self):
        key = "a" * 64
        v = _valid_verdict(key, "request_changes")
        raw = "Preamble {}\n```json\n" + json.dumps(v) + "\n```\nTrailing"
        parsed = parse_verdict(raw, key, reviewer="claude", reviewer_model="claude-sonnet-5-5")
        self.assertEqual(parsed.verdict, "request_changes")
        self.assertEqual(parsed.artifact_manifest_sha256, key)
        self.assertEqual(parsed.reviewer, "claude")
        self.assertEqual(parsed.reviewer_model, "claude-sonnet-5-5")
        self.assertEqual(len(parsed.findings), 1)

    def test_rejects_malformed_and_inconsistent_verdicts(self):
        key = "a" * 64
        bad_variants = []

        v = _valid_verdict(key)
        del v["schema_version"]
        bad_variants.append(v)

        v = _valid_verdict(key)
        v["extra"] = 1
        bad_variants.append(v)

        v = _valid_verdict(key)
        v["schema_version"] = True  # bool is subclass of int in Python!
        bad_variants.append(v)

        v = _valid_verdict(key)
        v["schema_version"] = 2
        bad_variants.append(v)

        v = _valid_verdict(key)
        v["artifact_manifest_sha256"] = "b" * 64
        bad_variants.append(v)

        v = _valid_verdict(key)
        v["verdict"] = "ship_it"
        bad_variants.append(v)

        v = _valid_verdict(key)
        v["checks"] = []
        bad_variants.append(v)

        v = _valid_verdict(key)
        v["findings"] = _valid_verdict(key, "request_changes")["findings"]
        bad_variants.append(v)  # approve with blocking finding

        v = _valid_verdict(key, "request_changes")
        v["findings"] = [{"severity": "minor", "location": "x", "issue": "y", "fix": "z"}]
        bad_variants.append(v)  # request_changes without blocking finding

        v = _valid_verdict(key, "escalate")
        v["findings"] = []
        bad_variants.append(v)  # escalate without blocking finding

        v = _valid_verdict(key, "request_changes")
        v["findings"][0]["severity"] = "Blocking"
        bad_variants.append(v)

        v = _valid_verdict(key, "request_changes")
        v["findings"] = [v["findings"][0]] * 31
        bad_variants.append(v)

        for variant in bad_variants:
            with self.subTest(variant=variant), self.assertRaises(ValueError):
                parse_verdict(json.dumps(variant), key)


class DeterministicValidatorsTests(unittest.TestCase):
    def test_individual_and_composite_checks(self):
        self.assertFalse(non_empty.run("   \n ", ()).passed)
        self.assertTrue(non_empty.run("ok", ()).passed)

        self.assertFalse(not_pass.run("PASS", ()).passed)
        self.assertFalse(not_pass.run(" pass. ", ()).passed)
        self.assertTrue(not_pass.run("PASS on step 1", ()).passed)

        self.assertFalse(max_length(limit=5).run("123456", ()).passed)
        self.assertTrue(max_length(limit=5).run("12345", ()).passed)

        self.assertFalse(balanced_code_fences.run("```python\nprint(1)\n", ()).passed)
        self.assertTrue(balanced_code_fences.run("```python\nprint(1)\n```\n", ()).passed)

        report = run_deterministic_checks("```py\nx=1\n```")
        self.assertTrue(report.passed)
        self.assertTrue(report.executed)
        self.assertEqual(len(report.checks), 4)

        bad_report = run_deterministic_checks("PASS")
        self.assertFalse(bad_report.passed)
        self.assertIn("not_pass", bad_report.summary)


class ManifestBindingTests(unittest.TestCase):
    def test_manifest_binding_and_tamper_detection(self):
        arts = [Artifact(path="out.txt", sha256=sha("hello"), bytes=5, content="hello")]
        det = run_deterministic_checks("Draft response", arts)
        m = build_manifest("task 1", "criteria 1", "Draft response", arts, det)

        self.assertTrue(verify_artifact_binding(m, "task 1", "criteria 1", "Draft response", arts, det))
        self.assertFalse(verify_artifact_binding(m, "task 2", "criteria 1", "Draft response", arts, det))
        self.assertFalse(verify_artifact_binding(m, "task 1", "criteria 2", "Draft response", arts, det))
        self.assertFalse(verify_artifact_binding(m, "task 1", "criteria 1", "Tampered", arts, det))

        tampered_arts = [Artifact(path="out.txt", sha256=sha("evil"), bytes=4, content="evil")]
        self.assertFalse(verify_artifact_binding(m, "task 1", "criteria 1", "Draft response", tampered_arts, det))

        failed_det = run_deterministic_checks("PASS", arts)
        self.assertFalse(verify_artifact_binding(m, "task 1", "criteria 1", "Draft response", arts, failed_det))

    def test_artifact_manifest_rejects_symlinks_and_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ok.txt").write_text("abc", encoding="utf-8")
            items = artifact_manifest(root)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["path"], "ok.txt")

            (root / "bad_link").symlink_to("/etc/passwd")
            with self.assertRaisesRegex(Blocked, "symlink"):
                artifact_manifest(root)
            (root / "bad_link").unlink()

            (root / "huge.bin").write_bytes(b"x" * (ARTIFACT_LIMIT + 1))
            with self.assertRaisesRegex(Blocked, "limit"):
                artifact_manifest(root)
            (root / "huge.bin").unlink()

            for i in range(55):
                (root / f"f{i:02d}.txt").write_text("1", encoding="utf-8")
            with self.assertRaisesRegex(Blocked, "limit"):
                artifact_manifest(root)

    def test_canonical_is_deterministic(self):
        self.assertEqual(canonical({"b": 1, "a": 2}), '{"a":2,"b":1}')


class _StubBackend:
    def __init__(self, caps_map, replies):
        self.caps_map = caps_map
        self.replies = list(replies)
        self.requests = []

    def capabilities(self, aid: str, role: str) -> ProviderCapabilities:
        return self.caps_map[aid]

    def invoke(self, request: ProviderCallRequest) -> ProviderCallResult:
        self.requests.append(request)
        if not self.replies:
            return ProviderCallResult(ok=False, error="no stub reply")
        return self.replies.pop(0)


class IndependentReviewerTests(unittest.TestCase):
    def test_review_prompt_contains_nonce_fence_and_disabled_tools_notice(self):
        det = run_deterministic_checks("A valid draft")
        m = build_manifest("task", "criteria", "A valid draft", (), det)
        prompt = review_prompt("task", "criteria", "A valid draft", m, ())
        self.assertIn("DATA-", prompt)
        self.assertIn("END-DATA-", prompt)
        self.assertIn("Tools are disabled", prompt)
        self.assertIn(m["artifact_manifest_sha256"], prompt)

    def test_reviewer_rejects_same_worker_and_unenforced_readonly(self):
        det = run_deterministic_checks("Valid draft")
        m = build_manifest("t", "c", "Valid draft", (), det)
        caps = {
            "claude": ProviderCapabilities("claude", True, True, "claude-dontask-tools-whitelist"),
            "gemini": ProviderCapabilities("gemini", True, False, "none", reason="frontmatter missing"),
        }
        backend = _StubBackend(caps, [])
        rev = IndependentReviewer(backend, Budget())

        with self.assertRaisesRegex(Blocked, "differ from worker"):
            rev.review("t", "c", "Valid draft", m, (), reviewer_aid="claude", worker_aid="claude")

        with self.assertRaisesRegex(Blocked, "read-only"):
            rev.review("t", "c", "Valid draft", m, (), reviewer_aid="gemini", worker_aid="claude")

    def test_reviewer_blocks_approve_when_deterministic_failed_and_retries_format(self):
        det_bad = run_deterministic_checks("PASS")
        m_bad = build_manifest("t", "c", "PASS", (), det_bad)
        caps = {
            "gpt": ProviderCapabilities("gpt", True, True, "codex-sandbox-read-only", supports_schema=True),
        }
        bad_approve = json.dumps(_valid_verdict(m_bad["artifact_manifest_sha256"], "approve"))
        backend = _StubBackend(
            caps,
            [
                ProviderCallResult(ok=True, text=bad_approve, model_version="gpt-5.4"),
                ProviderCallResult(ok=True, text=bad_approve, model_version="gpt-5.4"),
            ],
        )
        budget = Budget(max_calls=4)
        rev = IndependentReviewer(backend, budget=budget, format_retries=1)
        with self.assertRaisesRegex(Blocked, "invalid reviewer result"):
            rev.review("t", "c", "PASS", m_bad, (), reviewer_aid="gpt", worker_aid="claude")
        self.assertEqual(budget.calls, 2)
        self.assertTrue(backend.requests[0].require_read_only)
        self.assertIsNotNone(backend.requests[0].output_schema)


if __name__ == "__main__":
    unittest.main()

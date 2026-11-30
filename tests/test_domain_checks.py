"""Unit tests for the opt-in domain checks (py_compile, ast_valid, json_valid)."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aigc import config
from aigc.core.contracts import Artifact
from aigc.verification import validators
from aigc.verification.validators import (
    DEFAULT_CHECKS,
    DOMAIN_CHECKS,
    AstCheck,
    JsonValidCheck,
    PyCompileCheck,
    _fenced_blocks,
    domain_checks,
    run_deterministic_checks,
)


def fence(lang, body):
    return f"```{lang}\n{body}\n```"


def art(path, content):
    return Artifact(path=path, sha256="0" * 64, bytes=len(content or ""), content=content)


class FenceExtractionTests(unittest.TestCase):
    def test_only_closed_blocks_of_requested_languages(self):
        text = "\n".join(
            [
                fence("python", "a = 1"),
                fence("JSON", '{"k": 1}'),
                fence("", "plain"),
                "```py",
                "never closed = 1",
            ]
        )
        self.assertEqual(_fenced_blocks(text, ("python", "py")), ["a = 1"])
        self.assertEqual(_fenced_blocks(text, ("json",)), ['{"k": 1}'])
        self.assertEqual(_fenced_blocks("", ("python",)), [])
        self.assertEqual(_fenced_blocks(None, ("python",)), [])


class NotApplicableTests(unittest.TestCase):
    def test_checks_never_fail_replies_they_do_not_apply_to(self):
        prose = "Just words, no code. " + fence("bash", "ls -la")
        for chk in (PyCompileCheck(), AstCheck(), JsonValidCheck()):
            with self.subTest(check=chk.name):
                res = chk.run(prose, ())
                self.assertTrue(res.passed)
                self.assertFalse(res.executed)
        # Wrong language for the check, and artifacts without content, are ignored too.
        self.assertFalse(PyCompileCheck().run(fence("json", "{}"), ()).executed)
        self.assertFalse(JsonValidCheck().run(fence("python", "x = 1"), ()).executed)
        self.assertFalse(PyCompileCheck().run("x", [Artifact(path="a.py", sha256="0" * 64, bytes=1)]).executed)


class PyCompileTests(unittest.TestCase):
    def test_valid_and_invalid_snippets(self):
        ok = PyCompileCheck().run(fence("python", "def f(x):\n    return x + 1"), ())
        self.assertTrue(ok.passed)
        self.assertTrue(ok.executed)

        bad = PyCompileCheck().run(fence("py", "def f(:\n    pass"), ())
        self.assertFalse(bad.passed)
        self.assertTrue(bad.executed)
        self.assertIn("code block 1", bad.detail)
        self.assertIn("SyntaxError", bad.detail)

    def test_compile_catches_what_a_plain_parse_accepts(self):
        src = fence("python", "return 1")
        self.assertFalse(PyCompileCheck().run(src, ()).passed)
        self.assertTrue(AstCheck().run(src, ()).passed)

    def test_python_artifacts_are_checked(self):
        res = PyCompileCheck().run("see artifact", [art("out/tool.py", "x = (")])
        self.assertFalse(res.passed)
        self.assertIn("artifact out/tool.py", res.detail)
        self.assertTrue(PyCompileCheck().run("see artifact", [art("out/tool.py", "x = 1")]).passed)

    def test_snippet_is_compiled_never_executed_and_leaves_nothing_behind(self):
        with tempfile.TemporaryDirectory() as scratch:
            marker = Path(scratch) / "marker.txt"
            code = f"import pathlib\npathlib.Path({str(marker)!r}).write_text('ran')"
            old = os.getcwd()
            os.chdir(scratch)
            try:
                res = PyCompileCheck().run(fence("python", code), ())
            finally:
                os.chdir(old)
            self.assertTrue(res.passed)
            self.assertFalse(marker.exists(), "snippet was executed, not just compiled")
            self.assertEqual(os.listdir(scratch), [], "check left files in the working directory")

    def test_caps_fail_closed(self):
        many = "\n".join(fence("python", f"x{i} = {i}") for i in range(4))
        res = PyCompileCheck(max_blocks=3).run(many, ())
        self.assertFalse(res.passed)
        self.assertIn("exceed the limit", res.detail)

        big = PyCompileCheck(max_bytes=10).run(fence("python", "x = 1  # " + "a" * 50), ())
        self.assertFalse(big.passed)
        self.assertIn("over the limit", big.detail)

    def test_timeout_is_a_failure_but_spawn_error_is_not_run(self):
        src = fence("python", "x = 1")
        with mock.patch.object(
            validators.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="x", timeout=1)
        ):
            res = PyCompileCheck(timeout_sec=1).run(src, ())
        self.assertFalse(res.passed)
        self.assertTrue(res.executed)
        self.assertIn("timed out", res.detail)

        with mock.patch.object(validators.subprocess, "run", side_effect=OSError("no interpreter")):
            res = PyCompileCheck().run(src, ())
        self.assertTrue(res.passed)
        self.assertFalse(res.executed)
        self.assertIn("could not start", res.detail)

    def test_constructor_validation(self):
        for kwargs in ({"timeout_sec": 0}, {"max_blocks": 0}, {"max_bytes": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                PyCompileCheck(**kwargs)


class AstCheckTests(unittest.TestCase):
    def test_parse_and_syntax_errors(self):
        self.assertTrue(AstCheck().run(fence("python", "x = [i for i in range(3)]"), ()).passed)
        bad = AstCheck().run(fence("python", "x = = 1"), ())
        self.assertFalse(bad.passed)
        self.assertIn("SyntaxError", bad.detail)

    def test_deeply_nested_source_fails_instead_of_crashing(self):
        res = AstCheck().run(fence("python", "x = " + "(" * 500 + "1" + ")" * 500), ())
        self.assertFalse(res.passed)
        self.assertTrue(res.executed)

    def test_forbidden_calls_and_imports(self):
        code = "\n".join(
            [
                "import subprocess.run as r",
                "from os import path",
                "from subprocess import Popen",
                "import json",
                "os.system('x')",
                "eval('1')",
                "print('fine')",
            ]
        )
        chk = AstCheck(forbidden_calls=["eval", "os.system"], forbidden_imports=["subprocess"])
        res = chk.run(fence("python", code), ())
        self.assertFalse(res.passed)
        for needle in ("forbidden import subprocess.run", "forbidden import from subprocess", "os.system()", "eval()"):
            self.assertIn(needle, res.detail)
        self.assertNotIn("json", res.detail)
        self.assertNotIn("print", res.detail)

        # Nothing forbidden by default.
        self.assertTrue(AstCheck().run(fence("python", code), ()).passed)

    def test_detail_is_truncated(self):
        code = "\n".join(f"eval({i})" for i in range(12))
        res = AstCheck(forbidden_calls=["eval"]).run(fence("python", code), ())
        self.assertFalse(res.passed)
        self.assertIn("and 7 more", res.detail)


class JsonValidTests(unittest.TestCase):
    def test_parse(self):
        self.assertTrue(JsonValidCheck().run(fence("json", '{"a": [1, 2, {"b": null}]}'), ()).passed)
        for bad in ("{'a': 1}", '{"a": 1,}', "", '{"a": NaN}', '{"a": Infinity}'):
            with self.subTest(bad=bad):
                res = JsonValidCheck().run(fence("json", bad), ())
                self.assertFalse(res.passed)
                self.assertIn("invalid JSON", res.detail)

    def test_json_artifacts_are_checked(self):
        self.assertFalse(JsonValidCheck().run("x", [art("data.JSON", "{bad")]).passed)
        self.assertTrue(JsonValidCheck().run("x", [art("data.json", "[]")]).passed)

    def test_schema_subset(self):
        schema = {
            "type": "object",
            "required": ["name", "tags"],
            "additionalProperties": False,
            "properties": {
                "name": {"type": "string"},
                "age": {"type": ["integer", "null"]},
                "kind": {"enum": ["a", "b"]},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
        }
        chk = JsonValidCheck(schema=schema)

        def run(doc):
            return chk.run(fence("json", doc), ())

        self.assertTrue(run('{"name": "x", "age": null, "kind": "a", "tags": ["t"]}').passed)

        cases = {
            "{}": "missing required key 'name'",
            '{"name": 1, "tags": []}': "$.name: expected string",
            '{"name": "x", "tags": [], "extra": 1}': "unexpected key 'extra'",
            '{"name": "x", "tags": [], "kind": "z"}': "$.kind: not one of the allowed values",
            '{"name": "x", "tags": ["ok", 2]}': "$.tags[1]: expected string",
            '{"name": "x", "tags": [], "age": true}': "$.age: expected integer/null",
            '{"name": "x", "tags": [], "age": 1.5}': "$.age: expected integer/null",
        }
        for doc, needle in cases.items():
            with self.subTest(doc=doc):
                res = run(doc)
                self.assertFalse(res.passed)
                self.assertIn(needle, res.detail)

    def test_additional_properties_schema_and_ignored_keywords(self):
        chk = JsonValidCheck(schema={"type": "object", "additionalProperties": {"type": "number"}, "pattern": "^x$"})
        self.assertTrue(chk.run(fence("json", '{"a": 1, "b": 2.5}'), ()).passed)
        self.assertFalse(chk.run(fence("json", '{"a": "1"}'), ()).passed)

    def test_constructor_validation(self):
        with self.assertRaises(ValueError):
            JsonValidCheck(schema=["not", "a", "dict"])
        with self.assertRaises(ValueError):
            JsonValidCheck(max_blocks=0)


class CompositionTests(unittest.TestCase):
    def test_defaults_are_untouched(self):
        self.assertEqual(len(DEFAULT_CHECKS), 4)
        self.assertTrue(set(DOMAIN_CHECKS).isdisjoint(c.name for c in DEFAULT_CHECKS))
        report = run_deterministic_checks(fence("python", "x = (") + "\n" + fence("json", "{bad"))
        self.assertTrue(report.passed)
        self.assertEqual(len(report.checks), 4)

    def test_domain_checks_join_the_report(self):
        reply = fence("python", "x = (")
        checks = list(DEFAULT_CHECKS) + domain_checks(["py_compile", "json_valid"])
        report = run_deterministic_checks(reply, (), checks)
        self.assertFalse(report.passed)
        self.assertEqual([c.name for c in report.checks][-2:], ["py_compile", "json_valid"])
        self.assertIn("py_compile", report.summary)
        self.assertNotIn("json_valid", report.summary)  # not applicable, so it did not fail

        clean = run_deterministic_checks(fence("python", "x = 1"), (), checks)
        self.assertTrue(clean.passed)

    def test_registry_helper(self):
        got = domain_checks(["json_valid", "bogus", "py_compile", "json_valid"])
        self.assertEqual([c.name for c in got], ["json_valid", "py_compile"])
        self.assertEqual(domain_checks([]), [])


class ConfigNormalizationTests(unittest.TestCase):
    def test_names_stay_in_sync_with_the_registry(self):
        self.assertEqual(tuple(DOMAIN_CHECKS), config.DOMAIN_CHECK_NAMES)

    def test_normalize(self):
        norm = config.normalize_domain_checks
        self.assertEqual(norm(["py_compile", "PY_COMPILE", " ast_valid ", "nope", 7, None]), ["py_compile", "ast_valid"])
        self.assertEqual(norm("py_compile"), [])
        self.assertEqual(norm(None), [])
        self.assertEqual(norm({"py_compile": True}), [])
        self.assertEqual(norm(("json_valid",)), ["json_valid"])

    def test_default_is_off(self):
        self.assertEqual(config.DEFAULT_CONFIG["domain_checks"], [])


if __name__ == "__main__":
    unittest.main()

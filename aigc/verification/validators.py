"""Composable deterministic verification checks (distinct from AI review)."""

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

from aigc.core.contracts import Artifact, CheckResult, DeterministicReport, VerificationCheck
from aigc.verification.manifests import ARTIFACT_LIMIT


_FENCE_LINE_RE = re.compile(r"^\s*```")


class NonEmptyCheck:
    name = "non_empty"

    def run(self, text: str, artifacts: Sequence[Artifact] = ()) -> CheckResult:
        ok = bool((text or "").strip())
        return CheckResult(
            name=self.name,
            passed=ok,
            executed=True,
            detail="non-empty response" if ok else "response text is empty",
        )


class NotPassCheck:
    name = "not_pass"

    def run(self, text: str, artifacts: Sequence[Artifact] = ()) -> CheckResult:
        is_pass = (text or "").strip().strip(".").upper() == "PASS"
        return CheckResult(
            name=self.name,
            passed=not is_pass,
            executed=True,
            detail="substantive response" if not is_pass else "response is a PASS token",
        )


class MaxLengthCheck:
    name = "max_length"

    def __init__(self, limit: int = 100000) -> None:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        self.limit = int(limit)

    def __call__(self, limit: int = 100000) -> "MaxLengthCheck":
        return MaxLengthCheck(limit=limit)

    def run(self, text: str, artifacts: Sequence[Artifact] = ()) -> CheckResult:
        length = len(text or "")
        ok = length <= self.limit
        return CheckResult(
            name=self.name,
            passed=ok,
            executed=True,
            detail=f"length {length} <= {self.limit}" if ok else f"length {length} exceeds {self.limit}",
        )


class BalancedCodeFencesCheck:
    name = "balanced_code_fences"

    def run(self, text: str, artifacts: Sequence[Artifact] = ()) -> CheckResult:
        fences = sum(1 for ln in (text or "").splitlines() if _FENCE_LINE_RE.match(ln))
        ok = (fences % 2) == 0
        return CheckResult(
            name=self.name,
            passed=ok,
            executed=True,
            detail=f"{fences} code fence markers (balanced)" if ok else f"unbalanced code fences ({fences} markers)",
        )


non_empty = NonEmptyCheck()
not_pass = NotPassCheck()
max_length = MaxLengthCheck()
balanced_code_fences = BalancedCodeFencesCheck()

DEFAULT_CHECKS: Sequence[VerificationCheck] = (
    non_empty,
    not_pass,
    max_length,
    balanced_code_fences,
)


# --- Opt-in domain checks -----------------------------------------------------------------------
# Never part of DEFAULT_CHECKS: they run only when explicitly enabled (config "domain_checks").
# Each one inspects fenced code blocks of its language plus matching artifacts that carry content.
# When a reply has nothing of that language the check returns passed=True, executed=False, so it
# can never fail a reply it does not apply to.

DOMAIN_MAX_BLOCKS = 8
DOMAIN_MAX_BYTES = ARTIFACT_LIMIT
DOMAIN_JSON_DEPTH = 32
DOMAIN_ERROR_LIMIT = 5

_FENCE_TAG_RE = re.compile(r"^\s*```\s*([A-Za-z0-9_+\-]*)\s*$")
_PY_LANGS = ("python", "py", "python3")
_JSON_LANGS = ("json",)
_COMPILE_SNIPPET = (
    "import sys\n"
    "p = sys.argv[1]\n"
    "src = open(p, encoding='utf-8').read()\n"
    "try:\n"
    "    compile(src, p, 'exec', dont_inherit=True)\n"
    "except SyntaxError as e:\n"
    "    print('%s: %s (line %s)' % (type(e).__name__, e.msg, e.lineno))\n"
    "    sys.exit(1)\n"
    "except (ValueError, RecursionError, MemoryError) as e:\n"
    "    print('%s: %s' % (type(e).__name__, e))\n"
    "    sys.exit(1)\n"
)
_ENV_KEYS = ("PATH", "LD_LIBRARY_PATH", "LANG", "LC_ALL", "SYSTEMROOT")


def _fenced_blocks(text: str, langs: Sequence[str]) -> List[str]:
    """Bodies of closed ``` blocks whose language tag is in `langs` (unclosed blocks are ignored)."""
    blocks: List[str] = []
    lang: Optional[str] = None
    body: List[str] = []
    for ln in (text or "").splitlines():
        m = _FENCE_TAG_RE.match(ln)
        if lang is None:
            if m:
                lang, body = m.group(1).lower(), []
        elif m and not m.group(1):
            if lang in langs:
                blocks.append("\n".join(body))
            lang = None
        else:
            body.append(ln)
    return blocks


def _domain_sources(
    text: str, artifacts: Sequence[Artifact], langs: Sequence[str], suffixes: Sequence[str]
) -> List[Tuple[str, str]]:
    """(label, source) pairs: fenced blocks of `langs`, then artifacts with a matching suffix."""
    out: List[Tuple[str, str]] = []
    for i, body in enumerate(_fenced_blocks(text, langs), 1):
        out.append((f"code block {i}", body))
    for art in artifacts:
        if art.content is not None and art.path.lower().endswith(tuple(suffixes)):
            out.append((f"artifact {art.path}", art.content))
    return out


def _not_applicable(name: str, what: str) -> CheckResult:
    return CheckResult(name=name, passed=True, executed=False, detail=f"no {what} to check")


def _cap_failure(name: str, sources: Sequence[Tuple[str, str]], max_blocks: int, max_bytes: int) -> Optional[CheckResult]:
    if len(sources) > max_blocks:
        return CheckResult(
            name=name,
            passed=False,
            executed=True,
            detail=f"{len(sources)} sources exceed the limit of {max_blocks}",
        )
    for label, src in sources:
        size = len(src.encode("utf-8", "replace"))
        if size > max_bytes:
            return CheckResult(
                name=name,
                passed=False,
                executed=True,
                detail=f"{label} is {size} bytes, over the limit of {max_bytes}",
            )
    return None


def _outcome(name: str, count: int, errors: Sequence[str], what: str) -> CheckResult:
    if errors:
        shown = list(errors[:DOMAIN_ERROR_LIMIT])
        if len(errors) > DOMAIN_ERROR_LIMIT:
            shown.append(f"... and {len(errors) - DOMAIN_ERROR_LIMIT} more")
        return CheckResult(name=name, passed=False, executed=True, detail="; ".join(shown))
    return CheckResult(name=name, passed=True, executed=True, detail=f"{count} {what} OK")


class PyCompileCheck:
    """Compile each Python snippet in a throwaway directory and child interpreter (never executes it)."""

    name = "py_compile"

    def __init__(
        self, timeout_sec: float = 10.0, max_blocks: int = DOMAIN_MAX_BLOCKS, max_bytes: int = DOMAIN_MAX_BYTES
    ) -> None:
        if timeout_sec <= 0 or max_blocks < 1 or max_bytes < 1:
            raise ValueError("timeout_sec, max_blocks and max_bytes must be positive")
        self.timeout_sec = float(timeout_sec)
        self.max_blocks = int(max_blocks)
        self.max_bytes = int(max_bytes)

    def run(self, text: str, artifacts: Sequence[Artifact] = ()) -> CheckResult:
        sources = _domain_sources(text, artifacts, _PY_LANGS, (".py",))
        if not sources:
            return _not_applicable(self.name, "Python code")
        capped = _cap_failure(self.name, sources, self.max_blocks, self.max_bytes)
        if capped:
            return capped

        env = {k: os.environ[k] for k in _ENV_KEYS if k in os.environ}
        env["PYTHONIOENCODING"] = "utf-8"
        errors: List[str] = []
        with tempfile.TemporaryDirectory(prefix="aigc-pycompile-") as tmp:
            for i, (label, src) in enumerate(sources):
                path = os.path.join(tmp, f"snippet_{i}.py")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(src)
                try:
                    proc = subprocess.run(
                        [sys.executable, "-I", "-c", _COMPILE_SNIPPET, path],
                        cwd=tmp,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=self.timeout_sec,
                    )
                except subprocess.TimeoutExpired:
                    errors.append(f"{label}: compile timed out after {self.timeout_sec:g}s")
                except OSError as e:
                    # Could not start a checker at all: report "not run" rather than blaming the reply.
                    return CheckResult(
                        name=self.name,
                        passed=True,
                        executed=False,
                        detail=f"could not start Python to compile: {e}",
                    )
                else:
                    if proc.returncode != 0:
                        msg = proc.stdout.decode("utf-8", "replace").strip() or proc.stderr.decode("utf-8", "replace").strip()
                        errors.append(f"{label}: {msg[:200] or 'compile failed'}")
        return _outcome(self.name, len(sources), errors, "Python snippet(s) compile")


def _dotted_name(node: ast.AST) -> str:
    parts: List[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return ""


class AstCheck:
    """Parse Python snippets in-process and optionally reject named calls/imports.

    Unlike py_compile this stops at the parse (so ``return 1`` at top level passes) but can walk the
    tree: ``forbidden_calls`` matches the dotted callee (``eval``, ``os.system``) and
    ``forbidden_imports`` matches the top-level module (``subprocess``).
    """

    name = "ast_valid"

    def __init__(
        self,
        forbidden_calls: Sequence[str] = (),
        forbidden_imports: Sequence[str] = (),
        max_blocks: int = DOMAIN_MAX_BLOCKS,
        max_bytes: int = DOMAIN_MAX_BYTES,
    ) -> None:
        if max_blocks < 1 or max_bytes < 1:
            raise ValueError("max_blocks and max_bytes must be positive")
        self.forbidden_calls = frozenset(forbidden_calls)
        self.forbidden_imports = frozenset(forbidden_imports)
        self.max_blocks = int(max_blocks)
        self.max_bytes = int(max_bytes)

    def _violations(self, tree: ast.AST) -> List[str]:
        found: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and self.forbidden_calls:
                callee = _dotted_name(node.func)
                if callee in self.forbidden_calls:
                    found.append(f"forbidden call {callee}() at line {node.lineno}")
            elif isinstance(node, ast.Import) and self.forbidden_imports:
                for alias in node.names:
                    if alias.name.split(".")[0] in self.forbidden_imports:
                        found.append(f"forbidden import {alias.name} at line {node.lineno}")
            elif isinstance(node, ast.ImportFrom) and self.forbidden_imports and node.module:
                if node.module.split(".")[0] in self.forbidden_imports:
                    found.append(f"forbidden import from {node.module} at line {node.lineno}")
        return found

    def run(self, text: str, artifacts: Sequence[Artifact] = ()) -> CheckResult:
        sources = _domain_sources(text, artifacts, _PY_LANGS, (".py",))
        if not sources:
            return _not_applicable(self.name, "Python code")
        capped = _cap_failure(self.name, sources, self.max_blocks, self.max_bytes)
        if capped:
            return capped

        errors: List[str] = []
        for label, src in sources:
            try:
                tree = ast.parse(src, filename=label)
            except SyntaxError as e:
                errors.append(f"{label}: SyntaxError: {e.msg} (line {e.lineno})")
                continue
            except (ValueError, RecursionError, MemoryError) as e:
                errors.append(f"{label}: {type(e).__name__}: {e}")
                continue
            errors.extend(f"{label}: {v}" for v in self._violations(tree))
        return _outcome(self.name, len(sources), errors, "Python snippet(s) parse")


_JSON_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
}


def _schema_errors(value: Any, schema: Any, path: str, depth: int = 0) -> List[str]:
    """Validate `value` against a small JSON Schema subset (stdlib only).

    Supported: type, enum, required, properties, additionalProperties (bool or schema), items.
    Any other keyword is ignored.
    """
    if not isinstance(schema, dict) or depth > DOMAIN_JSON_DEPTH:
        return []
    errs: List[str] = []
    want = schema.get("type")
    if want is not None:
        names = [want] if isinstance(want, str) else list(want)
        if not any(_JSON_TYPES.get(n, lambda _v: False)(value) for n in names):
            return [f"{path}: expected {'/'.join(map(str, names))}"]
    if "enum" in schema and value not in schema["enum"]:
        errs.append(f"{path}: not one of the allowed values")
    if isinstance(value, dict):
        for key in schema.get("required", ()):
            if key not in value:
                errs.append(f"{path}: missing required key '{key}'")
        props = schema.get("properties") or {}
        extra = schema.get("additionalProperties", True)
        for key, sub in value.items():
            if key in props:
                errs.extend(_schema_errors(sub, props[key], f"{path}.{key}", depth + 1))
            elif extra is False:
                errs.append(f"{path}: unexpected key '{key}'")
            elif isinstance(extra, dict):
                errs.extend(_schema_errors(sub, extra, f"{path}.{key}", depth + 1))
    elif isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            errs.extend(_schema_errors(item, schema["items"], f"{path}[{i}]", depth + 1))
    return errs


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-standard JSON constant {token}")


class JsonValidCheck:
    """Parse JSON snippets strictly and optionally validate them against a small schema subset."""

    name = "json_valid"

    def __init__(
        self,
        schema: Optional[Dict[str, Any]] = None,
        max_blocks: int = DOMAIN_MAX_BLOCKS,
        max_bytes: int = DOMAIN_MAX_BYTES,
    ) -> None:
        if schema is not None and not isinstance(schema, dict):
            raise ValueError("schema must be a dict")
        if max_blocks < 1 or max_bytes < 1:
            raise ValueError("max_blocks and max_bytes must be positive")
        self.schema = schema
        self.max_blocks = int(max_blocks)
        self.max_bytes = int(max_bytes)

    def run(self, text: str, artifacts: Sequence[Artifact] = ()) -> CheckResult:
        sources = _domain_sources(text, artifacts, _JSON_LANGS, (".json",))
        if not sources:
            return _not_applicable(self.name, "JSON")
        capped = _cap_failure(self.name, sources, self.max_blocks, self.max_bytes)
        if capped:
            return capped

        errors: List[str] = []
        for label, src in sources:
            try:
                value = json.loads(src, parse_constant=_reject_json_constant)
            except RecursionError:
                errors.append(f"{label}: nested too deeply")
                continue
            except ValueError as e:
                errors.append(f"{label}: invalid JSON: {e}")
                continue
            if self.schema is not None:
                errors.extend(f"{label}: {e}" for e in _schema_errors(value, self.schema, "$"))
        return _outcome(self.name, len(sources), errors, "JSON snippet(s) valid")


DOMAIN_CHECKS = {
    PyCompileCheck.name: PyCompileCheck,
    AstCheck.name: AstCheck,
    JsonValidCheck.name: JsonValidCheck,
}


def domain_checks(names: Sequence[str]) -> List[VerificationCheck]:
    """Default-configured instances for the known names in `names` (unknown names are ignored)."""
    out: List[VerificationCheck] = []
    seen = set()
    for n in names:
        if n in DOMAIN_CHECKS and n not in seen:
            seen.add(n)
            out.append(DOMAIN_CHECKS[n]())
    return out


def run_deterministic_checks(
    text: str,
    artifacts: Sequence[Artifact] = (),
    checks: Optional[Sequence[VerificationCheck]] = None,
) -> DeterministicReport:
    active = list(checks) if checks is not None else list(DEFAULT_CHECKS)
    results: List[CheckResult] = []
    for chk in active:
        results.append(chk.run(text, artifacts))

    passed = all(r.passed for r in results)
    executed = any(r.executed for r in results)
    failed_names = [r.name for r in results if not r.passed]
    if passed:
        summary = f"{len(results)}/{len(results)} deterministic checks passed"
    else:
        summary = f"failed deterministic checks: {', '.join(failed_names)}"
    return DeterministicReport(
        passed=passed,
        executed=executed,
        checks=results,
        summary=summary,
    )

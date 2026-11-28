"""Composable deterministic verification checks (distinct from AI review)."""

import re
from typing import List, Optional, Sequence

from aigc.core.contracts import Artifact, CheckResult, DeterministicReport, VerificationCheck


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

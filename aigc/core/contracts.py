"""Pure Python 3.9+ stdlib contracts (dataclasses & Protocols) for the AIGC orchestration kernel."""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable


@dataclass(frozen=True)
class ProviderCapabilities:
    aid: str
    installed: bool
    read_only_enforced: bool
    enforcement_method: str
    supports_schema: bool = False
    supports_tools_disable: bool = False
    reason: str = ""


@dataclass
class ProviderCallRequest:
    aid: str
    role: str
    prompt: str
    system_prompt: str = ""
    model: str = ""
    effort: str = ""
    mode: str = "normal"
    web: bool = False
    timeout_sec: float = 180.0
    cwd: str = ""
    output_schema: Optional[Dict[str, Any]] = None
    require_read_only: bool = True
    attachments: Optional[Dict[str, Any]] = None


@dataclass
class ProviderCallResult:
    ok: bool
    text: str = ""
    error: str = ""
    timed_out: bool = False
    aborted: str = ""
    latency_sec: float = 0.0
    model_version: str = ""
    usage: Dict[str, Any] = field(default_factory=dict)
    meta: Dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ProviderAdapter(Protocol):
    def capabilities(self, aid: str, role: str) -> ProviderCapabilities:
        ...

    def call(self, request: ProviderCallRequest) -> ProviderCallResult:
        ...


@dataclass(frozen=True)
class TaskAssessment:
    category: str
    difficulty: str
    risk: str
    uncertainty: str
    needs_review: bool
    reasons: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CandidateScore:
    aid: str
    score: float
    preference_rank: int
    samples: int = 0
    lcb: float = 0.5
    reason: str = ""


@dataclass
class RouteDecision:
    assessment: TaskAssessment
    worker: Optional[str]
    reviewer: Optional[str]
    candidate_scores: List[CandidateScore] = field(default_factory=list)
    excluded: Dict[str, str] = field(default_factory=dict)
    reason: str = ""


@runtime_checkable
class RouterContract(Protocol):
    def assess(self, task: str, context: Optional[Mapping[str, Any]] = None) -> TaskAssessment:
        ...

    def choose(
        self,
        task: str,
        enabled: Sequence[str],
        capabilities: Mapping[str, ProviderCapabilities],
        explicit_verify: bool = False,
        preferred_worker: Optional[str] = None,
        preferred_reviewer: Optional[str] = None,
    ) -> RouteDecision:
        ...


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    executed: bool = True
    detail: str = ""


@dataclass
class DeterministicReport:
    passed: bool
    executed: bool
    checks: List[CheckResult] = field(default_factory=list)
    summary: str = ""


@dataclass(frozen=True)
class Artifact:
    path: str
    sha256: str
    bytes: int
    content: Optional[str] = None


@runtime_checkable
class VerificationCheck(Protocol):
    name: str

    def run(self, text: str, artifacts: Sequence[Artifact]) -> CheckResult:
        ...


@dataclass
class ReviewVerdict:
    schema_version: int
    artifact_manifest_sha256: str
    verdict: str
    findings: List[Dict[str, str]] = field(default_factory=list)
    checks: List[str] = field(default_factory=list)
    reviewer: str = ""
    reviewer_model: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "artifact_manifest_sha256": self.artifact_manifest_sha256,
            "verdict": self.verdict,
            "findings": [dict(f) for f in self.findings],
            "checks": list(self.checks),
            "reviewer": self.reviewer,
            "reviewer_model": self.reviewer_model,
        }


@runtime_checkable
class ReviewerContract(Protocol):
    def review(
        self,
        task: str,
        criteria: str,
        draft: str,
        manifest: Mapping[str, Any],
        artifacts: Sequence[Artifact],
        reviewer_aid: str,
    ) -> ReviewVerdict:
        ...


@runtime_checkable
class ExperienceStore(Protocol):
    def record(self, entry: Mapping[str, Any]) -> None:
        ...

    def score_candidates(
        self,
        category: str,
        candidates: Sequence[str],
        role: str = "worker",
    ) -> Dict[str, CandidateScore]:
        ...

    def record_feedback(self, trace_id: str, feedback: str) -> bool:
        ...


@runtime_checkable
class ExecutionBackend(Protocol):
    def capabilities(self, aid: str, role: str) -> ProviderCapabilities:
        ...

    def invoke(self, request: ProviderCallRequest) -> ProviderCallResult:
        ...

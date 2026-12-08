"""Task assessment, health cooldowns, and capability/experience-aware routing."""

import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from aigc.core.contracts import (
    CandidateScore,
    ExperienceStore,
    ProviderCapabilities,
    RouteDecision,
    TaskAssessment,
)


RISK_RE = re.compile(
    r"\b(flash|wipe|erase|delete|rm\s+-rf|purchase|buy\s+now|pay|repartition|"
    r"factory\s+reset|unlock\s+bootloader|transfer\s+money|drop\s+table|"
    r"sudo|chmod|chown|publish|deploy|send\s+email)\b",
    re.I,
)

_MEDIUM_RISK_RE = re.compile(
    r"\b(auth|security|password|token|secret|production|migration|sql|"
    r"database|medical|diagnosis|legal|contract|tax|invest|encrypt|firewall)\b",
    re.I,
)

_UNCERTAINTY_RE = re.compile(
    r"\b(unverified|not\s+sure|unsure|cannot\s+confirm|can't\s+confirm|"
    r"uncertain|maybe|probably|approx(?:imately)?|guess|unknown|latest|"
    r"current|today|real-?time|might\s+be)\b",
    re.I,
)

_COMPLEXITY_RE = re.compile(
    r"\b(architect|architecture|design|debug|refactor|implement|verify|"
    r"compare|trade-?off|benchmark|security|audit|concurrency|race\s+condition|"
    r"protocol|kernel|migration)\b",
    re.I,
)

_RESET_RE = re.compile(r"Resets in (\d+)h(\d+)m(\d+)s")

WORKER_PREF: Dict[str, List[str]] = {
    "development": ["gemini", "claude", "gpt"],
    "education": ["gemini", "claude", "gpt"],
    "shopping": ["gemini", "claude", "gpt"],
    "general": ["gemini", "claude", "gpt"],
}

REVIEW_PREF: Dict[str, List[str]] = {
    "development": ["gpt", "claude", "gemini"],
    "education": ["claude", "gpt", "gemini"],
    "shopping": ["claude", "gpt", "gemini"],
    "general": ["claude", "gpt", "gemini"],
}


def classify(task: str) -> str:
    low = (task or "").lower()
    if re.search(
        r"\b(kernel|linux|termux|android|bug|debug|script|program|html|code|"
        r"github|build|python|javascript|api|sql|test|function|refactor|git)\b",
        low,
    ):
        return "development"
    if re.search(
        r"\b(toddle|homework|school|lesson|worksheet|education|study|exam|grade|tutor|quiz)\b",
        low,
    ):
        return "education"
    if re.search(
        r"\b(noon|amazon|price|headphone|earbud|buy|shopping|recommend|budget)\b",
        low,
    ):
        return "shopping"
    return "general"


def assess_uncertainty(
    task: str,
    draft: str = "",
    context: Optional[Mapping[str, Any]] = None,
) -> Tuple[str, List[str]]:
    reasons: List[str] = []
    combined = f"{task or ''}\n{draft or ''}"
    matches = _UNCERTAINTY_RE.findall(combined)
    if matches:
        reasons.append(f"uncertainty cues: {', '.join(sorted({m.lower() for m in matches})[:4])}")
    if len((task or "").strip()) < 15:
        reasons.append("short or underspecified task")
    ctx = context or {}
    if ctx.get("needs_live_data"):
        reasons.append("requires live/current data")
    if ctx.get("has_conflicts"):
        reasons.append("conflicting context signals")
    if ctx.get("uncertain"):
        reasons.append("explicit uncertainty flag")

    if len(reasons) >= 2 or ctx.get("has_conflicts") or ctx.get("uncertain"):
        return "high", reasons
    if len(reasons) == 1:
        return "medium", reasons
    return "low", reasons


def assess(task: str, context: Optional[Mapping[str, Any]] = None) -> TaskAssessment:
    text = task or ""
    ctx = context or {}
    category = classify(text)
    reasons: List[str] = []

    if RISK_RE.search(text):
        risk = "high"
        reasons.append("high-risk action keyword matched")
    elif _MEDIUM_RISK_RE.search(text):
        risk = "medium"
        reasons.append("medium-risk domain keyword matched")
    else:
        risk = "low"

    comp_hits = len({m.lower() for m in _COMPLEXITY_RE.findall(text)})
    if len(text) > 600 or comp_hits >= 2:
        difficulty = "high"
        reasons.append("high task complexity")
    elif len(text) > 160 or comp_hits == 1 or category == "development":
        difficulty = "medium"
    else:
        difficulty = "low"

    draft = str(ctx.get("draft") or "")
    uncertainty, unc_reasons = assess_uncertainty(text, draft, ctx)
    reasons.extend(unc_reasons)

    explicit_verify = bool(ctx.get("explicit_verify"))
    if explicit_verify:
        reasons.append("explicit verification requested")

    needs_review = bool(
        explicit_verify
        or risk != "low"
        or difficulty == "high"
        or uncertainty != "low"
    )
    return TaskAssessment(
        category=category,
        difficulty=difficulty,
        risk=risk,
        uncertainty=uncertainty,
        needs_review=needs_review,
        reasons=tuple(reasons),
    )


class CooldownState:
    """Thread-safe in-memory cooldown map with optional private 0o600 JSON persistence."""

    def __init__(self, initial: Optional[Mapping[str, Any]] = None, path: Optional[Union[str, Path]] = None) -> None:
        self._lock = threading.Lock()
        self.path = Path(path) if path else None
        self.data: Dict[str, Dict[str, Any]] = {}
        if initial:
            for k, v in initial.items():
                if isinstance(v, Mapping):
                    self.data[str(k)] = dict(v)
        elif self.path and self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = {str(k): dict(v) for k, v in loaded.items() if isinstance(v, dict)}
            except (OSError, ValueError):
                self.data = {}

    def _save_locked(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".tmp-cd-", suffix=".json")
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def save(self) -> None:
        with self._lock:
            self._save_locked()

    def is_healthy(self, aid: str, now: Optional[float] = None) -> bool:
        current = time.time() if now is None else float(now)
        with self._lock:
            entry = self.data.get(aid)
            if not isinstance(entry, Mapping):
                return True
            return float(entry.get("until", 0.0)) <= current

    def set(self, aid: str, entry: Mapping[str, Any], persist: bool = True) -> Dict[str, Any]:
        with self._lock:
            self.data[aid] = dict(entry)
            if persist:
                self._save_locked()
            return self.data

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self.data.items()}


def _unwrap_state(state: Optional[Union[CooldownState, Dict[str, Any]]]) -> Dict[str, Any]:
    if isinstance(state, CooldownState):
        return state.data
    if state is None:
        return {}
    return state


def healthy(
    aid: str,
    state: Optional[Union[CooldownState, Mapping[str, Any]]] = None,
    now: Optional[float] = None,
) -> bool:
    if isinstance(state, CooldownState):
        return state.is_healthy(aid, now=now)
    current = time.time() if now is None else float(now)
    mapping = state or {}
    entry = mapping.get(aid)
    if not isinstance(entry, Mapping):
        return True
    return float(entry.get("until", 0.0)) <= current


def mark_unhealthy(
    aid: str,
    message: str,
    state: Optional[Union[CooldownState, Dict[str, Any]]] = None,
    now: Optional[float] = None,
    path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    current = time.time() if now is None else float(now)
    reason_text = str(message or "")
    low = reason_text.lower()
    is_quota = (
        "quota" in low
        or "resource_exhausted" in low
        or "429" in low
        or "rate limit" in low
    )
    m = _RESET_RE.search(reason_text)
    if m:
        seconds = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + 60
    elif is_quota:
        seconds = 12 * 3600
    else:
        seconds = 900

    entry = {
        "until": current + seconds,
        "reason": "QUOTA" if is_quota else "TIMEOUT_OR_ERROR",
        "detail": reason_text[:200],
    }
    if isinstance(state, CooldownState):
        return state.set(aid, entry, persist=True)

    target = _unwrap_state(state)
    target[aid] = entry
    if path is not None:
        cs = CooldownState(initial=target, path=path)
        cs.save()
    return target


def _rank_candidates(
    candidates: Sequence[str],
    pref_order: Sequence[str],
    exp_scores: Mapping[str, CandidateScore],
) -> List[CandidateScore]:
    pref_index = {aid: i for i, aid in enumerate(pref_order)}
    scored: List[CandidateScore] = []
    for aid in candidates:
        rank = pref_index.get(aid, len(pref_order) + len(scored))
        es = exp_scores.get(aid)
        if es is None:
            scored.append(
                CandidateScore(
                    aid=aid,
                    score=0.50,
                    preference_rank=rank,
                    samples=0,
                    lcb=0.50,
                    reason="default prior",
                )
            )
        else:
            scored.append(
                CandidateScore(
                    aid=aid,
                    score=es.score,
                    preference_rank=rank,
                    samples=es.samples,
                    lcb=es.lcb,
                    reason=es.reason,
                )
            )
    scored.sort(key=lambda c: (-round(c.lcb, 6), c.preference_rank, c.aid))
    return scored


class Router:
    """Capability-, health-, and experience-aware worker/reviewer router."""

    def __init__(
        self,
        experience: Optional[ExperienceStore] = None,
        cooldowns: Optional[Union[CooldownState, Dict[str, Any]]] = None,
        cooldown_path: Optional[Union[str, Path]] = None,
    ) -> None:
        self.experience = experience
        if isinstance(cooldowns, CooldownState):
            self.cooldowns = cooldowns
        else:
            self.cooldowns = CooldownState(initial=cooldowns, path=cooldown_path)

    def healthy(self, aid: str, now: Optional[float] = None) -> bool:
        return healthy(aid, self.cooldowns, now=now)

    def mark_unhealthy(self, aid: str, message: str, now: Optional[float] = None) -> None:
        mark_unhealthy(aid, message, state=self.cooldowns, now=now)

    def assess(self, task: str, context: Optional[Mapping[str, Any]] = None) -> TaskAssessment:
        return assess(task, context=context)

    def choose(
        self,
        task: str,
        enabled: Sequence[str],
        capabilities: Mapping[str, ProviderCapabilities],
        explicit_verify: bool = False,
        preferred_worker: Optional[str] = None,
        preferred_reviewer: Optional[str] = None,
        context: Optional[Mapping[str, Any]] = None,
        require_read_only: bool = True,
    ) -> RouteDecision:
        ctx = dict(context or {})
        if explicit_verify:
            ctx["explicit_verify"] = True
        assessment = self.assess(task, ctx)

        excluded: Dict[str, str] = {}
        eligible: List[str] = []
        seen = set()
        for aid in enabled:
            if aid in seen:
                continue
            seen.add(aid)
            if not self.healthy(aid):
                excluded[aid] = "unhealthy"
                continue
            cap = capabilities.get(aid)
            if cap is None or not cap.installed:
                excluded[aid] = (cap.reason if cap and cap.reason else "not_installed")
                continue
            if require_read_only and not cap.read_only_enforced:
                excluded[aid] = cap.reason or "read_only_not_enforced"
                continue
            eligible.append(aid)

        w_pref = WORKER_PREF.get(assessment.category, WORKER_PREF["general"])
        w_exp = (
            self.experience.score_candidates(assessment.category, eligible, role="worker")
            if self.experience and eligible
            else {}
        )
        ranked_workers = _rank_candidates(eligible, w_pref, w_exp)

        has_existing_draft = bool(ctx.get("has_draft"))
        if has_existing_draft and preferred_worker:
            worker: Optional[str] = preferred_worker
        elif preferred_worker and preferred_worker in eligible:
            worker = preferred_worker
        elif ranked_workers:
            worker = ranked_workers[0].aid
        else:
            worker = None

        reviewer: Optional[str] = None
        if assessment.needs_review or explicit_verify:
            rev_candidates = [aid for aid in eligible if aid != worker]
            if preferred_reviewer and preferred_reviewer == worker and preferred_reviewer not in excluded:
                excluded[preferred_reviewer] = "same_as_worker"
            r_pref = REVIEW_PREF.get(assessment.category, REVIEW_PREF["general"])
            r_exp = (
                self.experience.score_candidates(assessment.category, rev_candidates, role="reviewer")
                if self.experience and rev_candidates
                else {}
            )
            ranked_reviewers = _rank_candidates(rev_candidates, r_pref, r_exp)
            if preferred_reviewer and preferred_reviewer in rev_candidates:
                reviewer = preferred_reviewer
            elif ranked_reviewers:
                reviewer = ranked_reviewers[0].aid

        reason_parts = [f"category={assessment.category}", f"needs_review={assessment.needs_review}"]
        if worker:
            reason_parts.append(f"worker={worker}")
        if reviewer:
            reason_parts.append(f"reviewer={reviewer}")
        elif assessment.needs_review or explicit_verify:
            reason_parts.append("reviewer=none")

        return RouteDecision(
            assessment=assessment,
            worker=worker,
            reviewer=reviewer,
            candidate_scores=ranked_workers,
            excluded=excluded,
            reason=", ".join(reason_parts),
        )

"""Orchestration kernel coordinating budget, state machine, routing, verification, and tracing."""

import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from aigc.core.budget import Blocked, Budget, Cancelled
from aigc.core.contracts import (
    Artifact,
    DeterministicReport,
    ExecutionBackend,
    ProviderCallRequest,
    ProviderCapabilities,
    ReviewVerdict,
    RouteDecision,
    VerificationCheck,
)
from aigc.core.experience import Experience
from aigc.core.router import Router
from aigc.core.state_machine import StateMachine
from aigc.core.trace import ExecutionTrace, TraceStore, redact_text
from aigc.verification.manifests import build_manifest, sha, verify_artifact_binding
from aigc.verification.reviewers import IndependentReviewer
from aigc.verification.validators import run_deterministic_checks


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _det_report_to_dict(report: Optional[DeterministicReport]) -> Dict[str, Any]:
    if report is None:
        return {"passed": False, "executed": False, "checks": [], "summary": "not executed"}
    return {
        "passed": bool(report.passed),
        "executed": bool(report.executed),
        "checks": [
            {
                "name": c.name,
                "passed": bool(c.passed),
                "executed": bool(c.executed),
                "detail": c.detail,
            }
            for c in report.checks
        ],
        "summary": report.summary,
    }


def _verdict_to_dict(v: Optional[ReviewVerdict]) -> Optional[Dict[str, Any]]:
    if v is None:
        return None
    return {
        "schema_version": v.schema_version,
        "artifact_manifest_sha256": v.artifact_manifest_sha256,
        "verdict": v.verdict,
        "findings": list(v.findings),
        "checks": list(v.checks),
        "reviewer": v.reviewer,
        "reviewer_model": v.reviewer_model,
    }


def _route_to_dict(rd: Optional[RouteDecision]) -> Dict[str, Any]:
    if rd is None:
        return {}
    return {
        "category": rd.assessment.category,
        "difficulty": rd.assessment.difficulty,
        "risk": rd.assessment.risk,
        "uncertainty": rd.assessment.uncertainty,
        "needs_review": rd.assessment.needs_review,
        "reasons": list(rd.assessment.reasons),
        "worker": rd.worker,
        "reviewer": rd.reviewer,
        "candidate_scores": [
            {
                "aid": cs.aid,
                "score": cs.score,
                "preference_rank": cs.preference_rank,
                "samples": cs.samples,
                "lcb": cs.lcb,
                "reason": cs.reason,
            }
            for cs in rd.candidate_scores
        ],
        "excluded": dict(rd.excluded),
        "reason": rd.reason,
    }


def _merge_usage(acc: Dict[str, int], raw: Mapping[str, Any]) -> None:
    if not isinstance(raw, Mapping):
        return
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "thinking_tokens",
        "total_tokens",
    ):
        val = raw.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            acc[key] = acc.get(key, 0) + int(val)


class Orchestrator:
    """Isolated orchestration kernel for draft, deterministic check, and independent review."""

    def __init__(
        self,
        backend: ExecutionBackend,
        router: Router,
        experience: Experience,
        trace_store: TraceStore,
        validators: Optional[Sequence[VerificationCheck]] = None,
        max_calls: int = 4,
        total_timeout: float = 900.0,
    ) -> None:
        self.backend = backend
        self.router = router
        self.experience = experience
        self.trace_store = trace_store
        self.validators = list(validators) if validators is not None else None
        self.max_calls = int(max_calls)
        self.total_timeout = float(total_timeout)

    def _safe_transition(self, sm: StateMachine, target: str, reason: str = "") -> None:
        if sm.is_terminal():
            return
        if sm.can_transition(target):
            sm.transition(target, reason)

    def run(
        self,
        task: str,
        enabled: Sequence[str],
        explicit_verify: bool = False,
        draft: Optional[str] = None,
        criteria: str = "",
        artifacts: Sequence[Artifact] = (),
        preferred_worker: Optional[str] = None,
        preferred_reviewer: Optional[str] = None,
        context: Optional[Mapping[str, Any]] = None,
        model_classifier: Optional[Callable[[str], Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        trace_id = uuid.uuid4().hex[:12]
        t0 = time.monotonic()
        sm = StateMachine("queued")
        budget = Budget(max_calls=self.max_calls, total_timeout=self.total_timeout)

        ctx = dict(context or {})
        has_existing_draft = draft is not None
        if has_existing_draft:
            ctx["has_draft"] = True
            ctx["draft"] = draft

        escalation_reasons: List[str] = []
        diagnostics: List[str] = []
        verdicts_log: List[Dict[str, Any]] = []
        usage_totals: Dict[str, int] = {}

        worker: Optional[str] = preferred_worker
        worker_model = str(ctx.get("worker_model") or "")
        reviewer: Optional[str] = None
        reviewer_model = ""
        rounds = 0
        first_verdict: Optional[str] = None
        final_verdict: Optional[str] = None
        final_verdict_obj: Optional[ReviewVerdict] = None
        manifest_sha256 = ""
        det_report: Optional[DeterministicReport] = None
        route_decision: Optional[RouteDecision] = None
        current_draft = draft if draft is not None else ""
        final_status = "blocked"
        corrected = False
        cancelled = False

        try:
            sm.transition("assessing", "assessing task and provider capabilities")
            if model_classifier is not None:
                budget.reserve("classify")
                extra = model_classifier(task)
                if isinstance(extra, Mapping):
                    ctx.update(extra)

            caps: Dict[str, ProviderCapabilities] = {}
            for aid in enabled:
                role = "reviewer" if (has_existing_draft and aid != preferred_worker) else "worker"
                caps[aid] = self.backend.capabilities(aid, role)

            route_decision = self.router.choose(
                task,
                enabled,
                caps,
                explicit_verify=explicit_verify,
                preferred_worker=preferred_worker,
                preferred_reviewer=preferred_reviewer,
                context=ctx,
                require_read_only=True,
            )
            assessment = route_decision.assessment
            worker = route_decision.worker
            reviewer = route_decision.reviewer

            if not has_existing_draft:
                if not worker:
                    raise Blocked("no eligible read-only worker available")
                sm.transition("drafting", f"drafting with {worker}")
                budget.reserve(f"draft:{worker}")
                w_res = self.backend.invoke(
                    ProviderCallRequest(
                        aid=worker,
                        role="worker",
                        prompt=task,
                        mode="normal",
                        timeout_sec=min(180.0, budget.remaining()),
                        require_read_only=True,
                    )
                )
                worker_model = w_res.model_version or ""
                _merge_usage(usage_totals, w_res.usage)
                if not w_res.ok:
                    err = w_res.error or w_res.aborted or "worker execution failed"
                    self.router.mark_unhealthy(worker, err)
                    raise Blocked(f"worker {worker} failed: {err}")
                current_draft = w_res.text

            sm.transition("checking", "running deterministic verification checks")
            det_report = run_deterministic_checks(current_draft, artifacts, self.validators)

            need_review = bool(explicit_verify or assessment.needs_review)
            if det_report is not None and not det_report.passed:
                escalation_reasons.append(f"deterministic checks failed: {det_report.summary}")
                sm.transition("escalated", det_report.summary)
                final_status = "escalated"
            elif not need_review:
                sm.transition("delivered", "delivered_unreviewed (auto policy)")
                final_status = "delivered_unreviewed"
            else:
                if not reviewer or reviewer == worker:
                    if explicit_verify:
                        escalation_reasons.append("no eligible independent reviewer available")
                        sm.transition("escalated", "no eligible independent reviewer available")
                        final_status = "escalated"
                    else:
                        diagnostics.append("independent review skipped: no distinct reviewer available")
                        sm.transition("delivered", "delivered_unreviewed (no distinct reviewer available)")
                        final_status = "delivered_unreviewed"
                else:
                    manifest = build_manifest(task, criteria, current_draft, artifacts, det_report)
                    manifest_sha256 = manifest["artifact_manifest_sha256"]

                    rounds = 1
                    sm.transition("reviewing", f"independent review by {reviewer}")
                    reviewer_runner = IndependentReviewer(
                        self.backend,
                        budget=budget,
                        format_retries=1 if budget.calls_left() >= 2 else 0,
                        timeout_sec=min(180.0, budget.remaining()),
                    )

                    rev_candidates = [reviewer] + [
                        aid
                        for aid in enabled
                        if aid != reviewer
                        and aid != worker
                        and self.router.healthy(aid)
                        and caps.get(aid) is not None
                        and caps[aid].installed
                        and caps[aid].read_only_enforced
                    ]

                    verdict_obj: Optional[ReviewVerdict] = None
                    rev_errors: List[str] = []
                    for cand in rev_candidates:
                        try:
                            verdict_obj = reviewer_runner.review(
                                task,
                                criteria,
                                current_draft,
                                manifest,
                                artifacts,
                                reviewer_aid=cand,
                                worker_aid=worker or "",
                            )
                            reviewer = cand
                            reviewer_model = verdict_obj.reviewer_model
                            _merge_usage(usage_totals, reviewer_runner.last_usage)
                            break
                        except Blocked:
                            raise
                        except RuntimeError as exc:
                            self.router.mark_unhealthy(cand, str(exc))
                            rev_errors.append(f"{cand}: {exc}")
                            if not budget.can_afford(1):
                                break

                    if verdict_obj is None:
                        escalation_reasons.append("review failed: " + "; ".join(rev_errors or ["no reviewer succeeded"]))
                        sm.transition("escalated", "reviewer execution failed")
                        final_status = "escalated"
                    else:
                        if not verify_artifact_binding(manifest, task, criteria, current_draft, artifacts, det_report):
                            raise Blocked("artifact binding mismatch after review; approval invalidated")

                        first_verdict = verdict_obj.verdict
                        final_verdict = verdict_obj.verdict
                        final_verdict_obj = verdict_obj
                        verdicts_log.append(_verdict_to_dict(verdict_obj) or {})

                        if verdict_obj.verdict == "approve":
                            if not det_report.passed:
                                raise Blocked("approval rejected: deterministic checks failed")
                            sm.transition("delivered", "approved by independent reviewer")
                            final_status = "delivered"
                        elif verdict_obj.verdict == "escalate":
                            escalation_reasons.extend(f["issue"] for f in verdict_obj.findings)
                            sm.transition("escalated", "reviewer escalated")
                            final_status = "escalated"
                        else:
                            # request_changes
                            allow_correction = bool(ctx.get("allow_correction", not has_existing_draft))
                            if not allow_correction or not worker:
                                escalation_reasons.extend(f["issue"] for f in verdict_obj.findings)
                                sm.transition("escalated", "changes requested on supplied draft")
                                final_status = "escalated"
                            elif not budget.can_afford(2):
                                reason = "insufficient budget for correction + independent re-review"
                                escalation_reasons.append(reason)
                                escalation_reasons.extend(f["issue"] for f in verdict_obj.findings)
                                sm.transition("escalated", reason)
                                final_status = "escalated"
                            else:
                                sm.transition("correcting", f"correcting draft with {worker}")
                                corrected = True
                                budget.reserve(f"correct:{worker}")
                                corr_prompt = (
                                    f"TASK:\n{task}\n\n"
                                    f"CRITERIA:\n{criteria}\n\n"
                                    f"PRIOR DRAFT:\n{current_draft}\n\n"
                                    "REVIEW FINDINGS TO FIX:\n"
                                    + "\n".join(
                                        f"- [{f['severity']}] {f['location']}: {f['issue']} (fix: {f['fix']})"
                                        for f in verdict_obj.findings
                                    )
                                )
                                c_res = self.backend.invoke(
                                    ProviderCallRequest(
                                        aid=worker,
                                        role="corrector",
                                        prompt=corr_prompt,
                                        mode="normal",
                                        timeout_sec=min(180.0, budget.remaining()),
                                        require_read_only=True,
                                    )
                                )
                                _merge_usage(usage_totals, c_res.usage)
                                if not c_res.ok:
                                    err = c_res.error or c_res.aborted or "correction failed"
                                    self.router.mark_unhealthy(worker, err)
                                    escalation_reasons.append(f"correction failed: {err}")
                                    sm.transition("escalated", err)
                                    final_status = "escalated"
                                else:
                                    current_draft = c_res.text
                                    sm.transition("checking", "re-checking corrected draft")
                                    det_report = run_deterministic_checks(current_draft, artifacts, self.validators)
                                    if det_report is not None and not det_report.passed:
                                        escalation_reasons.append(f"deterministic checks failed: {det_report.summary}")
                                        sm.transition("escalated", det_report.summary)
                                        final_status = "escalated"
                                    else:
                                        manifest = build_manifest(task, criteria, current_draft, artifacts, det_report)
                                        manifest_sha256 = manifest["artifact_manifest_sha256"]

                                        rounds = 2
                                        sm.transition("rereviewing", f"re-reviewing with {reviewer}")
                                        reviewer_runner2 = IndependentReviewer(
                                            self.backend,
                                            budget=budget,
                                            format_retries=1 if budget.calls_left() >= 2 else 0,
                                            timeout_sec=min(180.0, budget.remaining()),
                                        )
                                        verdict_obj2 = reviewer_runner2.review(
                                            task,
                                            criteria,
                                            current_draft,
                                            manifest,
                                            artifacts,
                                            reviewer_aid=reviewer,
                                            worker_aid=worker,
                                        )
                                        _merge_usage(usage_totals, reviewer_runner2.last_usage)
                                        reviewer_model = verdict_obj2.reviewer_model or reviewer_model
                                        if not verify_artifact_binding(
                                            manifest, task, criteria, current_draft, artifacts, det_report
                                        ):
                                            raise Blocked("artifact binding mismatch after re-review; approval invalidated")

                                        final_verdict = verdict_obj2.verdict
                                        final_verdict_obj = verdict_obj2
                                        verdicts_log.append(_verdict_to_dict(verdict_obj2) or {})
                                        if verdict_obj2.verdict == "approve":
                                            if not det_report.passed:
                                                raise Blocked("approval rejected: deterministic checks failed")
                                            sm.transition("delivered", "approved after correction")
                                            final_status = "delivered"
                                        else:
                                            escalation_reasons.extend(f["issue"] for f in verdict_obj2.findings)
                                            sm.transition("escalated", f"re-review ended with {verdict_obj2.verdict}")
                                            final_status = "escalated"

        except Blocked as exc:
            cancelled = isinstance(exc, Cancelled)
            diagnostics.append(redact_text(str(exc)))
            escalation_reasons.append(redact_text(str(exc)))
            self._safe_transition(sm, "blocked", str(exc))
            final_status = "blocked"
        except Exception as exc:
            diagnostics.append(redact_text(str(exc)))
            escalation_reasons.append(redact_text(str(exc)))
            self._safe_transition(sm, "blocked", str(exc))
            final_status = "blocked"

        latency_sec = round(time.monotonic() - t0, 3)
        det_dict = _det_report_to_dict(det_report)
        route_dict = _route_to_dict(route_decision)
        verdict_dict = _verdict_to_dict(final_verdict_obj)
        disagreement = bool(first_verdict is not None and first_verdict != "approve")
        failed = final_status in ("blocked", "escalated")

        category = route_decision.assessment.category if route_decision else "general"
        difficulty = route_decision.assessment.difficulty if route_decision else "low"
        risk = route_decision.assessment.risk if route_decision else "low"
        uncertainty = route_decision.assessment.uncertainty if route_decision else "low"

        if not cancelled:
            self.experience.record(
                {
                    "ts": _utc_now(),
                    "trace_id": trace_id,
                    "category": category,
                    "difficulty": difficulty,
                    "risk": risk,
                    "uncertainty": uncertainty,
                    "worker": worker,
                    "worker_model": worker_model,
                    "reviewer": reviewer,
                    "reviewer_model": reviewer_model,
                    "status": final_status,
                    "rounds": rounds,
                    "calls": budget.calls,
                    "first_verdict": first_verdict,
                    "final_verdict": final_verdict,
                    "deterministic_passed": det_dict["passed"],
                    "disagreement": disagreement,
                    "corrected": corrected,
                    "failed": failed,
                    "latency_sec": latency_sec,
                    "usage": usage_totals,
                    "manifest_sha256": manifest_sha256,
                    "user_feedback": None,
                }
            )

        trace = ExecutionTrace(
            trace_id=trace_id,
            ts=_utc_now(),
            task_sha256=sha(task),
            category=category,
            assessment={
                "category": category,
                "difficulty": difficulty,
                "risk": risk,
                "uncertainty": uncertainty,
                "needs_review": route_decision.assessment.needs_review if route_decision else False,
                "reasons": list(route_decision.assessment.reasons) if route_decision else [],
            },
            route_decision=route_dict,
            states=list(sm.history),
            checks=list(det_dict.get("checks") or []),
            verdicts=verdicts_log,
            escalation_reasons=[redact_text(r) for r in escalation_reasons],
            final_status=final_status,
            budget_calls=budget.calls,
            latency_sec=latency_sec,
            manifest_sha256=manifest_sha256,
            diagnostics=diagnostics,
        )
        self.trace_store.save(trace)

        return {
            "trace_id": trace_id,
            "status": final_status,
            "text": current_draft,
            "worker": worker,
            "worker_model": worker_model,
            "reviewer": reviewer,
            "reviewer_model": reviewer_model,
            "rounds": rounds,
            "calls": budget.calls,
            "deterministic_report": det_dict,
            "verdict": verdict_dict,
            "first_verdict": first_verdict,
            "final_verdict": final_verdict,
            "manifest_sha256": manifest_sha256,
            "route_decision": route_dict,
            "escalation_reasons": [redact_text(r) for r in escalation_reasons],
            "latency_sec": latency_sec,
            "usage": usage_totals,
        }

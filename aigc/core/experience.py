"""JSONL Experience store and conservative Beta-Binomial LCB candidate scoring."""

import json
import math
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Union

from aigc.core.contracts import CandidateScore


EXPERIENCE_FIELDS = (
    "ts",
    "trace_id",
    "category",
    "difficulty",
    "risk",
    "uncertainty",
    "worker",
    "worker_model",
    "reviewer",
    "reviewer_model",
    "status",
    "rounds",
    "calls",
    "first_verdict",
    "final_verdict",
    "deterministic_passed",
    "disagreement",
    "corrected",
    "failed",
    "latency_sec",
    "usage",
    "manifest_sha256",
    "user_feedback",
)

_VALID_FEEDBACK = frozenset(("up", "down", "good", "bad"))
_MIN_SAMPLES_FOR_ADJUSTMENT = 3
_PRIOR_ALPHA = 2.0
_PRIOR_BETA = 2.0
_LCB_Z = 1.0
_PATH_LOCKS = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_entry(entry: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "ts": str(entry.get("ts") or _utc_now()),
        "trace_id": str(entry.get("trace_id") or ""),
        "category": str(entry.get("category") or "general"),
        "difficulty": str(entry.get("difficulty") or "low"),
        "risk": str(entry.get("risk") or "low"),
        "uncertainty": str(entry.get("uncertainty") or "low"),
        "worker": entry.get("worker"),
        "worker_model": str(entry.get("worker_model") or ""),
        "reviewer": entry.get("reviewer"),
        "reviewer_model": str(entry.get("reviewer_model") or ""),
        "status": str(entry.get("status") or ""),
        "rounds": int(entry.get("rounds") or 0),
        "calls": int(entry.get("calls") or 0),
        "first_verdict": entry.get("first_verdict"),
        "final_verdict": entry.get("final_verdict"),
        "deterministic_passed": bool(entry.get("deterministic_passed", False)),
        "disagreement": bool(entry.get("disagreement", False)),
        "corrected": bool(entry.get("corrected", False)),
        "failed": bool(entry.get("failed", False)),
        "latency_sec": float(entry.get("latency_sec") or 0.0),
        "usage": dict(entry.get("usage") or {}) if isinstance(entry.get("usage"), Mapping) else {},
        "manifest_sha256": str(entry.get("manifest_sha256") or ""),
        "user_feedback": entry.get("user_feedback"),
    }
    return out


class Experience:
    """Append-only (atomic feedback-updatable) JSONL store with 0o600 permissions."""

    def __init__(self, path: Union[str, Path]) -> None:
        self.path = Path(path).resolve()
        with _PATH_LOCKS_GUARD:
            self._lock = _PATH_LOCKS.setdefault(self.path, threading.Lock())
        self._ensure_parent()

    def _ensure_parent(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.path.parent, 0o700)
        except OSError:
            pass

    def _ensure_file_mode(self) -> None:
        try:
            if self.path.exists():
                os.chmod(self.path, 0o600)
        except OSError:
            pass

    def record(self, entry: Mapping[str, Any]) -> None:
        row = _normalize_entry(entry)
        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            self._ensure_parent()
            fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.chmod(self.path, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(line)
                    f.flush()
                    os.fsync(f.fileno())
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
            self._ensure_file_mode()

    def _read_all_unlocked(self) -> List[Dict[str, Any]]:
        if not self.path.is_file():
            return []
        rows: List[Dict[str, Any]] = []
        try:
            text = self.path.read_bytes()
        except OSError:
            return []
        for raw in text.split(b"\n"):
            s = raw.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    rows.append(obj)
            except (ValueError, UnicodeError):
                continue
        return rows

    def entries(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._read_all_unlocked()
        if limit <= 0:
            return []
        return rows[-limit:]

    def _read_feedback_lines(self):
        # Binary iteration splits only on LF, preserving malformed records verbatim.
        with self.path.open("rb") as f:
            return list(f)

    def record_feedback(self, trace_id: str, feedback: str) -> bool:
        fb = str(feedback or "").strip().lower()
        if fb not in _VALID_FEEDBACK:
            raise ValueError(f"Invalid feedback {feedback!r}; expected one of {sorted(_VALID_FEEDBACK)}")
        if fb == "good":
            fb = "up"
        elif fb == "bad":
            fb = "down"

        with self._lock:
            try:
                lines = self._read_feedback_lines()
            except FileNotFoundError:
                return False
            found = False
            for i, raw in enumerate(lines):
                try:
                    row = json.loads(raw)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(row, dict) and row.get("trace_id") == trace_id:
                    row["user_feedback"] = fb
                    ending = b"\n" if raw.endswith(b"\n") else b""
                    lines[i] = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + ending
                    found = True
            if not found:
                return False
            self._ensure_parent()
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".tmp-exp-", suffix=".jsonl")
            try:
                os.chmod(tmp, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.writelines(lines)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, self.path)
                self._ensure_file_mode()
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return True

    @staticmethod
    def _is_score_sample(row: Mapping[str, Any], role: str) -> bool:
        if row.get("status") == "delivered_unreviewed":
            return False
        if role != "reviewer":
            return True
        # An independent review can legitimately reject a draft. Delivery is not
        # ground truth for the reviewer's quality. Use only evidence of usefulness.
        if row.get("first_verdict") not in ("approve", "request_changes", "escalate"):
            return False
        return (row.get("user_feedback") in ("up", "down", "good", "bad")
                or bool(row.get("corrected") and row.get("first_verdict") == "request_changes"
                        and row.get("final_verdict") == "approve"
                        and row.get("deterministic_passed") and row.get("status") == "delivered"))

    @staticmethod
    def _is_success(row: Mapping[str, Any], role: str) -> bool:
        fb = str(row.get("user_feedback") or "").lower()
        if role == "reviewer":
            return Experience._is_score_sample(row, role) and fb not in ("down", "bad")
        if fb == "down":
            return False
        if row.get("failed"):
            return False
        status = str(row.get("status") or "")
        if status in ("blocked", "escalated"):
            return False
        if row.get("corrected") or not row.get("deterministic_passed", True):
            return False
        fv = row.get("first_verdict")
        if fv is not None and fv != "approve":
            return False
        return status == "delivered"

    def score_candidates(
        self,
        category: str,
        candidates: Sequence[str],
        role: str = "worker",
    ) -> Dict[str, CandidateScore]:
        with self._lock:
            rows = self._read_all_unlocked()

        field_name = "reviewer" if role == "reviewer" else "worker"
        relevant = [
            r for r in rows
            if self._is_score_sample(r, role)
            and (not category or r.get("category") == category)
        ]

        scores: Dict[str, CandidateScore] = {}
        for idx, aid in enumerate(candidates):
            hist = [r for r in relevant if r.get(field_name) == aid]
            n_samples = len(hist)
            if n_samples < _MIN_SAMPLES_FOR_ADJUSTMENT:
                scores[aid] = CandidateScore(
                    aid=aid,
                    score=0.50,
                    preference_rank=idx,
                    samples=n_samples,
                    lcb=0.50,
                    reason=f"neutral ({n_samples} < {_MIN_SAMPLES_FOR_ADJUSTMENT} samples)",
                )
                continue
            successes = sum(1 for r in hist if self._is_success(r, role))
            failures = n_samples - successes
            alpha = _PRIOR_ALPHA + float(successes)
            beta = _PRIOR_BETA + float(failures)
            total = alpha + beta
            mean = alpha / total
            se = math.sqrt((mean * (1.0 - mean)) / (total + 1.0))
            lcb = round(max(0.0, mean - _LCB_Z * se), 4)
            scores[aid] = CandidateScore(
                aid=aid,
                score=lcb,
                preference_rank=idx,
                samples=n_samples,
                lcb=lcb,
                reason=f"beta-lcb {successes}/{n_samples} (mean={mean:.3f}, lcb={lcb:.3f})",
            )
        return scores

    def summary(self) -> Dict[str, Any]:
        with self._lock:
            rows = self._read_all_unlocked()
        by_status: Dict[str, int] = {}
        by_category: Dict[str, int] = {}
        feedback = {"up": 0, "down": 0, "none": 0}
        unreviewed = 0
        for r in rows:
            st = str(r.get("status") or "unknown")
            by_status[st] = by_status.get(st, 0) + 1
            if st == "delivered_unreviewed":
                unreviewed += 1
            cat = str(r.get("category") or "general")
            by_category[cat] = by_category.get(cat, 0) + 1
            fb = r.get("user_feedback")
            if fb in ("up", "down"):
                feedback[fb] += 1
            else:
                feedback["none"] += 1
        return {
            "total": len(rows),
            "reviewed": len(rows) - unreviewed,
            "unreviewed_excluded": unreviewed,
            "by_status": by_status,
            "by_category": by_category,
            "feedback": feedback,
        }

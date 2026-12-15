"""Global execution budget, deadline enforcement, and pure-kernel usage telemetry."""

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union


_USAGE_LOCKS_GUARD = threading.Lock()
_USAGE_PATH_LOCKS: Dict[str, threading.Lock] = {}


def _usage_lock_for(path: Optional[Path]) -> threading.Lock:
    if path is None:
        return threading.Lock()
    key = str(path.resolve())
    with _USAGE_LOCKS_GUARD:
        lock = _USAGE_PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _USAGE_PATH_LOCKS[key] = lock
        return lock


class Blocked(Exception):
    """Hard-stop kernel exception for exhausted budget, tampering, or unverified read-only."""


class Cancelled(Blocked):
    """User cancellation, not evidence of provider failure."""


class Budget:
    """Tracks global model-call limits and total wall-clock execution deadline."""

    def __init__(self, max_calls: int = 4, total_timeout: float = 900.0, calls: int = 0) -> None:
        if max_calls < 1:
            raise ValueError("max_calls must be >= 1")
        if total_timeout <= 0:
            raise ValueError("total_timeout must be > 0")
        if calls < 0:
            raise ValueError("calls must be >= 0")
        self.max_calls = int(max_calls)
        self.total_timeout = float(total_timeout)
        self.calls = int(calls)
        self.started_monotonic = time.monotonic()
        self.deadline = self.started_monotonic + self.total_timeout
        self.history: List[Tuple[str, int]] = []

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise Blocked("total task deadline exhausted")
        return left

    def elapsed(self) -> float:
        return max(0.0, time.monotonic() - self.started_monotonic)

    def calls_left(self) -> int:
        return max(0, self.max_calls - self.calls)

    def can_afford(self, n: int = 1) -> bool:
        if n < 0:
            raise ValueError("n must be >= 0")
        return (self.calls + n <= self.max_calls) and ((self.deadline - time.monotonic()) > 0.0)

    def reserve(self, step_label: str = "call") -> int:
        self.remaining()
        if self.calls >= self.max_calls:
            raise Blocked(
                f"call budget exhausted at {step_label} ({self.calls}/{self.max_calls})"
            )
        self.calls += 1
        self.history.append((str(step_label), self.calls))
        return self.calls


class UsageStore:
    """Thread-safe, pure-kernel per-call usage telemetry store with 0o600 append-only JSONL persistence."""

    VERSION = 1
    DEFAULT_MAX_EVENTS = 5000
    DEFAULT_COMPACT_SLACK = 500

    def __init__(
        self,
        path: Optional[Union[str, Path]] = None,
        max_events: int = DEFAULT_MAX_EVENTS,
        compact_threshold: Optional[int] = None,
    ) -> None:
        if max_events < 1:
            raise ValueError("max_events must be >= 1")
        self.path: Optional[Path] = Path(path) if path is not None else None
        self.max_events = int(max_events)
        if compact_threshold is not None:
            if int(compact_threshold) < self.max_events:
                raise ValueError("compact_threshold must be >= max_events")
            self.compact_threshold = int(compact_threshold)
        else:
            slack = min(self.DEFAULT_COMPACT_SLACK, max(1, self.max_events // 4))
            self.compact_threshold = self.max_events + slack
        self._lock = _usage_lock_for(self.path)
        self._events: List[Dict[str, Any]] = []
        self._disk_lines: int = 0
        self._needs_rewrite: bool = False
        self.reload()

    @staticmethod
    def _normalize_event(raw: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        try:
            ts = float(raw.get("timestamp", 0.0))
        except (TypeError, ValueError):
            ts = 0.0
        try:
            duration_ms = max(0, int(round(float(raw.get("duration_ms", 0) or 0))))
        except (TypeError, ValueError):
            duration_ms = 0
        try:
            prompt_chars = max(0, int(raw.get("prompt_chars", 0) or 0))
        except (TypeError, ValueError):
            prompt_chars = 0
        try:
            response_chars = max(0, int(raw.get("response_chars", 0) or 0))
        except (TypeError, ValueError):
            response_chars = 0
        ok = bool(raw.get("ok", True))
        error = str(raw.get("error") or "").strip()[:300]
        return {
            "timestamp": ts,
            "chat_id": str(raw.get("chat_id") or "").strip()[:120],
            "aid": str(raw.get("aid") or "").strip()[:120],
            "vendor": str(raw.get("vendor") or "").strip()[:64],
            "model": str(raw.get("model") or "").strip()[:200],
            "billing_pool": str(raw.get("billing_pool") or "").strip()[:64],
            "stage": str(raw.get("stage") or "").strip()[:64],
            "kind": str(raw.get("kind") or "").strip()[:64],
            "duration_ms": duration_ms,
            "prompt_chars": prompt_chars,
            "response_chars": response_chars,
            "ok": ok,
            "error": error,
        }

    def reload(self) -> None:
        """Reload persisted events from disk (supports append-only JSONL and legacy JSON snapshots)."""
        with self._lock:
            self._events, self._disk_lines, self._needs_rewrite = self._load_locked()

    def _load_locked(self) -> Tuple[List[Dict[str, Any]], int, bool]:
        if self.path is None or not self.path.is_file():
            return [], 0, False
        try:
            raw_text = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return [], 0, False
        if not raw_text.strip():
            return [], 0, False

        # Backward compatibility: migrate legacy JSON snapshot {"version": 1, "events": [...]}.
        stripped = raw_text.lstrip()
        if stripped.startswith("{") and '"events"' in stripped[:256]:
            try:
                payload = json.loads(stripped)
            except (ValueError, TypeError):
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("events"), list):
                events: List[Dict[str, Any]] = []
                for item in payload["events"]:
                    norm = self._normalize_event(item)
                    if norm is not None:
                        events.append(norm)
                if len(events) > self.max_events:
                    events = events[-self.max_events:]
                return events, len(events), True

        # Primary format: append-only JSONL (one event JSON object per line).
        events = []
        line_count = 0
        had_malformed = False
        for raw_line in raw_text.splitlines():
            s = raw_line.strip()
            if not s:
                continue
            line_count += 1
            try:
                item = json.loads(s)
            except (ValueError, TypeError):
                had_malformed = True
                continue
            if isinstance(item, dict) and isinstance(item.get("events"), list):
                had_malformed = True
                for sub in item["events"]:
                    norm = self._normalize_event(sub)
                    if norm is not None:
                        events.append(norm)
                continue
            norm = self._normalize_event(item)
            if norm is not None:
                events.append(norm)
            else:
                had_malformed = True
        if len(events) > self.max_events:
            events = events[-self.max_events:]
        needs_rewrite = had_malformed or (line_count >= self.compact_threshold)
        return events, line_count, needs_rewrite

    def _ensure_mode_locked(self, fd: Optional[int] = None) -> None:
        if fd is not None and hasattr(os, "fchmod"):
            try:
                os.fchmod(fd, 0o600)
                return
            except OSError:
                pass
        if self.path is not None:
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass

    def _append_locked(self, event: Dict[str, Any]) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        fd = os.open(str(self.path), flags, 0o600)
        try:
            self._ensure_mode_locked(fd)
            view = memoryview(line)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write appending usage event")
                written += n
        finally:
            os.close(fd)

    def _compact_locked(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".tmp-usage-", suffix=".jsonl")
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for ev in self._events:
                    f.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
            self._disk_lines = len(self._events)
            self._needs_rewrite = False
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    _save_locked = _compact_locked

    def compact(self) -> int:
        """Atomically compact the backing file to contain only the retained events."""
        with self._lock:
            self._compact_locked()
            return len(self._events)

    def record(
        self,
        aid: str = "",
        *,
        chat_id: str = "",
        vendor: str = "",
        model: str = "",
        billing_pool: str = "",
        stage: str = "",
        kind: str = "",
        duration_ms: float = 0.0,
        prompt_chars: int = 0,
        response_chars: int = 0,
        ok: bool = True,
        error: str = "",
        timestamp: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Record a single model-call telemetry event via O(1) append (compacting periodically)."""
        ts = float(time.time() if timestamp is None else timestamp)
        event = self._normalize_event(
            {
                "timestamp": ts,
                "chat_id": chat_id,
                "aid": aid,
                "vendor": vendor,
                "model": model,
                "billing_pool": billing_pool,
                "stage": stage,
                "kind": kind,
                "duration_ms": duration_ms,
                "prompt_chars": prompt_chars,
                "response_chars": response_chars,
                "ok": ok,
                "error": error,
            }
        )
        assert event is not None
        with self._lock:
            need_compact = self._needs_rewrite or (self._disk_lines + 1 >= self.compact_threshold)
            if need_compact:
                prev_events = self._events
                prev_lines = self._disk_lines
                prev_rewrite = self._needs_rewrite
                updated = self._events + [event]
                if len(updated) > self.max_events:
                    updated = updated[-self.max_events:]
                self._events = updated
                try:
                    self._compact_locked()
                except Exception:
                    self._events = prev_events
                    self._disk_lines = prev_lines
                    self._needs_rewrite = prev_rewrite
                    raise
            else:
                self._append_locked(event)
                self._events.append(event)
                if len(self._events) > self.max_events:
                    del self._events[: len(self._events) - self.max_events]
                self._disk_lines += 1
            return dict(event)

    def recent(
        self,
        limit: int = 50,
        *,
        chat_id: str = "",
        aid: str = "",
        billing_pool: str = "",
    ) -> List[Dict[str, Any]]:
        """Return up to `limit` most recent events (newest first), optionally filtered."""
        cap = int(limit)
        if cap <= 0:
            return []
        with self._lock:
            out: List[Dict[str, Any]] = []
            for ev in reversed(self._events):
                if chat_id and ev.get("chat_id") != chat_id:
                    continue
                if aid and ev.get("aid") != aid:
                    continue
                if billing_pool and ev.get("billing_pool") != billing_pool:
                    continue
                out.append(dict(ev))
                if len(out) >= cap:
                    break
            return out

    def summary(
        self,
        window_hours: Optional[float] = 24.0,
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Aggregate usage metrics over the last `window_hours` (or all events if None/<=0)."""
        eff_window: Optional[float] = None
        cutoff: Optional[float] = None
        if window_hours is not None and float(window_hours) > 0.0:
            eff_window = float(window_hours)
            current = float(time.time() if now is None else now)
            cutoff = current - eff_window * 3600.0

        def _bump(buckets: Dict[str, Dict[str, Any]], key: str, ev: Dict[str, Any]) -> None:
            k = key or "unknown"
            b = buckets.get(k)
            if b is None:
                b = {
                    "calls": 0,
                    "ok_calls": 0,
                    "error_calls": 0,
                    "duration_ms": 0,
                    "prompt_chars": 0,
                    "response_chars": 0,
                }
                buckets[k] = b
            b["calls"] += 1
            if ev["ok"]:
                b["ok_calls"] += 1
            else:
                b["error_calls"] += 1
            b["duration_ms"] += ev["duration_ms"]
            b["prompt_chars"] += ev["prompt_chars"]
            b["response_chars"] += ev["response_chars"]

        total_calls = 0
        ok_calls = 0
        error_calls = 0
        total_duration_ms = 0
        total_prompt_chars = 0
        total_response_chars = 0
        by_aid: Dict[str, Dict[str, Any]] = {}
        by_vendor: Dict[str, Dict[str, Any]] = {}
        by_model: Dict[str, Dict[str, Any]] = {}
        by_pool: Dict[str, Dict[str, Any]] = {}
        by_stage: Dict[str, Dict[str, Any]] = {}

        with self._lock:
            snapshot = list(self._events)

        for ev in snapshot:
            if cutoff is not None and ev["timestamp"] < cutoff:
                continue
            total_calls += 1
            if ev["ok"]:
                ok_calls += 1
            else:
                error_calls += 1
            total_duration_ms += ev["duration_ms"]
            total_prompt_chars += ev["prompt_chars"]
            total_response_chars += ev["response_chars"]
            _bump(by_aid, ev["aid"], ev)
            _bump(by_vendor, ev["vendor"], ev)
            _bump(by_model, ev["model"], ev)
            _bump(by_pool, ev["billing_pool"], ev)
            _bump(by_stage, ev["stage"] or ev["kind"], ev)

        avg_duration_ms = round(total_duration_ms / total_calls, 1) if total_calls else 0.0
        return {
            "window_hours": eff_window,
            "total_calls": total_calls,
            "ok_calls": ok_calls,
            "error_calls": error_calls,
            "total_duration_ms": total_duration_ms,
            "avg_duration_ms": avg_duration_ms,
            "total_prompt_chars": total_prompt_chars,
            "total_response_chars": total_response_chars,
            "by_aid": by_aid,
            "by_vendor": by_vendor,
            "by_model": by_model,
            "by_pool": by_pool,
            "by_stage": by_stage,
        }

    def clear(self) -> None:
        """Clear all recorded events and persist the empty store."""
        with self._lock:
            self._events = []
            self._save_locked()

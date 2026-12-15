"""Selective retry classification and batch backoff for background thread memos."""

import re
import threading
import time
from typing import Any, Dict, Optional, Tuple

_NON_RETRYABLE_RE = re.compile(
    r"(?i)(?:timed?\s*out|timeout|429|rate.?limit|quota|too\s+many\s+requests|"
    r"resource_exhausted|unauthorized|authentication|not\s+logged\s+in|forbidden|"
    r"401|403|connection\s+refused|network|dns|cancelled|aborted)"
)

_EFFORT_REJECT_RE = re.compile(
    r"(?i)(?:"
    r"(?:unknown|unrecognized|invalid|unsupported|unexpected|bad)[^.\n]{0,40}"
    r"(?:--effort|reasoning[_\s-]?effort|\beffort\b)"
    r"|(?:--effort|reasoning[_\s-]?effort|\beffort\b)[^.\n]{0,50}"
    r"(?:not\s+supported|unsupported|invalid|unknown|unrecognized|disallowed|not\s+allowed|does\s+not\s+support|isn't\s+supported)"
    r"|does\s+not\s+support\s+reasoning\s+effort"
    r")"
)


def is_effort_rejected_error(error: Any, timed_out: bool = False) -> bool:
    """Return True only when an error explicitly indicates the `--effort` / `reasoning_effort` value was rejected."""
    if timed_out:
        return False
    msg = str(error or "").strip()
    if not msg:
        return False
    if _NON_RETRYABLE_RE.search(msg):
        return False
    return bool(_EFFORT_REJECT_RE.search(msg))


class MemoBackoffTracker:
    """Thread-safe exponential backoff for repeatedly failing memo batches `(chat_id, upto_seq)`."""

    def __init__(
        self,
        base_sec: float = 60.0,
        factor: float = 3.0,
        max_sec: float = 1800.0,
        max_entries: int = 256,
    ) -> None:
        self.base_sec = max(1.0, float(base_sec))
        self.factor = max(1.0, float(factor))
        self.max_sec = max(self.base_sec, float(max_sec))
        self.max_entries = max(16, int(max_entries))
        self._lock = threading.Lock()
        # chat_id -> (upto_seq, failures, retry_after_monotonic)
        self._state: Dict[str, Tuple[int, int, float]] = {}

    def should_skip(self, chat_id: str, upto_seq: int, now: Optional[float] = None) -> bool:
        t = time.monotonic() if now is None else float(now)
        with self._lock:
            entry = self._state.get(str(chat_id or ""))
            if entry is None:
                return False
            seq, _fails, until = entry
            if seq != int(upto_seq):
                return False
            return t < until

    def record_failure(self, chat_id: str, upto_seq: int, now: Optional[float] = None) -> float:
        t = time.monotonic() if now is None else float(now)
        cid = str(chat_id or "")
        seq = int(upto_seq)
        with self._lock:
            prev = self._state.get(cid)
            if prev is not None and prev[0] == seq:
                fails = prev[1] + 1
            else:
                fails = 1
            delay = min(self.max_sec, self.base_sec * (self.factor ** (fails - 1)))
            if len(self._state) >= self.max_entries and cid not in self._state:
                oldest = min(self._state, key=lambda k: self._state[k][2])
                self._state.pop(oldest, None)
            self._state[cid] = (seq, fails, t + delay)
            return delay

    def record_success(self, chat_id: str) -> None:
        with self._lock:
            self._state.pop(str(chat_id or ""), None)

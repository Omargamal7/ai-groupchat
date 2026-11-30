"""Global execution budget and deadline enforcement."""

import time
from typing import List, Tuple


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

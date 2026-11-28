"""Strict orchestration state machine with immutable terminal states."""

from datetime import datetime, timezone
from typing import Dict, FrozenSet, List


STATES = (
    "queued",
    "assessing",
    "drafting",
    "checking",
    "reviewing",
    "correcting",
    "rereviewing",
    "delivered",
    "escalated",
    "blocked",
)

TERMINAL_STATES: FrozenSet[str] = frozenset(("delivered", "escalated", "blocked"))

TRANSITIONS: Dict[str, FrozenSet[str]] = {
    "queued": frozenset(("assessing", "blocked")),
    "assessing": frozenset(("drafting", "checking", "reviewing", "escalated", "blocked")),
    "drafting": frozenset(("checking", "delivered", "escalated", "blocked")),
    "checking": frozenset(("reviewing", "rereviewing", "delivered", "correcting", "escalated", "blocked")),
    "reviewing": frozenset(("delivered", "correcting", "escalated", "blocked")),
    "correcting": frozenset(("checking", "escalated", "blocked")),
    "rereviewing": frozenset(("delivered", "escalated", "blocked")),
    "delivered": frozenset(),
    "escalated": frozenset(),
    "blocked": frozenset(),
}


class InvalidTransition(ValueError):
    """Raised when attempting a disallowed state transition."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StateMachine:
    """Enforces allowed transitions across the 10 orchestration lifecycle states."""

    def __init__(self, initial: str = "queued") -> None:
        if initial not in STATES:
            raise InvalidTransition(f"Unknown initial state: {initial!r}")
        self.state = initial
        self.history: List[Dict[str, str]] = [
            {"ts": _utc_now(), "from": "", "to": initial, "reason": "initialized"}
        ]

    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    def can_transition(self, target: str) -> bool:
        return target in TRANSITIONS.get(self.state, frozenset())

    def transition(self, target: str, reason: str = "") -> str:
        if target not in STATES:
            raise InvalidTransition(f"Unknown target state: {target!r}")
        if not self.can_transition(target):
            raise InvalidTransition(f"Disallowed transition: {self.state} -> {target}")
        prev = self.state
        self.state = target
        self.history.append(
            {"ts": _utc_now(), "from": prev, "to": target, "reason": str(reason)}
        )
        return self.state

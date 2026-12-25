"""State machine enums and transition rules aligned with runner-ledger design."""

from __future__ import annotations

from enum import StrEnum


class RunState(StrEnum):
    PLANNED = "PLANNED"
    RUNNING = "RUNNING"
    PAUSING = "PAUSING"
    PAUSED = "PAUSED"
    AWAIT_APPROVAL = "AWAIT_APPROVAL"
    RECOVERING = "RECOVERING"
    FINALIZING = "FINALIZING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    STOPPED = "STOPPED"


class StopReason(StrEnum):
    TARGET_MET = "target_met"
    PLATEAU_STOP = "plateau_stop"
    BUDGET_EXHAUSTED = "budget_exhausted"
    CAPABILITY_STOP = "capability_stop"
    RISK_STOP = "risk_stop"
    APPROVAL_DENIED = "approval_denied"
    CANCELLED = "cancelled"


class RunOutcome(StrEnum):
    VALIDATED_IMPROVEMENT = "validated_improvement"
    BASELINE_ONLY = "baseline_only"
    DIAGNOSTIC_ONLY = "diagnostic_only"
    FAILED = "failed"
    STOPPED = "stopped"


class CapabilityStatus(StrEnum):
    AVAILABLE = "available"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"
    FORBIDDEN = "forbidden"


VALID_TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.PLANNED: frozenset({RunState.RUNNING, RunState.STOPPED, RunState.FAILED}),
    RunState.RUNNING: frozenset(
        {
            RunState.PAUSING,
            RunState.AWAIT_APPROVAL,
            RunState.RECOVERING,
            RunState.FINALIZING,
            RunState.STOPPED,
            RunState.FAILED,
        }
    ),
    RunState.PAUSING: frozenset({RunState.PAUSED, RunState.RECOVERING, RunState.STOPPED}),
    RunState.PAUSED: frozenset({RunState.RECOVERING, RunState.STOPPED}),
    RunState.AWAIT_APPROVAL: frozenset({RunState.RECOVERING, RunState.STOPPED}),
    RunState.RECOVERING: frozenset(
        {
            RunState.RUNNING,
            RunState.FINALIZING,
            RunState.AWAIT_APPROVAL,
            RunState.STOPPED,
            RunState.FAILED,
        }
    ),
    RunState.FINALIZING: frozenset(
        {RunState.RECOVERING, RunState.SUCCEEDED, RunState.STOPPED, RunState.FAILED}
    ),
    RunState.SUCCEEDED: frozenset(),
    RunState.FAILED: frozenset(),
    RunState.STOPPED: frozenset(),
}


def can_transition(current: RunState, target: RunState) -> bool:
    """Return True if a run state transition is allowed by the state machine."""
    return target in VALID_TRANSITIONS[current]

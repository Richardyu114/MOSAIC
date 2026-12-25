"""The four separated experiment objects: Card, Candidate, Verification, Decision."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class ExperimentPurpose(StrEnum):
    DIAGNOSTIC = "diagnostic"
    OPTIMIZATION = "optimization"


class CandidateStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    UNSUPPORTED = "unsupported"
    CANCELLED = "cancelled"


class VerificationStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"


class PromotionVerdict(StrEnum):
    PROMOTE = "promote"
    RETAIN_ALTERNATIVE = "retain_alternative"
    INCONCLUSIVE = "inconclusive"
    REJECT = "reject"


class ActionSpec(BaseModel):
    type: Literal[
        "modify_launch_config",
        "modify_environment",
        "switch_backend",
        "apply_patch",
        "run_microbenchmark",
        "collect_profile",
        "invoke_specialist",
    ]
    adapter: str = Field(min_length=1)
    changes: dict[str, Any] = Field(default_factory=dict)
    preconditions: list[str] = Field(default_factory=list)


class ExperimentBudget(BaseModel):
    gpu_count: int = Field(ge=1)
    gpu_hours: float = Field(gt=0)
    wall_minutes: float = Field(gt=0)


class RollbackSpec(BaseModel):
    type: Literal["discard_workspace", "restore_lock"] = "discard_workspace"
    restore_lock_ref: str | None = None


class ExperimentCard(BaseModel):
    schema_version: Literal[1] = 1
    run_id: str = Field(min_length=1)
    experiment_id: str = Field(min_length=1)
    parent: str = Field(min_length=1)
    baseline_ref: str = Field(min_length=1)
    contract_ref: str = Field(min_length=1)
    stack_lock_ref: str = Field(min_length=1)
    workload_ref: str = Field(min_length=1)
    purpose: ExperimentPurpose = ExperimentPurpose.OPTIMIZATION
    lane: str = Field(min_length=1)
    hypothesis: str = Field(min_length=1)
    action: ActionSpec
    allowed_paths: list[str] = Field(default_factory=list)
    budget: ExperimentBudget
    rollback: RollbackSpec = Field(default_factory=RollbackSpec)


class UsageRecord(BaseModel):
    gpu_hours: float = Field(default=0.0, ge=0.0)
    wall_seconds: float = Field(default=0.0, ge=0.0)


class CandidateResult(BaseModel):
    schema_version: Literal[1] = 1
    run_id: str = Field(min_length=1)
    experiment_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    candidate_id: str | None = None
    status: CandidateStatus
    actual_stack_ref: str | None = None
    effective_config: dict[str, Any] = Field(default_factory=dict)
    artifacts_ref: str | None = None
    usage: UsageRecord = Field(default_factory=UsageRecord)
    error: str | None = None


class VerificationResult(BaseModel):
    schema_version: Literal[1] = 1
    run_id: str = Field(min_length=1)
    experiment_id: str = Field(min_length=1)
    verification_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1)
    baseline_ref: str = Field(min_length=1)
    contract_ref: str = Field(min_length=1)
    workload_ref: str = Field(min_length=1)
    paired_repeats: int = Field(ge=1)
    status: VerificationStatus
    quality_passed: bool | None = None
    missing_metrics: list[str] = Field(default_factory=list)
    points: dict[str, dict[str, Any]] = Field(default_factory=dict)
    usage: UsageRecord = Field(default_factory=UsageRecord)


class PromotionDecision(BaseModel):
    schema_version: Literal[1] = 1
    run_id: str = Field(min_length=1)
    experiment_id: str = Field(min_length=1)
    decision_id: str = Field(min_length=1)
    verification_ref: str = Field(min_length=1)
    policy_ref: str = Field(min_length=1)
    previous_best: str = Field(min_length=1)
    candidate_id: str | None = None
    decision: PromotionVerdict
    primary_relative_gain: float | None = None
    worst_p99_relative_increase: float | None = None
    reason_codes: list[str] = Field(default_factory=list)
    requires_final_validation: bool = True

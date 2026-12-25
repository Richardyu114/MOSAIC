"""The four separated experiment objects: Card, Candidate, Verification, Decision."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mosaic.domain.contract import OptimizationContract


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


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


class ActionSpec(_StrictModel):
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


class ExperimentBudget(_StrictModel):
    gpu_count: int = Field(ge=1)
    gpu_hours: float = Field(gt=0)
    wall_minutes: float = Field(gt=0)


class RollbackSpec(_StrictModel):
    type: Literal["discard_workspace", "restore_lock"] = "discard_workspace"
    restore_lock_ref: str | None = None


class ExperimentCard(_StrictModel):
    schema_version: Literal[1] = 1
    run_id: str = Field(min_length=1)
    experiment_id: str = Field(min_length=1)
    parent: str = Field(min_length=1)
    baseline_ref: str = Field(min_length=1)
    contract_ref: str = Field(min_length=1)
    stack_lock_ref: str = Field(min_length=1)
    workload_ref: str = Field(min_length=1)
    benchmark_ref: str | None = None
    purpose: ExperimentPurpose = ExperimentPurpose.OPTIMIZATION
    lane: str = Field(min_length=1)
    hypothesis: str = Field(min_length=1)
    action: ActionSpec
    allowed_paths: list[str] = Field(default_factory=list)
    budget: ExperimentBudget
    rollback: RollbackSpec = Field(default_factory=RollbackSpec)


class UsageRecord(_StrictModel):
    gpu_hours: float = Field(default=0.0, ge=0.0)
    wall_seconds: float = Field(default=0.0, ge=0.0)


class CandidateResult(_StrictModel):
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


class QualityResult(_StrictModel):
    suite_ref: str = Field(min_length=1)
    correctness: Literal["pass", "fail", "inconclusive"]
    reference_score: float | None = None
    candidate_score: float | None = None


class VerificationResult(_StrictModel):
    schema_version: Literal[1] = 1
    run_id: str = Field(min_length=1)
    experiment_id: str = Field(min_length=1)
    verification_id: str = Field(min_length=1)
    candidate_id: str = Field(min_length=1)
    baseline_ref: str = Field(min_length=1)
    contract_ref: str = Field(min_length=1)
    workload_ref: str = Field(min_length=1)
    benchmark_ref: str | None = None
    stack_refs: dict[str, str] = Field(default_factory=dict)
    hardware_ref: str | None = None
    paired_repeats: int = Field(ge=1)
    noise_ref: str | None = None
    raw_samples_ref: str | None = None
    quality: QualityResult | None = None
    quality_passed: bool | None = None
    missing_metrics: list[str] = Field(default_factory=list)
    points: dict[str, dict[str, Any]] = Field(default_factory=dict)
    usage: UsageRecord = Field(default_factory=UsageRecord)
    status: VerificationStatus

    @model_validator(mode="after")
    def _validate_consistency(self) -> VerificationResult:
        if self.quality is not None and self.quality_passed is not None:
            expected_pass = self.quality.correctness == "pass"
            if self.quality_passed != expected_pass:
                raise ValueError(
                    "Contradictory quality_passed and quality.correctness values."
                )

        if self.status == VerificationStatus.PASSED:
            if self.quality_passed is False:
                raise ValueError("Verification cannot pass when quality_passed is False.")
            if self.quality is not None and self.quality.correctness != "pass":
                raise ValueError(
                    "Verification cannot pass when quality.correctness is not 'pass'."
                )
            if self.missing_metrics:
                raise ValueError(
                    f"Verification cannot pass with missing metrics: {self.missing_metrics}"
                )
            if not self.points:
                raise ValueError("Verification cannot pass with empty points.")
        return self


def validate_verification_against_contract(
    verification: VerificationResult,
    contract: OptimizationContract,
) -> list[str]:
    """Return a list of contract violations preventing `verification` from passing."""
    errors: list[str] = []
    if verification.contract_ref != contract.id:
        errors.append(
            f"Contract mismatch: expected {contract.id}, got {verification.contract_ref}"
        )
    if verification.workload_ref != contract.workload_ref:
        errors.append(
            f"Workload mismatch: expected {contract.workload_ref}, got {verification.workload_ref}"
        )
    if verification.status != VerificationStatus.PASSED:
        return errors

    if contract.constraints.correctness == "pass":
        q_ok = (
            verification.quality.correctness == "pass"
            if verification.quality is not None
            else verification.quality_passed is True
        )
        if not q_ok:
            errors.append("Contract requires correctness='pass' with recorded quality evidence.")

    for point_id in contract.constraints.required_points:
        point_data = verification.points.get(point_id)
        if point_data is None:
            errors.append(f"Missing required workload point: {point_id}")
            continue
        if contract.constraints.max_p99_latency_relative_increase is not None:
            has_ref_p99 = (
                isinstance(point_data.get("reference"), dict)
                and "p99_latency_ms" in point_data["reference"]
            )
            has_cand_p99 = (
                isinstance(point_data.get("candidate"), dict)
                and "p99_latency_ms" in point_data["candidate"]
            )
            if not (has_ref_p99 and has_cand_p99):
                errors.append(f"Missing required P99 latency metric at point: {point_id}")
    return errors


class PromotionDecision(_StrictModel):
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

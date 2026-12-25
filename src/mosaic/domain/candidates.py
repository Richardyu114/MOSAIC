"""The four separated experiment objects: Card, Candidate, Verification, Decision."""

from __future__ import annotations

from enum import StrEnum
import math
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


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def validate_verification_against_contract(
    verification: VerificationResult,
    contract: OptimizationContract,
) -> list[str]:
    """Return a list of contract violations preventing `verification` from passing.

    Checks structural completeness, finite metric bounds, and hard constraint
    thresholds across the union of `contract.constraints.required_points` and
    `contract.objective.point`. Promotion-level decisions (minimum useful gain
    from confidence lower bounds and Pareto selection) are evaluated separately
    by the promotion policy when emitting a `PromotionDecision`.
    """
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

    if verification.paired_repeats < contract.verification.paired_repeats:
        errors.append(
            f"Insufficient paired_repeats: expected >= {contract.verification.paired_repeats}, "
            f"got {verification.paired_repeats}"
        )

    if contract.constraints.correctness == "pass":
        q_ok = (
            verification.quality.correctness == "pass"
            if verification.quality is not None
            else verification.quality_passed is True
        )
        if not q_ok:
            errors.append("Contract requires correctness='pass' with recorded quality evidence.")

    if verification.quality is not None:
        ref_q = verification.quality.reference_score
        cand_q = verification.quality.candidate_score
        if ref_q is not None or cand_q is not None:
            ref_qf = _finite_number(ref_q)
            cand_qf = _finite_number(cand_q)
            if ref_qf is None or cand_qf is None:
                errors.append("Quality scores must be finite numbers when provided.")
            elif ref_qf - cand_qf > contract.constraints.max_quality_drop:
                errors.append(
                    f"Quality score drop {ref_qf - cand_qf:.4f} exceeds max_quality_drop "
                    f"{contract.constraints.max_quality_drop:.4f}"
                )

    required_points = list(dict.fromkeys(contract.constraints.required_points))
    if not required_points:
        required_points = list(verification.points.keys())
    if contract.objective.point is not None and contract.objective.point not in required_points:
        required_points.append(contract.objective.point)
    if not required_points:
        errors.append("Verification has no workload points to validate.")

    primary_metric = contract.objective.metric
    primary_point = contract.objective.point

    for point_id in required_points:
        point_data = verification.points.get(point_id)
        if not isinstance(point_data, dict):
            errors.append(f"Missing required workload point: {point_id}")
            continue

        ref = point_data.get("reference")
        cand = point_data.get("candidate")
        if not isinstance(ref, dict) or not isinstance(cand, dict):
            errors.append(f"Missing reference/candidate metrics at point: {point_id}")
            continue

        if primary_point is None or point_id == primary_point:
            ref_prim = _finite_number(ref.get(primary_metric))
            cand_prim = _finite_number(cand.get(primary_metric))
            if ref_prim is None or cand_prim is None or ref_prim <= 0:
                errors.append(
                    f"Missing or non-finite primary metric '{primary_metric}' at point: {point_id}"
                )

        if "error_rate" in cand:
            err_rate = _finite_number(cand.get("error_rate"))
            if err_rate is None or err_rate < 0.0 or err_rate > 1.0:
                errors.append(
                    f"Invalid error_rate {cand.get('error_rate')!r} at point: {point_id} "
                    "(must be finite in [0, 1])"
                )
            elif err_rate > contract.constraints.max_error_rate:
                errors.append(
                    f"Error rate {err_rate:.4f} exceeds max_error_rate "
                    f"{contract.constraints.max_error_rate:.4f} at point: {point_id}"
                )
        else:
            errors.append(f"Missing required error_rate at point: {point_id}")

        # Always require throughput on every validated point when max_throughput_relative_drop
        # is declared on the contract (removing it from both sides must not bypass the gate).
        ref_tps = _finite_number(ref.get("output_tokens_per_second"))
        cand_tps = _finite_number(cand.get("output_tokens_per_second"))
        if ref_tps is None or cand_tps is None or ref_tps <= 0 or cand_tps < 0:
            errors.append(
                f"Missing or invalid required output_tokens_per_second at point: {point_id}"
            )
        else:
            tps_drop = (ref_tps - cand_tps) / ref_tps
            if tps_drop > contract.constraints.max_throughput_relative_drop:
                errors.append(
                    f"Throughput drop {tps_drop:.4f} exceeds max_throughput_relative_drop "
                    f"{contract.constraints.max_throughput_relative_drop:.4f} at point: {point_id}"
                )

        if contract.constraints.max_p99_latency_relative_increase is not None:
            max_inc = contract.constraints.max_p99_latency_relative_increase
            ref_p99 = _finite_number(ref.get("p99_latency_ms"))
            cand_p99 = _finite_number(cand.get("p99_latency_ms"))
            if ref_p99 is None or cand_p99 is None or ref_p99 <= 0 or cand_p99 <= 0:
                errors.append(
                    f"Missing or non-finite required P99 latency metric at point: {point_id}"
                )
            else:
                p99_inc = (cand_p99 - ref_p99) / ref_p99
                if p99_inc > max_inc:
                    errors.append(
                        f"P99 latency increase {p99_inc:.4f} exceeds max_p99_latency_relative_increase "
                        f"{max_inc:.4f} at point: {point_id}"
                    )
            if "p99_increase_upper_bound" in point_data:
                ub = _finite_number(point_data.get("p99_increase_upper_bound"))
                if ub is None:
                    errors.append(f"Non-finite p99_increase_upper_bound at point: {point_id}")
                elif ub > max_inc:
                    errors.append(
                        f"P99 upper bound {ub:.4f} exceeds max_p99_latency_relative_increase "
                        f"{max_inc:.4f} at point: {point_id}"
                    )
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

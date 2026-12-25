"""GPU-free unit tests for domain models, state machine, and contract examples."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from mosaic.domain import (
    ActionSpec,
    BudgetSpec,
    CandidateResult,
    CandidateStatus,
    ExperimentBudget,
    ExperimentCard,
    ExperimentPurpose,
    ModelSpec,
    OptimizationContract,
    PromotionDecision,
    PromotionVerdict,
    QualityResult,
    RunState,
    ServingSpec,
    VerificationResult,
    VerificationStatus,
    WorkloadManifest,
    WorkloadPoint,
    can_transition,
    validate_verification_against_contract,
)

DOC_PATH = Path(__file__).resolve().parents[2] / "docs" / "optimization" / "experiment-contracts.zh-CN.md"


def _extract_doc_yaml_blocks() -> list[dict]:
    text = DOC_PATH.read_text(encoding="utf-8")
    blocks = re.findall(r"```yaml\n(.*?)\n```", text, flags=re.DOTALL)
    return [yaml.safe_load(b) for b in blocks]


def test_endpoint_only_workload_rejected() -> None:
    with pytest.raises(ValidationError):
        WorkloadManifest(
            id="wl-bad",
            model=ModelSpec(access="endpoint_only"),  # type: ignore[arg-type]
            serving=ServingSpec(gpu_count=8),
            points=[WorkloadPoint(id="short", input_tokens=512, output_tokens=128, concurrency=4)],
        )


def test_state_machine_transitions() -> None:
    assert can_transition(RunState.PLANNED, RunState.RUNNING)
    assert can_transition(RunState.RUNNING, RunState.AWAIT_APPROVAL)
    assert can_transition(RunState.AWAIT_APPROVAL, RunState.RECOVERING)
    assert can_transition(RunState.FINALIZING, RunState.SUCCEEDED)
    assert not can_transition(RunState.SUCCEEDED, RunState.RUNNING)
    assert not can_transition(RunState.PLANNED, RunState.SUCCEEDED)


def test_documented_yaml_examples_roundtrip_without_loss() -> None:
    blocks = _extract_doc_yaml_blocks()
    # Blocks in docs/optimization/experiment-contracts.zh-CN.md:
    # 0=workload, 1=contract, 2=ExperimentCard, 3=CandidateResult,
    # 4=VerificationResult, 5=PromotionDecision
    assert len(blocks) == 6

    workload = WorkloadManifest.model_validate(blocks[0])
    contract = OptimizationContract.model_validate(blocks[1])
    card = ExperimentCard.model_validate(blocks[2])
    cand = CandidateResult.model_validate(blocks[3])
    verify = VerificationResult.model_validate(blocks[4])
    decision = PromotionDecision.model_validate(blocks[5])

    assert workload.id == "workload-01"
    assert card.benchmark_ref == "replay-01"
    assert cand.candidate_id == "cand-07"
    assert verify.benchmark_ref == "replay-01"
    assert verify.hardware_ref == "allocation-01"
    assert verify.noise_ref == "noise-01"
    assert verify.raw_samples_ref == "samples-07"
    assert verify.stack_refs == {"reference": "stack-01", "candidate": "stack-07"}
    assert verify.quality is not None
    assert verify.quality.correctness == "pass"
    assert validate_verification_against_contract(verify, contract) == []
    assert decision.decision == PromotionVerdict.PROMOTE


def test_strict_models_reject_unexpected_fields() -> None:
    with pytest.raises(ValidationError):
        ExperimentCard(
            run_id="run-01",
            experiment_id="exp-01",
            parent="base-01",
            baseline_ref="base-01",
            contract_ref="contract-01",
            stack_lock_ref="stack-01",
            workload_ref="workload-01",
            purpose=ExperimentPurpose.OPTIMIZATION,
            lane="scheduling",
            hypothesis="test",
            action=ActionSpec(type="modify_launch_config", adapter="sglang"),
            budget=ExperimentBudget(gpu_count=8, gpu_hours=1, wall_minutes=10),
            unexpected_extra_field="boom",  # type: ignore[call-arg]
        )


def test_verification_rejects_contradictory_pass_verdicts() -> None:
    with pytest.raises(ValidationError, match="quality_passed"):
        VerificationResult(
            run_id="run-01",
            experiment_id="exp-01",
            verification_id="verify-01",
            candidate_id="cand-01",
            baseline_ref="base-01",
            contract_ref="contract-01",
            workload_ref="workload-01",
            paired_repeats=5,
            status=VerificationStatus.PASSED,
            quality_passed=False,
            points={"short": {"reference": {"p99_latency_ms": 10}, "candidate": {"p99_latency_ms": 10}}},
        )

    with pytest.raises(ValidationError, match="empty points"):
        VerificationResult(
            run_id="run-01",
            experiment_id="exp-01",
            verification_id="verify-02",
            candidate_id="cand-01",
            baseline_ref="base-01",
            contract_ref="contract-01",
            workload_ref="workload-01",
            paired_repeats=5,
            status=VerificationStatus.PASSED,
            quality_passed=True,
            points={},
        )

    with pytest.raises(ValidationError, match="missing metrics"):
        VerificationResult(
            run_id="run-01",
            experiment_id="exp-01",
            verification_id="verify-03",
            candidate_id="cand-01",
            baseline_ref="base-01",
            contract_ref="contract-01",
            workload_ref="workload-01",
            paired_repeats=5,
            status=VerificationStatus.PASSED,
            quality_passed=True,
            missing_metrics=["p99_latency_ms"],
            points={"short": {"reference": {}, "candidate": {}}},
        )

    contract = OptimizationContract(
        id="contract-01",
        workload_ref="workload-01",
        constraints={
            "required_points": ["short", "long"],
            "max_p99_latency_relative_increase": 0.05,
        },
        budget=BudgetSpec(wall_minutes=60, gpu_hours=8, max_experiments=5),
    )
    missing_p99 = VerificationResult(
        run_id="run-01",
        experiment_id="exp-01",
        verification_id="verify-04",
        candidate_id="cand-01",
        baseline_ref="base-01",
        contract_ref="contract-01",
        workload_ref="workload-01",
        paired_repeats=5,
        status=VerificationStatus.PASSED,
        quality=QualityResult(suite_ref="q1", correctness="pass"),
        points={"short": {"reference": {"p95_latency_ms": 10}, "candidate": {"p95_latency_ms": 9}}},
    )
    errors = validate_verification_against_contract(missing_p99, contract)
    assert any("P99" in e for e in errors)
    assert any("long" in e for e in errors)


@pytest.mark.parametrize(
    "mutation",
    [
        "null_p99",
        "omit_primary_throughput",
        "omit_long_throughput_both_sides",
        "missing_objective_point",
        "p99_spike_1600",
        "p99_upper_bound_1_1",
        "quality_drop_to_0_20",
        "error_rate_0_80",
        "error_rate_negative",
        "error_rate_above_one",
        "paired_repeats_1",
    ],
)
def test_contract_validation_rejects_single_field_violations(mutation: str) -> None:
    import copy

    blocks = _extract_doc_yaml_blocks()
    contract = OptimizationContract.model_validate(blocks[1])
    raw_verify = copy.deepcopy(blocks[4])

    if mutation == "null_p99":
        raw_verify["points"]["short"]["candidate"]["p99_latency_ms"] = None
    elif mutation == "omit_primary_throughput":
        raw_verify["points"]["short"]["candidate"].pop("output_tokens_per_second")
    elif mutation == "omit_long_throughput_both_sides":
        raw_verify["points"]["long"]["reference"].pop("output_tokens_per_second")
        raw_verify["points"]["long"]["candidate"].pop("output_tokens_per_second")
    elif mutation == "missing_objective_point":
        contract.constraints.required_points = ["long"]
        raw_verify["points"].pop("short")
    elif mutation == "p99_spike_1600":
        raw_verify["points"]["short"]["candidate"]["p99_latency_ms"] = 1600
    elif mutation == "p99_upper_bound_1_1":
        raw_verify["points"]["short"]["p99_increase_upper_bound"] = 1.1
    elif mutation == "quality_drop_to_0_20":
        raw_verify["quality"]["candidate_score"] = 0.20
    elif mutation == "error_rate_0_80":
        raw_verify["points"]["short"]["candidate"]["error_rate"] = 0.80
    elif mutation == "error_rate_negative":
        raw_verify["points"]["short"]["candidate"]["error_rate"] = -0.1
    elif mutation == "error_rate_above_one":
        raw_verify["points"]["short"]["candidate"]["error_rate"] = 1.2
    elif mutation == "paired_repeats_1":
        raw_verify["paired_repeats"] = 1

    verify = VerificationResult.model_validate(raw_verify)
    errors = validate_verification_against_contract(verify, contract)
    assert errors, f"Expected contract violation for mutation '{mutation}'"


@pytest.mark.parametrize("required_mode", ["omitted", "empty", "explicit_long_only"])
def test_required_points_fallback_preserves_observed_points(required_mode: str) -> None:
    import copy

    blocks = _extract_doc_yaml_blocks()
    raw_contract = copy.deepcopy(blocks[1])
    raw_verify = copy.deepcopy(blocks[4])

    if required_mode == "omitted":
        raw_contract["constraints"].pop("required_points", None)
    elif required_mode == "empty":
        raw_contract["constraints"]["required_points"] = []
    elif required_mode == "explicit_long_only":
        raw_contract["constraints"]["required_points"] = ["long"]

    contract = OptimizationContract.model_validate(raw_contract)
    assert contract.objective.point == "short"

    # Regression on long point must still be caught in all three modes.
    raw_verify["points"]["long"]["candidate"]["error_rate"] = 0.8
    verify = VerificationResult.model_validate(raw_verify)
    errors = validate_verification_against_contract(verify, contract)
    assert any("Error rate" in e and "long" in e for e in errors)


def test_explicit_required_points_subset_allows_unlisted_point() -> None:
    import copy

    blocks = _extract_doc_yaml_blocks()
    raw_contract = copy.deepcopy(blocks[1])
    raw_verify = copy.deepcopy(blocks[4])

    raw_contract["constraints"]["required_points"] = ["short"]
    contract = OptimizationContract.model_validate(raw_contract)
    raw_verify["points"]["long"]["candidate"]["error_rate"] = 0.8
    verify = VerificationResult.model_validate(raw_verify)
    assert validate_verification_against_contract(verify, contract) == []

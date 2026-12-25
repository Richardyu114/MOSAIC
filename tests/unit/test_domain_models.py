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

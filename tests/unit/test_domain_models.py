"""GPU-free unit tests for domain models and state machine."""

from __future__ import annotations

import pytest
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
    RunState,
    ServingSpec,
    VerificationResult,
    VerificationStatus,
    WorkloadManifest,
    WorkloadPoint,
    can_transition,
)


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


def test_four_experiment_objects_roundtrip() -> None:
    contract = OptimizationContract(
        id="contract-01",
        workload_ref="workload-01",
        budget=BudgetSpec(
            wall_minutes=240,
            gpu_hours=32,
            final_reserve_gpu_hours=4,
            final_reserve_minutes=30,
            max_experiments=12,
        ),
    )
    assert contract.constraints.production_changes == "forbidden"

    card = ExperimentCard(
        run_id="run-01",
        experiment_id="exp-07",
        parent="base-01",
        baseline_ref="base-01",
        contract_ref=contract.id,
        stack_lock_ref="stack-01",
        workload_ref="workload-01",
        purpose=ExperimentPurpose.OPTIMIZATION,
        lane="scheduling",
        hypothesis="Enable decode graph replay",
        action=ActionSpec(
            type="modify_launch_config",
            adapter="sglang",
            changes={"decode_graph_replay": {"from": False, "to": True}},
        ),
        budget=ExperimentBudget(gpu_count=8, gpu_hours=6, wall_minutes=45),
    )
    cand = CandidateResult(
        run_id="run-01",
        experiment_id=card.experiment_id,
        attempt_id="attempt-07a",
        candidate_id="cand-07",
        status=CandidateStatus.COMPLETED,
    )
    verify = VerificationResult(
        run_id="run-01",
        experiment_id=card.experiment_id,
        verification_id="verify-07",
        candidate_id="cand-07",
        baseline_ref="base-01",
        contract_ref=contract.id,
        workload_ref="workload-01",
        paired_repeats=5,
        status=VerificationStatus.PASSED,
        quality_passed=True,
    )
    decision = PromotionDecision(
        run_id="run-01",
        experiment_id=card.experiment_id,
        decision_id="decision-07",
        verification_ref=verify.verification_id,
        policy_ref=contract.id,
        previous_best="base-01",
        candidate_id=cand.candidate_id,
        decision=PromotionVerdict.PROMOTE,
        primary_relative_gain=0.08,
    )
    assert decision.requires_final_validation is True

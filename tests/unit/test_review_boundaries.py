"""Regression tests from PR #6 round-3 Codex review boundaries."""

from __future__ import annotations

import sqlite3
import sys

import pytest

from mosaic.control import ForegroundWorker, StepSpec
from mosaic.domain.states import RunState, StopReason
from mosaic.ledger import RunLedger, StaleStateError
from mosaic.runner import (
    AllocationLeaseStore,
    DeviceIdentity,
    ExecutionRequest,
    LeaseOwnershipError,
    LocalProcessRunner,
)


@pytest.fixture
def ctx(tmp_path):
    with RunLedger(tmp_path / "run.db") as db, AllocationLeaseStore(tmp_path / "gpu.db") as store:
        db.create_run("r")
        db.transition_run("r", RunState.RUNNING)
        runner = LocalProcessRunner(base_env={})
        yield db, store, runner, ForegroundWorker(ledger=db, lease_store=store, runner=runner)


def test_executor_between_steps(ctx):
    db, _, _, worker = ctx
    db.acquire_executor("r", executor_id="live", expected_generation=1)
    with pytest.raises((LeaseOwnershipError, StaleStateError)):
        worker.recover_run("r", expected_generation=1, project_id="p")
    assert db.get_run("r").generation == 1


def test_approval_after_interrupted_recovery(ctx):
    db, _, _, worker = ctx
    db.transition_run("r", RunState.AWAIT_APPROVAL)
    # Reopen at the durable boundary immediately after the recovery claim.
    db.claim_generation("r", expected_generation=1, phase="recovering")
    with RunLedger(db.db_path) as reopened:
        retry = ForegroundWorker(ledger=reopened, runner=LocalProcessRunner())
        result, _ = retry.recover_run(
            "r", expected_generation=2, project_id="p", confirm_prior_owner_gone=True
        )
        assert result.state == RunState.AWAIT_APPROVAL


def test_control_at_finalization(ctx, monkeypatch):
    db, _, _, worker = ctx
    transition = db.transition_run

    def interleave(run_id, target, **kw):
        if target == RunState.FINALIZING:
            with RunLedger(db.db_path) as ctrl:
                receipt = ctrl.submit_control_request(
                    "s", run_id, "stop", expected_state=RunState.RUNNING
                )
                assert receipt["status"] == "accepted"
        return transition(run_id, target, **kw)

    monkeypatch.setattr(db, "transition_run", interleave)
    result = worker.run_steps("r", [], allocation_id="a", project_id="p")
    assert result.run.state == RunState.STOPPED
    assert not db.list_pending_control_requests("r")


def test_superseded_pause(ctx):
    db, _, _, worker = ctx
    db.submit_control_request("p", "r", "pause")
    db.submit_control_request("s", "r", "stop")
    result = worker.run_steps("r", [], allocation_id="a", project_id="p")
    assert result.run.state == RunState.STOPPED
    assert not db.list_pending_control_requests("r")


def gpu():
    return DeviceIdentity(
        allocation_id="a",
        device_id="s0",
        runtime_index="0",
        id_source="asic_serial",
        asic_serial="s0",
    )


def test_failed_risk_stop_write(ctx, monkeypatch):
    db, store, runner, worker = ctx
    with sqlite3.connect(db.db_path) as conn:
        conn.execute(
            """CREATE TRIGGER fail_stop BEFORE UPDATE OF state ON runs
               WHEN NEW.state='STOPPED' BEGIN SELECT RAISE(ABORT,'stop failed'); END"""
        )

    def fail(*a, **kw):
        raise RuntimeError("runner failed")

    req = ExecutionRequest(execution_id="x", executable=sys.executable, arguments=["-c", "pass"])
    with monkeypatch.context() as m:
        m.setattr(runner, "run", fail)
        with pytest.raises((RuntimeError, sqlite3.Error)):
            worker.run_steps(
                "r",
                [StepSpec(step_id="x", request=req, devices=[gpu()])],
                allocation_id="a",
                project_id="p",
            )
    with sqlite3.connect(db.db_path) as conn:
        conn.execute("DROP TRIGGER fail_stop")
    assert store.list_quarantined_leases()
    try:
        worker.run_steps("r", [], allocation_id="a", project_id="p")
    except (StaleStateError, LeaseOwnershipError):
        return
    assert db.get_run("r").stop_reason == StopReason.RISK_STOP


def test_interrupted_attempt_cost(ctx):
    db, store, _, worker = ctx
    db.start_attempt("r", "old", "x", worker_generation=1)
    held = store.acquire(
        project_id="p",
        allocation_id="a",
        run_id="r",
        attempt_id="old",
        worker_generation=1,
        devices=[gpu()],
        now_epoch=100,
    )
    store.release(held.lease_id, worker_generation=1, cleaned_up=True, now_epoch=103)
    worker.recover_run("r", expected_generation=1, project_id="p", confirm_prior_owner_gone=True)
    assert db.total_gpu_seconds("r") == 3
    assert db.list_attempts("r")[0]["gpu_seconds"] == 3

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


@pytest.mark.parametrize("action", ["stop", "pause"])
def test_control_after_finalizing_commit(ctx, monkeypatch, action):
    db, _, _, worker = ctx
    transition = db.transition_run
    receipts = []

    def interleave(run_id, target, **kw):
        result = transition(run_id, target, **kw)
        if target == RunState.FINALIZING:
            with RunLedger(db.db_path) as ctrl:
                receipts.append(ctrl.submit_control_request(
                    "late", run_id, action, expected_state=RunState.FINALIZING
                ))
        return result

    monkeypatch.setattr(db, "transition_run", interleave)
    result = worker.run_steps("r", [], allocation_id="a", project_id="p")
    assert not db.list_pending_control_requests("r")
    if receipts and receipts[0]["status"] == "accepted" and action == "stop":
        assert result.run.state == RunState.STOPPED


def test_superseded_pause_during_execution(ctx, monkeypatch):
    from mosaic.runner import ExecutionResult, ExecutionStatus

    db, _, runner, worker = ctx

    def executing(request, *, cancel_event):
        # Publish the two requests before the watcher's next successful poll.
        with RunLedger(db.db_path) as ctrl:
            ctrl.submit_control_request("p", "r", "pause")
            ctrl.submit_control_request("s", "r", "stop")
        assert cancel_event.wait(2)
        return ExecutionResult(execution_id=request.execution_id, status=ExecutionStatus.CANCELLED)

    monkeypatch.setattr(runner, "run", executing)
    spec = StepSpec(step_id="x", request=ExecutionRequest(execution_id="x", executable=sys.executable))
    result = worker.run_steps("r", [spec], allocation_id="a", project_id="p")
    assert result.run.state == RunState.STOPPED
    assert not db.list_pending_control_requests("r")
    assert db.submit_control_request("p", "r", "pause")["outcome"] == "superseded_by_stop"


def test_stop_after_gpu_grant_before_spawn(ctx, monkeypatch):
    db, store, runner, worker = ctx
    run_child = runner.run
    pids = []

    def observed(*args, **kw):
        result = run_child(*args, **kw)
        if result.pid is not None:
            pids.append(result.pid)
        return result

    monkeypatch.setattr(runner, "run", observed)
    record = db.record_lease_event

    def interleave(**kw):
        written = record(**kw)
        if kw["event_type"] == "lease_acquired":
            with RunLedger(db.db_path) as ctrl:
                ctrl.submit_control_request("s", "r", "stop", expected_state=RunState.RUNNING)
        return written

    monkeypatch.setattr(db, "record_lease_event", interleave)
    req = ExecutionRequest(execution_id="x", executable=sys.executable, arguments=[
        "-c", "import time; time.sleep(0.15)"
    ])
    spec = StepSpec(step_id="x", request=req, devices=[gpu()])
    result = worker.run_steps("r", [spec], allocation_id="a", project_id="p")
    assert result.run.state == RunState.STOPPED
    assert not store.list_active_leases()
    assert not db.list_pending_control_requests("r")
    assert not pids

"""Acceptance tests for Task B3: ForegroundWorker, control requests, and recovery."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mosaic.control import ForegroundWorker, StepSpec
from mosaic.domain.states import RunState, StopReason
from mosaic.ledger import RunLedger, StaleStateError
from mosaic.runner import (
    AllocationLeaseStore,
    DeviceIdentity,
    ExecutionRequest,
    ExecutionResult,
    ExecutionStatus,
    LeaseState,
    LocalProcessRunner,
    ResourceLimits,
)


def _device(alloc: str = "alloc-b3", idx: int = 0) -> DeviceIdentity:
    return DeviceIdentity(
        allocation_id=alloc,
        device_id=f"serial-{idx}",
        runtime_index=str(idx),
        launch_selector=str(idx),
        asic_serial=f"serial-{idx}",
        id_source="asic_serial",
    )


def test_b3_pause_resume_preserves_sealed_step_and_budget(tmp_path: Path) -> None:
    ledger_db = tmp_path / "mosaic.db"
    res_db = tmp_path / "resources.db"
    step1_log = tmp_path / "step1.count"
    step2_started = tmp_path / "step2.started"
    step2_done = tmp_path / "step2.done"
    dev = _device()

    steps = [
        StepSpec(
            step_id="step-1",
            devices=[dev],
            request=ExecutionRequest(
                execution_id="exec-s1",
                executable=sys.executable,
                arguments=[
                    "-c",
                    f"open({str(step1_log)!r}, 'a').write('1\\n'); print('s1-ok')",
                ],
            ),
        ),
        StepSpec(
            step_id="step-2",
            devices=[dev],
            request=ExecutionRequest(
                execution_id="exec-s2",
                executable=sys.executable,
                arguments=[
                    "-c",
                    (
                        "import pathlib, time\n"
                        f"pathlib.Path({str(step2_started)!r}).write_text('1')\n"
                        "time.sleep(0.35)\n"
                        f"pathlib.Path({str(step2_done)!r}).write_text('done')\n"
                    ),
                ],
                resources=ResourceLimits(timeout_seconds=10.0, grace_period_seconds=0.5),
            ),
        ),
    ]

    with RunLedger(ledger_db) as ledger, AllocationLeaseStore(res_db) as store:
        ledger.create_run("run-b3-pr")
        worker = ForegroundWorker(ledger=ledger, runner=LocalProcessRunner(), lease_store=store)
        supported, msg = worker.supports_detach()
        assert supported is False
        assert "Foreground-only" in msg

        pause_ev = threading.Event()

        def trigger_pause() -> None:
            deadline = time.monotonic() + 5.0
            while not step2_started.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            with RunLedger(ledger_db) as ctrl_ledger:
                req = ctrl_ledger.submit_control_request("req-pause-1", "run-b3-pr", "pause")
                dup = ctrl_ledger.submit_control_request("req-pause-1", "run-b3-pr", "pause")
                assert dup == req
            pause_ev.set()

        t = threading.Thread(target=trigger_pause, daemon=True)
        t.start()
        out1 = worker.run_steps(
            "run-b3-pr",
            steps,
            allocation_id="alloc-b3",
            project_id="proj-b3",
            pause_event=pause_ev,
        )
        t.join(timeout=2.0)

        assert out1.run.state == RunState.PAUSED
        assert out1.sealed_steps == ["step-1"]
        assert store.list_active_leases("alloc-b3") == []
        gpu_before_resume = ledger.total_gpu_seconds("run-b3-pr")
        assert gpu_before_resume > 0.0
        assert not step2_done.exists()

        # Mark control request completed (distinct from receipt).
        ledger.complete_control_request(
            "req-pause-1",
            worker_generation=out1.run.generation,
            outcome="paused",
        )
        ev_types = [e["event_type"] for e in ledger.list_events("run-b3-pr")]
        assert "control_request_completed" in ev_types

        # Resume: step-1 MUST NOT re-execute; step-2 gets a NEW attempt_id; GPU seconds accumulate.
        out2 = worker.run_steps(
            "run-b3-pr",
            steps,
            allocation_id="alloc-b3",
            project_id="proj-b3",
        )
        assert out2.run.state == RunState.SUCCEEDED
        assert out2.sealed_steps == ["step-1", "step-2"]
        assert step1_log.read_text(encoding="utf-8").splitlines() == ["1"]
        assert step2_done.read_text(encoding="utf-8") == "done"
        assert ledger.total_gpu_seconds("run-b3-pr") > gpu_before_resume

        s2_attempts = [a for a in ledger.list_attempts("run-b3-pr") if a["step_id"] == "step-2"]
        assert len(s2_attempts) == 2
        assert s2_attempts[0]["attempt_id"] != s2_attempts[1]["attempt_id"]
        assert s2_attempts[0]["status"] == "paused"
        assert s2_attempts[1]["status"] == "succeeded"


def test_b3_concurrent_recovery_stale_writes_and_lease_reconciliation(tmp_path: Path) -> None:
    ledger_db = tmp_path / "mosaic.db"
    res_db = tmp_path / "resources.db"
    dev = _device()

    with RunLedger(ledger_db) as ledger, AllocationLeaseStore(res_db) as store:
        ledger.create_run("run-b3-rec")
        r_start = ledger.transition_run("run-b3-rec", RunState.RUNNING)
        assert r_start.generation == 1

        # Simulate a lease committed as RELEASED in resources.db whose terminal event
        # never made it into the project ledger before the crash.
        lease = store.acquire(
            allocation_id="alloc-b3",
            project_id="proj-b3",
            run_id="run-b3-rec",
            attempt_id="att-orphan",
            worker_generation=1,
            devices=[dev],
            now_epoch=100.0,
        )
        store.release(
            lease.lease_id,
            worker_generation=1,
            cleaned_up=True,
            reason="crash_before_ledger",
            now_epoch=112.0,
        )
        assert ledger.total_gpu_seconds("run-b3-rec") == 0.0

    # Two concurrent recoverers race to claim generation 2: exactly ONE wins.
    barrier = threading.Barrier(2)
    winners: list[int] = []
    losers: list[str] = []

    def try_recover() -> None:
        with RunLedger(ledger_db) as lconn, AllocationLeaseStore(res_db) as sconn:
            w = ForegroundWorker(ledger=lconn, runner=LocalProcessRunner(), lease_store=sconn)
            barrier.wait()
            try:
                resumed, _ = w.recover_run(
                    "run-b3-rec",
                    expected_generation=1,
                    allocation_id="alloc-b3",
                )
                winners.append(resumed.generation)
            except StaleStateError:
                losers.append("stale")

    t1 = threading.Thread(target=try_recover)
    t2 = threading.Thread(target=try_recover)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert winners == [2]
    assert losers == ["stale"]

    with RunLedger(ledger_db) as ledger, AllocationLeaseStore(res_db) as store:
        # Stale generation-1 writes are ALL rejected.
        with pytest.raises(StaleStateError):
            ledger.append_event("run-b3-rec", "late_ev", {}, expected_generation=1)
        with pytest.raises(StaleStateError):
            ledger.record_artifact("run-b3-rec", "late.bin", "0" * 64, 1, expected_generation=1)
        with pytest.raises(StaleStateError):
            ledger.seal_checkpoint("run-b3-rec", "step-x", "att-x", worker_generation=1)
        with pytest.raises(StaleStateError):
            ledger.transition_run("run-b3-rec", RunState.PAUSING, expected_generation=1)

        # Reconciled lease charge appears exactly once (12.0 GPU-seconds); repeated
        # reconciliation never double-bills.
        worker = ForegroundWorker(ledger=ledger, runner=LocalProcessRunner(), lease_store=store)
        worker.reconcile_released_leases("run-b3-rec", allocation_id="alloc-b3")
        worker.reconcile_released_leases("run-b3-rec", allocation_id="alloc-b3")
        assert ledger.total_gpu_seconds("run-b3-rec") == pytest.approx(12.0)


def test_b3_quarantine_risk_stop_and_stop_spares_unrelated_process(
    tmp_path: Path, monkeypatch
) -> None:
    ledger_db = tmp_path / "mosaic.db"
    res_db = tmp_path / "resources.db"
    dev = _device()
    runner = LocalProcessRunner()

    # 1. cleaned_up=False triggers RISK_STOP and leaves suspicious lock quarantined.
    def fake_unclean(req: ExecutionRequest, *, cancel_event=None) -> ExecutionResult:
        return ExecutionResult(
            execution_id=req.execution_id,
            command=[req.executable],
            status=ExecutionStatus.FAILED,
            cleaned_up=False,
            error="cleanup unconfirmed",
        )

    with RunLedger(ledger_db) as ledger, AllocationLeaseStore(res_db) as store:
        ledger.create_run("run-b3-q")
        monkeypatch.setattr(runner, "run", fake_unclean)
        worker = ForegroundWorker(ledger=ledger, runner=runner, lease_store=store)
        out = worker.run_steps(
            "run-b3-q",
            [
                StepSpec(
                    step_id="step-q",
                    devices=[dev],
                    request=ExecutionRequest(
                        execution_id="e-q", executable=sys.executable, arguments=["-c", "pass"]
                    ),
                )
            ],
            allocation_id="alloc-b3",
            project_id="proj-b3",
        )
        assert out.run.state == RunState.STOPPED
        assert out.run.stop_reason == StopReason.RISK_STOP
        assert len(store.list_quarantined_leases("alloc-b3")) == 1
        assert store.list_quarantined_leases("alloc-b3")[0].state == LeaseState.QUARANTINED

    # 2. Stop event prevents dispatching new work and leaves unrelated processes alive.
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        marker = tmp_path / "must_not_run"
        stop_ev = threading.Event()
        stop_ev.set()
        with RunLedger(ledger_db) as ledger:
            ledger.create_run("run-b3-stop")
            worker = ForegroundWorker(ledger=ledger, runner=LocalProcessRunner())
            out = worker.run_steps(
                "run-b3-stop",
                [
                    StepSpec(
                        step_id="step-never",
                        request=ExecutionRequest(
                            execution_id="e-never",
                            executable=sys.executable,
                            arguments=["-c", f"open({str(marker)!r}, 'w').write('x')"],
                        ),
                    )
                ],
                allocation_id="alloc-b3",
                project_id="proj-b3",
                stop_event=stop_ev,
            )
            assert out.run.state == RunState.STOPPED
            assert out.run.stop_reason == StopReason.CANCELLED
            assert not marker.exists()
            assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=3.0)

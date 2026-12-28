"""Acceptance and regression tests for Task B3: ForegroundWorker, controls, and recovery."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from mosaic.control import ForegroundWorker, StepSpec
from mosaic.domain.states import RunState, StopReason
from mosaic.ledger import RunLedger, StaleStateError, StepBusyError
from mosaic.runner import (
    AllocationLeaseStore,
    DeviceIdentity,
    ExecutionRequest,
    ExecutionResult,
    ExecutionStatus,
    LeaseConflictError,
    LeaseOwnershipError,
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


def test_b3_pause_and_stop_via_durable_control_requests_only(tmp_path: Path) -> None:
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
                        "time.sleep(0.5)\n"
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

        # Submit pause ONLY via second ledger connection — NO manual pause_event or manual complete!
        def send_pause_only() -> None:
            deadline = time.monotonic() + 5.0
            while not step2_started.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            with RunLedger(ledger_db) as ctrl_ledger:
                ctrl_ledger.submit_control_request("req-pause-1", "run-b3-pr", "pause")

        t = threading.Thread(target=send_pause_only, daemon=True)
        t.start()
        out1 = worker.run_steps(
            "run-b3-pr",
            steps,
            allocation_id="alloc-b3",
            project_id="proj-b3",
        )
        t.join(timeout=2.0)

        assert out1.run.state == RunState.PAUSED
        assert out1.sealed_steps == ["step-1"]
        assert store.list_active_leases("alloc-b3") == []
        gpu_before_resume = ledger.total_gpu_seconds("run-b3-pr")
        assert gpu_before_resume > 0.0
        assert not step2_done.exists()

        # Retrying the completed request ID returns the COMPLETED outcome (not stale accepted).
        retry_res = ledger.submit_control_request("req-pause-1", "run-b3-pr", "pause")
        assert retry_res["status"] == "completed"
        assert retry_res["outcome"] == "paused"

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


def test_b3_concurrent_recovery_project_scoping_and_stale_writes(tmp_path: Path) -> None:
    ledger_db = tmp_path / "mosaic.db"
    res_db = tmp_path / "resources.db"
    dev0 = _device("alloc-old", 0)
    dev1 = _device("alloc-new", 1)

    with RunLedger(ledger_db) as ledger, AllocationLeaseStore(res_db) as store:
        ledger.create_run("shared-run-id")
        r_start = ledger.transition_run("shared-run-id", RunState.RUNNING)
        assert r_start.generation == 1

        # Project A released lease in prior allocation (3 GPU-seconds) — must reconcile!
        la = store.acquire(
            allocation_id="alloc-old", project_id="proj-A", run_id="shared-run-id",
            attempt_id="att-a", worker_generation=1, devices=[dev0], now_epoch=100.0,
        )
        store.release(la.lease_id, worker_generation=1, cleaned_up=True, now_epoch=103.0)

        # Project B ALSO used the same run_id (11 GPU-seconds) — must NOT be charged to Project A!
        lb = store.acquire(
            allocation_id="alloc-new", project_id="proj-B", run_id="shared-run-id",
            attempt_id="att-b", worker_generation=1, devices=[dev1], now_epoch=100.0,
        )
        store.release(lb.lease_id, worker_generation=1, cleaned_up=True, now_epoch=111.0)

    # Two concurrent recoverers race to claim generation 2: exactly ONE wins.
    barrier = threading.Barrier(2)
    winners: list[tuple[int, int]] = []
    losers: list[str] = []

    def try_recover() -> None:
        with RunLedger(ledger_db) as lconn, AllocationLeaseStore(res_db) as sconn:
            w = ForegroundWorker(ledger=lconn, runner=LocalProcessRunner(), lease_store=sconn)
            barrier.wait()
            try:
                resumed, repaired = w.recover_run(
                    "shared-run-id",
                    expected_generation=1,
                    project_id="proj-A",
                    allocation_id="alloc-new",
                )
                winners.append((resumed.generation, repaired))
            except StaleStateError:
                losers.append("stale")

    t1 = threading.Thread(target=try_recover)
    t2 = threading.Thread(target=try_recover)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert winners == [(2, 1)]
    assert losers == ["stale"]

    with RunLedger(ledger_db) as ledger, AllocationLeaseStore(res_db) as store:
        # Only Project A's 3.0 GPU-seconds are charged (NOT Project B's 11.0!).
        assert ledger.total_gpu_seconds("shared-run-id") == pytest.approx(3.0)

        # Second reconciliation reports 0 actual repairs.
        worker = ForegroundWorker(ledger=ledger, runner=LocalProcessRunner(), lease_store=store)
        assert worker.reconcile_released_leases("shared-run-id", project_id="proj-A") == 0
        assert ledger.total_gpu_seconds("shared-run-id") == pytest.approx(3.0)

        # Stale generation-1 writes and run_steps are ALL rejected.
        with pytest.raises(StaleStateError):
            ledger.append_event("shared-run-id", "late_ev", {}, expected_generation=1)
        with pytest.raises(StaleStateError):
            ledger.record_artifact("shared-run-id", "late.bin", "0" * 64, 1, expected_generation=1)
        with pytest.raises(StaleStateError):
            ledger.seal_checkpoint("shared-run-id", "step-x", "att-x", worker_generation=1)
        with pytest.raises(StaleStateError):
            ledger.transition_run("shared-run-id", RunState.PAUSING, expected_generation=1)

        marker = tmp_path / "stale_must_not_run"
        with pytest.raises(StaleStateError):
            worker.run_steps(
                "shared-run-id",
                [
                    StepSpec(
                        step_id="step-stale",
                        request=ExecutionRequest(
                            execution_id="e-stale",
                            executable=sys.executable,
                            arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
                        ),
                    )
                ],
                allocation_id="alloc-new",
                project_id="proj-A",
                worker_generation=1,
            )
        assert not marker.exists()


def test_b3_live_lease_blocks_recovery_and_non_runnable_states_rejected(tmp_path: Path) -> None:
    ledger_db = tmp_path / "mosaic.db"
    res_db = tmp_path / "resources.db"
    dev = _device()

    with RunLedger(ledger_db) as ledger, AllocationLeaseStore(res_db) as store:
        ledger.create_run("run-live")
        ledger.transition_run("run-live", RunState.RUNNING)
        store.acquire(
            allocation_id="alloc-b3", project_id="proj-b3", run_id="run-live",
            attempt_id="att-live", worker_generation=1, devices=[dev], ttl_seconds=60.0,
        )
        worker = ForegroundWorker(ledger=ledger, runner=LocalProcessRunner(), lease_store=store)
        with pytest.raises(LeaseOwnershipError, match="active lease"):
            worker.recover_run("run-live", expected_generation=1, project_id="proj-b3")

        # STOPPED run rejects run_steps before creating any attempt or marker.
        ledger.transition_run("run-live", RunState.STOPPED, stop_reason=StopReason.CANCELLED)
        marker = tmp_path / "stopped_marker"
        with pytest.raises(StaleStateError, match="non-runnable"):
            worker.run_steps(
                "run-live",
                [
                    StepSpec(
                        step_id="s1",
                        request=ExecutionRequest(
                            execution_id="e1",
                            executable=sys.executable,
                            arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
                        ),
                    )
                ],
                allocation_id="alloc-b3",
                project_id="proj-b3",
            )
        assert not marker.exists()
        assert ledger.list_attempts("run-live") == []


def test_b3_atomic_step_reservation_and_checkpoint_provenance(tmp_path: Path) -> None:
    ledger_db = tmp_path / "mosaic.db"
    with RunLedger(ledger_db) as ledger:
        ledger.create_run("run-res")
        ledger.transition_run("run-res", RunState.RUNNING)

        # First reservation succeeds; second concurrent reservation for same step raises StepBusyError.
        ledger.start_attempt("run-res", "att-1", "step-1", worker_generation=1, require_state=RunState.RUNNING)
        with pytest.raises(StepBusyError):
            ledger.start_attempt("run-res", "att-2", "step-1", worker_generation=1, require_state=RunState.RUNNING)

        # Sealing with nonexistent or non-succeeded attempt fails.
        with pytest.raises(ValueError, match="missing, mismatched, or not succeeded"):
            ledger.seal_checkpoint("run-res", "step-1", "att-missing", worker_generation=1)
        with pytest.raises(ValueError, match="missing, mismatched, or not succeeded"):
            ledger.seal_checkpoint("run-res", "step-1", "att-1", worker_generation=1)

        # Atomic complete_step_attempt commits attempt + checkpoint + both events together.
        ledger.complete_step_attempt("run-res", "step-1", "att-1", worker_generation=1, gpu_seconds=2.5)
        assert "step-1" in ledger.get_sealed_step_ids("run-res")
        assert ledger.list_attempts("run-res")[0]["status"] == "succeeded"

        # Stale control receipt cannot be marked completed.
        ledger.transition_run("run-res", RunState.PAUSING)
        stale = ledger.submit_control_request(
            "req-stale", "run-res", "pause", expected_state=RunState.RUNNING
        )
        assert stale["status"] == "stale"
        with pytest.raises(ValueError, match="stale"):
            ledger.complete_control_request("req-stale", worker_generation=1, outcome="paused")


def test_b3_gpu_dispatch_requires_lease_and_conflict_closes_attempt(tmp_path: Path) -> None:
    ledger_db = tmp_path / "mosaic.db"
    res_db = tmp_path / "resources.db"
    dev = _device()
    marker = tmp_path / "gpu_bypass"

    with RunLedger(ledger_db) as ledger, AllocationLeaseStore(res_db) as store:
        ledger.create_run("run-gpu-guard")

        # 1. Worker without lease_store refuses step.devices.
        no_store_worker = ForegroundWorker(ledger=ledger, runner=LocalProcessRunner())
        with pytest.raises(LeaseOwnershipError, match="no AllocationLeaseStore"):
            no_store_worker.run_steps(
                "run-gpu-guard",
                [
                    StepSpec(
                        step_id="s-gpu",
                        devices=[dev],
                        request=ExecutionRequest(
                            execution_id="e1",
                            executable=sys.executable,
                            arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
                        ),
                    )
                ],
                allocation_id="alloc-b3",
                project_id="proj-a",
            )
        assert not marker.exists()

        # 2. request.resources.gpu_ids without step.devices is refused.
        worker = ForegroundWorker(ledger=ledger, runner=LocalProcessRunner(), lease_store=store)
        with pytest.raises(LeaseOwnershipError, match="without verified lease devices"):
            worker.run_steps(
                "run-gpu-guard",
                [
                    StepSpec(
                        step_id="s-bypass",
                        request=ExecutionRequest(
                            execution_id="e2",
                            executable=sys.executable,
                            arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
                            resources=ResourceLimits(gpu_ids=["0"]),
                        ),
                    )
                ],
                allocation_id="alloc-b3",
                project_id="proj-a",
            )
        assert not marker.exists()

        # 3. LeaseConflictError closes the attempt as 'busy' (never leaves it 'running').
        holder = store.acquire(
            allocation_id="alloc-b3", project_id="proj-b", run_id="r-b",
            attempt_id="a-b", worker_generation=1, devices=[dev],
        )
        with pytest.raises(LeaseConflictError):
            worker.run_steps(
                "run-gpu-guard",
                [
                    StepSpec(
                        step_id="s-contend",
                        devices=[dev],
                        request=ExecutionRequest(
                            execution_id="e3", executable=sys.executable, arguments=["-c", "print('ok')"]
                        ),
                    )
                ],
                allocation_id="alloc-b3",
                project_id="proj-a",
            )
        attempts = ledger.list_attempts("run-gpu-guard")
        assert len(attempts) == 1
        assert attempts[0]["status"] == "busy"
        store.release(holder.lease_id, worker_generation=1, cleaned_up=True)

        # Retry succeeds with zero open attempts.
        out = worker.run_steps(
            "run-gpu-guard",
            [
                StepSpec(
                    step_id="s-contend",
                    devices=[dev],
                    request=ExecutionRequest(
                        execution_id="e4", executable=sys.executable, arguments=["-c", "print('ok')"]
                    ),
                )
            ],
            allocation_id="alloc-b3",
            project_id="proj-a",
        )
        assert out.run.state == RunState.SUCCEEDED
        assert all(a["status"] != "running" for a in ledger.list_attempts("run-gpu-guard"))


def test_b3_standalone_cancel_before_launch_and_quarantine_stop(
    tmp_path: Path, monkeypatch
) -> None:
    ledger_db = tmp_path / "mosaic.db"
    res_db = tmp_path / "resources.db"
    dev = _device()

    # 1. Pre-set cancel_event does NOT spawn child and routes to STOPPED/CANCELLED.
    marker = tmp_path / "must_not_run"
    cancel_ev = threading.Event()
    cancel_ev.set()
    with RunLedger(ledger_db) as ledger:
        ledger.create_run("run-cancel")
        worker = ForegroundWorker(ledger=ledger, runner=LocalProcessRunner())
        out = worker.run_steps(
            "run-cancel",
            [
                StepSpec(
                    step_id="s-cancel",
                    request=ExecutionRequest(
                        execution_id="e-c",
                        executable=sys.executable,
                        arguments=["-c", f"open({str(marker)!r}, 'w').write('x')"],
                    ),
                )
            ],
            allocation_id="alloc-b3",
            project_id="proj-b3",
            cancel_event=cancel_ev,
        )
        assert out.run.state == RunState.STOPPED
        assert out.run.stop_reason == StopReason.CANCELLED
        assert not marker.exists()
        assert ledger.list_attempts("run-cancel") == []

    # 2. cleaned_up=False triggers RISK_STOP and leaves suspicious lock quarantined.
    runner = LocalProcessRunner()

    def fake_unclean(req: ExecutionRequest, *, cancel_event=None) -> ExecutionResult:
        return ExecutionResult(
            execution_id=req.execution_id,
            command=[req.executable],
            status=ExecutionStatus.FAILED,
            cleaned_up=False,
            error="cleanup unconfirmed",
        )

    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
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
            assert unrelated.poll() is None
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=3.0)


def test_b3_round2_mask_bypass_missing_project_and_approval_preserved(tmp_path: Path) -> None:
    ledger_db = tmp_path / "mosaic.db"
    res_db = tmp_path / "resources.db"
    marker = tmp_path / "mask_bypass"

    with RunLedger(ledger_db) as ledger, AllocationLeaseStore(res_db) as store:
        # 1. Mask-only env_overrides without verified lease devices is rejected.
        ledger.create_run("r-mask")
        worker = ForegroundWorker(ledger=ledger, runner=LocalProcessRunner(), lease_store=store)
        with pytest.raises(LeaseOwnershipError, match="device visibility overrides"):
            worker.run_steps(
                "r-mask",
                [
                    StepSpec(
                        step_id="s-mask",
                        request=ExecutionRequest(
                            execution_id="e-mask",
                            executable=sys.executable,
                            arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
                            env_overrides={"ROCR_VISIBLE_DEVICES": "0", "HIP_VISIBLE_DEVICES": "0"},
                        ),
                    )
                ],
                allocation_id="alloc-b3",
                project_id="proj-b3",
            )
        assert not marker.exists()

        # 2. Recover with lease_store requires project_id.
        with pytest.raises(LeaseOwnershipError, match="without project_id"):
            worker.recover_run("r-mask", expected_generation=1)

        # 3. Recovering AWAIT_APPROVAL preserves AWAIT_APPROVAL (never jumps to RUNNING).
        ledger.create_run("r-appr")
        ledger.transition_run("r-appr", RunState.RUNNING)
        ledger.transition_run("r-appr", RunState.AWAIT_APPROVAL)
        resumed, _ = worker.recover_run("r-appr", expected_generation=1, project_id="proj-b3")
        assert resumed.state == RunState.AWAIT_APPROVAL
        assert resumed.generation == 2


def test_b3_round2_abandoned_attempt_and_competing_executor_and_exception_quarantine(
    tmp_path: Path, monkeypatch
) -> None:
    ledger_db = tmp_path / "mosaic.db"
    res_db = tmp_path / "resources.db"
    dev = _device()

    with RunLedger(ledger_db) as ledger, AllocationLeaseStore(res_db) as store:
        # 1. Abandoned running attempt blocks recovery until confirmed, then gets interrupted & retried.
        ledger.create_run("r-aband")
        ledger.transition_run("r-aband", RunState.RUNNING)
        ledger.start_attempt("r-aband", "att-old", "step-1", worker_generation=1)
        worker = ForegroundWorker(ledger=ledger, runner=LocalProcessRunner(), lease_store=store)
        with pytest.raises(LeaseOwnershipError, match="unfinished running attempt"):
            worker.recover_run("r-aband", expected_generation=1, project_id="proj-b3")

        resumed, _ = worker.recover_run(
            "r-aband", expected_generation=1, project_id="proj-b3", confirm_prior_owner_gone=True
        )
        assert resumed.generation == 2
        assert ledger.list_attempts("r-aband")[0]["status"] == "interrupted"

        out = worker.run_steps(
            "r-aband",
            [
                StepSpec(
                    step_id="step-1",
                    request=ExecutionRequest(
                        execution_id="e-retry", executable=sys.executable, arguments=["-c", "print('ok')"]
                    ),
                )
            ],
            allocation_id="alloc-b3",
            project_id="proj-b3",
        )
        assert out.run.state == RunState.SUCCEEDED
        assert [a["status"] for a in ledger.list_attempts("r-aband")] == ["interrupted", "succeeded"]

        # 2. Competing executor with empty step list cannot finalize an owned run.
        ledger.create_run("r-exec")
        ledger.transition_run("r-exec", RunState.RUNNING)
        ledger.acquire_executor("r-exec", executor_id="other-exec", expected_generation=1)
        with pytest.raises(StaleStateError, match="already owned"):
            worker.run_steps("r-exec", [], allocation_id="alloc-b3", project_id="proj-b3")

        # 3. Runner exception with quarantined lease preserves RISK_STOP and positive charge.
        ledger.create_run("r-qexc")
        runner = LocalProcessRunner()

        def raise_after_lease(req, *, cancel_event=None):
            raise RuntimeError("boom after lease")

        monkeypatch.setattr(runner, "run", raise_after_lease)
        w_q = ForegroundWorker(ledger=ledger, runner=runner, lease_store=store)
        with pytest.raises(RuntimeError, match="boom after lease"):
            w_q.run_steps(
                "r-qexc",
                [
                    StepSpec(
                        step_id="s-q",
                        devices=[dev],
                        request=ExecutionRequest(
                            execution_id="e-qexc", executable=sys.executable, arguments=["-c", "pass"]
                        ),
                    )
                ],
                allocation_id="alloc-b3",
                project_id="proj-b3",
            )
        assert ledger.get_run("r-qexc").state == RunState.STOPPED
        assert ledger.get_run("r-qexc").stop_reason == StopReason.RISK_STOP
        assert ledger.list_attempts("r-qexc")[0]["status"] == "quarantined"
        assert len(store.list_quarantined_leases("alloc-b3")) == 1

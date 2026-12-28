"""CPU tests for allocation-scoped GPU leases, contention, quarantine, and accounting."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

from mosaic.ledger import RunLedger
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
    build_device_identities,
    run_with_lease,
)
from mosaic.runtime import DeviceInfo, RuntimeSnapshot, WorkspaceInfo


def _make_identities(alloc: str, count: int) -> list[DeviceIdentity]:
    return [
        DeviceIdentity(
            allocation_id=alloc,
            device_id=f"serial-{i:02d}",
            runtime_index=str(i),
            arch="gfx942",
            id_source="asic_serial",
        )
        for i in range(count)
    ]


def test_build_device_identities_valid_and_refused(tmp_path: Path) -> None:
    ws = WorkspaceInfo(path=str(tmp_path), exists=True, writable=True)
    snap = RuntimeSnapshot(
        allocation_ref="alloc-1",
        workspace=ws,
        devices=DeviceInfo(
            assigned=2,
            inventory_count=2,
            inventory_devices=[
                {"management_id": 0, "uuid": "uuid-0", "asic_serial": "s0", "arch": "gfx942"},
                {"management_id": 1, "uuid": None, "asic_serial": "s1", "arch": "gfx942"},
            ],
            visible=2,
            visibility_verified=True,
            runtime_devices=[
                {"index": 0, "name": "MI325X", "arch": "gfx942"},
                {"index": 1, "name": "MI325X", "arch": "gfx942"},
            ],
        ),
    )
    ids = build_device_identities(snap)
    assert [(d.device_id, d.id_source, d.runtime_index) for d in ids] == [
        ("uuid-0", "uuid", "0"),
        ("s1", "asic_serial", "1"),
    ]

    unverified = snap.model_copy(
        update={"devices": snap.devices.model_copy(update={"visibility_verified": False})}
    )
    with pytest.raises(LeaseOwnershipError, match="unverified"):
        build_device_identities(unverified)

    short_grant = snap.model_copy(
        update={"devices": snap.devices.model_copy(update={"assigned": 1})}
    )
    with pytest.raises(LeaseOwnershipError, match="Allocation mismatch"):
        build_device_identities(short_grant)


def test_concurrent_overlapping_projects_no_partial_allocation(tmp_path: Path) -> None:
    db_path = tmp_path / "resources.db"
    devs = _make_identities("alloc-8", 3)
    barrier = threading.Barrier(2)
    winners: list[str] = []
    conflicts: list[str] = []

    def try_acquire(project: str, subset: list[DeviceIdentity]) -> None:
        with AllocationLeaseStore(db_path) as store:
            barrier.wait()
            try:
                lease = store.acquire(
                    allocation_id="alloc-8",
                    project_id=project,
                    run_id=f"run-{project}",
                    attempt_id="att-1",
                    worker_generation=1,
                    devices=subset,
                )
                winners.append(lease.project_id)
            except LeaseConflictError:
                conflicts.append(project)

    t1 = threading.Thread(target=try_acquire, args=("proj-a", [devs[0], devs[1]]))
    t2 = threading.Thread(target=try_acquire, args=("proj-b", [devs[1], devs[2]]))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(winners) == 1
    assert len(conflicts) == 1

    with AllocationLeaseStore(db_path) as store:
        active = store.list_active_leases("alloc-8")
        assert len(active) == 1
        assert len(active[0].device_ids) == 2

        # Duplicate release is idempotent and never double-charges gpu_seconds.
        r1 = store.release(
            active[0].lease_id,
            worker_generation=1,
            cleaned_up=True,
            now_epoch=active[0].acquired_epoch + 10.0,
        )
        r2 = store.release(
            active[0].lease_id,
            worker_generation=1,
            cleaned_up=True,
            now_epoch=active[0].acquired_epoch + 999.0,
        )
        assert r1.gpu_seconds == pytest.approx(20.0)
        assert r2.gpu_seconds == pytest.approx(20.0)
        assert store.list_active_leases("alloc-8") == []


def test_stale_generation_and_heartbeat_timeout_never_steal_lease(tmp_path: Path) -> None:
    db_path = tmp_path / "resources.db"
    devs = _make_identities("alloc-1", 1)
    with AllocationLeaseStore(db_path) as store:
        lease = store.acquire(
            allocation_id="alloc-1",
            project_id="proj-a",
            run_id="run-1",
            attempt_id="att-1",
            worker_generation=2,
            devices=devs,
            ttl_seconds=10.0,
            now_epoch=100.0,
        )
        # Stale worker generation cannot heartbeat or release.
        with pytest.raises(LeaseOwnershipError, match="generation"):
            store.heartbeat(lease.lease_id, worker_generation=1, now_epoch=105.0)
        with pytest.raises(LeaseOwnershipError, match="generation"):
            store.release(lease.lease_id, worker_generation=1, cleaned_up=True, now_epoch=105.0)

        # Heartbeat timeout reports stale lease for inspection but does NOT free it.
        stale = store.check_stale_leases(now_epoch=200.0)
        assert [s.lease_id for s in stale] == [lease.lease_id]
        assert len(store.list_active_leases("alloc-1")) == 1
        with pytest.raises(LeaseConflictError):
            store.acquire(
                allocation_id="alloc-1",
                project_id="proj-b",
                run_id="run-2",
                attempt_id="att-1",
                worker_generation=1,
                devices=devs,
                now_epoch=201.0,
            )


def test_run_with_lease_lifecycle_and_quarantine_blocks_reallocation(
    tmp_path: Path, monkeypatch
) -> None:
    res_db = tmp_path / "resources.db"
    ledger_db = tmp_path / "mosaic.db"
    devs = _make_identities("alloc-2", 2)
    runner = LocalProcessRunner()

    with AllocationLeaseStore(res_db) as store, RunLedger(ledger_db) as ledger:
        ledger.create_run("run-life")

        # 1. Normal exit releases cleanly and records lease events.
        r_ok, l_ok = run_with_lease(
            runner=runner,
            lease_store=store,
            ledger=ledger,
            request=ExecutionRequest(
                execution_id="exec-ok",
                executable=sys.executable,
                arguments=["-c", "print('ok')"],
            ),
            allocation_id="alloc-2",
            project_id="proj-a",
            run_id="run-life",
            attempt_id="att-ok",
            worker_generation=1,
            devices=devs,
        )
        assert r_ok.status == ExecutionStatus.SUCCEEDED
        assert l_ok.state == LeaseState.RELEASED

        # 2. Launch failure releases cleanly.
        r_lf, l_lf = run_with_lease(
            runner=runner,
            lease_store=store,
            ledger=ledger,
            request=ExecutionRequest(
                execution_id="exec-lf",
                executable=str(tmp_path / "missing-exe"),
            ),
            allocation_id="alloc-2",
            project_id="proj-a",
            run_id="run-life",
            attempt_id="att-lf",
            worker_generation=1,
            devices=devs,
        )
        assert r_lf.status == ExecutionStatus.LAUNCH_FAILED
        assert l_lf.state == LeaseState.RELEASED

        # 3. Timeout releases cleanly.
        r_to, l_to = run_with_lease(
            runner=runner,
            lease_store=store,
            ledger=ledger,
            request=ExecutionRequest(
                execution_id="exec-to",
                executable=sys.executable,
                arguments=["-c", "import time; time.sleep(30)"],
                resources=ResourceLimits(timeout_seconds=0.3, grace_period_seconds=0.5),
            ),
            allocation_id="alloc-2",
            project_id="proj-a",
            run_id="run-life",
            attempt_id="att-to",
            worker_generation=1,
            devices=devs,
        )
        assert r_to.status == ExecutionStatus.TIMED_OUT
        assert l_to.state == LeaseState.RELEASED

        # 4. Cancel releases cleanly.
        cancel_ev = threading.Event()
        cancel_ev.set()
        r_ca, l_ca = run_with_lease(
            runner=runner,
            lease_store=store,
            ledger=ledger,
            request=ExecutionRequest(
                execution_id="exec-ca",
                executable=sys.executable,
                arguments=["-c", "print('never')"],
            ),
            allocation_id="alloc-2",
            project_id="proj-a",
            run_id="run-life",
            attempt_id="att-ca",
            worker_generation=1,
            devices=devs,
            cancel_event=cancel_ev,
        )
        assert r_ca.status == ExecutionStatus.CANCELLED
        assert l_ca.state == LeaseState.RELEASED

        assert ledger.total_gpu_seconds("run-life") >= 0.0
        assert len(ledger.list_lease_events("run-life")) == 8

        # 5. Unconfirmed cleanup (cleaned_up=False) quarantines devices and blocks reallocation.
        def fake_unclean(req: ExecutionRequest, *, cancel_event=None) -> ExecutionResult:
            return ExecutionResult(
                execution_id=req.execution_id,
                command=[req.executable],
                status=ExecutionStatus.FAILED,
                cleaned_up=False,
                error="cleanup unconfirmed",
            )

        monkeypatch.setattr(runner, "run", fake_unclean)
        _, l_q = run_with_lease(
            runner=runner,
            lease_store=store,
            ledger=ledger,
            request=ExecutionRequest(
                execution_id="exec-q",
                executable=sys.executable,
                arguments=["-c", "print('x')"],
            ),
            allocation_id="alloc-2",
            project_id="proj-a",
            run_id="run-life",
            attempt_id="att-q",
            worker_generation=1,
            devices=devs,
        )
        assert l_q.state == LeaseState.QUARANTINED
        assert len(store.list_quarantined_leases("alloc-2")) == 1
        with pytest.raises(LeaseConflictError, match="quarantined"):
            store.acquire(
                allocation_id="alloc-2",
                project_id="proj-b",
                run_id="run-b",
                attempt_id="att-1",
                worker_generation=1,
                devices=[devs[0]],
            )

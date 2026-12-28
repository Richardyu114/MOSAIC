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


def test_reordered_mask_binds_child_to_exact_locked_selector(tmp_path: Path) -> None:
    ws = WorkspaceInfo(path=str(tmp_path), exists=True, writable=True)
    inv = [
        {"management_id": 0, "uuid": "u0", "asic_serial": "s0", "arch": "gfx942"},
        {"management_id": 1, "uuid": "u1", "asic_serial": "s1", "arch": "gfx942"},
    ]
    # Project A sees default order -> u0 has launch_selector "0".
    snap_a = RuntimeSnapshot(
        allocation_ref="alloc-map",
        workspace=ws,
        devices=DeviceInfo(
            assigned=2,
            inventory_count=2,
            inventory_devices=inv,
            visible=2,
            visibility_verified=True,
            runtime_devices=[
                {"index": 0, "name": "MI325X", "arch": "gfx942"},
                {"index": 1, "name": "MI325X", "arch": "gfx942"},
            ],
        ),
    )
    ids_a = build_device_identities(snap_a)
    assert ids_a[0].device_id == "u0" and ids_a[0].effective_selector == "0"

    # Project B has reversed mask ROCR_VISIBLE_DEVICES=1,0 and reversed inventory list order.
    snap_b = RuntimeSnapshot(
        allocation_ref="alloc-map",
        workspace=ws,
        devices=DeviceInfo(
            assigned=2,
            inventory_count=2,
            inventory_devices=list(reversed(inv)),
            visible=2,
            visibility_verified=True,
            visibility_hints={"ROCR_VISIBLE_DEVICES": ["1", "0"]},
            runtime_devices=[
                {"index": 0, "name": "MI325X", "arch": "gfx942"},
                {"index": 1, "name": "MI325X", "arch": "gfx942"},
            ],
        ),
    )
    ids_b = build_device_identities(snap_b)
    # Local ordinal 0 maps to inventory management_id 1 (u1), with launch_selector "1"!
    assert ids_b[0].device_id == "u1"
    assert ids_b[0].runtime_index == "0"
    assert ids_b[0].effective_selector == "1"

    with AllocationLeaseStore(tmp_path / "resources.db") as store:
        store.acquire(
            allocation_id="alloc-map",
            project_id="proj-a",
            run_id="r-a",
            attempt_id="a1",
            worker_generation=1,
            devices=[ids_a[0]],  # holds u0
        )
        res_b, lease_b = run_with_lease(
            runner=LocalProcessRunner(base_env={"ROCR_VISIBLE_DEVICES": "1,0"}),
            lease_store=store,
            request=ExecutionRequest(
                execution_id="exec-b",
                executable=sys.executable,
                arguments=[
                    "-c",
                    "import os; print(f\"{os.environ['ROCR_VISIBLE_DEVICES']}|{os.environ['HIP_VISIBLE_DEVICES']}\")",
                ],
                capture_stdout_for_parsing=True,
            ),
            allocation_id="alloc-map",
            project_id="proj-b",
            run_id="r-b",
            attempt_id="b1",
            worker_generation=1,
            devices=[ids_b[0]],  # acquires u1 with selector "1"
        )
        assert res_b.status == ExecutionStatus.SUCCEEDED
        # ROCR selects physical GPU 1, HIP renumbers it to local ordinal 0.
        assert (res_b.stdout_raw or "").strip() == "1|0"
        assert lease_b.state == LeaseState.RELEASED

    # Verify multi-GPU non-default selectors [2, 5] and reordered [1, 0].
    from mosaic.runner import build_subprocess_env

    env_25 = build_subprocess_env({}, gpu_ids=["2", "5"])
    assert env_25["ROCR_VISIBLE_DEVICES"] == "2,5"
    assert env_25["HIP_VISIBLE_DEVICES"] == "0,1"

    env_10 = build_subprocess_env({}, gpu_ids=["1", "0"])
    assert env_10["ROCR_VISIBLE_DEVICES"] == "1,0"
    assert env_10["HIP_VISIBLE_DEVICES"] == "0,1"


def test_device_aliases_block_uuid_and_serial_in_both_orders(tmp_path: Path) -> None:
    db_path = tmp_path / "resources.db"
    dual = DeviceIdentity(
        allocation_id="alloc-alias",
        device_id="u0",
        runtime_index="0",
        uuid="u0",
        asic_serial="s0",
        id_source="uuid",
    )
    serial_only = DeviceIdentity(
        allocation_id="alloc-alias",
        device_id="s0",
        runtime_index="0",
        uuid=None,
        asic_serial="s0",
        id_source="asic_serial",
    )
    with AllocationLeaseStore(db_path) as store:
        # Order 1: dual -> serial_only
        l1 = store.acquire(
            allocation_id="alloc-alias",
            project_id="p1",
            run_id="r1",
            attempt_id="a1",
            worker_generation=1,
            devices=[dual],
        )
        with pytest.raises(LeaseConflictError):
            store.acquire(
                allocation_id="alloc-alias",
                project_id="p2",
                run_id="r2",
                attempt_id="a1",
                worker_generation=1,
                devices=[serial_only],
            )
        store.release(l1.lease_id, worker_generation=1, cleaned_up=True)

        # Order 2: serial_only -> dual
        l2 = store.acquire(
            allocation_id="alloc-alias",
            project_id="p2",
            run_id="r2",
            attempt_id="a2",
            worker_generation=1,
            devices=[serial_only],
        )
        with pytest.raises(LeaseConflictError):
            store.acquire(
                allocation_id="alloc-alias",
                project_id="p1",
                run_id="r1",
                attempt_id="a2",
                worker_generation=1,
                devices=[dual],
            )
        store.release(l2.lease_id, worker_generation=1, cleaned_up=True)


def test_build_device_identities_rejects_failed_compute_verification(tmp_path: Path) -> None:
    ws = WorkspaceInfo(path=str(tmp_path), exists=True, writable=True)
    snap = RuntimeSnapshot(
        allocation_ref="alloc-c",
        workspace=ws,
        devices=DeviceInfo(
            assigned=2,
            inventory_count=2,
            inventory_devices=[
                {"management_id": 0, "uuid": "u0", "asic_serial": "s0", "arch": "gfx942"},
                {"management_id": 1, "uuid": "u1", "asic_serial": "s1", "arch": "gfx942"},
            ],
            visible=2,
            visibility_verified=True,
            verified_count=1,
            gpu_smoke="failed",
            verification_details=[
                {"index": 0, "status": "passed"},
                {"index": 1, "status": "failed", "error": "HIP OOM"},
            ],
            runtime_devices=[
                {"index": 0, "name": "MI325X", "arch": "gfx942"},
                {"index": 1, "name": "MI325X", "arch": "gfx942"},
            ],
        ),
    )
    with pytest.raises(LeaseOwnershipError, match="Compute verification failed"):
        build_device_identities(snap)


def test_pre_launch_failure_unwinds_lease_and_blocks_stale_generation(
    tmp_path: Path, monkeypatch
) -> None:
    res_db = tmp_path / "resources.db"
    ledger_db = tmp_path / "mosaic.db"
    devs = _make_identities("alloc-uw", 1)
    runner = LocalProcessRunner()
    marker = tmp_path / "child_ran"

    with AllocationLeaseStore(res_db) as store, RunLedger(ledger_db) as ledger:
        # 1. Missing run_id fails cleanly without leaving a lock.
        with pytest.raises(KeyError):
            run_with_lease(
                runner=runner,
                lease_store=store,
                ledger=ledger,
                request=ExecutionRequest(
                    execution_id="e-miss",
                    executable=sys.executable,
                    arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
                ),
                allocation_id="alloc-uw",
                project_id="p1",
                run_id="missing-run",
                attempt_id="a1",
                worker_generation=1,
                devices=devs,
            )
        assert store.list_active_leases("alloc-uw") == []
        assert not marker.exists()

        # 2. Failed ledger write after acquire unwinds reservation cleanly.
        ledger.create_run("r-uw")
        real_rec = ledger.record_lease_event

        def fail_first(**kwargs):
            raise RuntimeError("Simulated ledger write failure")

        monkeypatch.setattr(ledger, "record_lease_event", fail_first)
        with pytest.raises(RuntimeError, match="Simulated ledger write failure"):
            run_with_lease(
                runner=runner,
                lease_store=store,
                ledger=ledger,
                request=ExecutionRequest(
                    execution_id="e-fail",
                    executable=sys.executable,
                    arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
                ),
                allocation_id="alloc-uw",
                project_id="p1",
                run_id="r-uw",
                attempt_id="a1",
                worker_generation=1,
                devices=devs,
            )
        assert store.list_active_leases("alloc-uw") == []
        assert not marker.exists()
        monkeypatch.setattr(ledger, "record_lease_event", real_rec)

        # 3. Stale run generation is rejected before acquiring/launching.
        from mosaic.domain.states import RunState

        ledger.transition_run("r-uw", RunState.RUNNING)
        ledger.transition_run("r-uw", RunState.RECOVERING)
        r_gen2 = ledger.transition_run("r-uw", RunState.RUNNING)
        assert r_gen2.generation == 2

        with pytest.raises(LeaseOwnershipError, match="Stale worker_generation"):
            run_with_lease(
                runner=runner,
                lease_store=store,
                ledger=ledger,
                request=ExecutionRequest(
                    execution_id="e-stale",
                    executable=sys.executable,
                    arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
                ),
                allocation_id="alloc-uw",
                project_id="p1",
                run_id="r-uw",
                attempt_id="a2",
                worker_generation=1,
                devices=devs,
            )
        assert not marker.exists()
        assert store.list_active_leases("alloc-uw") == []


def test_ledger_terminal_lease_event_idempotent_and_distinct_leases_sum(tmp_path: Path) -> None:
    with RunLedger(tmp_path / "mosaic.db") as ledger:
        ledger.create_run("r-acct")
        kw = dict(
            run_id="r-acct",
            attempt_id="a1",
            lease_id="lease-1",
            allocation_id="alloc-1",
            event_type="lease_released",
            worker_generation=1,
            device_ids=["d0"],
            gpu_seconds=20.0,
        )
        ledger.record_lease_event(**kw)
        # Replaying identical terminal event is idempotent.
        ledger.record_lease_event(**kw)
        assert ledger.total_gpu_seconds("r-acct") == pytest.approx(20.0)

        # Conflicting terminal payload is rejected.
        with pytest.raises(ValueError, match="Conflicting terminal"):
            ledger.record_lease_event(**{**kw, "gpu_seconds": 99.0})

        # Distinct lease with the same charge IS counted.
        ledger.record_lease_event(**{**kw, "lease_id": "lease-2"})
        assert ledger.total_gpu_seconds("r-acct") == pytest.approx(40.0)


def test_sqlite_wait_excluded_from_ttl_and_live_heartbeat_renews_deadline(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "resources.db"
    devs = _make_identities("alloc-hb", 1)

    with AllocationLeaseStore(db_path) as store:
        # 1. Heartbeat without explicit TTL advances deadline using stored TTL.
        l1 = store.acquire(
            allocation_id="alloc-hb",
            project_id="p1",
            run_id="r1",
            attempt_id="a1",
            worker_generation=1,
            devices=devs,
            ttl_seconds=10.0,
            now_epoch=100.0,
        )
        hb = store.heartbeat(l1.lease_id, worker_generation=1, now_epoch=109.0)
        assert hb.expires_at_epoch == pytest.approx(119.0)
        assert store.check_stale_leases(now_epoch=111.0) == []
        store.release(l1.lease_id, worker_generation=1, cleaned_up=True, now_epoch=112.0)

        # 2. Time queued waiting on another SQLite writer lock does not burn TTL.
        locked = threading.Event()

        def hold_writer_briefly() -> None:
            holder = sqlite3.connect(str(db_path), isolation_level=None)
            holder.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(0.35)
            holder.execute("ROLLBACK")
            holder.close()

        t = threading.Thread(target=hold_writer_briefly)
        t.start()
        assert locked.wait(timeout=2.0)
        l2 = store.acquire(
            allocation_id="alloc-hb",
            project_id="p1",
            run_id="r2",
            attempt_id="a1",
            worker_generation=1,
            devices=devs,
            ttl_seconds=0.25,
        )
        t.join()
        assert store.check_stale_leases(now_epoch=time.time()) == []
        store.release(l2.lease_id, worker_generation=1, cleaned_up=True)

        # 3. Live job running longer than TTL stays renewed via background heartbeat thread.
        res, l3 = run_with_lease(
            runner=LocalProcessRunner(),
            lease_store=store,
            request=ExecutionRequest(
                execution_id="exec-hb",
                executable=sys.executable,
                arguments=["-c", "import time; time.sleep(0.45)"],
                resources=ResourceLimits(timeout_seconds=5.0),
            ),
            allocation_id="alloc-hb",
            project_id="p1",
            run_id="r3",
            attempt_id="a1",
            worker_generation=1,
            devices=devs,
            ttl_seconds=0.15,
        )
        assert res.status == ExecutionStatus.SUCCEEDED
        assert l3.state == LeaseState.RELEASED
        assert l3.heartbeat_epoch > l3.acquired_epoch


@pytest.mark.parametrize("state_mode", ["active", "quarantined"])
@pytest.mark.parametrize("order", ["serial_first", "uuid_first"])
def test_third_snapshot_alias_cannot_bypass_lock_or_quarantine(
    tmp_path: Path, state_mode: str, order: str
) -> None:
    db_path = tmp_path / "resources.db"
    serial_only = DeviceIdentity(
        allocation_id="alloc-3", device_id="s0", runtime_index="0",
        uuid=None, asic_serial="s0", id_source="asic_serial",
    )
    uuid_only = DeviceIdentity(
        allocation_id="alloc-3", device_id="u0", runtime_index="0",
        uuid="u0", asic_serial=None, id_source="uuid",
    )
    dual = DeviceIdentity(
        allocation_id="alloc-3", device_id="u0", runtime_index="0",
        uuid="u0", asic_serial="s0", id_source="uuid",
    )
    first, third = (serial_only, uuid_only) if order == "serial_first" else (uuid_only, serial_only)

    with AllocationLeaseStore(db_path) as store:
        la = store.acquire(
            allocation_id="alloc-3", project_id="A", run_id="rA", attempt_id="a1",
            worker_generation=1, devices=[first],
        )
        if state_mode == "quarantined":
            store.release(la.lease_id, worker_generation=1, cleaned_up=False, reason="unclean")

        # Rejected dual-ID request MUST still persist the connecting alias evidence.
        with pytest.raises(LeaseConflictError):
            store.acquire(
                allocation_id="alloc-3", project_id="B", run_id="rB", attempt_id="a1",
                worker_generation=1, devices=[dual],
            )
        # Third snapshot carrying only the alternate identifier must also be blocked.
        with pytest.raises(LeaseConflictError):
            store.acquire(
                allocation_id="alloc-3", project_id="C", run_id="rC", attempt_id="a1",
                worker_generation=1, devices=[third],
            )
        assert len(store.list_active_leases("alloc-3")) == (1 if state_mode == "active" else 0)
        assert len(store.list_quarantined_leases("alloc-3")) == (1 if state_mode == "quarantined" else 0)


def test_renewal_startup_failure_unwinds_and_ownership_checked_after_startup(
    tmp_path: Path, monkeypatch
) -> None:
    from mosaic.domain.states import RunState

    res_db = tmp_path / "resources.db"
    ledger_db = tmp_path / "mosaic.db"
    devs = _make_identities("alloc-rs", 1)
    runner = LocalProcessRunner()
    marker = tmp_path / "child_started"
    real_start = threading.Thread.start

    with AllocationLeaseStore(res_db) as store, RunLedger(ledger_db) as ledger:
        ledger.create_run("r-rs")

        # 1. Thread.start() failure unwinds ACTIVE lease and records lease_released.
        def fail_start(self: threading.Thread) -> None:
            if self._target and self._target.__name__ == "_renew_loop":
                raise RuntimeError("can't start new thread")
            real_start(self)

        monkeypatch.setattr(threading.Thread, "start", fail_start)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            run_with_lease(
                runner=runner, lease_store=store, ledger=ledger,
                request=ExecutionRequest(
                    execution_id="e1", executable=sys.executable,
                    arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
                ),
                allocation_id="alloc-rs", project_id="p1", run_id="r-rs",
                attempt_id="a1", worker_generation=1, devices=devs, ttl_seconds=1.0,
            )
        assert not marker.exists()
        assert store.list_active_leases("alloc-rs") == []
        assert any(e["event_type"] == "lease_released" for e in ledger.list_lease_events("r-rs"))

        # 2. Generation change during renewal startup is caught BEFORE launching child.
        ledger.transition_run("r-rs", RunState.RUNNING)

        def bump_gen_on_start(self: threading.Thread) -> None:
            if self._target and self._target.__name__ == "_renew_loop":
                ledger.transition_run("r-rs", RunState.RECOVERING)
                ledger.transition_run("r-rs", RunState.RUNNING)
            real_start(self)

        monkeypatch.setattr(threading.Thread, "start", bump_gen_on_start)
        with pytest.raises(LeaseOwnershipError, match="Stale worker_generation"):
            run_with_lease(
                runner=runner, lease_store=store, ledger=ledger,
                request=ExecutionRequest(
                    execution_id="e2", executable=sys.executable,
                    arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
                ),
                allocation_id="alloc-rs", project_id="p1", run_id="r-rs",
                attempt_id="a2", worker_generation=1, devices=devs, ttl_seconds=1.0,
            )
        assert not marker.exists()
        assert store.list_active_leases("alloc-rs") == []
        monkeypatch.setattr(threading.Thread, "start", real_start)


def test_heartbeat_retries_transient_error_and_surfaces_persistent_failure(
    tmp_path: Path, monkeypatch
) -> None:
    import sqlite3

    res_db = tmp_path / "resources.db"
    devs = _make_identities("alloc-hbr", 1)
    runner = LocalProcessRunner()

    real_hb = AllocationLeaseStore.heartbeat
    calls = 0

    def flaky_once(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("transient database is locked")
        return real_hb(self, *args, **kwargs)

    monkeypatch.setattr(AllocationLeaseStore, "heartbeat", flaky_once)
    with AllocationLeaseStore(res_db) as store:
        res_ok, l_ok = run_with_lease(
            runner=runner, lease_store=store,
            request=ExecutionRequest(
                execution_id="e-flaky", executable=sys.executable,
                arguments=["-c", "import time; time.sleep(0.35)"],
                resources=ResourceLimits(timeout_seconds=5.0),
            ),
            allocation_id="alloc-hbr", project_id="p1", run_id="r1",
            attempt_id="a1", worker_generation=1, devices=devs, ttl_seconds=0.12,
        )
        assert calls >= 2
        assert l_ok.heartbeat_epoch > l_ok.acquired_epoch
        assert res_ok.error is None

    # Persistent failure surfaces diagnostic in result.error.
    def always_fail(self, *args, **kwargs):
        raise sqlite3.OperationalError("persistent disk IO error")

    monkeypatch.setattr(AllocationLeaseStore, "heartbeat", always_fail)
    with AllocationLeaseStore(res_db) as store:
        res_bad, _ = run_with_lease(
            runner=runner, lease_store=store,
            request=ExecutionRequest(
                execution_id="e-perm", executable=sys.executable,
                arguments=["-c", "import time; time.sleep(0.45)"],
                resources=ResourceLimits(timeout_seconds=5.0),
            ),
            allocation_id="alloc-hbr", project_id="p1", run_id="r2",
            attempt_id="a1", worker_generation=1, devices=devs, ttl_seconds=0.12,
        )
        assert "heartbeat_persistent_failure" in (res_bad.error or "")


def test_inherited_rocr_hip_grant_composed_before_validation(tmp_path: Path) -> None:
    from mosaic.runner import build_subprocess_env

    # Inherited ROCR=1,2 + HIP=1 resolves to physical GPU 2 only; requesting selector 1 must fail.
    marker = tmp_path / "should_not_run"
    with pytest.raises(ValueError, match="exceed inherited effective device grant"):
        build_subprocess_env(
            {"ROCR_VISIBLE_DEVICES": "1,2", "HIP_VISIBLE_DEVICES": "1"},
            gpu_ids=["1"],
        )

    res_bad = LocalProcessRunner(
        base_env={"ROCR_VISIBLE_DEVICES": "1,2", "HIP_VISIBLE_DEVICES": "1"}
    ).run(
        ExecutionRequest(
            execution_id="exec-bad-grant",
            executable=sys.executable,
            arguments=["-c", f"open({str(marker)!r}, 'w').write('bad')"],
            resources=ResourceLimits(gpu_ids=["1"]),
        )
    )
    assert res_bad.status == ExecutionStatus.LAUNCH_FAILED
    assert res_bad.pid is None
    assert not marker.exists()

    # Inherited ROCR=2,5 with gpu_ids=["2","5"] and matching local HIP=0,1 override succeeds.
    env_ok = build_subprocess_env(
        {"ROCR_VISIBLE_DEVICES": "2,5"},
        gpu_ids=["2", "5"],
        overrides={"HIP_VISIBLE_DEVICES": "0,1"},
    )
    assert env_ok["ROCR_VISIBLE_DEVICES"] == "2,5"
    assert env_ok["HIP_VISIBLE_DEVICES"] == "0,1"


@pytest.mark.parametrize("state_mode", ["active", "quarantined"])
@pytest.mark.parametrize("order", ["serial_first", "uuid_first"])
def test_disjoint_ids_cannot_reuse_protected_selector(
    tmp_path: Path, state_mode: str, order: str
) -> None:
    db_path = tmp_path / "resources.db"
    serial_only = DeviceIdentity(
        allocation_id="alloc-sel", device_id="s0", runtime_index="0",
        launch_selector="0", uuid=None, asic_serial="s0", id_source="asic_serial",
    )
    uuid_only = DeviceIdentity(
        allocation_id="alloc-sel", device_id="u0", runtime_index="0",
        launch_selector="0", uuid="u0", asic_serial=None, id_source="uuid",
    )
    other_selector = DeviceIdentity(
        allocation_id="alloc-sel", device_id="u1", runtime_index="1",
        launch_selector="1", uuid="u1", asic_serial=None, id_source="uuid",
    )
    first, second = (serial_only, uuid_only) if order == "serial_first" else (uuid_only, serial_only)

    with AllocationLeaseStore(db_path) as store:
        la = store.acquire(
            allocation_id="alloc-sel", project_id="A", run_id="rA", attempt_id="a1",
            worker_generation=1, devices=[first],
        )
        if state_mode == "quarantined":
            store.release(la.lease_id, worker_generation=1, cleaned_up=False, reason="unclean")

    # Reopen store with NO intervening dual-ID snapshot: selector "0" must still be blocked.
    with AllocationLeaseStore(db_path) as store:
        with pytest.raises(LeaseConflictError, match="selector:0"):
            store.acquire(
                allocation_id="alloc-sel", project_id="B", run_id="rB", attempt_id="a1",
                worker_generation=1, devices=[second],
            )
        # Distinct selector "1" is allowed.
        lb = store.acquire(
            allocation_id="alloc-sel", project_id="B", run_id="rB", attempt_id="a2",
            worker_generation=1, devices=[other_selector],
        )
        store.release(lb.lease_id, worker_generation=1, cleaned_up=True)

        # Confirmed release frees selector "0" for reuse.
        if state_mode == "active":
            store.release(la.lease_id, worker_generation=1, cleaned_up=True)
            lc = store.acquire(
                allocation_id="alloc-sel", project_id="C", run_id="rC", attempt_id="a1",
                worker_generation=1, devices=[second],
            )
            assert lc.state == LeaseState.ACTIVE
            store.release(lc.lease_id, worker_generation=1, cleaned_up=True)


@pytest.mark.parametrize(
    ("inherited", "gpu_ids", "overrides"),
    [
        ({"HIP_VISIBLE_DEVICES": "0"}, [], {"HIP_VISIBLE_DEVICES": "1"}),
        ({"HIP_VISIBLE_DEVICES": "0"}, [], {"ROCR_VISIBLE_DEVICES": "2,1"}),
        ({"CUDA_VISIBLE_DEVICES": "1"}, ["1"], {}),
        ({"CUDA_VISIBLE_DEVICES": ""}, ["1"], {}),
        ({"GPU_DEVICE_ORDINAL": ""}, ["1"], {}),
        ({"HIP_VISIBLE_DEVICES": "7,1"}, ["2"], {}),
    ],
)
def test_mask_changes_cannot_expand_an_inherited_grant(
    inherited: dict[str, str], gpu_ids: list[str], overrides: dict[str, str]
) -> None:
    result = LocalProcessRunner(base_env={"ROCR_VISIBLE_DEVICES": "1,2", **inherited}).run(
        ExecutionRequest(
            execution_id="mask-conflict",
            executable=sys.executable,
            arguments=["-c", "print('unexpected launch')"],
            resources=ResourceLimits(gpu_ids=gpu_ids),
            env_overrides=overrides,
        )
    )
    assert result.status == ExecutionStatus.LAUNCH_FAILED
    assert result.pid is None


def test_override_only_compares_composed_selectors_after_all_changes() -> None:
    from mosaic.runner import build_subprocess_env

    source = {"ROCR_VISIBLE_DEVICES": "1,2", "HIP_VISIBLE_DEVICES": "1"}
    # The two edits together retain physical selector 2 in either insertion order.
    for overrides in (
        {"HIP_VISIBLE_DEVICES": "0", "ROCR_VISIBLE_DEVICES": "2"},
        {"ROCR_VISIBLE_DEVICES": "2", "HIP_VISIBLE_DEVICES": "0"},
    ):
        assert build_subprocess_env(source, overrides=overrides) == overrides

    fallback = {"ROCR_VISIBLE_DEVICES": "1,2", "CUDA_VISIBLE_DEVICES": "1"}
    env = build_subprocess_env(fallback, gpu_ids=["2"])
    assert env["ROCR_VISIBLE_DEVICES"] == "2"
    assert env["HIP_VISIBLE_DEVICES"] == "0"


@pytest.mark.parametrize("first_source", ["uuid", "asic_serial"])
def test_restored_dual_identity_after_disjoint_snapshots(
    tmp_path: Path, first_source: str
) -> None:
    uuid = DeviceIdentity(
        allocation_id="a", device_id="u", runtime_index="0", uuid="u", id_source="uuid"
    )
    serial = DeviceIdentity(
        allocation_id="a", device_id="s", runtime_index="0", asic_serial="s", id_source="asic_serial"
    )
    dual = uuid.model_copy(update={"asic_serial": "s"})
    first, second = (uuid, serial) if first_source == "uuid" else (serial, uuid)

    with AllocationLeaseStore(tmp_path / "resources.db") as store:
        def acquire(device: DeviceIdentity, attempt: str):
            return store.acquire(
                allocation_id="a", project_id="p", run_id="r",
                attempt_id=attempt, worker_generation=1, devices=[device],
            )

        old = acquire(first, "old")
        with pytest.raises(LeaseConflictError):
            acquire(second, "busy")
        store.release(old.lease_id, worker_generation=1, cleaned_up=True)
        retry = acquire(second, "retry")
        store.release(retry.lease_id, worker_generation=1, cleaned_up=True)

        restored = acquire(dual, "restored")
        # Stable aliases still block access if a later probe changes its selector.
        with pytest.raises(LeaseConflictError):
            acquire(first.model_copy(update={"launch_selector": "1"}), "conflict")
        store.release(restored.lease_id, worker_generation=1, cleaned_up=True)

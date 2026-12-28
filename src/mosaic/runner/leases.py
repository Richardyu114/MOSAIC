"""Allocation-scoped GPU leases and GPU-second accounting (In-Container Mode).

Uses a local SQLite resource store (`resources.db`) shared across projects within
the same container allocation. Never holds a SQLite transaction during subprocess
execution, never allocates partial device sets, never double-bills on duplicate
release, and quarantines devices whenever cleanup cannot be confirmed.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from mosaic.runner.local import LocalProcessRunner
from mosaic.runner.models import ExecutionRequest, ExecutionResult

if TYPE_CHECKING:
    from mosaic.ledger.db import RunLedger
    from mosaic.runtime.capabilities import RuntimeSnapshot


def _utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


class LeaseState(StrEnum):
    ACTIVE = "active"
    RELEASED = "released"
    QUARANTINED = "quarantined"


class LeaseConflictError(RuntimeError):
    """Raised when one or more requested devices are already active or quarantined."""


class LeaseOwnershipError(RuntimeError):
    """Raised when device identity or worker lease ownership cannot be confirmed."""


class DeviceIdentity(BaseModel):
    schema_version: Literal[1] = 1
    allocation_id: str = Field(min_length=1)
    device_id: str = Field(min_length=1)
    runtime_index: str = Field(min_length=1)
    arch: str | None = None
    id_source: Literal["uuid", "asic_serial"]


class LeaseRecord(BaseModel):
    schema_version: Literal[1] = 1
    lease_id: str
    allocation_id: str
    project_id: str
    run_id: str
    attempt_id: str
    worker_generation: int
    device_ids: list[str]
    runtime_indices: list[str]
    state: LeaseState
    acquired_at: str
    acquired_epoch: float
    heartbeat_at: str
    heartbeat_epoch: float
    expires_at_epoch: float | None = None
    released_at: str | None = None
    released_epoch: float | None = None
    gpu_seconds: float = 0.0
    release_reason: str | None = None


def build_device_identities(
    snapshot: RuntimeSnapshot,
    *,
    allocation_id: str | None = None,
) -> list[DeviceIdentity]:
    """Derive stable, verified device identities from a `RuntimeSnapshot`.

    Refuses unverified visibility, allocation mismatches where the subset cannot
    be mapped, or inventory entries lacking a stable UUID/ASIC serial.
    """
    d = snapshot.devices
    alloc = allocation_id or snapshot.allocation_ref
    if not alloc or alloc == "unknown":
        raise LeaseOwnershipError(
            "Allocation ID is unknown; provide an explicit allocation_id for lease scoping."
        )
    if not d.visibility_verified or d.visible is None or not d.runtime_devices:
        raise LeaseOwnershipError(
            "Cannot build lease device identities: runtime GPU visibility is unverified."
        )
    if d.assigned is not None and d.assigned < d.visible:
        raise LeaseOwnershipError(
            f"Allocation mismatch (assigned={d.assigned} < runtime_visible={d.visible}); "
            "cannot determine which devices belong to this grant."
        )
    if len(d.inventory_devices) != len(d.runtime_devices):
        raise LeaseOwnershipError(
            f"Cannot map runtime devices ({len(d.runtime_devices)}) to management inventory "
            f"({len(d.inventory_devices)}) unambiguously."
        )
    if len(d.visibility_hints) > 1:
        raise LeaseOwnershipError(
            f"Multiple visibility masks set ({', '.join(sorted(d.visibility_hints))}); "
            "refusing ambiguous inventory-to-runtime device mapping."
        )
    # If a single visibility mask is set, honour it only when it explicitly selects
    # valid integer indices into inventory_devices (or matches full order).
    identities: list[DeviceIdentity] = []
    if d.visibility_hints:
        mask_key, mask_vals = next(iter(d.visibility_hints.items()))
        if len(mask_vals) != len(d.runtime_devices):
            raise LeaseOwnershipError(
                f"Visibility mask {mask_key} length ({len(mask_vals)}) does not match "
                f"runtime device count ({len(d.runtime_devices)})."
            )
        mapped_inv = []
        for tok in mask_vals:
            if not tok.isdigit():
                raise LeaseOwnershipError(
                    f"Non-numeric token {tok!r} in {mask_key}; cannot map to inventory unambiguously."
                )
            idx = int(tok)
            if idx < 0 or idx >= len(d.inventory_devices):
                raise LeaseOwnershipError(
                    f"Visibility mask index {idx} out of range for inventory ({len(d.inventory_devices)})."
                )
            mapped_inv.append(d.inventory_devices[idx])
    else:
        mapped_inv = d.inventory_devices

    for rt_dev, inv_dev in zip(d.runtime_devices, mapped_inv, strict=True):
        rt_idx = str(rt_dev.get("index"))
        uuid_val = inv_dev.get("uuid")
        serial_val = inv_dev.get("asic_serial")
        if uuid_val:
            device_id = str(uuid_val)
            id_source: Literal["uuid", "asic_serial"] = "uuid"
        elif serial_val:
            device_id = str(serial_val)
            id_source = "asic_serial"
        else:
            raise LeaseOwnershipError(
                f"Device at runtime index {rt_idx} lacks a stable UUID or ASIC serial."
            )
        identities.append(
            DeviceIdentity(
                allocation_id=alloc,
                device_id=device_id,
                runtime_index=rt_idx,
                arch=rt_dev.get("arch") or inv_dev.get("arch"),
                id_source=id_source,
            )
        )
    return identities


LEASE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS leases (
    lease_id TEXT PRIMARY KEY,
    allocation_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    worker_generation INTEGER NOT NULL,
    device_ids_json TEXT NOT NULL,
    runtime_indices_json TEXT NOT NULL,
    state TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    acquired_epoch REAL NOT NULL,
    heartbeat_at TEXT NOT NULL,
    heartbeat_epoch REAL NOT NULL,
    expires_at_epoch REAL,
    released_at TEXT,
    released_epoch REAL,
    gpu_seconds REAL NOT NULL DEFAULT 0.0,
    release_reason TEXT
);

CREATE TABLE IF NOT EXISTS device_locks (
    allocation_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY (allocation_id, device_id),
    FOREIGN KEY (lease_id) REFERENCES leases(lease_id)
);
"""


def _row_to_lease(row: sqlite3.Row) -> LeaseRecord:
    return LeaseRecord(
        lease_id=row["lease_id"],
        allocation_id=row["allocation_id"],
        project_id=row["project_id"],
        run_id=row["run_id"],
        attempt_id=row["attempt_id"],
        worker_generation=int(row["worker_generation"]),
        device_ids=json.loads(row["device_ids_json"]),
        runtime_indices=json.loads(row["runtime_indices_json"]),
        state=LeaseState(row["state"]),
        acquired_at=row["acquired_at"],
        acquired_epoch=float(row["acquired_epoch"]),
        heartbeat_at=row["heartbeat_at"],
        heartbeat_epoch=float(row["heartbeat_epoch"]),
        expires_at_epoch=(
            float(row["expires_at_epoch"]) if row["expires_at_epoch"] is not None else None
        ),
        released_at=row["released_at"],
        released_epoch=(
            float(row["released_epoch"]) if row["released_epoch"] is not None else None
        ),
        gpu_seconds=float(row["gpu_seconds"]),
        release_reason=row["release_reason"],
    )


class AllocationLeaseStore:
    """SQLite-backed atomic GPU lease store shared within one container allocation."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA busy_timeout = 5000;")
        self._conn.executescript(LEASE_SCHEMA_SQL)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> AllocationLeaseStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def acquire(
        self,
        *,
        allocation_id: str,
        project_id: str,
        run_id: str,
        attempt_id: str,
        worker_generation: int,
        devices: list[DeviceIdentity],
        lease_id: str | None = None,
        ttl_seconds: float | None = None,
        now_epoch: float | None = None,
    ) -> LeaseRecord:
        if not devices:
            raise ValueError("Cannot acquire an empty device lease.")
        for dev in devices:
            if dev.allocation_id != allocation_id:
                raise LeaseOwnershipError(
                    f"Device {dev.device_id} belongs to allocation '{dev.allocation_id}', "
                    f"not '{allocation_id}'."
                )

        device_ids = [d.device_id for d in devices]
        if len(set(device_ids)) != len(device_ids):
            raise ValueError("Duplicate device IDs in lease request.")
        runtime_indices = [d.runtime_index for d in devices]
        lid = lease_id or f"lease-{uuid.uuid4().hex[:12]}"
        now = time.time() if now_epoch is None else now_epoch
        now_iso = _utc_iso(now)
        expires = (now + ttl_seconds) if ttl_seconds is not None else None

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            placeholders = ",".join("?" for _ in device_ids)
            conflicts = self._conn.execute(
                f"""
                SELECT device_id, lease_id, state
                FROM device_locks
                WHERE allocation_id = ? AND device_id IN ({placeholders})
                """,
                [allocation_id, *device_ids],
            ).fetchall()
            if conflicts:
                summary = ", ".join(
                    f"{r['device_id']}({r['state']}:{r['lease_id']})" for r in conflicts
                )
                raise LeaseConflictError(
                    f"Cannot acquire full device set [{', '.join(device_ids)}]; "
                    f"conflicts: {summary}"
                )

            self._conn.execute(
                """
                INSERT INTO leases (
                    lease_id, allocation_id, project_id, run_id, attempt_id,
                    worker_generation, device_ids_json, runtime_indices_json, state,
                    acquired_at, acquired_epoch, heartbeat_at, heartbeat_epoch,
                    expires_at_epoch, gpu_seconds
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0)
                """,
                (
                    lid,
                    allocation_id,
                    project_id,
                    run_id,
                    attempt_id,
                    worker_generation,
                    json.dumps(device_ids),
                    json.dumps(runtime_indices),
                    LeaseState.ACTIVE.value,
                    now_iso,
                    now,
                    now_iso,
                    now,
                    expires,
                ),
            )
            for dev_id in device_ids:
                self._conn.execute(
                    """
                    INSERT INTO device_locks (allocation_id, device_id, lease_id, state)
                    VALUES (?, ?, ?, ?)
                    """,
                    (allocation_id, dev_id, lid, LeaseState.ACTIVE.value),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_lease(lid)

    def get_lease(self, lease_id: str) -> LeaseRecord:
        row = self._conn.execute(
            "SELECT * FROM leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Lease not found: {lease_id}")
        return _row_to_lease(row)

    def list_active_leases(self, allocation_id: str | None = None) -> list[LeaseRecord]:
        if allocation_id is None:
            rows = self._conn.execute(
                "SELECT * FROM leases WHERE state = ? ORDER BY acquired_epoch ASC",
                (LeaseState.ACTIVE.value,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM leases
                WHERE state = ? AND allocation_id = ?
                ORDER BY acquired_epoch ASC
                """,
                (LeaseState.ACTIVE.value, allocation_id),
            ).fetchall()
        return [_row_to_lease(r) for r in rows]

    def list_quarantined_leases(self, allocation_id: str | None = None) -> list[LeaseRecord]:
        if allocation_id is None:
            rows = self._conn.execute(
                "SELECT * FROM leases WHERE state = ? ORDER BY acquired_epoch ASC",
                (LeaseState.QUARANTINED.value,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM leases
                WHERE state = ? AND allocation_id = ?
                ORDER BY acquired_epoch ASC
                """,
                (LeaseState.QUARANTINED.value, allocation_id),
            ).fetchall()
        return [_row_to_lease(r) for r in rows]

    def check_stale_leases(self, *, now_epoch: float | None = None) -> list[LeaseRecord]:
        """Return ACTIVE leases past their heartbeat deadline for inspection.

        Never automatically steals or releases devices on heartbeat timeout.
        """
        now = time.time() if now_epoch is None else now_epoch
        rows = self._conn.execute(
            """
            SELECT * FROM leases
            WHERE state = ? AND expires_at_epoch IS NOT NULL AND expires_at_epoch <= ?
            ORDER BY expires_at_epoch ASC
            """,
            (LeaseState.ACTIVE.value, now),
        ).fetchall()
        return [_row_to_lease(r) for r in rows]

    def heartbeat(
        self,
        lease_id: str,
        *,
        worker_generation: int,
        ttl_seconds: float | None = None,
        now_epoch: float | None = None,
    ) -> LeaseRecord:
        now = time.time() if now_epoch is None else now_epoch
        now_iso = _utc_iso(now)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT state, worker_generation, expires_at_epoch FROM leases WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Lease not found: {lease_id}")
            if int(row["worker_generation"]) != worker_generation:
                raise LeaseOwnershipError(
                    f"Stale worker_generation for lease {lease_id}: "
                    f"expected {row['worker_generation']}, got {worker_generation}."
                )
            if LeaseState(row["state"]) != LeaseState.ACTIVE:
                raise LeaseOwnershipError(
                    f"Cannot heartbeat lease {lease_id} in state {row['state']}."
                )
            expires = (
                now + ttl_seconds
                if ttl_seconds is not None
                else row["expires_at_epoch"]
            )
            self._conn.execute(
                """
                UPDATE leases
                SET heartbeat_at = ?, heartbeat_epoch = ?, expires_at_epoch = ?
                WHERE lease_id = ?
                """,
                (now_iso, now, expires, lease_id),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_lease(lease_id)

    def release(
        self,
        lease_id: str,
        *,
        worker_generation: int,
        cleaned_up: bool,
        reason: str | None = None,
        now_epoch: float | None = None,
    ) -> LeaseRecord:
        """Release a lease after confirmed cleanup, or quarantine devices if unconfirmed.

        Idempotent for an already-released lease with matching worker_generation:
        never double-counts `gpu_seconds`.
        """
        now = time.time() if now_epoch is None else now_epoch
        now_iso = _utc_iso(now)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT * FROM leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Lease not found: {lease_id}")
            if int(row["worker_generation"]) != worker_generation:
                raise LeaseOwnershipError(
                    f"Stale worker_generation for lease {lease_id}: "
                    f"expected {row['worker_generation']}, got {worker_generation}."
                )

            current_state = LeaseState(row["state"])
            if current_state == LeaseState.RELEASED:
                self._conn.execute("COMMIT")
                return _row_to_lease(row)
            if current_state == LeaseState.QUARANTINED:
                if not cleaned_up:
                    self._conn.execute("COMMIT")
                    return _row_to_lease(row)
                raise LeaseOwnershipError(
                    f"Lease {lease_id} is quarantined; explicit reconciliation is required before release."
                )

            device_ids = json.loads(row["device_ids_json"])
            held_seconds = max(0.0, now - float(row["acquired_epoch"]))
            gpu_seconds = held_seconds * len(device_ids)

            if not cleaned_up:
                self._conn.execute(
                    """
                    UPDATE leases
                    SET state = ?, released_at = ?, released_epoch = ?,
                        gpu_seconds = ?, release_reason = ?
                    WHERE lease_id = ?
                    """,
                    (
                        LeaseState.QUARANTINED.value,
                        now_iso,
                        now,
                        gpu_seconds,
                        reason or "cleanup_unconfirmed",
                        lease_id,
                    ),
                )
                self._conn.execute(
                    "UPDATE device_locks SET state = ? WHERE lease_id = ?",
                    (LeaseState.QUARANTINED.value, lease_id),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE leases
                    SET state = ?, released_at = ?, released_epoch = ?,
                        gpu_seconds = ?, release_reason = ?
                    WHERE lease_id = ?
                    """,
                    (
                        LeaseState.RELEASED.value,
                        now_iso,
                        now,
                        gpu_seconds,
                        reason or "released",
                        lease_id,
                    ),
                )
                self._conn.execute("DELETE FROM device_locks WHERE lease_id = ?", (lease_id,))
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_lease(lease_id)


def run_with_lease(
    *,
    runner: LocalProcessRunner,
    lease_store: AllocationLeaseStore,
    request: ExecutionRequest,
    allocation_id: str,
    project_id: str,
    run_id: str,
    attempt_id: str,
    worker_generation: int,
    devices: list[DeviceIdentity],
    ledger: RunLedger | None = None,
    ttl_seconds: float | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[ExecutionResult, LeaseRecord]:
    """Acquire a full GPU lease, execute outside any SQLite transaction, and release/quarantine."""
    lease = lease_store.acquire(
        allocation_id=allocation_id,
        project_id=project_id,
        run_id=run_id,
        attempt_id=attempt_id,
        worker_generation=worker_generation,
        devices=devices,
        ttl_seconds=ttl_seconds,
    )
    if ledger is not None:
        ledger.record_lease_event(
            run_id=run_id,
            attempt_id=attempt_id,
            lease_id=lease.lease_id,
            allocation_id=allocation_id,
            event_type="lease_acquired",
            worker_generation=worker_generation,
            device_ids=lease.device_ids,
            gpu_seconds=0.0,
        )

    scoped_request = request.model_copy(
        update={
            "resources": request.resources.model_copy(
                update={"gpu_ids": list(lease.runtime_indices)}
            )
        }
    )

    result: ExecutionResult | None = None
    try:
        result = runner.run(scoped_request, cancel_event=cancel_event)
    except BaseException as exc:
        final_lease = lease_store.release(
            lease.lease_id,
            worker_generation=worker_generation,
            cleaned_up=False,
            reason=f"exception:{type(exc).__name__}",
        )
        if ledger is not None:
            ledger.record_lease_event(
                run_id=run_id,
                attempt_id=attempt_id,
                lease_id=lease.lease_id,
                allocation_id=allocation_id,
                event_type="lease_quarantined",
                worker_generation=worker_generation,
                device_ids=final_lease.device_ids,
                gpu_seconds=final_lease.gpu_seconds,
                reason=final_lease.release_reason,
            )
        raise

    reason = (
        result.status.value
        if result.cleaned_up
        else f"cleanup_unconfirmed:{result.status.value}"
    )
    final_lease = lease_store.release(
        lease.lease_id,
        worker_generation=worker_generation,
        cleaned_up=result.cleaned_up,
        reason=reason,
    )
    if ledger is not None:
        event_type = (
            "lease_released"
            if final_lease.state == LeaseState.RELEASED
            else "lease_quarantined"
        )
        ledger.record_lease_event(
            run_id=run_id,
            attempt_id=attempt_id,
            lease_id=lease.lease_id,
            allocation_id=allocation_id,
            event_type=event_type,
            worker_generation=worker_generation,
            device_ids=final_lease.device_ids,
            gpu_seconds=final_lease.gpu_seconds,
            reason=final_lease.release_reason,
        )
    return result, final_lease

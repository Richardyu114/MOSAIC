"""Allocation-scoped GPU leases and GPU-second accounting (In-Container Mode).

Uses a local SQLite resource store (`resources.db`) shared across projects within
the same container allocation. Never holds a SQLite transaction during subprocess
execution, keeps stable identities and aliases consistent, enforces compute
verification eligibility, unwinds failed pre-launch reservations, renews active
heartbeats, never double-bills terminal events, and quarantines devices whenever
cleanup cannot be confirmed.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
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
    launch_selector: str | None = None
    uuid: str | None = None
    asic_serial: str | None = None
    arch: str | None = None
    id_source: Literal["uuid", "asic_serial"]

    @property
    def effective_selector(self) -> str:
        return self.launch_selector if self.launch_selector is not None else self.runtime_index

    def aliases(self) -> list[str]:
        keys: list[str] = []
        if self.uuid:
            keys.append(f"uuid:{self.uuid}")
        if self.asic_serial:
            keys.append(f"serial:{self.asic_serial}")
        if not keys:
            prefix = "uuid" if self.id_source == "uuid" else "serial"
            keys.append(f"{prefix}:{self.device_id}")
        return keys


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
    ttl_seconds: float | None = None
    expires_at_epoch: float | None = None
    released_at: str | None = None
    released_epoch: float | None = None
    gpu_seconds: float = 0.0
    release_reason: str | None = None


def build_device_identities(
    snapshot: RuntimeSnapshot,
    *,
    allocation_id: str | None = None,
    require_compute: bool = False,
) -> list[DeviceIdentity]:
    """Derive stable, verified device identities and launch selectors from a `RuntimeSnapshot`.

    Distinguishes stable identity (`device_id` + `uuid`/`asic_serial` aliases),
    local ordinal (`runtime_index`), and the launch selector (`launch_selector`)
    passed to `HIP_VISIBLE_DEVICES`/`ROCR_VISIBLE_DEVICES`.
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

    must_verify_compute = require_compute or d.gpu_smoke in {"passed", "failed"}
    if must_verify_compute:
        if d.gpu_smoke != "passed" or d.verified_count is None or d.verified_count < d.visible:
            raise LeaseOwnershipError(
                f"Compute verification failed or incomplete "
                f"(gpu_smoke={d.gpu_smoke}, verified_count={d.verified_count}, visible={d.visible})."
            )
        failed_indices = [
            str(entry.get("index"))
            for entry in d.verification_details
            if isinstance(entry, dict) and entry.get("status") != "passed"
        ]
        if failed_indices:
            raise LeaseOwnershipError(
                f"Compute verification failed on device indices: {', '.join(failed_indices)}."
            )

    if len(d.visibility_hints) > 1:
        raise LeaseOwnershipError(
            f"Multiple visibility masks set ({', '.join(sorted(d.visibility_hints))}); "
            "refusing ambiguous inventory-to-runtime device mapping."
        )

    inv_by_id: dict[int, dict] = {}
    for pos, inv in enumerate(d.inventory_devices):
        mid = inv.get("management_id")
        if isinstance(mid, int):
            inv_by_id[mid] = inv
        elif isinstance(mid, str) and mid.isdigit():
            inv_by_id[int(mid)] = inv
        else:
            inv_by_id[pos] = inv

    identities: list[DeviceIdentity] = []
    if d.visibility_hints:
        mask_key, mask_vals = next(iter(d.visibility_hints.items()))
        if len(mask_vals) != len(d.runtime_devices):
            raise LeaseOwnershipError(
                f"Visibility mask {mask_key} length ({len(mask_vals)}) does not match "
                f"runtime device count ({len(d.runtime_devices)})."
            )
        mapped_pairs: list[tuple[dict, dict, str]] = []
        for rt_dev, tok in zip(d.runtime_devices, mask_vals, strict=True):
            if not tok.isdigit():
                raise LeaseOwnershipError(
                    f"Non-numeric token {tok!r} in {mask_key}; cannot map to inventory unambiguously."
                )
            idx = int(tok)
            if idx not in inv_by_id:
                raise LeaseOwnershipError(
                    f"Visibility mask index {idx} not found in management inventory."
                )
            mapped_pairs.append((rt_dev, inv_by_id[idx], tok))
    else:
        if len(d.inventory_devices) != len(d.runtime_devices):
            raise LeaseOwnershipError(
                f"Cannot map runtime devices ({len(d.runtime_devices)}) to management inventory "
                f"({len(d.inventory_devices)}) unambiguously."
            )
        sorted_ids = sorted(inv_by_id.keys())
        mapped_pairs = [
            (rt_dev, inv_by_id[mid], str(mid))
            for rt_dev, mid in zip(d.runtime_devices, sorted_ids, strict=True)
        ]

    for rt_dev, inv_dev, selector in mapped_pairs:
        rt_idx = str(rt_dev.get("index"))
        uuid_val = str(inv_dev["uuid"]) if inv_dev.get("uuid") else None
        serial_val = str(inv_dev["asic_serial"]) if inv_dev.get("asic_serial") else None
        if uuid_val:
            device_id = uuid_val
            id_source: Literal["uuid", "asic_serial"] = "uuid"
        elif serial_val:
            device_id = serial_val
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
                launch_selector=selector,
                uuid=uuid_val,
                asic_serial=serial_val,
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
    ttl_seconds REAL,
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

CREATE TABLE IF NOT EXISTS device_aliases (
    allocation_id TEXT NOT NULL,
    alias_key TEXT NOT NULL,
    canonical_device_id TEXT NOT NULL,
    PRIMARY KEY (allocation_id, alias_key)
);

CREATE TABLE IF NOT EXISTS selector_locks (
    allocation_id TEXT NOT NULL,
    launch_selector TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    state TEXT NOT NULL,
    PRIMARY KEY (allocation_id, launch_selector),
    FOREIGN KEY (lease_id) REFERENCES leases(lease_id)
);
"""


def _row_to_lease(row: sqlite3.Row) -> LeaseRecord:
    keys = row.keys()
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
        ttl_seconds=(
            float(row["ttl_seconds"])
            if "ttl_seconds" in keys and row["ttl_seconds"] is not None
            else None
        ),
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
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(leases)").fetchall()
        }
        if "ttl_seconds" not in cols:
            self._conn.execute("ALTER TABLE leases ADD COLUMN ttl_seconds REAL")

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

        lid = lease_id or f"lease-{uuid.uuid4().hex[:12]}"
        runtime_indices = [d.effective_selector for d in devices]

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            # Remember only observed pairs. A lone ID is still protected by
            # device_locks, but must not become a permanent competing identity
            # if a later snapshot supplies both IDs after a clean release.
            canonical_ids: list[str] = []
            for dev in devices:
                aliases = dev.aliases()
                slots = ",".join("?" for _ in aliases)
                observed_ids = [alias.partition(":")[2] for alias in aliases]
                matches = self._conn.execute(
                    f"""
                    SELECT canonical_device_id FROM device_aliases
                    WHERE allocation_id = ? AND alias_key IN ({slots})
                    UNION
                    SELECT device_id FROM device_locks
                    WHERE allocation_id = ? AND device_id IN ({slots})
                    """,
                    [allocation_id, *aliases, allocation_id, *observed_ids],
                ).fetchall()
                if len(matches) > 1:
                    raise LeaseOwnershipError(f"Conflicting device aliases for {aliases}.")
                canonical = matches[0]["canonical_device_id"] if matches else dev.device_id
                canonical_ids.append(canonical)
                if len(aliases) > 1:
                    self._conn.executemany(
                        """
                        INSERT OR IGNORE INTO device_aliases
                            (allocation_id, alias_key, canonical_device_id)
                        VALUES (?, ?, ?)
                        """,
                        [(allocation_id, alias, canonical) for alias in aliases],
                    )

            if len(set(canonical_ids)) != len(canonical_ids):
                raise ValueError("Duplicate device identities in lease request.")

            placeholders = ",".join("?" for _ in canonical_ids)
            conflicts = self._conn.execute(
                f"""
                SELECT device_id, lease_id, state
                FROM device_locks
                WHERE allocation_id = ? AND device_id IN ({placeholders})
                """,
                [allocation_id, *canonical_ids],
            ).fetchall()
            sel_placeholders = ",".join("?" for _ in runtime_indices)
            sel_conflicts = self._conn.execute(
                f"""
                SELECT launch_selector, lease_id, state
                FROM selector_locks
                WHERE allocation_id = ? AND launch_selector IN ({sel_placeholders})
                """,
                [allocation_id, *runtime_indices],
            ).fetchall()
            if conflicts or sel_conflicts:
                # Commit the observed pairs. No leases or locks have been written.
                self._conn.execute("COMMIT")
                parts = [
                    f"{r['device_id']}({r['state']}:{r['lease_id']})" for r in conflicts
                ] + [
                    f"selector:{r['launch_selector']}({r['state']}:{r['lease_id']})"
                    for r in sel_conflicts
                ]
                raise LeaseConflictError(
                    f"Cannot acquire full device set [{', '.join(canonical_ids)}]; "
                    f"conflicts: {', '.join(parts)}"
                )

            # Sample timestamp AFTER acquiring SQLite lock and passing conflict checks,
            # so time queued on SQLite never consumes TTL or GPU budget.
            now = time.time() if now_epoch is None else now_epoch
            now_iso = _utc_iso(now)
            expires = (now + ttl_seconds) if ttl_seconds is not None else None

            self._conn.execute(
                """
                INSERT INTO leases (
                    lease_id, allocation_id, project_id, run_id, attempt_id,
                    worker_generation, device_ids_json, runtime_indices_json, state,
                    acquired_at, acquired_epoch, heartbeat_at, heartbeat_epoch,
                    ttl_seconds, expires_at_epoch, gpu_seconds
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0)
                """,
                (
                    lid,
                    allocation_id,
                    project_id,
                    run_id,
                    attempt_id,
                    worker_generation,
                    json.dumps(canonical_ids),
                    json.dumps(runtime_indices),
                    LeaseState.ACTIVE.value,
                    now_iso,
                    now,
                    now_iso,
                    now,
                    ttl_seconds,
                    expires,
                ),
            )
            for dev_id in canonical_ids:
                self._conn.execute(
                    """
                    INSERT INTO device_locks (allocation_id, device_id, lease_id, state)
                    VALUES (?, ?, ?, ?)
                    """,
                    (allocation_id, dev_id, lid, LeaseState.ACTIVE.value),
                )
            for sel in runtime_indices:
                self._conn.execute(
                    """
                    INSERT INTO selector_locks (allocation_id, launch_selector, lease_id, state)
                    VALUES (?, ?, ?, ?)
                    """,
                    (allocation_id, sel, lid, LeaseState.ACTIVE.value),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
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

    def list_active_leases_for_run(
        self,
        project_id: str,
        run_id: str,
    ) -> list[LeaseRecord]:
        rows = self._conn.execute(
            """
            SELECT * FROM leases
            WHERE state = ? AND project_id = ? AND run_id = ?
            ORDER BY acquired_epoch ASC
            """,
            (LeaseState.ACTIVE.value, project_id, run_id),
        ).fetchall()
        return [_row_to_lease(r) for r in rows]

    def list_terminal_leases_for_run(
        self,
        project_id: str,
        run_id: str,
        *,
        allocation_id: str | None = None,
    ) -> list[LeaseRecord]:
        if allocation_id is None:
            rows = self._conn.execute(
                """
                SELECT * FROM leases
                WHERE project_id = ? AND run_id = ? AND state IN (?, ?)
                ORDER BY acquired_epoch ASC
                """,
                (
                    project_id,
                    run_id,
                    LeaseState.RELEASED.value,
                    LeaseState.QUARANTINED.value,
                ),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT * FROM leases
                WHERE project_id = ? AND run_id = ? AND allocation_id = ?
                  AND state IN (?, ?)
                ORDER BY acquired_epoch ASC
                """,
                (
                    project_id,
                    run_id,
                    allocation_id,
                    LeaseState.RELEASED.value,
                    LeaseState.QUARANTINED.value,
                ),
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
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT state, worker_generation, ttl_seconds, expires_at_epoch FROM leases WHERE lease_id = ?",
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
            now = time.time() if now_epoch is None else now_epoch
            now_iso = _utc_iso(now)
            effective_ttl = (
                ttl_seconds
                if ttl_seconds is not None
                else (float(row["ttl_seconds"]) if row["ttl_seconds"] is not None else None)
            )
            expires = (
                now + effective_ttl
                if effective_ttl is not None
                else row["expires_at_epoch"]
            )
            self._conn.execute(
                """
                UPDATE leases
                SET heartbeat_at = ?, heartbeat_epoch = ?, ttl_seconds = ?, expires_at_epoch = ?
                WHERE lease_id = ?
                """,
                (now_iso, now, effective_ttl, expires, lease_id),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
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

            now = time.time() if now_epoch is None else now_epoch
            now_iso = _utc_iso(now)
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
                self._conn.execute(
                    "UPDATE selector_locks SET state = ? WHERE lease_id = ?",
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
                self._conn.execute("DELETE FROM selector_locks WHERE lease_id = ?", (lease_id,))
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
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
    before_launch: Callable[[], None] | None = None,
) -> tuple[ExecutionResult, LeaseRecord]:
    """Acquire a full GPU lease, validate ownership, renew heartbeat, execute, and release."""
    # Pre-validate run existence and current generation BEFORE acquiring any device lock.
    if ledger is not None:
        run = ledger.get_run(run_id)
        if run.generation != worker_generation:
            raise LeaseOwnershipError(
                f"Stale worker_generation for run '{run_id}': "
                f"ledger has {run.generation}, caller supplied {worker_generation}."
            )

    lease = lease_store.acquire(
        allocation_id=allocation_id,
        project_id=project_id,
        run_id=run_id,
        attempt_id=attempt_id,
        worker_generation=worker_generation,
        devices=devices,
        ttl_seconds=ttl_seconds,
    )

    # Guard ALL pre-launch setup INCLUDING renewal thread startup and the final
    # ownership/generation check executed AFTER renewal startup.
    stop_renew = threading.Event()
    renew_thread: threading.Thread | None = None
    renewal_errors: list[str] = []

    try:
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

        # Start renewal thread BEFORE final ownership check so startup errors
        # unwind cleanly and interleavings during startup are caught.
        if ttl_seconds is not None and ttl_seconds > 0:
            interval = max(0.02, min(10.0, ttl_seconds / 3.0))
            db_path = lease_store.db_path
            max_retries = 3

            def _renew_loop() -> None:
                consecutive_failures = 0
                try:
                    with AllocationLeaseStore(db_path) as hb_store:
                        while not stop_renew.wait(interval):
                            try:
                                hb_store.heartbeat(
                                    lease.lease_id,
                                    worker_generation=worker_generation,
                                )
                                consecutive_failures = 0
                            except (KeyError, LeaseOwnershipError) as exc:
                                renewal_errors.append(f"heartbeat_ownership_lost: {exc}")
                                break
                            except sqlite3.OperationalError as exc:
                                consecutive_failures += 1
                                if consecutive_failures >= max_retries:
                                    renewal_errors.append(
                                        f"heartbeat_persistent_failure ({consecutive_failures}x): {exc}"
                                    )
                                    break
                                stop_renew.wait(min(interval, 0.05 * consecutive_failures))
                except BaseException as exc:
                    renewal_errors.append(f"heartbeat_loop_error: {exc}")

            renew_thread = threading.Thread(target=_renew_loop, daemon=True)
            renew_thread.start()

        # Final pre-dispatch check: revalidate run generation and ACTIVE attempt ownership.
        if ledger is not None:
            run_now = ledger.get_run(run_id)
            if run_now.generation != worker_generation:
                raise LeaseOwnershipError(
                    f"Stale worker_generation for run '{run_id}' before launch: "
                    f"ledger has {run_now.generation}, caller supplied {worker_generation}."
                )
        current_lease = lease_store.get_lease(lease.lease_id)
        if (
            current_lease.state != LeaseState.ACTIVE
            or current_lease.worker_generation != worker_generation
            or current_lease.attempt_id != attempt_id
        ):
            raise LeaseOwnershipError(
                f"Lease {lease.lease_id} is no longer actively owned by attempt '{attempt_id}' "
                f"(state={current_lease.state.value}, gen={current_lease.worker_generation})."
            )
        if before_launch is not None:
            before_launch()
    except BaseException:
        stop_renew.set()
        if renew_thread is not None and renew_thread.is_alive():
            renew_thread.join(timeout=2.0)
        # Only release if still ACTIVE (never clear an externally quarantined lease).
        cur = lease_store.get_lease(lease.lease_id)
        if cur.state == LeaseState.ACTIVE and cur.worker_generation == worker_generation:
            unwound = lease_store.release(
                lease.lease_id,
                worker_generation=worker_generation,
                cleaned_up=True,
                reason="pre_launch_setup_failed",
            )
            if ledger is not None:
                try:
                    ledger.record_lease_event(
                        run_id=run_id,
                        attempt_id=attempt_id,
                        lease_id=lease.lease_id,
                        allocation_id=allocation_id,
                        event_type="lease_released",
                        worker_generation=worker_generation,
                        device_ids=unwound.device_ids,
                        gpu_seconds=unwound.gpu_seconds,
                        reason=unwound.release_reason,
                    )
                except Exception:
                    pass
        raise

    result: ExecutionResult | None = None
    try:
        result = runner.run(scoped_request, cancel_event=cancel_event)
    except BaseException as exc:
        stop_renew.set()
        if renew_thread is not None:
            renew_thread.join(timeout=2.0)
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
    finally:
        stop_renew.set()
        if renew_thread is not None:
            renew_thread.join(timeout=2.0)

    if renewal_errors:
        joined = "; ".join(renewal_errors)
        combined = f"{result.error}; {joined}" if result.error else joined
        result = result.model_copy(update={"error": combined})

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

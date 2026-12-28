"""SQLite Run Ledger for run state, monotonic events, artifacts, and control requests."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from mosaic.domain.states import RunOutcome, RunState, StopReason, can_transition
from mosaic.runtime.capabilities import RuntimeSnapshot


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class StaleStateError(ValueError):
    """Raised when a run state transition loses an optimistic concurrency check."""


class StepBusyError(RuntimeError):
    """Raised when a step already has a running attempt."""


class StepAlreadyCompleteError(RuntimeError):
    """Raised when a step already has a sealed checkpoint."""


class PendingControlRequestError(StaleStateError):
    """Raised when finalizing is blocked by a pending control request."""


class ControlRequestConflictError(ValueError):
    """Raised when a request_id is reused for a different run_id or action."""


class RunRecord(BaseModel):
    run_id: str
    state: RunState
    phase: str
    generation: int
    state_version: int = 1
    stop_reason: StopReason | None = None
    outcome: RunOutcome | None = None
    created_at: str
    updated_at: str
    metadata: dict[str, Any]


class LedgerSnapshot(BaseModel):
    """Consistent single-transaction view of a run, its recorded environment, and events."""

    run: RunRecord
    runtime_snapshot: RuntimeSnapshot | None = None
    events: list[dict[str, Any]]
    last_event_seq: int = 0


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    phase TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    state_version INTEGER NOT NULL DEFAULT 1,
    stop_reason TEXT,
    outcome TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    runtime_snapshot_json TEXT
);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS control_requests (
    request_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    action TEXT NOT NULL,
    expected_state TEXT,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    worker_generation INTEGER NOT NULL,
    status TEXT NOT NULL,
    exit_reason TEXT,
    gpu_seconds REAL NOT NULL DEFAULT 0.0,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    metadata_json TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_attempt_active_unique
ON attempts (run_id, step_id)
WHERE status = 'running';

CREATE TABLE IF NOT EXISTS checkpoints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    worker_generation INTEGER NOT NULL,
    attempt_id TEXT NOT NULL,
    state_json TEXT NOT NULL,
    sealed_at TEXT NOT NULL,
    UNIQUE (run_id, step_id),
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE TABLE IF NOT EXISTS lease_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    allocation_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    worker_generation INTEGER NOT NULL,
    device_ids_json TEXT NOT NULL,
    gpu_seconds REAL NOT NULL DEFAULT 0.0,
    timestamp TEXT NOT NULL,
    reason TEXT,
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_lease_terminal_unique
ON lease_events (allocation_id, lease_id)
WHERE event_type IN ('lease_released', 'lease_quarantined');
"""


def _row_to_run(row: sqlite3.Row) -> RunRecord:
    keys = row.keys()
    return RunRecord(
        run_id=row["run_id"],
        state=RunState(row["state"]),
        phase=row["phase"],
        generation=row["generation"],
        state_version=row["state_version"] if "state_version" in keys else 1,
        stop_reason=StopReason(row["stop_reason"]) if row["stop_reason"] else None,
        outcome=RunOutcome(row["outcome"]) if row["outcome"] else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        metadata=json.loads(row["metadata_json"]),
    )


class RunLedger:
    """Single-project SQLite ledger with explicit transactional concurrency guards."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None gives explicit control over BEGIN / BEGIN IMMEDIATE / COMMIT.
        self._conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA busy_timeout = 5000;")
        self._conn.executescript(SCHEMA_SQL)
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(runs)").fetchall()
        }
        if "state_version" not in cols:
            self._conn.execute(
                "ALTER TABLE runs ADD COLUMN state_version INTEGER NOT NULL DEFAULT 1"
            )
        if "runtime_snapshot_json" not in cols:
            self._conn.execute("ALTER TABLE runs ADD COLUMN runtime_snapshot_json TEXT")
        if "owner_id" not in cols:
            self._conn.execute("ALTER TABLE runs ADD COLUMN owner_id TEXT")
        if "pre_recovery_state" not in cols:
            self._conn.execute("ALTER TABLE runs ADD COLUMN pre_recovery_state TEXT")
        cr_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(control_requests)").fetchall()
        }
        if "completed_at" not in cr_cols:
            self._conn.execute("ALTER TABLE control_requests ADD COLUMN completed_at TEXT")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> RunLedger:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def create_run(
        self,
        run_id: str,
        *,
        phase: str = "intake",
        metadata: dict[str, Any] | None = None,
        runtime_snapshot: RuntimeSnapshot | None = None,
    ) -> RunRecord:
        now = _utc_now_iso()
        meta = dict(metadata or {})
        snapshot_json = (
            json.dumps(runtime_snapshot.model_dump(mode="json"), ensure_ascii=False)
            if runtime_snapshot is not None
            else None
        )
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                """
                INSERT INTO runs (
                    run_id, state, phase, generation, state_version,
                    created_at, updated_at, metadata_json, runtime_snapshot_json
                )
                VALUES (?, ?, ?, 1, 1, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    RunState.PLANNED.value,
                    phase,
                    now,
                    now,
                    json.dumps(meta),
                    snapshot_json,
                ),
            )
            self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (run_id, "run_created", now, json.dumps({"phase": phase})),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> RunRecord:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Run not found: {run_id}")
        return _row_to_run(row)

    def list_runs(self) -> list[RunRecord]:
        rows = self._conn.execute(
            "SELECT * FROM runs ORDER BY created_at DESC"
        ).fetchall()
        return [_row_to_run(row) for row in rows]

    def read_snapshot(self, run_id: str) -> LedgerSnapshot:
        """Read run, recorded runtime snapshot, and events inside one read transaction."""
        self._conn.execute("BEGIN")
        try:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Run not found: {run_id}")
            run = _row_to_run(row)
            raw_snap = (
                row["runtime_snapshot_json"]
                if "runtime_snapshot_json" in row.keys()
                else None
            )
            runtime_snapshot = (
                RuntimeSnapshot.model_validate_json(raw_snap) if raw_snap else None
            )
            event_rows = self._conn.execute(
                """
                SELECT seq, run_id, event_type, timestamp, payload_json
                FROM events
                WHERE run_id = ?
                ORDER BY seq ASC
                """,
                (run_id,),
            ).fetchall()
            events = [
                {
                    "seq": er["seq"],
                    "run_id": er["run_id"],
                    "event_type": er["event_type"],
                    "timestamp": er["timestamp"],
                    "payload": json.loads(er["payload_json"]),
                }
                for er in event_rows
            ]
            last_seq = events[-1]["seq"] if events else 0
            self._conn.execute("COMMIT")
            return LedgerSnapshot(
                run=run,
                runtime_snapshot=runtime_snapshot,
                events=events,
                last_event_seq=last_seq,
            )
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def transition_run(
        self,
        run_id: str,
        target: RunState,
        *,
        phase: str | None = None,
        stop_reason: StopReason | None = None,
        outcome: RunOutcome | None = None,
        expected_state: RunState | None = None,
        expected_version: int | None = None,
        expected_generation: int | None = None,
        bump_generation: bool = True,
    ) -> RunRecord:
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT state, phase, state_version, generation FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Run not found: {run_id}")

            current = RunState(row["state"])
            current_version = int(row["state_version"])
            current_gen = int(row["generation"])

            if expected_state is not None and current != expected_state:
                raise StaleStateError(
                    f"Stale state for {run_id}: expected {expected_state.value}, got {current.value}"
                )
            if expected_version is not None and current_version != expected_version:
                raise StaleStateError(
                    f"Stale state_version for {run_id}: expected {expected_version}, got {current_version}"
                )
            if expected_generation is not None and current_gen != expected_generation:
                raise StaleStateError(
                    f"Stale generation for {run_id}: expected {expected_generation}, got {current_gen}"
                )

            if not can_transition(current, target):
                raise ValueError(f"Invalid transition: {current.value} -> {target.value}")

            if target in {RunState.FINALIZING, RunState.SUCCEEDED}:
                open_att = self._conn.execute(
                    "SELECT attempt_id FROM attempts WHERE run_id = ? AND status = 'running' LIMIT 1",
                    (run_id,),
                ).fetchone()
                if open_att is not None:
                    raise StaleStateError(
                        f"Cannot transition {run_id} to {target.value}: "
                        f"attempt '{open_att['attempt_id']}' is still running."
                    )
                pending_ctrl = self._conn.execute(
                    """
                    SELECT request_id, action FROM control_requests
                    WHERE run_id = ? AND status = 'accepted'
                      AND action IN ('stop', 'pause')
                    LIMIT 1
                    """,
                    (run_id,),
                ).fetchone()
                if pending_ctrl is not None:
                    raise PendingControlRequestError(
                        f"Cannot transition {run_id} to {target.value}: pending "
                        f"'{pending_ctrl['action']}' request '{pending_ctrl['request_id']}'."
                    )

            new_phase = phase if phase is not None else row["phase"]
            new_gen = (
                current_gen + 1
                if bump_generation
                and current == RunState.RECOVERING
                and target in {RunState.RUNNING, RunState.FINALIZING, RunState.AWAIT_APPROVAL}
                else current_gen
            )
            clear_pre_rec = current == RunState.RECOVERING and target != RunState.RECOVERING
            cursor = self._conn.execute(
                """
                UPDATE runs
                SET state = ?, phase = ?, state_version = state_version + 1,
                    generation = ?, stop_reason = ?, outcome = ?, updated_at = ?,
                    pre_recovery_state = CASE WHEN ? THEN NULL ELSE pre_recovery_state END
                WHERE run_id = ? AND state = ? AND state_version = ? AND generation = ?
                """,
                (
                    target.value,
                    new_phase,
                    new_gen,
                    stop_reason.value if stop_reason else None,
                    outcome.value if outcome else None,
                    now,
                    1 if clear_pre_rec else 0,
                    run_id,
                    current.value,
                    current_version,
                    current_gen,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleStateError(f"Concurrent modification detected for {run_id}")

            self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    "state_changed",
                    now,
                    json.dumps(
                        {
                            "from": current.value,
                            "to": target.value,
                            "phase": new_phase,
                            "state_version": current_version + 1,
                            "generation": new_gen,
                            "stop_reason": stop_reason.value if stop_reason else None,
                            "outcome": outcome.value if outcome else None,
                        }
                    ),
                ),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        return self.get_run(run_id)

    def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        expected_generation: int | None = None,
    ) -> int:
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if expected_generation is not None:
                self._assert_generation(run_id, expected_generation)
            cursor = self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (run_id, event_type, now, json.dumps(payload or {})),
            )
            seq = int(cursor.lastrowid)
            self._conn.execute("COMMIT")
            return seq
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def _assert_generation(self, run_id: str, expected_generation: int) -> None:
        row = self._conn.execute(
            "SELECT generation FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Run not found: {run_id}")
        current_gen = int(row["generation"])
        if current_gen != expected_generation:
            raise StaleStateError(
                f"Stale generation for {run_id}: expected {expected_generation}, got {current_gen}"
            )

    def get_pre_recovery_state(self, run_id: str) -> RunState | None:
        row = self._conn.execute(
            "SELECT pre_recovery_state FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None or not row["pre_recovery_state"]:
            return None
        return RunState(str(row["pre_recovery_state"]))

    def has_active_executor(self, run_id: str) -> bool:
        row = self._conn.execute(
            "SELECT owner_id FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return row is not None and row["owner_id"] is not None

    def claim_generation(
        self,
        run_id: str,
        *,
        expected_generation: int,
        expected_state: RunState | None = None,
        target_state: RunState = RunState.RECOVERING,
        phase: str | None = None,
        allow_active_executor: bool = False,
    ) -> RunRecord:
        """Atomically claim a new worker generation using CAS.

        Checks `owner_id` inside the transaction (rejecting takeover of a live
        executor unless `allow_active_executor=True`) and preserves the first
        `pre_recovery_state` across repeated recovery claims.
        """
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT state, phase, state_version, generation, owner_id, pre_recovery_state FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Run not found: {run_id}")
            current = RunState(row["state"])
            current_ver = int(row["state_version"])
            current_gen = int(row["generation"])
            if current_gen != expected_generation:
                raise StaleStateError(
                    f"Stale generation for {run_id}: expected {expected_generation}, got {current_gen}"
                )
            if expected_state is not None and current != expected_state:
                raise StaleStateError(
                    f"Stale state for {run_id}: expected {expected_state.value}, got {current.value}"
                )
            if row["owner_id"] is not None and not allow_active_executor:
                raise StaleStateError(
                    f"Cannot claim generation for {run_id}: active executor '{row['owner_id']}' owns it."
                )
            if current != target_state and not can_transition(current, target_state):
                raise ValueError(f"Invalid transition: {current.value} -> {target_state.value}")

            pre_rec = (
                row["pre_recovery_state"]
                if current == RunState.RECOVERING and row["pre_recovery_state"]
                else (current.value if target_state == RunState.RECOVERING else row["pre_recovery_state"])
            )
            new_gen = current_gen + 1
            new_ver = current_ver + 1
            new_phase = phase if phase is not None else row["phase"]
            cur = self._conn.execute(
                """
                UPDATE runs
                SET state = ?, phase = ?, state_version = ?, generation = ?,
                    owner_id = NULL, pre_recovery_state = ?, updated_at = ?
                WHERE run_id = ? AND state = ? AND state_version = ? AND generation = ?
                """,
                (
                    target_state.value,
                    new_phase,
                    new_ver,
                    new_gen,
                    pre_rec,
                    now,
                    run_id,
                    current.value,
                    current_ver,
                    current_gen,
                ),
            )
            if cur.rowcount != 1:
                raise StaleStateError(f"Concurrent claim detected for {run_id}")
            self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    "generation_claimed",
                    now,
                    json.dumps(
                        {
                            "from_state": current.value,
                            "to_state": target_state.value,
                            "previous_generation": current_gen,
                            "generation": new_gen,
                            "state_version": new_ver,
                        }
                    ),
                ),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        return self.get_run(run_id)

    def start_attempt(
        self,
        run_id: str,
        attempt_id: str,
        step_id: str,
        *,
        worker_generation: int,
        require_state: RunState | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT state, generation FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Run not found: {run_id}")
            if int(row["generation"]) != worker_generation:
                raise StaleStateError(
                    f"Stale generation for {run_id}: expected {worker_generation}, got {row['generation']}"
                )
            if require_state is not None and RunState(row["state"]) != require_state:
                raise StaleStateError(
                    f"Run {run_id} is not in required state {require_state.value} (got {row['state']})"
                )
            cp = self._conn.execute(
                "SELECT 1 FROM checkpoints WHERE run_id = ? AND step_id = ?",
                (run_id, step_id),
            ).fetchone()
            if cp is not None:
                raise StepAlreadyCompleteError(
                    f"Step '{step_id}' in run '{run_id}' already has a sealed checkpoint."
                )
            active = self._conn.execute(
                "SELECT attempt_id FROM attempts WHERE run_id = ? AND step_id = ? AND status = 'running'",
                (run_id, step_id),
            ).fetchone()
            if active is not None:
                raise StepBusyError(
                    f"Step '{step_id}' in run '{run_id}' already has running attempt '{active['attempt_id']}'."
                )
            self._conn.execute(
                """
                INSERT INTO attempts (
                    attempt_id, run_id, step_id, worker_generation,
                    status, started_at, metadata_json
                )
                VALUES (?, ?, ?, ?, 'running', ?, ?)
                """,
                (attempt_id, run_id, step_id, worker_generation, now, json.dumps(metadata or {})),
            )
            self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    "attempt_started",
                    now,
                    json.dumps(
                        {
                            "attempt_id": attempt_id,
                            "step_id": step_id,
                            "worker_generation": worker_generation,
                        }
                    ),
                ),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def complete_step_attempt(
        self,
        run_id: str,
        step_id: str,
        attempt_id: str,
        *,
        worker_generation: int,
        gpu_seconds: float = 0.0,
        state: dict[str, Any] | None = None,
    ) -> None:
        """Atomically mark attempt succeeded, seal checkpoint, and emit both events."""
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._assert_generation(run_id, worker_generation)
            cur = self._conn.execute(
                """
                UPDATE attempts
                SET status = 'succeeded', exit_reason = 'ok', gpu_seconds = ?, ended_at = ?
                WHERE attempt_id = ? AND run_id = ? AND step_id = ?
                  AND worker_generation = ? AND status = 'running'
                """,
                (gpu_seconds, now, attempt_id, run_id, step_id, worker_generation),
            )
            if cur.rowcount != 1:
                raise StaleStateError(
                    f"Cannot complete attempt '{attempt_id}' for step '{step_id}' "
                    f"in run '{run_id}' under generation {worker_generation}"
                )
            self._conn.execute(
                """
                INSERT INTO checkpoints (
                    run_id, step_id, worker_generation, attempt_id, state_json, sealed_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, step_id, worker_generation, attempt_id, json.dumps(state or {}), now),
            )
            self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    "attempt_finished",
                    now,
                    json.dumps(
                        {
                            "attempt_id": attempt_id,
                            "status": "succeeded",
                            "exit_reason": "ok",
                            "gpu_seconds": gpu_seconds,
                            "worker_generation": worker_generation,
                        }
                    ),
                ),
            )
            self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    "checkpoint_sealed",
                    now,
                    json.dumps(
                        {
                            "step_id": step_id,
                            "attempt_id": attempt_id,
                            "worker_generation": worker_generation,
                        }
                    ),
                ),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def finish_attempt(
        self,
        run_id: str,
        attempt_id: str,
        *,
        worker_generation: int,
        status: str,
        exit_reason: str | None = None,
        gpu_seconds: float = 0.0,
    ) -> None:
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._assert_generation(run_id, worker_generation)
            cur = self._conn.execute(
                """
                UPDATE attempts
                SET status = ?, exit_reason = ?, gpu_seconds = ?, ended_at = ?
                WHERE attempt_id = ? AND run_id = ? AND worker_generation = ?
                """,
                (status, exit_reason, gpu_seconds, now, attempt_id, run_id, worker_generation),
            )
            if cur.rowcount != 1:
                raise StaleStateError(
                    f"Cannot finish attempt '{attempt_id}' for run '{run_id}' "
                    f"under generation {worker_generation}"
                )
            self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    "attempt_finished",
                    now,
                    json.dumps(
                        {
                            "attempt_id": attempt_id,
                            "status": status,
                            "exit_reason": exit_reason,
                            "gpu_seconds": gpu_seconds,
                            "worker_generation": worker_generation,
                        }
                    ),
                ),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def acquire_executor(
        self,
        run_id: str,
        *,
        executor_id: str,
        expected_generation: int,
    ) -> None:
        """Atomically claim single-executor ownership of a run for the current generation."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT generation, owner_id FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Run not found: {run_id}")
            if int(row["generation"]) != expected_generation:
                raise StaleStateError(
                    f"Stale generation for {run_id}: expected {expected_generation}, got {row['generation']}"
                )
            current_owner = row["owner_id"]
            if current_owner is not None and current_owner != executor_id:
                raise StaleStateError(
                    f"Run '{run_id}' is already owned by another active executor."
                )
            self._conn.execute(
                "UPDATE runs SET owner_id = ? WHERE run_id = ? AND generation = ?",
                (executor_id, run_id, expected_generation),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def release_executor(
        self,
        run_id: str,
        *,
        executor_id: str,
        expected_generation: int,
    ) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                """
                UPDATE runs SET owner_id = NULL
                WHERE run_id = ? AND generation = ? AND owner_id = ?
                """,
                (run_id, expected_generation, executor_id),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def has_running_attempts(self, run_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM attempts WHERE run_id = ? AND status = 'running' LIMIT 1",
            (run_id,),
        ).fetchone()
        return row is not None

    def interrupt_running_attempts(
        self,
        run_id: str,
        *,
        worker_generation: int,
        reason: str = "interrupted_before_recovery",
        attempt_gpu_seconds: dict[str, float] | None = None,
    ) -> int:
        """Mark abandoned `running` attempts from prior generations as `interrupted`."""
        now = _utc_now_iso()
        charges = attempt_gpu_seconds or {}
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._assert_generation(run_id, worker_generation)
            rows = self._conn.execute(
                """
                SELECT attempt_id, gpu_seconds FROM attempts
                WHERE run_id = ? AND status = 'running' AND worker_generation < ?
                """,
                (run_id, worker_generation),
            ).fetchall()
            for r in rows:
                att_id = str(r["attempt_id"])
                new_gpu = max(float(r["gpu_seconds"]), float(charges.get(att_id, 0.0)))
                self._conn.execute(
                    """
                    UPDATE attempts
                    SET status = 'interrupted', exit_reason = ?, gpu_seconds = ?, ended_at = ?
                    WHERE attempt_id = ?
                    """,
                    (reason, new_gpu, now, att_id),
                )
            count = len(rows)
            if count > 0:
                self._conn.execute(
                    """
                    INSERT INTO events (run_id, event_type, timestamp, payload_json)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        "attempts_interrupted",
                        now,
                        json.dumps(
                            {
                                "count": count,
                                "worker_generation": worker_generation,
                                "reason": reason,
                            }
                        ),
                    ),
                )
            self._conn.execute("COMMIT")
            return count
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def list_attempts(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM attempts WHERE run_id = ? ORDER BY started_at ASC, rowid ASC",
            (run_id,),
        ).fetchall()
        return [
            {
                "attempt_id": r["attempt_id"],
                "run_id": r["run_id"],
                "step_id": r["step_id"],
                "worker_generation": int(r["worker_generation"]),
                "status": r["status"],
                "exit_reason": r["exit_reason"],
                "gpu_seconds": float(r["gpu_seconds"]),
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
                "metadata": json.loads(r["metadata_json"]),
            }
            for r in rows
        ]

    def seal_checkpoint(
        self,
        run_id: str,
        step_id: str,
        attempt_id: str,
        *,
        worker_generation: int,
        state: dict[str, Any] | None = None,
    ) -> None:
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._assert_generation(run_id, worker_generation)
            # Require an existing successful attempt matching run, step, and generation.
            att = self._conn.execute(
                """
                SELECT status FROM attempts
                WHERE attempt_id = ? AND run_id = ? AND step_id = ? AND worker_generation = ?
                """,
                (attempt_id, run_id, step_id, worker_generation),
            ).fetchone()
            if att is None or att["status"] != "succeeded":
                raise ValueError(
                    f"Cannot seal checkpoint for step '{step_id}': attempt '{attempt_id}' "
                    f"is missing, mismatched, or not succeeded under generation {worker_generation}."
                )
            self._conn.execute(
                """
                INSERT INTO checkpoints (
                    run_id, step_id, worker_generation, attempt_id, state_json, sealed_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, step_id, worker_generation, attempt_id, json.dumps(state or {}), now),
            )
            self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    "checkpoint_sealed",
                    now,
                    json.dumps(
                        {
                            "step_id": step_id,
                            "attempt_id": attempt_id,
                            "worker_generation": worker_generation,
                        }
                    ),
                ),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def get_sealed_step_ids(self, run_id: str) -> set[str]:
        rows = self._conn.execute(
            "SELECT step_id FROM checkpoints WHERE run_id = ?", (run_id,)
        ).fetchall()
        return {str(r["step_id"]) for r in rows}

    def list_checkpoints(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM checkpoints WHERE run_id = ? ORDER BY id ASC",
            (run_id,),
        ).fetchall()
        return [
            {
                "step_id": r["step_id"],
                "attempt_id": r["attempt_id"],
                "worker_generation": int(r["worker_generation"]),
                "state": json.loads(r["state_json"]),
                "sealed_at": r["sealed_at"],
            }
            for r in rows
        ]

    def list_pending_control_requests(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT request_id, run_id, action, expected_state, status, created_at
            FROM control_requests
            WHERE run_id = ? AND status = 'accepted'
            ORDER BY created_at ASC, rowid ASC
            """,
            (run_id,),
        ).fetchall()
        return [
            {
                "request_id": str(r["request_id"]),
                "run_id": str(r["run_id"]),
                "action": str(r["action"]),
                "expected_state": r["expected_state"],
                "status": str(r["status"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]

    def complete_control_request(
        self,
        request_id: str,
        *,
        worker_generation: int,
        outcome: str,
    ) -> None:
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT run_id, action, status, result_json FROM control_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Control request not found: {request_id}")
            run_id = str(row["run_id"])
            self._assert_generation(run_id, worker_generation)
            if row["status"] == "completed":
                prev = json.loads(row["result_json"])
                if prev.get("outcome") == outcome:
                    self._conn.execute("COMMIT")
                    return
                raise ValueError(
                    f"Control request '{request_id}' already completed with outcome "
                    f"'{prev.get('outcome')}', not '{outcome}'."
                )
            if row["status"] != "accepted":
                raise ValueError(
                    f"Cannot complete control request '{request_id}' in status '{row['status']}'."
                )
            completed_payload = {
                "request_id": request_id,
                "status": "completed",
                "action": str(row["action"]),
                "outcome": outcome,
                "worker_generation": worker_generation,
                "completed_at": now,
            }
            self._conn.execute(
                """
                UPDATE control_requests
                SET status = 'completed', completed_at = ?, result_json = ?
                WHERE request_id = ?
                """,
                (now, json.dumps(completed_payload), request_id),
            )
            self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (
                    run_id,
                    "control_request_completed",
                    now,
                    json.dumps(completed_payload),
                ),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def list_events(self, run_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT seq, run_id, event_type, timestamp, payload_json
            FROM events
            WHERE run_id = ? AND seq > ?
            ORDER BY seq ASC
            """,
            (run_id, after_seq),
        ).fetchall()
        return [
            {
                "seq": row["seq"],
                "run_id": row["run_id"],
                "event_type": row["event_type"],
                "timestamp": row["timestamp"],
                "payload": json.loads(row["payload_json"]),
            }
            for row in rows
        ]

    def record_artifact(
        self,
        run_id: str,
        relative_path: str,
        sha256: str,
        size_bytes: int,
        *,
        expected_generation: int | None = None,
    ) -> None:
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if expected_generation is not None:
                self._assert_generation(run_id, expected_generation)
            self._conn.execute(
                """
                INSERT INTO artifacts (run_id, relative_path, sha256, size_bytes, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, relative_path, sha256, size_bytes, now),
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def submit_control_request(
        self,
        request_id: str,
        run_id: str,
        action: str,
        *,
        expected_state: RunState | None = None,
    ) -> dict[str, Any]:
        """Atomically reserve request_id, return stored result on equivalent retry,
        and reject reuse with a different run_id or action.
        """
        now = _utc_now_iso()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            existing = self._conn.execute(
                "SELECT run_id, action, result_json FROM control_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if existing is not None:
                if existing["run_id"] != run_id or existing["action"] != action:
                    raise ControlRequestConflictError(
                        f"request_id '{request_id}' was already used for "
                        f"run='{existing['run_id']}', action='{existing['action']}'"
                    )
                result = json.loads(existing["result_json"])
                self._conn.execute("COMMIT")
                return result

            run_row = self._conn.execute(
                "SELECT state FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if run_row is None:
                raise KeyError(f"Run not found: {run_id}")

            actual_state = run_row["state"]
            if expected_state is not None and actual_state != expected_state.value:
                result = {
                    "request_id": request_id,
                    "status": "stale",
                    "expected_state": expected_state.value,
                    "actual_state": actual_state,
                }
            elif action in {"stop", "pause"} and (
                RunState(actual_state) in {RunState.STOPPED, RunState.SUCCEEDED, RunState.FAILED}
                or (action == "pause" and actual_state == RunState.FINALIZING.value)
            ):
                # FINALIZING permits STOPPED but cannot transition to PAUSING.
                result = {
                    "request_id": request_id,
                    "status": "stale",
                    "action": action,
                    "actual_state": actual_state,
                }
            else:
                result = {
                    "request_id": request_id,
                    "status": "accepted",
                    "action": action,
                    "state": actual_state,
                }

            self._conn.execute(
                """
                INSERT INTO control_requests
                    (request_id, run_id, action, expected_state, status, result_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    run_id,
                    action,
                    expected_state.value if expected_state else None,
                    result["status"],
                    json.dumps(result),
                    now,
                ),
            )
            self._conn.execute("COMMIT")
            return result
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def record_lease_event(
        self,
        *,
        run_id: str,
        attempt_id: str,
        lease_id: str,
        allocation_id: str,
        event_type: str,
        worker_generation: int,
        device_ids: list[str],
        gpu_seconds: float = 0.0,
        reason: str | None = None,
    ) -> bool:
        now = _utc_now_iso()
        is_terminal = event_type in {"lease_released", "lease_quarantined"}
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            if is_terminal:
                existing = self._conn.execute(
                    """
                    SELECT run_id, attempt_id, event_type, worker_generation,
                           device_ids_json, gpu_seconds
                    FROM lease_events
                    WHERE allocation_id = ? AND lease_id = ?
                      AND event_type IN ('lease_released', 'lease_quarantined')
                    """,
                    (allocation_id, lease_id),
                ).fetchone()
                if existing is not None:
                    same = (
                        existing["run_id"] == run_id
                        and existing["attempt_id"] == attempt_id
                        and existing["event_type"] == event_type
                        and int(existing["worker_generation"]) == worker_generation
                        and json.loads(existing["device_ids_json"]) == device_ids
                        and abs(float(existing["gpu_seconds"]) - float(gpu_seconds)) < 1e-9
                    )
                    if same:
                        self._conn.execute("COMMIT")
                        return False
                    raise ValueError(
                        f"Conflicting terminal lease event for allocation='{allocation_id}', "
                        f"lease_id='{lease_id}'."
                    )

            self._conn.execute(
                """
                INSERT INTO lease_events (
                    run_id, attempt_id, lease_id, allocation_id, event_type,
                    worker_generation, device_ids_json, gpu_seconds, timestamp, reason
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    attempt_id,
                    lease_id,
                    allocation_id,
                    event_type,
                    worker_generation,
                    json.dumps(device_ids),
                    gpu_seconds,
                    now,
                    reason,
                ),
            )
            self._conn.execute("COMMIT")
            return True
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    def list_lease_events(self, run_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM lease_events
            WHERE run_id = ?
            ORDER BY id ASC
            """,
            (run_id,),
        ).fetchall()
        return [
            {
                "id": row["id"],
                "run_id": row["run_id"],
                "attempt_id": row["attempt_id"],
                "lease_id": row["lease_id"],
                "allocation_id": row["allocation_id"],
                "event_type": row["event_type"],
                "worker_generation": int(row["worker_generation"]),
                "device_ids": json.loads(row["device_ids_json"]),
                "gpu_seconds": float(row["gpu_seconds"]),
                "timestamp": row["timestamp"],
                "reason": row["reason"],
            }
            for row in rows
        ]

    def total_gpu_seconds(self, run_id: str) -> float:
        row = self._conn.execute(
            """
            SELECT COALESCE(SUM(gpu_seconds), 0.0) AS total
            FROM lease_events
            WHERE run_id = ? AND event_type IN ('lease_released', 'lease_quarantined')
            """,
            (run_id,),
        ).fetchone()
        return float(row["total"]) if row is not None else 0.0

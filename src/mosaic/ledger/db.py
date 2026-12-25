"""SQLite Run Ledger for run state, monotonic events, artifacts, and control requests."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from mosaic.domain.states import RunOutcome, RunState, StopReason, can_transition


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RunRecord(BaseModel):
    run_id: str
    state: RunState
    phase: str
    generation: int
    stop_reason: StopReason | None = None
    outcome: RunOutcome | None = None
    created_at: str
    updated_at: str
    metadata: dict[str, Any]


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    phase TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    stop_reason TEXT,
    outcome TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL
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
    FOREIGN KEY (run_id) REFERENCES runs(run_id)
);
"""


class RunLedger:
    """Single-project SQLite ledger with short transactional writes."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.executescript(SCHEMA_SQL)
        self._conn.commit()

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
    ) -> RunRecord:
        now = _utc_now_iso()
        meta = metadata or {}
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO runs (run_id, state, phase, generation, created_at, updated_at, metadata_json)
                VALUES (?, ?, ?, 1, ?, ?, ?)
                """,
                (run_id, RunState.PLANNED.value, phase, now, now, json.dumps(meta)),
            )
            self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (run_id, "run_created", now, json.dumps({"phase": phase})),
            )
        return self.get_run(run_id)

    def get_run(self, run_id: str) -> RunRecord:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"Run not found: {run_id}")
        return RunRecord(
            run_id=row["run_id"],
            state=RunState(row["state"]),
            phase=row["phase"],
            generation=row["generation"],
            stop_reason=StopReason(row["stop_reason"]) if row["stop_reason"] else None,
            outcome=RunOutcome(row["outcome"]) if row["outcome"] else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            metadata=json.loads(row["metadata_json"]),
        )

    def list_runs(self) -> list[RunRecord]:
        rows = self._conn.execute(
            "SELECT * FROM runs ORDER BY created_at DESC"
        ).fetchall()
        return [
            RunRecord(
                run_id=row["run_id"],
                state=RunState(row["state"]),
                phase=row["phase"],
                generation=row["generation"],
                stop_reason=StopReason(row["stop_reason"]) if row["stop_reason"] else None,
                outcome=RunOutcome(row["outcome"]) if row["outcome"] else None,
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                metadata=json.loads(row["metadata_json"]),
            )
            for row in rows
        ]

    def transition_run(
        self,
        run_id: str,
        target: RunState,
        *,
        phase: str | None = None,
        stop_reason: StopReason | None = None,
        outcome: RunOutcome | None = None,
    ) -> RunRecord:
        now = _utc_now_iso()
        with self._conn:
            row = self._conn.execute(
                "SELECT state, phase FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Run not found: {run_id}")
            current = RunState(row["state"])
            if not can_transition(current, target):
                raise ValueError(f"Invalid transition: {current.value} -> {target.value}")
            new_phase = phase if phase is not None else row["phase"]
            self._conn.execute(
                """
                UPDATE runs
                SET state = ?, phase = ?, stop_reason = ?, outcome = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (
                    target.value,
                    new_phase,
                    stop_reason.value if stop_reason else None,
                    outcome.value if outcome else None,
                    now,
                    run_id,
                ),
            )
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
                            "stop_reason": stop_reason.value if stop_reason else None,
                            "outcome": outcome.value if outcome else None,
                        }
                    ),
                ),
            )
        return self.get_run(run_id)

    def append_event(
        self, run_id: str, event_type: str, payload: dict[str, Any] | None = None
    ) -> int:
        now = _utc_now_iso()
        with self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO events (run_id, event_type, timestamp, payload_json)
                VALUES (?, ?, ?, ?)
                """,
                (run_id, event_type, now, json.dumps(payload or {})),
            )
            return int(cursor.lastrowid)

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
        self, run_id: str, relative_path: str, sha256: str, size_bytes: int
    ) -> None:
        now = _utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO artifacts (run_id, relative_path, sha256, size_bytes, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, relative_path, sha256, size_bytes, now),
            )

    def submit_control_request(
        self,
        request_id: str,
        run_id: str,
        action: str,
        *,
        expected_state: RunState | None = None,
    ) -> dict[str, Any]:
        """Idempotently record a control request; duplicate request_id returns stored result."""
        now = _utc_now_iso()
        with self._conn:
            existing = self._conn.execute(
                "SELECT result_json FROM control_requests WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if existing is not None:
                return json.loads(existing["result_json"])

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
            return result

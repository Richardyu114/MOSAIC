"""Unit tests for SQLite Run Ledger concurrency, snapshot consistency, and sealing."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from mosaic.domain.states import RunOutcome, RunState, StopReason
from mosaic.ledger import (
    ControlRequestConflictError,
    RunLedger,
    StaleStateError,
    seal_artifact_dir,
)


def test_ledger_stale_writer_cannot_revive_stopped_run(tmp_path: Path) -> None:
    db_path = tmp_path / "mosaic.db"
    with RunLedger(db_path) as conn_a, RunLedger(db_path) as conn_b:
        conn_a.create_run("run-01")
        started = conn_a.transition_run("run-01", RunState.RUNNING, phase="baseline")

        # Connection A reads state_version=2 / RUNNING before B stops the run.
        seen_by_a = conn_a.get_run("run-01")
        assert seen_by_a.state == RunState.RUNNING
        assert seen_by_a.state_version == started.state_version

        # Connection B commits STOPPED.
        conn_b.transition_run(
            "run-01",
            RunState.STOPPED,
            phase="stopped",
            stop_reason=StopReason.CANCELLED,
            expected_state=seen_by_a.state,
            expected_version=seen_by_a.state_version,
            expected_generation=seen_by_a.generation,
        )

        # Connection A tries to write PAUSING using its stale view.
        with pytest.raises(StaleStateError):
            conn_a.transition_run(
                "run-01",
                RunState.PAUSING,
                expected_state=seen_by_a.state,
                expected_version=seen_by_a.state_version,
                expected_generation=seen_by_a.generation,
            )

        final = conn_b.get_run("run-01")
        assert final.state == RunState.STOPPED
        events = conn_b.list_events("run-01")
        assert [e["payload"].get("to") for e in events if e["event_type"] == "state_changed"] == [
            "RUNNING",
            "STOPPED",
        ]


def test_ledger_recovery_bumps_generation_blocking_previous_owner(tmp_path: Path) -> None:
    db_path = tmp_path / "mosaic.db"
    with RunLedger(db_path) as ledger:
        ledger.create_run("run-rec")
        r1 = ledger.transition_run("run-rec", RunState.RUNNING, phase="baseline")
        assert r1.generation == 1

        ledger.transition_run("run-rec", RunState.RECOVERING, phase="recover")
        r2 = ledger.transition_run("run-rec", RunState.RUNNING, phase="baseline")
        assert r2.generation == 2

        with pytest.raises(StaleStateError, match="generation"):
            ledger.transition_run(
                "run-rec",
                RunState.PAUSING,
                expected_state=RunState.RUNNING,
                expected_generation=1,
            )


def test_control_requests_reject_cross_run_reuse_and_handle_concurrency(tmp_path: Path) -> None:
    db_path = tmp_path / "mosaic.db"
    with RunLedger(db_path) as ledger:
        ledger.create_run("run-a")
        ledger.create_run("run-b")

        res_a = ledger.submit_control_request("req-1", "run-a", "stop")
        assert res_a["status"] == "accepted"

        # Same request_id on same run/action returns the stored result.
        assert ledger.submit_control_request("req-1", "run-a", "stop") == res_a

        # Same request_id on a different run or action is rejected.
        with pytest.raises(ControlRequestConflictError):
            ledger.submit_control_request("req-1", "run-b", "resume")
        with pytest.raises(ControlRequestConflictError):
            ledger.submit_control_request("req-1", "run-a", "pause")

    # Concurrent duplicate submissions across two connections both succeed with identical result.
    results: list[dict] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def submit() -> None:
        try:
            with RunLedger(db_path) as conn:
                barrier.wait()
                results.append(conn.submit_control_request("req-concurrent", "run-b", "pause"))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=submit)
    t2 = threading.Thread(target=submit)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert errors == []
    assert len(results) == 2
    assert results[0] == results[1]
    assert results[0]["status"] == "accepted"


def test_ledger_lifecycle_and_snapshot(tmp_path: Path) -> None:
    db_path = tmp_path / "mosaic.db"
    with RunLedger(db_path) as ledger:
        ledger.create_run("run-01", metadata={"note": "test"})
        with pytest.raises(ValueError, match="Invalid transition"):
            ledger.transition_run("run-01", RunState.SUCCEEDED)

        ledger.transition_run("run-01", RunState.RUNNING, phase="baseline")
        ledger.transition_run("run-01", RunState.FINALIZING, phase="final_validation")
        done = ledger.transition_run(
            "run-01",
            RunState.SUCCEEDED,
            phase="done",
            stop_reason=StopReason.BUDGET_EXHAUSTED,
            outcome=RunOutcome.BASELINE_ONLY,
        )
        assert done.stop_reason == StopReason.BUDGET_EXHAUSTED
        assert done.outcome == RunOutcome.BASELINE_ONLY

        snap = ledger.read_snapshot("run-01")
        assert snap.run.state == RunState.SUCCEEDED
        assert snap.last_event_seq == snap.events[-1]["seq"]


def test_seal_artifact_dir(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "metrics.json").write_text('{"tps": 100}\n', encoding="utf-8")
    manifest_path = tmp_path / "manifest.json"

    manifest = seal_artifact_dir("run-01", data, manifest_path)
    assert len(manifest.files) == 1
    assert manifest.files[0].relative_path == "metrics.json"
    assert len(manifest.files[0].sha256) == 64

    loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert loaded["run_id"] == "run-01"

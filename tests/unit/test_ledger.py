"""Unit tests for SQLite Run Ledger and atomic artifact sealing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mosaic.domain.states import RunOutcome, RunState, StopReason
from mosaic.ledger import RunLedger, seal_artifact_dir


def test_ledger_lifecycle_and_idempotency(tmp_path: Path) -> None:
    db_path = tmp_path / "mosaic.db"
    with RunLedger(db_path) as ledger:
        run = ledger.create_run("run-01", metadata={"note": "test"})
        assert run.state == RunState.PLANNED

        with pytest.raises(ValueError, match="Invalid transition"):
            ledger.transition_run("run-01", RunState.SUCCEEDED)

        ledger.transition_run("run-01", RunState.RUNNING, phase="baseline")
        ledger.append_event("run-01", "probe_recorded", {"ok": True})

        r1 = ledger.submit_control_request(
            "req-1", "run-01", "pause", expected_state=RunState.RUNNING
        )
        r2 = ledger.submit_control_request(
            "req-1", "run-01", "pause", expected_state=RunState.PAUSED
        )
        assert r1["status"] == "accepted"
        assert r2 == r1

        stale = ledger.submit_control_request(
            "req-2", "run-01", "resume", expected_state=RunState.PAUSED
        )
        assert stale["status"] == "stale"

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

        events = ledger.list_events("run-01")
        seqs = [e["seq"] for e in events]
        assert seqs == sorted(seqs)
        assert len(events) == 5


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

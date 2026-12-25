"""GPU-free unit tests for offline HTML reporting and CLI."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from mosaic.cli.app import app
from mosaic.ledger import RunLedger
from mosaic.reports import build_offline_report
from mosaic.runtime import discover_runtime

runner = CliRunner()


def test_offline_report_escapes_html_and_seals_fresh_staging(tmp_path: Path) -> None:
    db_path = tmp_path / "mosaic.db"
    out_dir = tmp_path / "report"
    snapshot = discover_runtime(
        tmp_path,
        skip_gpu_probes=True,
        env={},
        rocm_root=tmp_path / "no-rocm",
        frameworks={},
        container_marker_exists=True,
    )
    with RunLedger(db_path) as ledger:
        ledger.create_run("run-a", runtime_snapshot=snapshot)
        ledger.append_event("run-a", "note", {"msg": "<script>alert(1)</script>"})
        index_a = build_offline_report(ledger, "run-a", out_dir)
        html_a = index_a.read_text(encoding="utf-8")
        assert "<script>alert(1)</script>" not in html_a
        manifest_a = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert any(f["relative_path"] == "environment.json" for f in manifest_a["files"])

        # Exporting run-b (with no runtime_snapshot) into the same output directory
        # must NOT include leftover environment.json from run-a.
        ledger.create_run("run-b", metadata={"env_fingerprint": "deadbeef"})
        build_offline_report(ledger, "run-b", out_dir)
        manifest_b = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
        assert all(f["relative_path"] != "environment.json" for f in manifest_b["files"])
        assert not (out_dir / "data" / "environment.json").exists()
        html_b = (out_dir / "index.html").read_text(encoding="utf-8")
        assert "deadbeef" in html_b
        assert "unknown" in html_b


def test_report_export_preserves_recorded_env_after_env_change(
    tmp_path: Path, monkeypatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    report_dir = tmp_path / "report"
    ledger_path = ws / ".mosaic" / "mosaic.db"

    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "0,1,2,3")
    res_init = runner.invoke(
        app,
        ["init", "--workspace", str(ws), "--run-id", "run-env", "--no-gpu-probes"],
    )
    assert res_init.exit_code == 0

    # Repeatable init on the same workspace succeeds without IntegrityError.
    res_init_again = runner.invoke(
        app,
        ["init", "--workspace", str(ws), "--run-id", "run-env", "--no-gpu-probes"],
    )
    assert res_init_again.exit_code == 0
    assert "already initialized" in res_init_again.stdout

    # Change environment between init and export.
    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "0")
    res_rep = runner.invoke(
        app,
        [
            "report",
            "export",
            "--run",
            "run-env",
            "--ledger",
            str(ledger_path),
            "--output",
            str(report_dir),
        ],
    )
    assert res_rep.exit_code == 0

    env_json = json.loads((report_dir / "data" / "environment.json").read_text(encoding="utf-8"))
    run_json = json.loads((report_dir / "data" / "run.json").read_text(encoding="utf-8"))
    assert env_json["devices"]["visibility_hints"] == {"HIP_VISIBLE_DEVICES": ["0", "1", "2", "3"]}
    assert env_json["fingerprint"] == run_json["metadata"]["env_fingerprint"]


def test_cli_json_errors_for_missing_ledger_and_run(tmp_path: Path) -> None:
    missing_ledger = tmp_path / "missing.db"
    res_missing_db = runner.invoke(
        app, ["status", "--run", "x", "--ledger", str(missing_ledger), "--json"]
    )
    assert res_missing_db.exit_code == 1
    assert json.loads(res_missing_db.stdout)["code"] == "ledger_not_found"

    ledger_path = tmp_path / "mosaic.db"
    with RunLedger(ledger_path) as ledger:
        ledger.create_run("run-only")

    res_missing_run = runner.invoke(
        app, ["status", "--run", "nope", "--ledger", str(ledger_path), "--json"]
    )
    assert res_missing_run.exit_code == 1
    assert json.loads(res_missing_run.stdout)["code"] == "run_not_found"

    res_rep_missing = runner.invoke(
        app,
        [
            "report",
            "export",
            "--run",
            "nope",
            "--ledger",
            str(ledger_path),
            "--output",
            str(tmp_path / "out"),
            "--json",
        ],
    )
    assert res_rep_missing.exit_code == 1
    assert json.loads(res_rep_missing.stdout)["code"] == "run_not_found"

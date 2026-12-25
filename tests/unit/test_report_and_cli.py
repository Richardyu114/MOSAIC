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


def test_offline_report_escapes_html_and_seals_manifest(tmp_path: Path) -> None:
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
        ledger.create_run("run-xss")
        ledger.append_event("run-xss", "note", {"msg": "<script>alert(1)</script>"})
        index_path = build_offline_report(ledger, "run-xss", out_dir, snapshot=snapshot)

    html = index_path.read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in html
    assert "MOSAIC 离线报告：run-xss" in html
    assert (out_dir / "manifest.json").is_file()
    assert (out_dir / "data" / "events.json").is_file()


def test_cli_flow_without_gpu_probes(tmp_path: Path) -> None:
    ledger_path = tmp_path / "mosaic.db"
    report_dir = tmp_path / "report"

    res_ver = runner.invoke(app, ["--version"])
    assert res_ver.exit_code == 0
    assert "mosaic 0.1.0.dev0" in res_ver.stdout

    res_doc = runner.invoke(
        app, ["doctor", "--workspace", str(tmp_path), "--no-gpu-probes", "--json"]
    )
    assert res_doc.exit_code == 0
    doc = json.loads(res_doc.stdout)
    assert doc["runtime"] == "in_container"
    assert doc["devices"]["gpu_smoke"] == "skipped"

    res_init = runner.invoke(
        app, ["init", "--run-id", "run-test", "--ledger", str(ledger_path), "--no-gpu-probes"]
    )
    assert res_init.exit_code == 0

    res_status = runner.invoke(
        app, ["status", "--run", "run-test", "--ledger", str(ledger_path), "--json"]
    )
    assert res_status.exit_code == 0
    runs = json.loads(res_status.stdout)
    assert runs[0]["run_id"] == "run-test"
    assert runs[0]["state"] == "PLANNED"

    res_rep = runner.invoke(
        app,
        [
            "report",
            "export",
            "--run",
            "run-test",
            "--ledger",
            str(ledger_path),
            "--output",
            str(report_dir),
            "--no-gpu-probes",
        ],
    )
    assert res_rep.exit_code == 0
    assert (report_dir / "index.html").is_file()
    assert (report_dir / "manifest.json").is_file()

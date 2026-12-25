"""GPU-free unit tests for immutable versioned offline HTML reporting and CLI."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from mosaic.cli.app import app
from mosaic.ledger import RunLedger
from mosaic.reports import allocate_export_dir, build_offline_report
from mosaic.runtime import discover_runtime

runner = CliRunner()


def test_versioned_exports_create_immutable_directories(tmp_path: Path) -> None:
    db_path = tmp_path / "mosaic.db"
    reports_root = tmp_path / "reports"
    snapshot = discover_runtime(
        tmp_path,
        skip_gpu_probes=True,
        env={},
        rocm_root=tmp_path / "no-rocm",
        frameworks={},
        container_marker_exists=True,
    )
    with RunLedger(db_path) as ledger:
        ledger.create_run("run-001", runtime_snapshot=snapshot)
        ledger.append_event("run-001", "note", {"msg": "<script>alert(1)</script>"})
        ledger.create_run("run-002", metadata={"env_fingerprint": "deadbeef"})

    res1 = runner.invoke(
        app,
        [
            "report",
            "export",
            "--run",
            "run-001",
            "--ledger",
            str(db_path),
            "--reports-root",
            str(reports_root),
            "--json",
        ],
    )
    assert res1.exit_code == 0
    exp1 = Path(json.loads(res1.stdout)["report"]).parent
    assert exp1 == (reports_root / "run-001" / "export-001").resolve()
    html1 = (exp1 / "index.html").read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in html1
    manifest1 = json.loads((exp1 / "manifest.json").read_text(encoding="utf-8"))
    manifest_paths = {f["relative_path"] for f in manifest1["files"]}
    assert "index.html" in manifest_paths
    assert "data/environment.json" in manifest_paths

    # User edits to export-001 remain untouched because the next export creates export-002.
    (exp1 / "index.html").write_text(html1 + "\n<!-- user note -->\n", encoding="utf-8")
    res2 = runner.invoke(
        app,
        [
            "report",
            "export",
            "--run",
            "run-001",
            "--ledger",
            str(db_path),
            "--reports-root",
            str(reports_root),
            "--json",
        ],
    )
    assert res2.exit_code == 0
    exp2 = Path(json.loads(res2.stdout)["report"]).parent
    assert exp2 == (reports_root / "run-001" / "export-002").resolve()
    assert "<!-- user note -->" in (exp1 / "index.html").read_text(encoding="utf-8")

    # Separate run starts at export-001 and legacy snapshotless run shows unknown fields.
    exp_run2 = allocate_export_dir(reports_root, "run-002")
    assert exp_run2 == reports_root / "run-002" / "export-001"
    with RunLedger(db_path) as ledger:
        build_offline_report(ledger, "run-002", exp_run2)
    manifest2 = json.loads((exp_run2 / "manifest.json").read_text(encoding="utf-8"))
    assert all(f["relative_path"] != "data/environment.json" for f in manifest2["files"])
    html2 = (exp_run2 / "index.html").read_text(encoding="utf-8")
    assert "deadbeef" in html2
    assert "unknown" in html2


def test_explicit_non_empty_or_overlapping_output_is_rejected(tmp_path: Path) -> None:
    db_path = tmp_path / "mosaic.db"
    out_dir = tmp_path / "existing"
    (out_dir / "data").mkdir(parents=True)
    html_file = out_dir / "index.html"
    manifest_file = out_dir / "manifest.json"
    html_file.write_text("<html>user page</html>", encoding="utf-8")
    manifest_file.write_text('{"run_id": "not-mosaic"}', encoding="utf-8")

    with RunLedger(db_path) as ledger:
        ledger.create_run("run-a")
        res = runner.invoke(
            app,
            [
                "report",
                "export",
                "--run",
                "run-a",
                "--ledger",
                str(db_path),
                "--output",
                str(out_dir),
                "--json",
            ],
        )
        assert res.exit_code == 1
        assert json.loads(res.stdout)["code"] == "invalid_output_dir"
        assert html_file.read_text(encoding="utf-8") == "<html>user page</html>"
        assert manifest_file.read_text(encoding="utf-8") == '{"run_id": "not-mosaic"}'

        # Overlapping ledger directory is rejected.
        try:
            build_offline_report(ledger, "run-a", tmp_path)
            raise AssertionError("Expected ValueError for overlapping output path")
        except ValueError:
            pass


def test_report_export_preserves_recorded_env_after_env_change(
    tmp_path: Path, monkeypatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    report_dir = tmp_path / "custom-report"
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

    # Explicit verification on an existing run_id is rejected rather than silently discarded.
    res_init_verify = runner.invoke(
        app,
        [
            "init",
            "--workspace",
            str(ws),
            "--run-id",
            "run-env",
            "--verify-gpu",
            "--assigned-gpus",
            "2",
        ],
    )
    assert res_init_verify.exit_code == 1
    assert "already exists" in res_init_verify.stdout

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

"""GPU-free unit tests for workload environment management and lockfiles."""

from __future__ import annotations

import json
import venv
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mosaic.cli.app import app
from mosaic.environments import (
    create_managed_environment,
    export_environment,
    inspect_existing_environment,
    install_dependencies,
    list_environments,
    remove_managed_environment,
    verify_environment,
)
from mosaic.probes import ProbeCommandOutput

runner = CliRunner()


def test_inspect_existing_environment_without_torch(tmp_path: Path) -> None:
    wl_venv = tmp_path / "rocm-only-venv"
    venv.create(wl_venv, symlinks=True, with_pip=False)
    wl_py = wl_venv / "bin" / "python"

    # Simulate base ROCm env with no PyTorch installed.
    def fake_runner(cmd: list[str]) -> ProbeCommandOutput:
        script = cmd[2]
        if '"probe_id": "python_info"' in script:
            return ProbeCommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "python_info",
                        "status": "ok",
                        "observed": {
                            "python_version": "3.12.3",
                            "python_executable": str(wl_py),
                            "prefix": str(wl_venv),
                            "base_prefix": "/usr",
                            "is_venv": True,
                        },
                    }
                ),
            )
        if '"probe_id": "package_inventory"' in script:
            return ProbeCommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "package_inventory",
                        "status": "ok",
                        "observed": {"packages": {"numpy": "2.0.0"}},
                    }
                ),
            )
        return ProbeCommandOutput(
            0,
            json.dumps(
                {
                    "schema_version": 1,
                    "probe_id": "torch_info",
                    "status": "missing",
                    "observed": {"installed": False},
                    "warnings": ["PyTorch is not installed."],
                }
            ),
        )

    rec = inspect_existing_environment(str(wl_py), name="rocm-only", runner=fake_runner)
    assert rec.mode == "existing"
    assert rec.torch_version is None
    assert rec.packages == {"numpy": "2.0.0"}

    # Refuses to install dependencies into existing user environment.
    install_res = install_dependencies(rec, ["sglang"])
    assert install_res.status == "refused"


def test_managed_environment_create_list_verify_export_and_cleanup(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    rec = create_managed_environment(ws, "baseline")
    assert rec.mode == "managed"
    assert (ws / "environments" / "baseline" / ".mosaic-owned.json").is_file()
    assert (ws / "locks" / "baseline.json").is_file()

    locks = list_environments(ws)
    assert [lk.name for lk in locks] == ["baseline"]

    verify_res = verify_environment(ws, "baseline", verify_gpu=False)
    assert verify_res["status"] == "passed"

    # Failed dependency install preserves diagnostics and leaves existing lock untouched.
    def fail_pip(_: list[str]) -> ProbeCommandOutput:
        return ProbeCommandOutput(1, "", "No matching distribution found for fake-pkg")

    dep_res = install_dependencies(rec, ["fake-pkg"], runner=fail_pip)
    assert dep_res.status == "failed"
    assert "No matching distribution" in (dep_res.error or "")

    # Export lockfile succeeds once and refuses to overwrite.
    exported = export_environment(ws, "baseline", tmp_path / "baseline-lock.json")
    assert exported.is_file()
    with pytest.raises(FileExistsError):
        export_environment(ws, "baseline", exported)

    # Cleanup refuses directories without MOSAIC ownership marker.
    foreign = ws / "environments" / "foreign"
    foreign.mkdir(parents=True)
    with pytest.raises(PermissionError):
        remove_managed_environment(ws, "foreign")
    assert foreign.is_dir()

    # Owned managed environment can be cleaned up cleanly.
    assert remove_managed_environment(ws, "baseline") is True
    assert not (ws / "environments" / "baseline").exists()


def test_cli_env_commands(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    out = tmp_path / "out.json"

    res_create = runner.invoke(
        app, ["env", "create", "baseline", "--workspace", str(ws), "--json"]
    )
    assert res_create.exit_code == 0
    assert json.loads(res_create.stdout)["mode"] == "managed"

    res_list = runner.invoke(app, ["env", "list", "--workspace", str(ws), "--json"])
    assert res_list.exit_code == 0
    assert json.loads(res_list.stdout)[0]["name"] == "baseline"

    res_verify = runner.invoke(
        app, ["env", "verify", "baseline", "--workspace", str(ws), "--json"]
    )
    assert res_verify.exit_code == 0
    assert json.loads(res_verify.stdout)["status"] == "passed"

    res_export = runner.invoke(
        app,
        ["env", "export", "baseline", "--workspace", str(ws), "--output", str(out), "--json"],
    )
    assert res_export.exit_code == 0
    assert out.is_file()

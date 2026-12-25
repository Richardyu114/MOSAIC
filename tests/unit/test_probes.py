"""GPU-free unit tests for standalone workload probes."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from mosaic.probes import ProbeCommandOutput
from mosaic.probes.gpu_smoke import run_gpu_smoke_probe
from mosaic.probes.gpu_visibility import run_gpu_visibility_probe
from mosaic.probes.package_inventory import run_package_inventory_probe
from mosaic.probes.python_info import run_python_info_probe
from mosaic.probes.rocm_info import run_rocm_info_probe
from mosaic.probes.torch_info import run_torch_info_probe


def test_python_and_package_probes_run_against_current_interpreter() -> None:
    py_res = run_python_info_probe(sys.executable)
    assert py_res.status == "ok"
    assert py_res.observed["python_executable"] == sys.executable

    pkg_res = run_package_inventory_probe(sys.executable, packages=("pydantic", "nonexistent-xyz"))
    assert pkg_res.status == "ok"
    assert "pydantic" in pkg_res.observed["packages"]
    assert "nonexistent-xyz" not in pkg_res.observed["packages"]


def test_rocm_info_probe_present_and_missing(tmp_path: Path) -> None:
    rocm_dir = tmp_path / "rocm"
    (rocm_dir / ".info").mkdir(parents=True)
    (rocm_dir / ".info" / "version").write_text("7.1.0\n", encoding="utf-8")

    ok_res = run_rocm_info_probe(
        rocm_root=rocm_dir,
        which=lambda name: f"/opt/rocm/bin/{name}" if name in {"hipcc", "amd-smi"} else None,
    )
    assert ok_res.status == "ok"
    assert ok_res.observed["rocm_version"] == "7.1.0"
    assert ok_res.observed["tools"]["hipcc"] is True
    assert ok_res.observed["tools"]["rocprofv3"] is False

    miss_res = run_rocm_info_probe(rocm_root=tmp_path / "nope", which=lambda _: None)
    assert miss_res.status == "missing"


def test_torch_visibility_and_smoke_probes_with_mock_runner() -> None:
    def missing_torch(_: list[str]) -> ProbeCommandOutput:
        return ProbeCommandOutput(
            0,
            json.dumps(
                {
                    "schema_version": 1,
                    "probe_id": "torch_info",
                    "probe_version": "1",
                    "status": "missing",
                    "observed": {"installed": False},
                    "warnings": ["PyTorch is not installed."],
                    "error": "No module named 'torch'",
                }
            ),
        )

    assert run_torch_info_probe("/fake/python", runner=missing_torch).status == "missing"

    def vis_ok(_: list[str]) -> ProbeCommandOutput:
        return ProbeCommandOutput(
            0,
            json.dumps(
                {
                    "schema_version": 1,
                    "probe_id": "gpu_visibility",
                    "probe_version": "1",
                    "status": "ok",
                    "observed": {
                        "visible_count": 2,
                        "backend": "HIP",
                        "devices": [
                            {"index": 0, "name": "MI325X", "arch": "gfx942"},
                            {"index": 1, "name": "MI325X", "arch": "gfx942"},
                        ],
                    },
                    "warnings": [],
                    "error": None,
                }
            ),
        )

    vis = run_gpu_visibility_probe("/fake/python", runner=vis_ok)
    assert vis.status == "ok"
    assert vis.observed["visible_count"] == 2
    assert vis.observed["backend"] == "HIP"

    def smoke_fail(_: list[str]) -> ProbeCommandOutput:
        return ProbeCommandOutput(
            0,
            json.dumps(
                {
                    "schema_version": 1,
                    "probe_id": "gpu_smoke",
                    "probe_version": "1",
                    "status": "failed",
                    "observed": {
                        "verified_count": 1,
                        "results": [
                            {"index": 0, "status": "passed", "checksum": 4096.0},
                            {"index": 1, "status": "failed", "error": "HIP OOM"},
                        ],
                    },
                    "warnings": [],
                    "error": "Verified 1/2 visible devices.",
                }
            ),
        )

    smoke = run_gpu_smoke_probe("/fake/python", runner=smoke_fail)
    assert smoke.status == "failed"
    assert smoke.observed["verified_count"] == 1
    assert smoke.error == "Verified 1/2 visible devices."

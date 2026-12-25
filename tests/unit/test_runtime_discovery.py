"""GPU-free unit tests for in-container runtime discovery."""

from __future__ import annotations

import json
from pathlib import Path

from mosaic.domain.states import CapabilityStatus
from mosaic.runtime import CommandOutput, discover_runtime


def test_discover_runtime_separates_inventory_and_visibility_hints(tmp_path: Path) -> None:
    rocm_dir = tmp_path / "rocm"
    (rocm_dir / ".info").mkdir(parents=True)
    (rocm_dir / ".info" / "version").write_text("7.1.0\n", encoding="utf-8")

    fake_tools = {
        "rocminfo": "/opt/rocm/bin/rocminfo",
        "amd-smi": "/opt/rocm/bin/amd-smi",
        "uv": "/usr/local/bin/uv",
        "systemctl": "/usr/bin/systemctl",
    }

    def fake_runner(cmd: list[str]) -> CommandOutput:
        if cmd[0] == "rocminfo":
            return CommandOutput(0, "  Name:                    gfx942\n")
        if cmd[0] == "amd-smi":
            return CommandOutput(
                0,
                "GPU 0\n  UUID: 0x0001\nGPU 1\n  UUID: 0x0002\n",
            )
        if len(cmd) > 2 and '"probe_id": "gpu_visibility"' in cmd[2]:
            return CommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "gpu_visibility",
                        "status": "unavailable",
                        "observed": {"visible_count": None, "devices": [], "backend": "unknown"},
                    }
                ),
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    snapshot = discover_runtime(
        tmp_path,
        skip_gpu_probes=False,
        command_runner=fake_runner,
        which=fake_tools.get,
        env={"HIP_VISIBLE_DEVICES": "0", "ROCR_VISIBLE_DEVICES": "0,1"},
        rocm_root=rocm_dir,
        frameworks={"sglang": "0.5.0"},
        container_marker_exists=True,
    )

    assert snapshot.runtime == "in_container"
    assert snapshot.policy.host_mutation == "forbidden"
    assert snapshot.policy.container_management == "forbidden"
    assert snapshot.devices.inventory_count == 2
    assert snapshot.devices.uuids == ["0x0001", "0x0002"]
    assert snapshot.devices.visible is None
    assert snapshot.devices.visibility_verified is False
    assert snapshot.devices.visibility_hints == {
        "HIP_VISIBLE_DEVICES": ["0"],
        "ROCR_VISIBLE_DEVICES": ["0", "1"],
    }
    assert any("Multiple device visibility masks" in w for w in snapshot.warnings)
    assert any("differs from management inventory" in w for w in snapshot.warnings)

    # Tool presence does not equal verified authorized capability.
    assert snapshot.capabilities.tools_present["uv"] is True
    assert snapshot.capabilities.tools_present["systemctl"] is True
    assert snapshot.capabilities.package_install == CapabilityStatus.UNKNOWN
    assert snapshot.capabilities.detached_worker == CapabilityStatus.UNKNOWN


def test_discover_runtime_unverified_capabilities_without_container_marker(tmp_path: Path) -> None:
    snapshot = discover_runtime(
        tmp_path,
        skip_gpu_probes=True,
        which=lambda name: f"/usr/bin/{name}" if name in {"systemctl", "pip"} else None,
        env={},
        rocm_root=tmp_path / "missing-rocm",
        frameworks={},
        container_marker_exists=False,
    )
    assert snapshot.container_detected is False
    assert snapshot.capabilities.detached_worker == CapabilityStatus.UNKNOWN
    assert snapshot.capabilities.package_install == CapabilityStatus.UNKNOWN
    assert snapshot.capabilities.tools_present["systemctl"] is True


def test_discover_runtime_queries_separate_workload_interpreter(tmp_path: Path) -> None:
    wl_python = tmp_path / "workload-venv" / "bin" / "python"
    wl_python.parent.mkdir(parents=True)
    wl_python.write_text("", encoding="utf-8")

    seen_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> CommandOutput:
        seen_cmds.append(cmd)
        if cmd[0] == str(wl_python):
            payload = {
                "python_executable": str(wl_python),
                "python_version": "3.11.9",
                "frameworks": {"sglang": "9.9.9"},
            }
            return CommandOutput(0, json.dumps(payload))
        raise AssertionError(f"Unexpected command: {cmd}")

    snapshot = discover_runtime(
        tmp_path,
        skip_gpu_probes=True,
        workload_python=wl_python,
        command_runner=fake_runner,
        env={},
        rocm_root=tmp_path / "missing-rocm",
    )

    assert len(seen_cmds) == 1
    assert seen_cmds[0][0] == str(wl_python)
    assert snapshot.base.workload_python_executable == str(wl_python)
    assert snapshot.base.workload_python_version == "3.11.9"
    assert snapshot.base.frameworks == {"sglang": "9.9.9"}


def test_discover_runtime_two_real_symlinked_venvs_sharing_base_python(tmp_path: Path) -> None:
    import venv

    wl_venv = tmp_path / "wl-venv"
    venv.create(wl_venv, symlinks=True, with_pip=False)
    wl_python = wl_venv / "bin" / "python"

    # Put fake sglang distribution metadata inside the workload venv only.
    site_packages = next(wl_venv.glob("lib/python*/site-packages"))
    dist_info = site_packages / "sglang-9.9.9.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: sglang\nVersion: 9.9.9\n",
        encoding="utf-8",
    )

    control_snap = discover_runtime(
        tmp_path,
        skip_gpu_probes=True,
        env={},
        rocm_root=tmp_path / "missing-rocm",
    )
    wl_snap = discover_runtime(
        tmp_path,
        skip_gpu_probes=True,
        workload_python=wl_python,
        env={},
        rocm_root=tmp_path / "missing-rocm",
    )

    assert wl_snap.base.workload_python_executable == str(wl_python)
    assert wl_snap.base.frameworks.get("sglang") == "9.9.9"
    assert wl_snap.fingerprint != control_snap.fingerprint


def test_discover_runtime_skip_gpu_probes_never_runs_gpu_commands(tmp_path: Path) -> None:
    def fail_if_called(cmd: list[str]) -> CommandOutput:
        raise AssertionError(f"Should not execute GPU probes when skipped: {cmd}")

    snapshot = discover_runtime(
        tmp_path,
        skip_gpu_probes=True,
        command_runner=fail_if_called,
        which=lambda _: "/usr/bin/fake",
        env={"HIP_VISIBLE_DEVICES": "0,1,2,3"},
        rocm_root=tmp_path / "missing-rocm",
        frameworks={},
        container_marker_exists=True,
    )

    assert snapshot.devices.gpu_smoke == "skipped"
    assert snapshot.devices.visible is None
    assert snapshot.devices.visibility_hints == {"HIP_VISIBLE_DEVICES": ["0", "1", "2", "3"]}
    assert any("--no-gpu-probes" in w for w in snapshot.warnings)


def test_discover_runtime_verifies_visibility_and_gpu_smoke_with_mocks(tmp_path: Path) -> None:
    def fake_runner(cmd: list[str]) -> CommandOutput:
        if cmd[0] == "rocminfo":
            return CommandOutput(0, "  Name:                    gfx942\n")
        if cmd[0] == "amd-smi":
            return CommandOutput(
                0,
                "GPU 0\n  UUID: 0x01\nGPU 1\n  UUID: 0x02\nGPU 2\n  UUID: 0x03\n",
            )
        script = cmd[2] if len(cmd) > 2 else ""
        if '"probe_id": "gpu_visibility"' in script:
            return CommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "gpu_visibility",
                        "status": "ok",
                        "observed": {
                            "visible_count": 1,
                            "backend": "HIP",
                            "devices": [{"index": 0, "name": "MI325X", "arch": "gfx942"}],
                        },
                    }
                ),
            )
        if '"probe_id": "gpu_smoke"' in script:
            return CommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "gpu_smoke",
                        "status": "ok",
                        "observed": {
                            "verified_count": 1,
                            "results": [{"index": 0, "status": "passed", "checksum": 4096.0}],
                        },
                    }
                ),
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    snapshot = discover_runtime(
        tmp_path,
        skip_gpu_probes=False,
        verify_gpu=True,
        command_runner=fake_runner,
        which=lambda name: f"/opt/rocm/bin/{name}" if name in {"rocminfo", "amd-smi"} else None,
        env={"HIP_VISIBLE_DEVICES": "0"},
        rocm_root=tmp_path / "missing-rocm",
        frameworks={"torch": "2.11.0+rocm"},
        container_marker_exists=True,
    )

    assert snapshot.devices.inventory_count == 3
    assert snapshot.devices.visibility_hints == {"HIP_VISIBLE_DEVICES": ["0"]}
    assert snapshot.devices.visible == 1
    assert snapshot.devices.visibility_verified is True
    assert snapshot.devices.verified_count == 1
    assert snapshot.devices.runtime_backend == "HIP"
    assert snapshot.devices.gpu_smoke == "passed"
    assert snapshot.devices.visibility_source is not None
    assert len(snapshot.devices.runtime_devices) == 1


def test_device_sufficiency_conflict_and_permission_denied(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from mosaic.cli.app import app
    from mosaic.runtime import check_device_sufficiency

    # Issue #2 A4: inventory=8, assigned=4, mask=8, runtime_visible=2 -> target=8 must report gap.
    def fake_runner(cmd: list[str]) -> CommandOutput:
        if cmd[0] == "rocminfo":
            return CommandOutput(0, "  Name:                    gfx942\n")
        if cmd[0] == "amd-smi":
            uuids = "\n".join(f"GPU {i}\n  UUID: 0x{i:02d}" for i in range(8))
            return CommandOutput(0, uuids)
        if len(cmd) > 2 and '"probe_id": "gpu_visibility"' in cmd[2]:
            return CommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "gpu_visibility",
                        "status": "ok",
                        "observed": {
                            "visible_count": 2,
                            "backend": "HIP",
                            "devices": [
                                {"index": 0, "name": "MI325X", "arch": "gfx942"},
                                {"index": 1, "name": "MI325X", "arch": "gfx942"},
                            ],
                        },
                    }
                ),
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    snap = discover_runtime(
        tmp_path,
        assigned_gpus=4,
        command_runner=fake_runner,
        which=lambda name: f"/opt/rocm/bin/{name}" if name in {"rocminfo", "amd-smi"} else None,
        env={"HIP_VISIBLE_DEVICES": "0,1,2,3,4,5,6,7"},
        rocm_root=tmp_path / "no-rocm",
        frameworks={"torch": "2.11.0+rocm"},
        container_marker_exists=True,
    )
    ok, msg = check_device_sufficiency(snap, required_gpus=8)
    assert ok is False
    assert "effective 2" in msg
    assert "required 8" in msg

    # Permission denied probe failure is recorded explicitly.
    def denied_runner(cmd: list[str]) -> CommandOutput:
        return CommandOutput(13, "", "Permission denied accessing /dev/kfd")

    denied = discover_runtime(
        tmp_path,
        command_runner=denied_runner,
        which=lambda _: None,
        env={},
        rocm_root=tmp_path / "no-rocm",
        frameworks={"torch": "2.11.0+rocm"},
        container_marker_exists=True,
    )
    assert denied.devices.visibility_verified is False
    assert denied.devices.visible is None
    assert "Permission denied" in (denied.devices.visibility_failure_reason or "")

    # Conflicting CLI flags (--no-gpu-probes + --verify-gpu) return structured error.
    res = CliRunner().invoke(
        app, ["doctor", "--no-gpu-probes", "--verify-gpu", "--json"]
    )
    assert res.exit_code == 1
    assert json.loads(res.stdout)["code"] == "conflicting_options"


def test_compute_probe_bounded_to_platform_allocation_and_partial_failure(tmp_path: Path) -> None:
    from mosaic.runtime import check_device_sufficiency

    def make_runner(visible_count: int, *, smoke_verified: int | None = None, vis_ok: bool = True):
        smoke_called = False

        def runner(cmd: list[str]) -> CommandOutput:
            nonlocal smoke_called
            if len(cmd) > 2 and '"probe_id": "gpu_visibility"' in cmd[2]:
                if not vis_ok:
                    return CommandOutput(1, "", "visibility failed")
                return CommandOutput(
                    0,
                    json.dumps(
                        {
                            "schema_version": 1,
                            "probe_id": "gpu_visibility",
                            "status": "ok",
                            "observed": {
                                "visible_count": visible_count,
                                "backend": "HIP",
                                "devices": [
                                    {"index": i, "name": "MI325X", "arch": "gfx942"}
                                    for i in range(visible_count)
                                ],
                            },
                        }
                    ),
                )
            if len(cmd) > 2 and '"probe_id": "gpu_smoke"' in cmd[2]:
                smoke_called = True
                vc = smoke_verified if smoke_verified is not None else visible_count
                ok = vc == visible_count and visible_count > 0
                return CommandOutput(
                    0,
                    json.dumps(
                        {
                            "schema_version": 1,
                            "probe_id": "gpu_smoke",
                            "status": "ok" if ok else "failed",
                            "observed": {"verified_count": vc, "results": []},
                            "error": None if ok else f"Verified {vc}/{visible_count}",
                        }
                    ),
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        return runner, lambda: smoke_called

    # assigned=0 skips smoke
    r0, called0 = make_runner(2)
    s0 = discover_runtime(
        tmp_path, verify_gpu=True, assigned_gpus=0, command_runner=r0,
        which=lambda _: None, env={}, rocm_root=tmp_path / "no", frameworks={"torch": "2.11"},
    )
    assert called0() is False
    assert s0.devices.gpu_smoke == "skipped"

    # assigned=1 < visible=2 skips smoke
    r1, called1 = make_runner(2)
    s1 = discover_runtime(
        tmp_path, verify_gpu=True, assigned_gpus=1, command_runner=r1,
        which=lambda _: None, env={}, rocm_root=tmp_path / "no", frameworks={"torch": "2.11"},
    )
    assert called1() is False
    assert s1.devices.gpu_smoke == "skipped"

    # failed visibility skips smoke
    rv, called_v = make_runner(2, vis_ok=False)
    sv = discover_runtime(
        tmp_path, verify_gpu=True, assigned_gpus=2, command_runner=rv,
        which=lambda _: None, env={}, rocm_root=tmp_path / "no", frameworks={"torch": "2.11"},
    )
    assert called_v() is False
    assert sv.devices.gpu_smoke == "unknown"

    # partial compute failure (1/2) must NOT satisfy sufficiency for 2 GPUs
    rp, called_p = make_runner(2, smoke_verified=1)
    sp = discover_runtime(
        tmp_path, verify_gpu=True, assigned_gpus=2, command_runner=rp,
        which=lambda _: None, env={}, rocm_root=tmp_path / "no", frameworks={"torch": "2.11"},
    )
    assert called_p() is True
    assert sp.devices.gpu_smoke == "failed"
    assert sp.devices.verified_count == 1
    ok, _ = check_device_sufficiency(sp, 2)
    assert ok is False


def test_amd_smi_parser_counts_one_record_per_gpu() -> None:
    from mosaic.runtime.discovery import _parse_amd_smi_devices

    # Both UUID and ASIC_SERIAL present -> still 2 devices, NOT 4.
    both_output = (
        "GPU: 0\n"
        "    ASIC:\n"
        "        UUID: uuid-0\n"
        "        ASIC_SERIAL: 0xAAA\n"
        "        TARGET_GRAPHICS_VERSION: gfx942\n"
        "GPU: 1\n"
        "    ASIC:\n"
        "        UUID: N/A\n"
        "        ASIC_SERIAL: 0xBBB\n"
        "        TARGET_GRAPHICS_VERSION: gfx942\n"
    )
    devs = _parse_amd_smi_devices(both_output)
    assert len(devs) == 2
    assert devs[0]["uuid"] == "uuid-0"
    assert devs[0]["asic_serial"] == "0xAAA"
    assert devs[1]["uuid"] is None
    assert devs[1]["asic_serial"] == "0xBBB"

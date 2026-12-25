"""GPU-free unit tests for in-container runtime discovery."""

from __future__ import annotations

from pathlib import Path

from mosaic.domain.states import CapabilityStatus
from mosaic.runtime import CommandOutput, discover_runtime


def test_discover_runtime_with_mocked_probes(tmp_path: Path) -> None:
    rocm_dir = tmp_path / "rocm"
    (rocm_dir / ".info").mkdir(parents=True)
    (rocm_dir / ".info" / "version").write_text("7.1.0\n", encoding="utf-8")

    fake_tools = {
        "rocminfo": "/opt/rocm/bin/rocminfo",
        "amd-smi": "/opt/rocm/bin/amd-smi",
        "uv": "/usr/local/bin/uv",
    }

    def fake_runner(cmd: list[str]) -> CommandOutput:
        if cmd[0] == "rocminfo":
            return CommandOutput(0, "  Name:                    gfx942\n")
        if cmd[0] == "amd-smi":
            return CommandOutput(
                0,
                "GPU 0\n  UUID: 0x0001\nGPU 1\n  UUID: 0x0002\n",
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    snapshot = discover_runtime(
        tmp_path,
        skip_gpu_probes=False,
        command_runner=fake_runner,
        which=fake_tools.get,
        env={"ROCR_VISIBLE_DEVICES": "0,1"},
        rocm_root=rocm_dir,
        frameworks={"sglang": "0.5.0"},
        container_marker_exists=True,
    )

    assert snapshot.runtime == "in_container"
    assert snapshot.policy.host_mutation == "forbidden"
    assert snapshot.policy.container_management == "forbidden"
    assert snapshot.container_detected is True
    assert snapshot.base.rocm_userspace == CapabilityStatus.AVAILABLE
    assert snapshot.base.rocm_version == "7.1.0"
    assert snapshot.devices.arch == ["gfx942"]
    assert snapshot.devices.visible == 2
    assert snapshot.devices.uuids == ["0x0001", "0x0002"]
    assert snapshot.capabilities.hip_compiler == CapabilityStatus.UNAVAILABLE
    assert snapshot.capabilities.package_install == CapabilityStatus.AVAILABLE
    assert len(snapshot.fingerprint) == 16


def test_discover_runtime_skip_gpu_probes_never_runs_commands(tmp_path: Path) -> None:
    def fail_if_called(cmd: list[str]) -> CommandOutput:
        raise AssertionError(f"Should not execute any command when skipping GPU probes: {cmd}")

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
    assert snapshot.devices.visible == 4
    assert any("--no-gpu-probes" in w for w in snapshot.warnings)

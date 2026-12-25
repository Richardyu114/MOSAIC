"""Read-only in-container runtime discovery.

Supports skipping GPU probes (`skip_gpu_probes=True`) and injecting a fake
command runner for GPU-free unit testing.
"""

from __future__ import annotations

import importlib.metadata
import os
import platform
import shutil
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from mosaic.domain.states import CapabilityStatus
from mosaic.runtime.capabilities import (
    BaseEnvInfo,
    CapabilitiesInfo,
    DeviceInfo,
    PolicyInfo,
    RuntimeSnapshot,
    WorkspaceInfo,
)
from mosaic.runtime.fingerprint import compute_env_fingerprint


@dataclass(frozen=True)
class CommandOutput:
    returncode: int
    stdout: str
    stderr: str = ""


CommandRunner = Callable[[list[str]], CommandOutput]


def _default_command_runner(cmd: list[str]) -> CommandOutput:
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return CommandOutput(proc.returncode, proc.stdout, proc.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        return CommandOutput(127, "", str(exc))


def _default_which(name: str) -> str | None:
    return shutil.which(name)


def _detect_rocm_version(rocm_root: Path) -> str | None:
    for candidate in (rocm_root / ".info" / "version", rocm_root / ".info" / "version-dev"):
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return text.splitlines()[0]
    return None


def _detect_installed_frameworks() -> dict[str, str]:
    found: dict[str, str] = {}
    for pkg in ("torch", "triton", "sglang", "vllm", "aiter"):
        try:
            found[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            continue
    return found


def _parse_visible_count_from_env(env: Mapping[str, str]) -> int | None:
    for key in ("ROCR_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES"):
        raw = env.get(key)
        if raw is not None and raw.strip() != "":
            tokens = [t.strip() for t in raw.split(",") if t.strip()]
            return len(tokens)
    return None


def _parse_rocminfo_arch(stdout: str) -> list[str]:
    archs: set[str] = set()
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("Name:") and "gfx" in stripped:
            parts = stripped.split()
            for part in parts:
                if part.startswith("gfx"):
                    archs.add(part)
    return sorted(archs)


def _parse_amd_smi_uuids(stdout: str) -> list[str]:
    uuids: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if "UUID" in stripped and ":" in stripped:
            value = stripped.split(":", 1)[1].strip()
            if value:
                uuids.append(value)
    return uuids


def discover_runtime(
    workspace_path: str | Path = ".",
    *,
    skip_gpu_probes: bool = False,
    command_runner: CommandRunner | None = None,
    which: Callable[[str], str | None] = _default_which,
    env: Mapping[str, str] | None = None,
    rocm_root: Path = Path("/opt/rocm"),
    frameworks: dict[str, str] | None = None,
    container_marker_exists: bool | None = None,
) -> RuntimeSnapshot:
    """Inspect the current container environment without mutating anything."""
    run_cmd = command_runner or _default_command_runner
    env_map = env if env is not None else os.environ
    ws = Path(workspace_path).resolve()

    container_detected = (
        container_marker_exists
        if container_marker_exists is not None
        else (Path("/.dockerenv").exists() or Path("/run/.containerenv").exists())
    )

    warnings: list[str] = []
    if env_map.get("DOCKER_HOST") or Path("/var/run/docker.sock").exists():
        warnings.append(
            "Docker control interface detected; MOSAIC v0.1 stays strictly in-container "
            "and forbids host or container management."
        )

    rocm_version = _detect_rocm_version(rocm_root)
    rocm_status = (
        CapabilityStatus.AVAILABLE
        if (rocm_version is not None or rocm_root.exists())
        else CapabilityStatus.UNKNOWN
    )

    installed_frameworks = (
        frameworks if frameworks is not None else _detect_installed_frameworks()
    )

    device_info = DeviceInfo(
        visible=_parse_visible_count_from_env(env_map),
        gpu_smoke="skipped" if skip_gpu_probes else "pending",
    )

    if skip_gpu_probes:
        warnings.append("GPU probes skipped (--no-gpu-probes); device state is unverified.")
    else:
        if which("rocminfo"):
            out = run_cmd(["rocminfo"])
            if out.returncode == 0:
                device_info.arch = _parse_rocminfo_arch(out.stdout)
            else:
                warnings.append(f"rocminfo exited with code {out.returncode}")
        if which("amd-smi"):
            out = run_cmd(["amd-smi", "static", "--asic"])
            if out.returncode == 0:
                uuids = _parse_amd_smi_uuids(out.stdout)
                if uuids:
                    device_info.uuids = uuids
                    device_info.visible = len(uuids)
            else:
                warnings.append(f"amd-smi exited with code {out.returncode}")

    hip_compiler = (
        CapabilityStatus.AVAILABLE if which("hipcc") else CapabilityStatus.UNAVAILABLE
    )
    rocm_profiler = (
        CapabilityStatus.AVAILABLE
        if (which("rocprofv3") or which("rocprof-compute") or which("rocprof"))
        else CapabilityStatus.UNAVAILABLE
    )
    torch_profiler = (
        CapabilityStatus.AVAILABLE
        if "torch" in installed_frameworks
        else CapabilityStatus.UNKNOWN
    )
    detached_worker = (
        CapabilityStatus.AVAILABLE
        if which("systemctl") and container_detected is False
        else CapabilityStatus.UNKNOWN
    )
    package_install = (
        CapabilityStatus.AVAILABLE
        if (which("uv") or which("pip") or which("pip3"))
        else CapabilityStatus.UNAVAILABLE
    )

    writable = ws.exists() and os.access(ws, os.W_OK)
    snapshot = RuntimeSnapshot(
        container_detected=container_detected,
        devices=device_info,
        base=BaseEnvInfo(
            os=f"{platform.system()} {platform.release()}",
            python_version=platform.python_version(),
            python_executable=os.sys.executable,
            rocm_userspace=rocm_status,
            rocm_version=rocm_version,
            frameworks=installed_frameworks,
        ),
        workspace=WorkspaceInfo(
            path=str(ws),
            exists=ws.exists(),
            writable=writable,
            persistence="unknown",
        ),
        capabilities=CapabilitiesInfo(
            local_process=CapabilityStatus.AVAILABLE,
            package_install=package_install,
            hip_compiler=hip_compiler,
            torch_profiler=torch_profiler,
            rocm_profiler=rocm_profiler,
            hardware_counters=CapabilityStatus.UNKNOWN,
            detached_worker=detached_worker,
        ),
        policy=PolicyInfo(),
        warnings=warnings,
    )
    snapshot.fingerprint = compute_env_fingerprint(snapshot)
    return snapshot

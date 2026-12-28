"""Read-only in-container runtime discovery.

Separates control and workload interpreters, management inventory from runtime
device visibility, and tool presence from verified authorized capabilities.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mosaic.domain.states import CapabilityStatus
from mosaic.runner import (
    ExecutionRequest,
    ExecutionStatus,
    LocalProcessRunner,
    ResourceLimits,
)
from mosaic.runtime.capabilities import (
    BaseEnvInfo,
    CapabilitiesInfo,
    DeviceInfo,
    PolicyInfo,
    RuntimeSnapshot,
    WorkspaceInfo,
)
from mosaic.runtime.fingerprint import compute_env_fingerprint

_FRAMEWORK_PACKAGES = ("torch", "triton", "sglang", "vllm", "aiter")
_VISIBILITY_ENV_VARS = ("ROCR_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES")
_METADATA_SNIPPET = (
    "import importlib.metadata, json, platform, sys; "
    f"pkgs = {_FRAMEWORK_PACKAGES!r}; "
    "found = {}; "
    "\nfor p in pkgs:\n"
    "    try:\n"
    "        found[p] = importlib.metadata.version(p)\n"
    "    except importlib.metadata.PackageNotFoundError:\n"
    "        pass\n"
    "print(json.dumps({'python_version': platform.python_version(), "
    "'python_executable': sys.executable, 'frameworks': found}))"
)


@dataclass(frozen=True)
class CommandOutput:
    returncode: int
    stdout: str
    stderr: str = ""


CommandRunner = Callable[[list[str]], CommandOutput]


def _default_command_runner(cmd: list[str]) -> CommandOutput:
    runner = LocalProcessRunner()
    req = ExecutionRequest(
        execution_id="discovery",
        executable=cmd[0],
        arguments=cmd[1:],
        capture_stdout_for_parsing=True,
        resources=ResourceLimits(timeout_seconds=60.0),
    )
    res = runner.run(req)
    if res.status == ExecutionStatus.TIMED_OUT:
        return CommandOutput(124, "", res.error or f"Command '{cmd[0]}' timed out after 60s")
    if res.status == ExecutionStatus.LAUNCH_FAILED:
        return CommandOutput(127, "", res.error or "launch failed")
    if res.status == ExecutionStatus.CANCELLED:
        return CommandOutput(130, "", res.error or "cancelled")
    if not res.cleaned_up or res.status == ExecutionStatus.FAILED:
        rc = res.returncode if (res.returncode is not None and res.returncode != 0) else 1
        return CommandOutput(rc, "", res.error or res.stderr_tail or res.stdout_tail)
    if res.stdout_truncated:
        return CommandOutput(
            125,
            "",
            "Command output truncated at capture limit; refusing incomplete structured evidence.",
        )
    return CommandOutput(0, res.stdout_raw or "", res.stderr_tail)


def _default_which(name: str) -> str | None:
    return shutil.which(name)


def _detect_rocm_version(rocm_root: Path) -> str | None:
    for candidate in (rocm_root / ".info" / "version", rocm_root / ".info" / "version-dev"):
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return text.splitlines()[0]
    return None


def _detect_local_frameworks() -> dict[str, str]:
    found: dict[str, str] = {}
    for pkg in _FRAMEWORK_PACKAGES:
        try:
            found[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            continue
    return found


def _inspect_workload_python(
    workload_python: str | None,
    run_cmd: CommandRunner,
) -> tuple[str, str, dict[str, str], list[str]]:
    """Inspect package metadata using the selected workload Python interpreter."""
    control_exe = sys.executable
    control_ver = platform.python_version()
    warnings: list[str] = []

    if workload_python is None:
        return control_exe, control_ver, _detect_local_frameworks(), warnings

    # Preserve symlinked venv paths: two venvs can share the same resolved base binary
    # while having completely different pyvenv.cfg and site-packages.
    selected = os.path.abspath(workload_python)
    if selected == os.path.abspath(control_exe):
        return control_exe, control_ver, _detect_local_frameworks(), warnings

    out = run_cmd([selected, "-c", _METADATA_SNIPPET])
    if out.returncode != 0:
        warnings.append(
            f"Failed to inspect workload interpreter '{selected}' (rc={out.returncode}); "
            "framework versions are unknown."
        )
        return selected, "unknown", {}, warnings

    try:
        payload = json.loads(out.stdout)
        return (
            str(payload.get("python_executable", selected)),
            str(payload.get("python_version", "unknown")),
            {str(k): str(v) for k, v in dict(payload.get("frameworks", {})).items()},
            warnings,
        )
    except (json.JSONDecodeError, TypeError, ValueError):
        warnings.append(
            f"Invalid metadata response from workload interpreter '{selected}'; "
            "framework versions are unknown."
        )
        return selected, "unknown", {}, warnings


def _parse_visibility_hints(env: Mapping[str, str]) -> dict[str, list[str]]:
    hints: dict[str, list[str]] = {}
    for key in _VISIBILITY_ENV_VARS:
        raw = env.get(key)
        if raw is not None and raw.strip() != "":
            hints[key] = [t.strip() for t in raw.split(",") if t.strip()]
    return hints


def _parse_rocminfo_arch(stdout: str) -> list[str]:
    archs: set[str] = set()
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("Name:") and "gfx" in stripped:
            for part in stripped.split():
                if part.startswith("gfx"):
                    archs.add(part)
    return sorted(archs)


def _parse_amd_smi_devices(stdout: str) -> list[dict[str, Any]]:
    """Parse one inventory record per GPU block from `amd-smi static --asic` output."""
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("GPU:") or (
            stripped.startswith("GPU ") and len(stripped.split()) >= 2 and stripped.split()[1].rstrip(":").isdigit()
        ):
            if current:
                blocks.append(current)
            current = [stripped]
        elif current:
            current.append(stripped)
    if current:
        blocks.append(current)

    devices: list[dict[str, Any]] = []
    for idx, block in enumerate(blocks):
        header = block[0]
        raw_id = header.split(":", 1)[1].strip() if ":" in header else header.split()[1].strip()
        mgmt_id: int | str = int(raw_id) if raw_id.isdigit() else raw_id
        uuid_val: str | None = None
        serial_val: str | None = None
        arch_val: str | None = None
        for entry in block[1:]:
            if ":" not in entry:
                continue
            key, raw_val = entry.split(":", 1)
            key_u = key.strip().upper()
            val = raw_val.strip()
            if not val or val.upper() in {"N/A", "NA", "NONE", "UNKNOWN"}:
                continue
            if key_u == "UUID" or (key_u.endswith("_UUID") and uuid_val is None):
                uuid_val = val
            elif key_u == "ASIC_SERIAL":
                serial_val = val
            elif key_u == "TARGET_GRAPHICS_VERSION":
                arch_val = val
        devices.append(
            {
                "management_id": mgmt_id if mgmt_id is not None else idx,
                "uuid": uuid_val,
                "asic_serial": serial_val,
                "arch": arch_val,
            }
        )
    return devices


def evaluate_compute_precheck(
    *,
    visibility_verified: bool,
    visible_count: int | None,
    assigned_gpus: int | None,
) -> tuple[bool, str, str | None]:
    """Shared pre-dispatch guard for compute smoke probes across doctor, init, and env verify.

    Returns `(allowed, fallback_status, reason)`.
    """
    if not visibility_verified or visible_count is None:
        return (
            False,
            "unknown",
            "Skipping GPU smoke verification because runtime device visibility is unverified.",
        )
    if assigned_gpus is not None and assigned_gpus == 0:
        return (
            False,
            "skipped",
            "Skipping GPU smoke verification: platform assigned 0 GPUs.",
        )
    if assigned_gpus is not None and assigned_gpus < visible_count:
        return (
            False,
            "skipped",
            f"Skipping GPU smoke verification: allocation mismatch "
            f"(assigned={assigned_gpus} < runtime_visible={visible_count}) "
            "and no mapping identifies which devices belong to this grant.",
        )
    return True, "pending", None


def check_device_sufficiency(
    snapshot: RuntimeSnapshot,
    required_gpus: int,
    *,
    require_compute: bool = False,
) -> tuple[bool, str]:
    """Check whether confirmed runtime (and optionally compute-verified) devices satisfy `required_gpus`.

    Never uses management inventory or unverified visibility masks to satisfy
    a device requirement. When `require_compute=True` or when a compute smoke
    test ran (`gpu_smoke` is `passed` or `failed`), compute readiness is enforced.
    """
    if required_gpus < 1:
        raise ValueError("required_gpus must be >= 1")
    d = snapshot.devices
    must_verify_compute = require_compute or d.gpu_smoke in {"passed", "failed"}
    if must_verify_compute:
        if d.gpu_smoke != "passed" or d.verified_count is None:
            return (
                False,
                f"Compute verification not passed for requirement {required_gpus} "
                f"(gpu_smoke={d.gpu_smoke}, verified_count={d.verified_count}, "
                f"assigned={d.assigned}, runtime_visible={d.visible}).",
            )
        effective_compute = d.verified_count
        if d.assigned is not None:
            effective_compute = min(effective_compute, d.assigned)
        if effective_compute >= required_gpus:
            return True, f"Sufficient compute-verified devices: {effective_compute} >= {required_gpus}."
        return (
            False,
            f"Insufficient compute-verified devices: required {required_gpus}, "
            f"verified {effective_compute} (assigned={d.assigned}, "
            f"runtime_visible={d.visible}, gpu_smoke={d.gpu_smoke}).",
        )

    if d.visibility_verified and d.visible is not None:
        effective = d.visible
        if d.assigned is not None:
            effective = min(effective, d.assigned)
        if effective >= required_gpus:
            return True, f"Sufficient devices: {effective} >= {required_gpus}."
        return (
            False,
            f"Insufficient devices: required {required_gpus}, effective {effective} "
            f"(assigned={d.assigned}, inventory={d.inventory_count}, "
            f"runtime_visible={d.visible}).",
        )
    return (
        False,
        f"Unverified device visibility for requirement {required_gpus} "
        f"(assigned={d.assigned}, inventory={d.inventory_count}, "
        f"visibility_hints={d.visibility_hints}).",
    )


def discover_runtime(
    workspace_path: str | Path = ".",
    *,
    skip_gpu_probes: bool = False,
    verify_gpu: bool = False,
    assigned_gpus: int | None = None,
    workload_python: str | Path | None = None,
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

    control_exe = sys.executable
    control_ver = platform.python_version()
    if frameworks is not None:
        wl_exe = str(workload_python) if workload_python is not None else control_exe
        wl_ver = "unknown" if workload_python is not None and str(workload_python) != control_exe else control_ver
        installed_frameworks = dict(frameworks)
    else:
        wl_exe, wl_ver, installed_frameworks, wl_warnings = _inspect_workload_python(
            str(workload_python) if workload_python is not None else None,
            run_cmd,
        )
        warnings.extend(wl_warnings)

    visibility_hints = _parse_visibility_hints(env_map)
    if len(visibility_hints) > 1:
        warnings.append(
            f"Multiple device visibility masks set ({', '.join(sorted(visibility_hints))}); "
            "effective runtime visibility requires in-interpreter verification."
        )

    device_info = DeviceInfo(
        assigned=assigned_gpus,
        visibility_hints=visibility_hints,
        visibility_verified=False,
        gpu_smoke="skipped" if skip_gpu_probes else "pending",
    )

    if skip_gpu_probes:
        warnings.append("GPU probes skipped (--no-gpu-probes); device state is unverified.")
        if verify_gpu:
            warnings.append("--verify-gpu ignored because --no-gpu-probes is set.")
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
                inv_devices = _parse_amd_smi_devices(out.stdout)
                if inv_devices:
                    device_info.inventory_devices = inv_devices
                    device_info.inventory_count = len(inv_devices)
                    device_info.uuids = [
                        str(dev["uuid"]) for dev in inv_devices if dev.get("uuid")
                    ]
                    if not device_info.arch:
                        archs = sorted(
                            {str(dev["arch"]) for dev in inv_devices if dev.get("arch")}
                        )
                        if archs:
                            device_info.arch = archs
            else:
                warnings.append(f"amd-smi exited with code {out.returncode}")

        # Verify actual runtime GPU visibility inside the selected workload interpreter.
        from mosaic.probes import ProbeCommandOutput
        from mosaic.probes.gpu_smoke import run_gpu_smoke_probe
        from mosaic.probes.gpu_visibility import run_gpu_visibility_probe

        def _probe_adapter(cmd: list[str]) -> ProbeCommandOutput:
            res = run_cmd(cmd)
            return ProbeCommandOutput(res.returncode, res.stdout, res.stderr)

        vis = run_gpu_visibility_probe(wl_exe, runner=_probe_adapter)
        warnings.extend(vis.warnings)
        if vis.status == "ok":
            count = vis.observed.get("visible_count")
            if isinstance(count, int):
                device_info.visible = count
                device_info.visibility_verified = True
                device_info.visibility_source = f"probe:{vis.probe_id}@{wl_exe}"
            raw_devs = vis.observed.get("devices", [])
            if isinstance(raw_devs, list):
                device_info.runtime_devices = [d for d in raw_devs if isinstance(d, dict)]
            backend = vis.observed.get("backend")
            if isinstance(backend, str) and backend:
                device_info.runtime_backend = backend
            if not device_info.arch:
                archs = sorted(
                    {
                        str(d["arch"])
                        for d in device_info.runtime_devices
                        if d.get("arch")
                    }
                )
                if archs:
                    device_info.arch = archs
        elif vis.status == "failed" and vis.error:
            device_info.visibility_failure_reason = vis.error
            warnings.append(f"Runtime GPU visibility probe failed: {vis.error}")
        elif vis.status == "unavailable":
            device_info.visibility_failure_reason = "probe_unavailable"

        if verify_gpu:
            allowed, fallback_status, skip_reason = evaluate_compute_precheck(
                visibility_verified=device_info.visibility_verified,
                visible_count=device_info.visible,
                assigned_gpus=assigned_gpus,
            )
            if not allowed:
                device_info.gpu_smoke = fallback_status  # type: ignore[assignment]
                if skip_reason:
                    warnings.append(skip_reason)
            else:
                smoke = run_gpu_smoke_probe(wl_exe, runner=_probe_adapter)
                warnings.extend(smoke.warnings)
                if smoke.status == "ok":
                    device_info.gpu_smoke = "passed"
                    vc = smoke.observed.get("verified_count")
                    if isinstance(vc, int):
                        device_info.verified_count = vc
                    device_info.verification_details = list(smoke.observed.get("results", []))
                elif smoke.status == "unavailable":
                    device_info.gpu_smoke = "unknown"
                else:
                    device_info.gpu_smoke = "failed"
                    vc = smoke.observed.get("verified_count")
                    if isinstance(vc, int):
                        device_info.verified_count = vc
                    device_info.verification_details = list(smoke.observed.get("results", []))
                    if smoke.error:
                        warnings.append(f"GPU smoke verification failed: {smoke.error}")

    if (
        device_info.inventory_count is not None
        and visibility_hints
        and any(len(mask) != device_info.inventory_count for mask in visibility_hints.values())
    ):
        warnings.append(
            "Device visibility mask differs from management inventory count; "
            "keeping inventory_count separate from runtime visibility."
        )

    tools_present = {
        "uv": bool(which("uv")),
        "pip": bool(which("pip") or which("pip3")),
        "systemctl": bool(which("systemctl")),
        "hipcc": bool(which("hipcc")),
        "rocprofv3": bool(which("rocprofv3")),
        "rocprof-compute": bool(which("rocprof-compute")),
        "rocprof": bool(which("rocprof")),
    }

    hip_compiler = (
        CapabilityStatus.AVAILABLE if tools_present["hipcc"] else CapabilityStatus.UNAVAILABLE
    )
    rocm_profiler = (
        CapabilityStatus.AVAILABLE
        if (
            tools_present["rocprofv3"]
            or tools_present["rocprof-compute"]
            or tools_present["rocprof"]
        )
        else CapabilityStatus.UNAVAILABLE
    )
    torch_profiler = (
        CapabilityStatus.AVAILABLE
        if "torch" in installed_frameworks
        else CapabilityStatus.UNKNOWN
    )
    # Tool presence alone does not verify install permission or supervisor support.
    package_install = (
        CapabilityStatus.UNKNOWN
        if (tools_present["uv"] or tools_present["pip"])
        else CapabilityStatus.UNAVAILABLE
    )
    detached_worker = CapabilityStatus.UNKNOWN

    writable = ws.exists() and os.access(ws, os.W_OK)
    snapshot = RuntimeSnapshot(
        container_detected=container_detected,
        devices=device_info,
        base=BaseEnvInfo(
            os=f"{platform.system()} {platform.release()}",
            python_version=control_ver,
            python_executable=control_exe,
            workload_python_version=wl_ver,
            workload_python_executable=wl_exe,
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
            tools_present=tools_present,
        ),
        policy=PolicyInfo(),
        warnings=warnings,
    )
    snapshot.fingerprint = compute_env_fingerprint(snapshot)
    return snapshot

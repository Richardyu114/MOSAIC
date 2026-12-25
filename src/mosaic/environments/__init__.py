"""Workload environment discovery, managed venv creation, lockfiles, and verification."""

from __future__ import annotations

import json
import os
from pathlib import Path

from mosaic.environments.base import (
    OWNERSHIP_MARKER,
    DependencyInstallResult,
    EnvironmentMode,
    EnvironmentRecord,
)
from mosaic.environments.dependencies import install_dependencies
from mosaic.environments.existing import inspect_existing_environment
from mosaic.environments.inventory import (
    collect_package_inventory,
    collect_package_inventory_result,
)
from mosaic.environments.lockfile import EnvironmentLock, build_lock, read_lockfile, write_lockfile
from mosaic.environments.python import (
    create_managed_environment,
    remove_managed_environment,
    verify_managed_ownership,
)
from mosaic.probes import ProbeRunner
from mosaic.probes.gpu_smoke import run_gpu_smoke_probe
from mosaic.probes.gpu_visibility import run_gpu_visibility_probe
from mosaic.probes.python_info import run_python_info_probe
from mosaic.runtime.discovery import evaluate_compute_precheck


def list_environments(workspace: Path) -> list[EnvironmentLock]:
    """List lockfile-backed environments recorded under `<workspace>/locks/`."""
    locks_dir = Path(workspace).resolve() / "locks"
    if not locks_dir.is_dir():
        return []
    locks: list[EnvironmentLock] = []
    for path in sorted(locks_dir.glob("*.json")):
        locks.append(read_lockfile(path))
    return locks


def verify_environment(
    workspace: Path,
    name: str,
    *,
    verify_gpu: bool = False,
    assigned_gpus: int | None = None,
    runner: ProbeRunner | None = None,
) -> dict:
    """Verify a lockfile-backed environment (integrity, interpreter, full inventory, optional GPU)."""
    lock_path = Path(workspace).resolve() / "locks" / f"{name}.json"
    if not lock_path.is_file():
        raise FileNotFoundError(f"Environment lockfile not found: {lock_path}")

    try:
        lock = read_lockfile(lock_path)
    except ValueError as exc:
        return {
            "name": name,
            "lock_digest": None,
            "status": "failed",
            "reason": "lockfile_invalid",
            "error": str(exc),
            "package_drifts": {},
            "extra_packages": {},
            "gpu_visibility": None,
            "gpu_smoke": None,
            "warnings": [],
        }

    py_exe = lock.python_executable
    if not os.path.exists(py_exe):
        return {
            "name": name,
            "lock_digest": lock.digest,
            "status": "failed",
            "reason": "interpreter_missing",
            "error": f"Interpreter not found: {py_exe}",
            "package_drifts": {},
            "extra_packages": {},
            "gpu_visibility": None,
            "gpu_smoke": None,
            "warnings": [f"Environment '{name}' interpreter is missing or removed: {py_exe}"],
        }

    warnings: list[str] = []
    py_res = run_python_info_probe(py_exe, runner=runner)
    warnings.extend(py_res.warnings)
    if py_res.status != "ok":
        return {
            "name": name,
            "lock_digest": lock.digest,
            "status": "failed",
            "reason": "python_probe_failed",
            "error": py_res.error or "python_info probe failed",
            "package_drifts": {},
            "extra_packages": {},
            "gpu_visibility": None,
            "gpu_smoke": None,
            "warnings": warnings,
        }

    actual_py_ver = str(py_res.observed.get("python_version", "unknown"))
    python_version_mismatch = actual_py_ver != lock.python_version
    if python_version_mismatch:
        warnings.append(
            f"Python version mismatch: locked={lock.python_version}, actual={actual_py_ver}"
        )

    inv_ok, packages, inv_warnings = collect_package_inventory_result(
        py_exe, packages=None, runner=runner
    )
    warnings.extend(inv_warnings)
    if not inv_ok:
        return {
            "name": name,
            "lock_digest": lock.digest,
            "status": "failed",
            "reason": "inventory_probe_failed",
            "error": "package_inventory probe failed",
            "package_drifts": {},
            "extra_packages": {},
            "gpu_visibility": None,
            "gpu_smoke": None,
            "warnings": warnings,
        }

    drifts = {
        pkg: {"locked": ver, "actual": packages.get(pkg)}
        for pkg, ver in lock.packages.items()
        if packages.get(pkg) != ver
    }
    extras = {
        pkg: ver
        for pkg, ver in packages.items()
        if pkg not in lock.packages
    }

    gpu_visibility = None
    gpu_smoke = None
    gpu_ok = True
    if verify_gpu:
        vis = run_gpu_visibility_probe(py_exe, runner=runner)
        gpu_visibility = vis.model_dump(mode="json")
        warnings.extend(vis.warnings)
        vis_ok = vis.status == "ok"
        vis_count = vis.observed.get("visible_count") if vis_ok else None
        allowed, fallback_status, skip_reason = evaluate_compute_precheck(
            visibility_verified=vis_ok and isinstance(vis_count, int),
            visible_count=vis_count if isinstance(vis_count, int) else None,
            assigned_gpus=assigned_gpus,
        )
        if not allowed:
            if skip_reason:
                warnings.append(skip_reason)
            gpu_smoke = {
                "schema_version": 1,
                "probe_id": "gpu_smoke",
                "probe_version": "1",
                "status": fallback_status,
                "observed": {"verified_count": None, "results": []},
                "warnings": [skip_reason] if skip_reason else [],
                "error": None,
            }
            gpu_ok = False
        else:
            smoke = run_gpu_smoke_probe(py_exe, runner=runner)
            gpu_smoke = smoke.model_dump(mode="json")
            warnings.extend(smoke.warnings)
            gpu_ok = vis_ok and smoke.status == "ok"

    ok = not python_version_mismatch and not drifts and not extras and gpu_ok
    return {
        "name": name,
        "lock_digest": lock.digest,
        "status": "passed" if ok else "failed",
        "python_version": {"locked": lock.python_version, "actual": actual_py_ver},
        "package_drifts": drifts,
        "extra_packages": extras,
        "gpu_visibility": gpu_visibility,
        "gpu_smoke": gpu_smoke,
        "warnings": warnings,
    }


def export_environment(workspace: Path, name: str, output_path: Path) -> Path:
    """Export an environment lockfile JSON to `output_path` without overwriting existing files."""
    lock_path = Path(workspace).resolve() / "locks" / f"{name}.json"
    if not lock_path.is_file():
        raise FileNotFoundError(f"Environment lockfile not found: {lock_path}")
    lock = read_lockfile(lock_path)
    out = Path(output_path).resolve()
    if out.exists():
        raise FileExistsError(f"Refusing to overwrite existing file: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        json.dumps(lock.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return out


__all__ = [
    "DependencyInstallResult",
    "EnvironmentLock",
    "EnvironmentMode",
    "EnvironmentRecord",
    "OWNERSHIP_MARKER",
    "build_lock",
    "collect_package_inventory",
    "collect_package_inventory_result",
    "create_managed_environment",
    "export_environment",
    "inspect_existing_environment",
    "install_dependencies",
    "list_environments",
    "read_lockfile",
    "remove_managed_environment",
    "verify_environment",
    "verify_managed_ownership",
    "write_lockfile",
]

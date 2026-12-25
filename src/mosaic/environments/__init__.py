"""Workload environment discovery, managed venv creation, lockfiles, and verification."""

from __future__ import annotations

import json
from pathlib import Path

from mosaic.environments.base import (
    OWNERSHIP_MARKER,
    DependencyInstallResult,
    EnvironmentMode,
    EnvironmentRecord,
)
from mosaic.environments.dependencies import install_dependencies
from mosaic.environments.existing import inspect_existing_environment
from mosaic.environments.inventory import collect_package_inventory
from mosaic.environments.lockfile import EnvironmentLock, build_lock, read_lockfile, write_lockfile
from mosaic.environments.python import create_managed_environment, remove_managed_environment
from mosaic.probes import ProbeRunner
from mosaic.probes.gpu_smoke import run_gpu_smoke_probe
from mosaic.probes.gpu_visibility import run_gpu_visibility_probe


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
    runner: ProbeRunner | None = None,
) -> dict:
    """Verify a lockfile-backed environment (and optionally run GPU smoke test)."""
    lock_path = Path(workspace).resolve() / "locks" / f"{name}.json"
    if not lock_path.is_file():
        raise FileNotFoundError(f"Environment lockfile not found: {lock_path}")
    lock = read_lockfile(lock_path)

    py_exe = lock.python_executable
    packages, warnings = collect_package_inventory(py_exe, packages=None, runner=runner)
    drifts = {
        pkg: {"locked": ver, "actual": packages.get(pkg)}
        for pkg, ver in lock.packages.items()
        if packages.get(pkg) != ver
    }

    gpu_visibility = None
    gpu_smoke = None
    if verify_gpu:
        vis = run_gpu_visibility_probe(py_exe, runner=runner)
        gpu_visibility = vis.model_dump(mode="json")
        smoke = run_gpu_smoke_probe(py_exe, runner=runner)
        gpu_smoke = smoke.model_dump(mode="json")
        warnings.extend(vis.warnings)
        warnings.extend(smoke.warnings)

    ok = not drifts and (gpu_smoke is None or gpu_smoke["status"] == "ok")
    return {
        "name": name,
        "lock_digest": lock.digest,
        "status": "passed" if ok else "failed",
        "package_drifts": drifts,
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
    "create_managed_environment",
    "export_environment",
    "inspect_existing_environment",
    "install_dependencies",
    "list_environments",
    "read_lockfile",
    "remove_managed_environment",
    "verify_environment",
    "write_lockfile",
]

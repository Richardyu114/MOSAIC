"""Read-only inspection of an existing user Python environment."""

from __future__ import annotations

import os
from datetime import datetime, timezone

from mosaic.environments.base import EnvironmentRecord
from mosaic.environments.inventory import collect_package_inventory
from mosaic.probes import ProbeRunner
from mosaic.probes.python_info import run_python_info_probe
from mosaic.probes.torch_info import run_torch_info_probe


def inspect_existing_environment(
    python_executable: str,
    *,
    name: str = "existing",
    packages_filter: tuple[str, ...] | None = None,
    runner: ProbeRunner | None = None,
) -> EnvironmentRecord:
    """Inspect a user-owned Python environment without modifying it."""
    # Preserve symlinked venv path; never resolve().
    exe = os.path.abspath(python_executable)
    warnings: list[str] = []

    py_res = run_python_info_probe(exe, runner=runner)
    warnings.extend(py_res.warnings)
    py_ver = "unknown"
    prefix = None
    base_prefix = None
    if py_res.status == "ok":
        py_ver = str(py_res.observed.get("python_version", "unknown"))
        prefix = py_res.observed.get("prefix")
        base_prefix = py_res.observed.get("base_prefix")
    elif py_res.error:
        warnings.append(f"Python inspection failed: {py_res.error}")

    packages, pkg_warnings = collect_package_inventory(
        exe, packages=packages_filter, runner=runner
    )
    warnings.extend(pkg_warnings)

    torch_res = run_torch_info_probe(exe, runner=runner)
    warnings.extend(torch_res.warnings)
    torch_version = None
    hip_version = None
    gpu_available = None
    if torch_res.status == "ok":
        torch_version = torch_res.observed.get("torch_version")
        hip_version = torch_res.observed.get("hip_version")
        gpu_available = torch_res.observed.get("gpu_available")

    return EnvironmentRecord(
        name=name,
        mode="existing",
        python_executable=exe,
        python_version=py_ver,
        prefix=prefix,
        base_prefix=base_prefix,
        packages=packages,
        torch_version=torch_version,
        hip_version=hip_version,
        gpu_available=gpu_available,
        warnings=warnings,
        created_at=datetime.now(timezone.utc).isoformat(),
    )

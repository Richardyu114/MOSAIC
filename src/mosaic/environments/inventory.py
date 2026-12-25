"""Package inventory helper querying the target Python interpreter."""

from __future__ import annotations

from mosaic.probes import ProbeRunner
from mosaic.probes.package_inventory import DEFAULT_PACKAGES, run_package_inventory_probe


def collect_package_inventory_result(
    python_executable: str,
    *,
    packages: tuple[str, ...] | None = DEFAULT_PACKAGES,
    runner: ProbeRunner | None = None,
) -> tuple[bool, dict[str, str], list[str]]:
    """Return `(ok, packages, warnings)` for the selected workload Python interpreter."""
    result = run_package_inventory_probe(
        python_executable, packages=packages, runner=runner
    )
    warnings = list(result.warnings)
    if result.status != "ok":
        if result.error:
            warnings.append(f"Package inventory failed: {result.error}")
        return False, {}, warnings
    raw_pkgs = result.observed.get("packages", {})
    if not isinstance(raw_pkgs, dict):
        warnings.append("Package inventory probe returned malformed packages field.")
        return False, {}, warnings
    return True, {str(k): str(v) for k, v in raw_pkgs.items()}, warnings


def collect_package_inventory(
    python_executable: str,
    *,
    packages: tuple[str, ...] | None = DEFAULT_PACKAGES,
    runner: ProbeRunner | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Return `(packages, warnings)` for the selected workload Python interpreter."""
    _, pkgs, warnings = collect_package_inventory_result(
        python_executable, packages=packages, runner=runner
    )
    return pkgs, warnings

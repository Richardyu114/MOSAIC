"""Dependency installation strictly restricted to verified MOSAIC-managed environments."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path

from mosaic.environments.base import DependencyInstallResult, EnvironmentRecord
from mosaic.environments.inventory import collect_package_inventory_result
from mosaic.environments.lockfile import write_lockfile
from mosaic.environments.python import verify_managed_ownership
from mosaic.probes import ProbeCommandOutput, ProbeRunner


def _default_install_runner(cmd: list[str]) -> ProbeCommandOutput:
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=600,
        )
        return ProbeCommandOutput(proc.returncode, proc.stdout, proc.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        return ProbeCommandOutput(127, "", str(exc))


def install_dependencies(
    record: EnvironmentRecord,
    packages: list[str],
    *,
    find_links: Path | None = None,
    index_url: str | None = None,
    no_index: bool = False,
    runner: ProbeRunner | None = None,
    probe_runner: ProbeRunner | None = None,
) -> DependencyInstallResult:
    """Install packages ONLY into a verified MOSAIC-managed environment.

    Rechecks on-disk ownership before dispatching pip, refuses `existing` or
    unverified environments, and on success re-freezes the full target inventory
    and updates the environment lockfile with sanitized provenance and a new digest.
    """
    if record.mode != "managed" or not record.managed_path:
        return DependencyInstallResult(
            environment_name=record.name,
            status="refused",
            requested_packages=list(packages),
            error="Refusing to modify an existing user environment; create a managed environment first.",
        )

    try:
        verify_managed_ownership(
            Path(record.managed_path),
            record.name,
            python_executable=record.python_executable,
        )
    except PermissionError as exc:
        return DependencyInstallResult(
            environment_name=record.name,
            status="refused",
            requested_packages=list(packages),
            error=str(exc),
        )

    if not packages:
        return DependencyInstallResult(
            environment_name=record.name,
            status="installed",
            requested_packages=[],
        )

    cmd = [record.python_executable, "-m", "pip", "install"]
    if no_index:
        cmd.append("--no-index")
    if index_url:
        cmd.extend(["--index-url", index_url])
    if find_links is not None:
        cmd.extend(["--find-links", str(find_links)])
    cmd.extend(packages)

    run_cmd = runner or _default_install_runner
    out = run_cmd(cmd)
    if out.returncode != 0:
        return DependencyInstallResult(
            environment_name=record.name,
            status="failed",
            requested_packages=list(packages),
            command=cmd,
            returncode=out.returncode,
            error=(out.stderr or out.stdout or f"pip exited with code {out.returncode}").strip(),
            stdout_tail=out.stdout[-2000:],
            stderr_tail=out.stderr[-2000:],
        )

    # Re-read full target inventory and update lockfile on success.
    inv_ok, new_packages, inv_warnings = collect_package_inventory_result(
        record.python_executable, packages=None, runner=probe_runner
    )
    if not inv_ok:
        return DependencyInstallResult(
            environment_name=record.name,
            status="failed",
            requested_packages=list(packages),
            command=cmd,
            returncode=0,
            error=(
                "Packages installed but refreshing lockfile inventory failed: "
                + ("; ".join(inv_warnings) or "probe failed")
            ),
            stdout_tail=out.stdout[-2000:],
            stderr_tail=out.stderr[-2000:],
        )

    provenance_entry = {
        "action": "pip_install",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "requested_packages": list(packages),
        "no_index": no_index,
        "index_url": index_url,
        "find_links": str(find_links) if find_links is not None else None,
    }
    record.packages = new_packages
    record.source_provenance.append(provenance_entry)

    updated_digest: str | None = None
    if record.lock_path:
        updated_lock = write_lockfile(record, Path(record.lock_path), exclusive=False)
        updated_digest = updated_lock.digest

    return DependencyInstallResult(
        environment_name=record.name,
        status="installed",
        requested_packages=list(packages),
        command=cmd,
        returncode=0,
        stdout_tail=out.stdout[-2000:],
        stderr_tail=out.stderr[-2000:],
        updated_lock_digest=updated_digest,
    )

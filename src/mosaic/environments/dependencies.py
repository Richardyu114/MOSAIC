"""Dependency installation strictly restricted to MOSAIC-managed environments."""

from __future__ import annotations

import subprocess
from pathlib import Path

from mosaic.environments.base import DependencyInstallResult, EnvironmentRecord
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
) -> DependencyInstallResult:
    """Install packages ONLY into a MOSAIC-managed environment.

    Refuses to modify `existing` user environments. Preserves diagnostics on failure.
    """
    if record.mode != "managed":
        return DependencyInstallResult(
            environment_name=record.name,
            status="refused",
            requested_packages=list(packages),
            error="Refusing to modify an existing user environment; create a managed environment first.",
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
    if out.returncode == 0:
        return DependencyInstallResult(
            environment_name=record.name,
            status="installed",
            requested_packages=list(packages),
            command=cmd,
            returncode=0,
            stdout_tail=out.stdout[-2000:],
            stderr_tail=out.stderr[-2000:],
        )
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

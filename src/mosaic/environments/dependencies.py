"""Dependency installation strictly restricted to verified MOSAIC-managed environments."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

from mosaic.environments.base import DependencyInstallResult, EnvironmentRecord
from mosaic.environments.inventory import collect_package_inventory_result
from mosaic.environments.lockfile import write_lockfile
from mosaic.environments.python import verify_managed_ownership
from mosaic.probes import ProbeCommandOutput, ProbeRunner
from mosaic.probes.python_info import run_python_info_probe
from mosaic.runner import (
    INSTALLER_ENV_ALLOWLIST,
    ExecutionRequest,
    ExecutionStatus,
    LocalProcessRunner,
    ResourceLimits,
    sanitize_tail,
    sanitize_text,
    sanitize_url,
)


def _default_install_runner(cmd: list[str]) -> ProbeCommandOutput:
    runner = LocalProcessRunner()
    req = ExecutionRequest(
        execution_id="pip-install",
        executable=cmd[0],
        arguments=cmd[1:],
        env_allowlist=list(INSTALLER_ENV_ALLOWLIST),
        capture_stdout_for_parsing=False,
        resources=ResourceLimits(timeout_seconds=600.0),
    )
    res = runner.run(req)
    if res.status == ExecutionStatus.TIMED_OUT:
        return ProbeCommandOutput(124, res.stdout_tail, res.error or res.stderr_tail)
    if res.status == ExecutionStatus.LAUNCH_FAILED:
        return ProbeCommandOutput(127, "", res.error or "launch failed")
    if res.status == ExecutionStatus.CANCELLED:
        return ProbeCommandOutput(130, res.stdout_tail, res.error or "cancelled")
    if not res.cleaned_up or res.status == ExecutionStatus.FAILED:
        rc = res.returncode if (res.returncode is not None and res.returncode != 0) else 1
        return ProbeCommandOutput(
            rc,
            res.stdout_tail,
            res.error or res.stderr_tail,
        )
    return ProbeCommandOutput(0, res.stdout_tail, res.stderr_tail)


def install_dependencies(
    record: EnvironmentRecord,
    packages: list[str],
    *,
    find_links: Path | None = None,
    index_url: str | None = None,
    no_index: bool = False,
    no_deps: bool = False,
    runner: ProbeRunner | None = None,
    probe_runner: ProbeRunner | None = None,
) -> DependencyInstallResult:
    """Install packages ONLY into a verified MOSAIC-managed environment.

    Rechecks on-disk ownership AND the target interpreter's effective `sys.prefix`
    and venv identity before dispatching pip. Sanitizes URLs, userinfo, query
    strings, and diagnostics in both the returned result and the refreshed lockfile.
    """
    if record.mode != "managed" or not record.managed_path:
        return DependencyInstallResult(
            environment_name=record.name,
            status="refused",
            requested_packages=[sanitize_text(p) for p in packages],
            error="Refusing to modify an existing user environment; create a managed environment first.",
        )

    try:
        managed_dir = verify_managed_ownership(
            Path(record.managed_path),
            record.name,
            python_executable=record.python_executable,
        )
    except PermissionError as exc:
        return DependencyInstallResult(
            environment_name=record.name,
            status="refused",
            requested_packages=[sanitize_text(p) for p in packages],
            error=sanitize_text(str(exc)),
        )

    # Confirm the interpreter's effective runtime prefix matches the managed venv
    # (fails closed if pyvenv.cfg is missing or altered).
    py_res = run_python_info_probe(record.python_executable, runner=probe_runner)
    if py_res.status != "ok":
        return DependencyInstallResult(
            environment_name=record.name,
            status="refused",
            requested_packages=[sanitize_text(p) for p in packages],
            error=sanitize_text(
                f"Interpreter probe failed before install: {py_res.error or py_res.status}"
            ),
        )
    is_venv = bool(py_res.observed.get("is_venv"))
    actual_prefix = py_res.observed.get("prefix")
    if (
        not is_venv
        or not isinstance(actual_prefix, str)
        or os.path.abspath(actual_prefix) != os.path.abspath(str(managed_dir))
    ):
        return DependencyInstallResult(
            environment_name=record.name,
            status="refused",
            requested_packages=[sanitize_text(p) for p in packages],
            error=(
                f"Interpreter active prefix '{actual_prefix}' (is_venv={is_venv}) "
                f"does not match managed environment '{managed_dir}'."
            ),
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
    if no_deps:
        cmd.append("--no-deps")
    if index_url:
        cmd.extend(["--index-url", index_url])
    if find_links is not None:
        cmd.extend(["--find-links", str(find_links)])
    cmd.extend(packages)

    safe_packages = [sanitize_text(p) for p in packages]
    safe_index_url = sanitize_url(index_url) if index_url else None
    safe_cmd = [sanitize_text(part) for part in cmd]

    run_cmd = runner or _default_install_runner
    out = run_cmd(cmd)
    if out.returncode != 0:
        return DependencyInstallResult(
            environment_name=record.name,
            status="failed",
            requested_packages=safe_packages,
            command=safe_cmd,
            returncode=out.returncode,
            error=sanitize_text(
                (out.stderr or out.stdout or f"pip exited with code {out.returncode}").strip()
            ),
            stdout_tail=sanitize_tail(out.stdout),
            stderr_tail=sanitize_tail(out.stderr),
        )

    inv_ok, new_packages, inv_warnings = collect_package_inventory_result(
        record.python_executable, packages=None, runner=probe_runner
    )
    if not inv_ok:
        return DependencyInstallResult(
            environment_name=record.name,
            status="failed",
            requested_packages=safe_packages,
            command=safe_cmd,
            returncode=0,
            error=sanitize_text(
                "Packages installed but refreshing lockfile inventory failed: "
                + ("; ".join(inv_warnings) or "probe failed")
            ),
            stdout_tail=sanitize_tail(out.stdout),
            stderr_tail=sanitize_tail(out.stderr),
        )

    provenance_entry = {
        "action": "pip_install",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "requested_packages": safe_packages,
        "no_index": no_index,
        "no_deps": no_deps,
        "index_url": safe_index_url,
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
        requested_packages=safe_packages,
        command=safe_cmd,
        returncode=0,
        stdout_tail=sanitize_tail(out.stdout),
        stderr_tail=sanitize_tail(out.stderr),
        updated_lock_digest=updated_digest,
    )

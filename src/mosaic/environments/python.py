"""Managed isolated Python venv creation and ownership-verified operations."""

from __future__ import annotations

import json
import os
import shutil
import sys
import venv
from datetime import datetime, timezone
from pathlib import Path

from mosaic.environments.base import OWNERSHIP_MARKER, EnvironmentRecord
from mosaic.environments.inventory import collect_package_inventory_result
from mosaic.environments.lockfile import write_lockfile
from mosaic.probes import ProbeRunner
from mosaic.probes.python_info import run_python_info_probe


def _validate_env_name(name: str) -> None:
    if not name or "/" in name or "\\" in name or name in {".", ".."}:
        raise ValueError(f"Invalid environment name: {name!r}")


def _venv_python(env_dir: Path) -> Path:
    unix_py = env_dir / "bin" / "python"
    if unix_py.exists():
        return unix_py
    win_py = env_dir / "Scripts" / "python.exe"
    return win_py if win_py.exists() else unix_py


def verify_managed_ownership(
    managed_dir: Path,
    name: str,
    *,
    python_executable: str | None = None,
) -> Path:
    """Verify that `managed_dir` is an intact MOSAIC-owned managed environment."""
    env_dir = Path(managed_dir).resolve()
    if not env_dir.is_dir():
        raise PermissionError(f"Managed environment directory does not exist: {env_dir}")

    marker_path = env_dir / OWNERSHIP_MARKER
    if not marker_path.is_file():
        raise PermissionError(
            f"Refusing operation on '{env_dir}': missing MOSAIC ownership marker."
        )
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PermissionError(
            f"Refusing operation on '{env_dir}': invalid ownership marker ({exc})."
        ) from exc
    if (
        marker.get("owner") != "mosaic"
        or marker.get("mode") != "managed"
        or marker.get("name") != name
    ):
        raise PermissionError(
            f"Refusing operation on '{env_dir}': ownership marker does not match '{name}'."
        )

    if python_executable is not None:
        py_abs = Path(os.path.abspath(python_executable))
        try:
            py_abs.relative_to(env_dir)
        except ValueError as exc:
            raise PermissionError(
                f"Interpreter '{py_abs}' does not belong to managed environment '{env_dir}'."
            ) from exc
        if not py_abs.exists():
            raise PermissionError(f"Interpreter does not exist: {py_abs}")
    return env_dir


def create_managed_environment(
    workspace: Path,
    name: str,
    *,
    system_site_packages: bool = False,
    with_pip: bool = True,
    base_python: str | None = None,
    runner: ProbeRunner | None = None,
) -> EnvironmentRecord:
    """Create a managed isolated venv inside `<workspace>/environments/<name>`.

    Reserves both the environment directory and lockfile path exclusively before
    populating them. Any failure during venv creation or mandatory metadata probes
    cleans up only resources created by this attempt.
    """
    _validate_env_name(name)
    if base_python is not None and os.path.abspath(base_python) != os.path.abspath(sys.executable):
        raise ValueError(
            "Creating a venv with a different base interpreter is not yet supported "
            "without Runner dispatch; invoke MOSAIC with the desired base Python."
        )

    ws = Path(workspace).resolve()
    env_dir = ws / "environments" / name
    lock_path = ws / "locks" / f"{name}.json"

    if lock_path.exists():
        raise FileExistsError(f"Environment lockfile already exists: {lock_path}")
    if env_dir.exists():
        raise FileExistsError(f"Environment directory already exists: {env_dir}")

    env_dir.parent.mkdir(parents=True, exist_ok=True)
    # Acquire the directory exclusively BEFORE populating so partial failures are rolled back.
    env_dir.mkdir(parents=False, exist_ok=False)
    created_lock = False
    try:
        builder = venv.EnvBuilder(
            system_site_packages=system_site_packages,
            symlinks=True,
            with_pip=with_pip,
        )
        builder.create(env_dir)

        now = datetime.now(timezone.utc).isoformat()
        marker = {
            "owner": "mosaic",
            "schema_version": 1,
            "name": name,
            "mode": "managed",
            "created_at": now,
            "system_site_packages": system_site_packages,
        }
        (env_dir / OWNERSHIP_MARKER).write_text(
            json.dumps(marker, indent=2) + "\n", encoding="utf-8"
        )

        py_exe = str(_venv_python(env_dir))
        py_res = run_python_info_probe(py_exe, runner=runner)
        if py_res.status != "ok":
            raise RuntimeError(
                f"Mandatory python_info probe failed for '{name}': {py_res.error or py_res.status}"
            )
        py_ver = str(py_res.observed.get("python_version", ""))
        if not py_ver or py_ver == "unknown":
            raise RuntimeError(f"Could not determine Python version for '{name}'.")

        inv_ok, packages, pkg_warnings = collect_package_inventory_result(
            py_exe, packages=None, runner=runner
        )
        if not inv_ok:
            raise RuntimeError(
                f"Mandatory package_inventory probe failed for '{name}': "
                f"{'; '.join(pkg_warnings) or 'probe failed'}"
            )

        record = EnvironmentRecord(
            name=name,
            mode="managed",
            python_executable=py_exe,
            python_version=py_ver,
            prefix=py_res.observed.get("prefix"),
            base_prefix=py_res.observed.get("base_prefix"),
            system_site_packages=system_site_packages,
            packages=packages,
            warnings=list(py_res.warnings) + pkg_warnings,
            created_at=now,
            managed_path=str(env_dir),
            lock_path=str(lock_path),
        )
        write_lockfile(record, lock_path, exclusive=True)
        created_lock = True
        return record
    except BaseException:
        if created_lock and lock_path.exists():
            lock_path.unlink(missing_ok=True)
        if env_dir.exists():
            shutil.rmtree(env_dir, ignore_errors=True)
        raise


def remove_managed_environment(workspace: Path, name: str) -> bool:
    """Remove a managed environment ONLY if its ownership marker is verified."""
    _validate_env_name(name)
    ws = Path(workspace).resolve()
    env_dir = ws / "environments" / name
    if not env_dir.exists():
        return False
    verify_managed_ownership(env_dir, name)
    shutil.rmtree(env_dir)
    return True

"""Managed isolated Python venv creation and ownership-verified cleanup."""

from __future__ import annotations

import json
import os
import shutil
import sys
import venv
from datetime import datetime, timezone
from pathlib import Path

from mosaic.environments.base import OWNERSHIP_MARKER, EnvironmentRecord
from mosaic.environments.inventory import collect_package_inventory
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


def create_managed_environment(
    workspace: Path,
    name: str,
    *,
    system_site_packages: bool = False,
    base_python: str | None = None,
    runner: ProbeRunner | None = None,
) -> EnvironmentRecord:
    """Create a managed isolated venv inside `<workspace>/environments/<name>`.

    Writes an ownership marker `.mosaic-owned.json` and an initial lockfile under
    `<workspace>/locks/<name>.json`. Never modifies the caller's environment.
    """
    _validate_env_name(name)
    if base_python is not None and os.path.abspath(base_python) != os.path.abspath(sys.executable):
        raise ValueError(
            "Creating a venv with a different base interpreter is not yet supported "
            "without Runner dispatch; invoke MOSAIC with the desired base Python."
        )

    ws = Path(workspace).resolve()
    env_dir = ws / "environments" / name
    if env_dir.exists():
        raise FileExistsError(f"Environment directory already exists: {env_dir}")

    env_dir.parent.mkdir(parents=True, exist_ok=True)
    builder = venv.EnvBuilder(
        system_site_packages=system_site_packages,
        symlinks=True,
        with_pip=False,
    )
    created_dir = False
    try:
        builder.create(env_dir)
        created_dir = True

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
        py_ver = (
            str(py_res.observed.get("python_version", "unknown"))
            if py_res.status == "ok"
            else "unknown"
        )
        packages, pkg_warnings = collect_package_inventory(py_exe, runner=runner)

        record = EnvironmentRecord(
            name=name,
            mode="managed",
            python_executable=py_exe,
            python_version=py_ver,
            prefix=py_res.observed.get("prefix") if py_res.status == "ok" else str(env_dir),
            base_prefix=py_res.observed.get("base_prefix") if py_res.status == "ok" else None,
            system_site_packages=system_site_packages,
            packages=packages,
            warnings=list(py_res.warnings) + pkg_warnings,
            created_at=now,
            managed_path=str(env_dir),
        )
        write_lockfile(record, ws / "locks" / f"{name}.json")
        return record
    except BaseException:
        if created_dir and env_dir.exists():
            shutil.rmtree(env_dir, ignore_errors=True)
        raise


def remove_managed_environment(workspace: Path, name: str) -> bool:
    """Remove a managed environment ONLY if its ownership marker is verified."""
    _validate_env_name(name)
    ws = Path(workspace).resolve()
    env_dir = ws / "environments" / name
    if not env_dir.exists():
        return False

    marker_path = env_dir / OWNERSHIP_MARKER
    if not marker_path.is_file():
        raise PermissionError(
            f"Refusing to remove '{env_dir}': missing MOSAIC ownership marker."
        )
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PermissionError(
            f"Refusing to remove '{env_dir}': invalid ownership marker ({exc})."
        ) from exc
    if marker.get("owner") != "mosaic" or marker.get("name") != name:
        raise PermissionError(
            f"Refusing to remove '{env_dir}': ownership marker does not match."
        )

    shutil.rmtree(env_dir)
    return True

"""Deterministic JSON lockfile writer/reader with digest verification and atomic no-clobber create."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from mosaic.environments.base import EnvironmentRecord


class EnvironmentLock(BaseModel):
    schema_version: Literal[1] = 1
    name: str = Field(min_length=1)
    mode: Literal["existing", "managed"]
    python_executable: str
    python_version: str
    system_site_packages: bool = False
    packages: dict[str, str] = Field(default_factory=dict)
    source_provenance: list[dict[str, Any]] = Field(default_factory=list)
    digest: str = ""


def _core_payload(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": data["schema_version"],
        "name": data["name"],
        "mode": data["mode"],
        "python_executable": data["python_executable"],
        "python_version": data["python_version"],
        "system_site_packages": data.get("system_site_packages", False),
        "packages": dict(sorted(data.get("packages", {}).items())),
        "source_provenance": data.get("source_provenance", []),
    }


def _compute_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def build_lock(record: EnvironmentRecord) -> EnvironmentLock:
    core = _core_payload(
        {
            "schema_version": 1,
            "name": record.name,
            "mode": record.mode,
            "python_executable": record.python_executable,
            "python_version": record.python_version,
            "system_site_packages": record.system_site_packages,
            "packages": record.packages,
            "source_provenance": record.source_provenance,
        }
    )
    return EnvironmentLock(**core, digest=_compute_digest(core))


def write_lockfile(
    record: EnvironmentRecord,
    lock_path: Path,
    *,
    exclusive: bool = False,
) -> EnvironmentLock:
    """Write a lockfile atomically via a unique sibling temp file.

    When `exclusive=True`, publishes using `os.link()` so an interrupted write
    never leaves a partial file at `lock_path` and an existing lock is never clobbered.
    """
    lock = build_lock(record)
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(lock.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{lock_path.name}.", suffix=".tmp", dir=str(lock_path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
        if exclusive:
            os.link(tmp_path, lock_path)
        else:
            tmp_path.replace(lock_path)
        return lock
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def read_lockfile(lock_path: Path) -> EnvironmentLock:
    """Read and verify the canonical digest of an environment lockfile."""
    lock = EnvironmentLock.model_validate_json(Path(lock_path).read_text(encoding="utf-8"))
    expected = _compute_digest(_core_payload(lock.model_dump(mode="json")))
    if lock.digest != expected:
        raise ValueError(
            f"Lockfile digest mismatch for '{lock_path}': "
            f"recorded='{lock.digest}', computed='{expected}'."
        )
    return lock

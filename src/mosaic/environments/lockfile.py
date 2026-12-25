"""Deterministic JSON lockfile writer/reader for workload environments."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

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
    digest: str = ""


def _compute_digest(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def build_lock(record: EnvironmentRecord) -> EnvironmentLock:
    core = {
        "schema_version": 1,
        "name": record.name,
        "mode": record.mode,
        "python_executable": record.python_executable,
        "python_version": record.python_version,
        "system_site_packages": record.system_site_packages,
        "packages": dict(sorted(record.packages.items())),
    }
    return EnvironmentLock(**core, digest=_compute_digest(core))


def write_lockfile(record: EnvironmentRecord, lock_path: Path) -> EnvironmentLock:
    lock = build_lock(record)
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = lock_path.with_suffix(lock_path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(lock.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp.replace(lock_path)
    return lock


def read_lockfile(lock_path: Path) -> EnvironmentLock:
    return EnvironmentLock.model_validate_json(Path(lock_path).read_text(encoding="utf-8"))

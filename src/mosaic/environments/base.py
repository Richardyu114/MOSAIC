"""Core data models for MOSAIC-managed and existing workload environments."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

EnvironmentMode = Literal["existing", "managed"]
OWNERSHIP_MARKER = ".mosaic-owned.json"


class EnvironmentRecord(BaseModel):
    schema_version: Literal[1] = 1
    name: str = Field(min_length=1)
    mode: EnvironmentMode
    python_executable: str = Field(min_length=1)
    python_version: str = "unknown"
    prefix: str | None = None
    base_prefix: str | None = None
    system_site_packages: bool = False
    packages: dict[str, str] = Field(default_factory=dict)
    source_provenance: list[dict[str, Any]] = Field(default_factory=list)
    torch_version: str | None = None
    hip_version: str | None = None
    gpu_available: bool | None = None
    warnings: list[str] = Field(default_factory=list)
    created_at: str | None = None
    managed_path: str | None = None
    lock_path: str | None = None


class DependencyInstallResult(BaseModel):
    schema_version: Literal[1] = 1
    environment_name: str
    status: Literal["installed", "failed", "refused"]
    requested_packages: list[str] = Field(default_factory=list)
    command: list[str] = Field(default_factory=list)
    returncode: int | None = None
    error: str | None = None
    stdout_tail: str = ""
    stderr_tail: str = ""
    updated_lock_digest: str | None = None

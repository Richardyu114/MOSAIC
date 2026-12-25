"""Capability snapshot models for In-Container Mode."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from mosaic.domain.states import CapabilityStatus


class DeviceInfo(BaseModel):
    assigned: int | None = Field(default=None, ge=0)
    inventory_count: int | None = Field(default=None, ge=0)
    inventory_devices: list[dict[str, Any]] = Field(default_factory=list)
    visible: int | None = Field(default=None, ge=0)
    visibility_verified: bool = False
    visibility_source: str | None = None
    visibility_failure_reason: str | None = None
    visibility_hints: dict[str, list[str]] = Field(default_factory=dict)
    runtime_devices: list[dict[str, Any]] = Field(default_factory=list)
    verified_count: int | None = Field(default=None, ge=0)
    runtime_backend: str = "unknown"
    arch: list[str] = Field(default_factory=list)
    uuids: list[str] = Field(default_factory=list)
    gpu_smoke: Literal["pending", "passed", "failed", "skipped", "unknown"] = "pending"
    verification_details: list[dict[str, Any]] = Field(default_factory=list)


class BaseEnvInfo(BaseModel):
    os: str = "unknown"
    python_version: str = "unknown"
    python_executable: str = "unknown"
    workload_python_version: str = "unknown"
    workload_python_executable: str = "unknown"
    rocm_userspace: CapabilityStatus = CapabilityStatus.UNKNOWN
    rocm_version: str | None = None
    image_digest: str = "unknown"
    frameworks: dict[str, str] = Field(default_factory=dict)


class WorkspaceInfo(BaseModel):
    path: str
    exists: bool
    writable: bool
    persistence: Literal["confirmed", "unknown", "ephemeral"] = "unknown"


class CapabilitiesInfo(BaseModel):
    local_process: CapabilityStatus = CapabilityStatus.AVAILABLE
    package_install: CapabilityStatus = CapabilityStatus.UNKNOWN
    hip_compiler: CapabilityStatus = CapabilityStatus.UNKNOWN
    torch_profiler: CapabilityStatus = CapabilityStatus.UNKNOWN
    rocm_profiler: CapabilityStatus = CapabilityStatus.UNKNOWN
    hardware_counters: CapabilityStatus = CapabilityStatus.UNKNOWN
    detached_worker: CapabilityStatus = CapabilityStatus.UNKNOWN
    tools_present: dict[str, bool] = Field(default_factory=dict)


class PolicyInfo(BaseModel):
    host_mutation: Literal["forbidden"] = "forbidden"
    container_management: Literal["forbidden"] = "forbidden"


class RuntimeSnapshot(BaseModel):
    schema_version: Literal[1] = 1
    runtime: Literal["in_container"] = "in_container"
    allocation_ref: str = "unknown"
    container_detected: bool = False
    devices: DeviceInfo = Field(default_factory=DeviceInfo)
    base: BaseEnvInfo = Field(default_factory=BaseEnvInfo)
    workspace: WorkspaceInfo
    capabilities: CapabilitiesInfo = Field(default_factory=CapabilitiesInfo)
    policy: PolicyInfo = Field(default_factory=PolicyInfo)
    warnings: list[str] = Field(default_factory=list)
    fingerprint: str = ""

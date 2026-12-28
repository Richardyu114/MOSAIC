"""Typed execution request and result models for the in-container Runner."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field


class ExecutionStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    LAUNCH_FAILED = "launch_failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"


class ResourceLimits(BaseModel):
    timeout_seconds: float | None = Field(default=60.0, gt=0)
    grace_period_seconds: float = Field(default=3.0, ge=0.0)
    gpu_ids: list[str] = Field(default_factory=list)
    max_tail_chars: int = Field(default=2000, ge=0)
    max_capture_bytes: int = Field(default=4 * 1024 * 1024, ge=0)


class LogPaths(BaseModel):
    stdout_log: str | None = None
    stderr_log: str | None = None


class ExecutionRequest(BaseModel):
    schema_version: Literal[1] = 1
    execution_id: str = Field(min_length=1)
    executable: str = Field(min_length=1)
    arguments: list[str] = Field(default_factory=list)
    cwd: str | None = None
    env_allowlist: list[str] | None = None
    env_overrides: dict[str, str] = Field(default_factory=dict)
    capture_stdout_for_parsing: bool = False
    resources: ResourceLimits = Field(default_factory=ResourceLimits)
    logs: LogPaths = Field(default_factory=LogPaths)


class ExecutionResult(BaseModel):
    schema_version: Literal[1] = 1
    execution_id: str = Field(min_length=1)
    command: list[str] = Field(default_factory=list)
    status: ExecutionStatus
    returncode: int | None = None
    duration_seconds: float = Field(default=0.0, ge=0.0)
    pid: int | None = None
    pgid: int | None = None
    cleaned_up: bool = True
    stdout_tail: str = ""
    stderr_tail: str = ""
    stdout_raw: str | None = Field(default=None, exclude=True, repr=False)
    stdout_truncated: bool = False
    stdout_log_path: str | None = None
    stderr_log_path: str | None = None
    error: str | None = None

"""Workload manifest models.

Explicitly rejects uncontrolled endpoint-only black-box APIs.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ModelAccessMode = Literal["local_weights", "managed_command"]


class ModelSpec(BaseModel):
    access: ModelAccessMode
    path: str | None = None
    revision: str | None = None


class ServingSpec(BaseModel):
    framework: Literal["sglang", "vllm", "custom"] = "sglang"
    gpu_count: int = Field(ge=1)
    precision: str = "bf16"
    command: list[str] | None = None


class WorkloadPoint(BaseModel):
    id: str = Field(min_length=1)
    input_tokens: int = Field(ge=1)
    output_tokens: int = Field(ge=1)
    concurrency: int = Field(ge=1)


class WorkloadManifest(BaseModel):
    schema_version: Literal[1] = 1
    id: str = Field(min_length=1)
    model: ModelSpec
    serving: ServingSpec
    points: list[WorkloadPoint] = Field(min_length=1)
    benchmark_ref: str | None = None
    quality_suite_ref: str | None = None
    holdout_ref: str | None = None

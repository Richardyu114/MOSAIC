"""Optimization contract models defining bounded objectives, gates, and budgets."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ObjectiveSpec(BaseModel):
    mode: Literal["throughput", "latency", "balanced"] = "balanced"
    point: str | None = None
    metric: str = "output_tokens_per_second"


class ConstraintsSpec(BaseModel):
    correctness: Literal["pass", "exploratory_only"] = "pass"
    max_quality_drop: float = Field(default=0.0, ge=0.0)
    max_error_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    max_p99_latency_relative_increase: float | None = Field(default=0.05, ge=0.0)
    max_throughput_relative_drop: float = Field(default=0.0, ge=0.0)
    required_points: list[str] = Field(default_factory=list)
    production_changes: Literal["forbidden"] = "forbidden"


class BudgetSpec(BaseModel):
    wall_minutes: float = Field(gt=0)
    gpu_hours: float = Field(gt=0)
    final_reserve_gpu_hours: float = Field(default=0.0, ge=0.0)
    final_reserve_minutes: float = Field(default=0.0, ge=0.0)
    max_experiments: int = Field(ge=1)
    max_provider_calls: int = Field(default=60, ge=0)


class VerificationSpec(BaseModel):
    paired_repeats: int = Field(default=5, ge=1)
    minimum_relative_gain: float = Field(default=0.02, ge=0.0)
    noise_ref: str | None = None


class StopSpec(BaseModel):
    lane_plateau_rounds: int = Field(default=3, ge=1)
    max_inconclusive_retests: int = Field(default=1, ge=0)


class OptimizationContract(BaseModel):
    schema_version: Literal[1] = 1
    id: str = Field(min_length=1)
    workload_ref: str = Field(min_length=1)
    objective: ObjectiveSpec = Field(default_factory=ObjectiveSpec)
    constraints: ConstraintsSpec = Field(default_factory=ConstraintsSpec)
    budget: BudgetSpec
    verification: VerificationSpec = Field(default_factory=VerificationSpec)
    stop: StopSpec = Field(default_factory=StopSpec)

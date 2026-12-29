"""Typed models for Recipe Catalog, Stack Resolver, and immutable Stack Locks."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class EvidenceLevel(StrEnum):
    DOCUMENTED = "documented"
    COMPATIBLE = "compatible"
    SMOKE_TESTED = "smoke_tested"
    BENCHMARKED = "benchmarked"
    VALIDATED = "validated"
    EXPIRED = "expired"


EVIDENCE_RANK: dict[EvidenceLevel, int] = {
    EvidenceLevel.VALIDATED: 5,
    EvidenceLevel.BENCHMARKED: 4,
    EvidenceLevel.SMOKE_TESTED: 3,
    EvidenceLevel.COMPATIBLE: 2,
    EvidenceLevel.DOCUMENTED: 1,
    EvidenceLevel.EXPIRED: 0,
}


class Recipe(BaseModel):
    schema_version: Literal[1] = 1
    recipe_id: str = Field(min_length=1)
    source: str = Field(min_length=1)
    evidence_level: EvidenceLevel = EvidenceLevel.DOCUMENTED
    framework: str = Field(min_length=1)
    gpu_arches: list[str] = Field(default_factory=list)
    rocm_prefixes: list[str] = Field(default_factory=list)
    python_prefixes: list[str] = Field(default_factory=list)
    model_families: list[str] = Field(default_factory=list)
    precisions: list[str] = Field(default_factory=list)
    min_gpus: int = Field(default=1, ge=1)
    required_packages: list[str] = Field(default_factory=list)
    optional_packages: list[str] = Field(default_factory=list)
    backend_defaults: dict[str, str] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class DependencyAction(BaseModel):
    package: str
    action: Literal["reuse", "install", "evaluate", "missing"]
    installed_version: str | None = None
    selected_version: str | None = None
    selected_artifact: str | None = None
    artifact_sha256: str | None = None
    available_wheels: list[str] = Field(default_factory=list)
    source: str = "unknown"
    reason: str = ""


class VersionLayerRecord(BaseModel):
    """Explicitly separates declared expectations, installed builds, and runtime-loaded state."""

    declared: dict[str, Any] = Field(default_factory=dict)
    installed: dict[str, str] = Field(default_factory=dict)
    runtime_loaded: dict[str, str] = Field(default_factory=dict)


class StackCandidate(BaseModel):
    candidate_id: str
    recipe_id: str | None = None
    source: str
    strategy: Literal["reuse_existing", "recipe_match", "minimal_fallback"]
    framework: str
    precision: str
    gpu_count: int
    evidence_level: EvidenceLevel = EvidenceLevel.DOCUMENTED
    status: Literal["eligible", "excluded", "needs_verification"]
    score: int = 0
    rank_reasons: list[str] = Field(default_factory=list)
    exclusion_reasons: list[str] = Field(default_factory=list)
    unknown_items: list[str] = Field(default_factory=list)
    dependencies: list[DependencyAction] = Field(default_factory=list)
    versions: VersionLayerRecord = Field(default_factory=VersionLayerRecord)
    expected_changes: dict[str, str] = Field(
        default_factory=lambda: {
            "host": "none",
            "container": "none",
            "workspace": "none",
        }
    )
    platform_recommendations: list[str] = Field(default_factory=list)


class StackPlan(BaseModel):
    schema_version: Literal[1] = 1
    workload_id: str
    env_fingerprint: str
    offline_mode: bool = False
    wheel_dir: str | None = None
    selected_candidate_id: str | None = None
    candidates: list[StackCandidate] = Field(default_factory=list)
    excluded_candidates: list[StackCandidate] = Field(default_factory=list)
    platform_recommendations: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

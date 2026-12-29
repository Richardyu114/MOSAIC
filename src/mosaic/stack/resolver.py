"""Deterministic Stack Resolver for AMD ROCm containers.

Pure read-only planning logic: never installs packages, never modifies
environments, never starts servers, and produces stable rankings for identical inputs.
"""

from __future__ import annotations

from pathlib import Path

from mosaic.domain.workload import WorkloadManifest
from mosaic.runtime.capabilities import RuntimeSnapshot
from mosaic.stack.catalog import load_recipes
from mosaic.stack.compatibility import check_recipe_compatibility
from mosaic.stack.models import (
    EVIDENCE_RANK,
    DependencyAction,
    EvidenceLevel,
    Recipe,
    StackCandidate,
    StackPlan,
    VersionLayerRecord,
)
from mosaic.stack.sources import normalize_pkg_name, scan_local_wheels


def _strategy_priority(strategy: str) -> int:
    # Prefer reusing a working existing environment, then matched recipes, then minimal fallback.
    return {"reuse_existing": 3, "recipe_match": 2, "minimal_fallback": 1}.get(strategy, 0)


def _check_existing_reuse(
    snapshot: RuntimeSnapshot,
    workload: WorkloadManifest,
    *,
    model_family: str | None = None,
) -> StackCandidate | None:
    """Emit a `reuse_existing` candidate when the target workload env already has the framework."""
    fw = workload.serving.framework
    installed_norm = {
        normalize_pkg_name(k): v for k, v in snapshot.base.frameworks.items()
    }
    if fw not in installed_norm:
        return None

    exclusions: list[str] = []
    unknowns: list[str] = [
        "model_loading_unverified",
        "runtime_loaded_backend_unverified",
    ]
    recommendations: list[str] = []

    if snapshot.devices.visibility_verified and snapshot.devices.visible is not None:
        effective = snapshot.devices.visible
        if snapshot.devices.assigned is not None:
            effective = min(effective, snapshot.devices.assigned)
        if effective < workload.serving.gpu_count:
            exclusions.append(
                f"Insufficient confirmed GPUs: target={workload.serving.gpu_count}, effective={effective}."
            )
            recommendations.append(
                f"Request a container allocation with at least {workload.serving.gpu_count} GPUs."
            )
    else:
        unknowns.append("runtime_gpu_visibility_unverified")

    deps: list[DependencyAction] = []
    for pkg in ("torch", fw):
        norm = normalize_pkg_name(pkg)
        if norm in installed_norm:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="reuse",
                    installed_version=installed_norm[norm],
                    source="existing_environment",
                    reason="Reusing pre-installed package as comparison baseline without upgrade.",
                )
            )
        else:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="missing",
                    source="existing_environment",
                    reason="Required package missing in existing workload environment.",
                )
            )
            exclusions.append(f"Existing environment is missing required package '{pkg}'.")

    for opt in ("triton", "aiter"):
        if opt in installed_norm:
            deps.append(
                DependencyAction(
                    package=opt,
                    action="reuse",
                    installed_version=installed_norm[opt],
                    source="existing_environment",
                    reason="Pre-installed optional library; verify actual loading in Task D.",
                )
            )

    if model_family:
        unknowns.append(f"existing_env_model_family_check:{model_family}")

    status = "excluded" if exclusions else ("needs_verification" if unknowns else "eligible")
    return StackCandidate(
        candidate_id=f"reuse-existing-{fw}",
        recipe_id=None,
        source="existing_environment",
        strategy="reuse_existing",
        framework=fw,
        precision=workload.serving.precision,
        gpu_count=workload.serving.gpu_count,
        evidence_level=EvidenceLevel.DOCUMENTED,
        status=status,
        score=100 if not exclusions else 0,
        rank_reasons=[
            "Reuses existing workload environment to preserve an unmodified baseline.",
            "Avoids unnecessary package upgrades or reinstalls.",
        ],
        exclusion_reasons=exclusions,
        unknown_items=sorted(set(unknowns)),
        dependencies=deps,
        versions=VersionLayerRecord(
            declared={
                "framework": fw,
                "precision": workload.serving.precision,
                "gpu_count": workload.serving.gpu_count,
            },
            installed=dict(sorted(snapshot.base.frameworks.items())),
            runtime_loaded={},
        ),
        expected_changes={"host": "none", "container": "none", "workspace": "none"},
        platform_recommendations=sorted(set(recommendations)),
    )


def _synthesize_minimal_fallback(
    snapshot: RuntimeSnapshot,
    workload: WorkloadManifest,
    *,
    offline_mode: bool,
    local_wheels: dict[str, list[str]],
) -> StackCandidate:
    """Build a minimal feasible candidate from model loading constraints when no recipe matches."""
    fw = workload.serving.framework
    installed_norm = {
        normalize_pkg_name(k): v for k, v in snapshot.base.frameworks.items()
    }
    exclusions: list[str] = []
    unknowns: list[str] = ["no_exact_recipe_match", "model_loading_unverified"]
    recommendations: list[str] = []
    deps: list[DependencyAction] = []

    required = ["torch", fw] if fw != "custom" else ["torch"]
    for pkg in required:
        norm = normalize_pkg_name(pkg)
        if norm in installed_norm:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="reuse",
                    installed_version=installed_norm[norm],
                    source="existing_environment",
                    reason="Reusing installed package in minimal fallback plan.",
                )
            )
        elif norm in local_wheels:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="install",
                    available_wheels=local_wheels[norm],
                    source="local_wheel_dir",
                    reason="Install from approved offline wheel into managed workspace venv.",
                )
            )
        elif offline_mode:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="missing",
                    source="offline_required",
                    reason="Missing in environment and absent from offline wheel directory.",
                )
            )
            exclusions.append(f"Offline mode: missing required wheel for '{pkg}'.")
            recommendations.append(
                f"Provide an approved offline wheel for '{pkg}' compatible with ROCm {snapshot.base.rocm_version or 'unknown'}."
            )
        else:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="install",
                    source="approved_mirror_required",
                    reason="Requires approved package index or offline wheel.",
                )
            )
            unknowns.append(f"package_source_unverified:{pkg}")

    if snapshot.devices.visibility_verified and snapshot.devices.visible is not None:
        effective = snapshot.devices.visible
        if snapshot.devices.assigned is not None:
            effective = min(effective, snapshot.devices.assigned)
        if effective < workload.serving.gpu_count:
            exclusions.append(
                f"Insufficient confirmed GPUs: target={workload.serving.gpu_count}, effective={effective}."
            )
            recommendations.append(
                f"Request a container allocation with at least {workload.serving.gpu_count} GPUs."
            )
    else:
        unknowns.append("runtime_gpu_visibility_unverified")

    needs_install = any(d.action == "install" for d in deps)
    status = "excluded" if exclusions else "needs_verification"
    return StackCandidate(
        candidate_id=f"minimal-fallback-{fw}-{workload.serving.precision}",
        recipe_id=None,
        source="synthesized_minimal_fallback",
        strategy="minimal_fallback",
        framework=fw,
        precision=workload.serving.precision,
        gpu_count=workload.serving.gpu_count,
        evidence_level=EvidenceLevel.DOCUMENTED,
        status=status,
        score=10 if not exclusions else 0,
        rank_reasons=[
            "Synthesized minimal path from workload constraints because no exact recipe matched."
        ],
        exclusion_reasons=exclusions,
        unknown_items=sorted(set(unknowns)),
        dependencies=deps,
        versions=VersionLayerRecord(
            declared={
                "framework": fw,
                "precision": workload.serving.precision,
                "gpu_count": workload.serving.gpu_count,
            },
            installed=dict(sorted(snapshot.base.frameworks.items())),
            runtime_loaded={},
        ),
        expected_changes={
            "host": "none",
            "container": "none",
            "workspace": "required" if needs_install else "none",
        },
        platform_recommendations=sorted(set(recommendations)),
    )


def resolve_stack(
    snapshot: RuntimeSnapshot,
    workload: WorkloadManifest,
    *,
    recipes: list[Recipe] | None = None,
    recipes_dir: Path | None = None,
    model_family: str | None = None,
    offline_mode: bool = False,
    wheel_dir: Path | None = None,
) -> StackPlan:
    """Resolve and deterministically rank candidate AMD inference stacks (read-only)."""
    catalog = recipes if recipes is not None else load_recipes(recipes_dir)
    local_wheels = scan_local_wheels(wheel_dir)
    warnings: list[str] = []

    if offline_mode and wheel_dir is None:
        warnings.append(
            "Offline mode enabled without --wheel-dir; only already-installed packages can be reused."
        )

    eligible: list[StackCandidate] = []
    excluded: list[StackCandidate] = []

    # 1. Existing environment reuse candidate (always evaluated first when present).
    reuse_cand = _check_existing_reuse(snapshot, workload, model_family=model_family)
    if reuse_cand is not None:
        if reuse_cand.status == "excluded":
            excluded.append(reuse_cand)
        else:
            eligible.append(reuse_cand)

    # 2. Local versioned recipe catalog candidates.
    exact_recipe_matched = False
    for recipe in sorted(catalog, key=lambda r: r.recipe_id):
        excl, unknowns, deps, recs = check_recipe_compatibility(
            recipe,
            snapshot,
            workload,
            model_family=model_family,
            offline_mode=offline_mode,
            local_wheels=local_wheels,
        )
        fam = (model_family or "").strip().lower()
        is_exact_family = bool(
            recipe.model_families
            and fam
            and any(fam == mf.lower() or fam.startswith(mf.lower()) for mf in recipe.model_families)
        )
        if is_exact_family and not excl:
            exact_recipe_matched = True

        needs_install = any(d.action == "install" for d in deps)
        install_count = sum(1 for d in deps if d.action == "install")
        rank_reasons = [f"Matched catalog recipe '{recipe.recipe_id}' ({recipe.evidence_level.value})."]
        if is_exact_family:
            rank_reasons.append(f"Model family '{model_family}' matches recipe scope.")
        if install_count == 0 and not excl:
            rank_reasons.append("All required packages are already installed.")
        elif needs_install:
            rank_reasons.append(f"Requires installing {install_count} package(s) in workspace venv.")

        score = (
            _strategy_priority("recipe_match") * 100
            + EVIDENCE_RANK[recipe.evidence_level] * 10
            + (20 if is_exact_family else 0)
            - install_count * 2
        )
        if excl:
            score = 0

        cand = StackCandidate(
            candidate_id=recipe.recipe_id,
            recipe_id=recipe.recipe_id,
            source=recipe.source,
            strategy="recipe_match",
            framework=recipe.framework,
            precision=workload.serving.precision,
            gpu_count=workload.serving.gpu_count,
            evidence_level=recipe.evidence_level,
            status="excluded" if excl else ("needs_verification" if unknowns else "eligible"),
            score=score,
            rank_reasons=rank_reasons,
            exclusion_reasons=excl,
            unknown_items=sorted(set(unknowns)),
            dependencies=deps,
            versions=VersionLayerRecord(
                declared={
                    "framework": recipe.framework,
                    "precision": workload.serving.precision,
                    "gpu_count": workload.serving.gpu_count,
                    "required_packages": recipe.required_packages,
                    "backend_defaults": recipe.backend_defaults,
                },
                installed=dict(sorted(snapshot.base.frameworks.items())),
                runtime_loaded={},
            ),
            expected_changes={
                "host": "none",
                "container": "none",
                "workspace": "required" if needs_install else "none",
            },
            platform_recommendations=sorted(set(recs)),
        )
        if cand.status == "excluded":
            excluded.append(cand)
        else:
            eligible.append(cand)

    # 3. Synthesize a minimal fallback candidate whenever no exact model recipe matched.
    if not exact_recipe_matched and not eligible:
        fallback = _synthesize_minimal_fallback(
            snapshot,
            workload,
            offline_mode=offline_mode,
            local_wheels=local_wheels,
        )
        if fallback.status == "excluded":
            excluded.append(fallback)
        else:
            eligible.append(fallback)

    # Deterministic stable sort: strategy priority first (reuse existing baseline before
    # recipe installs or fallback), then score, evidence rank, and candidate ID.
    eligible.sort(
        key=lambda c: (
            -_strategy_priority(c.strategy),
            -c.score,
            -EVIDENCE_RANK[c.evidence_level],
            c.candidate_id,
        )
    )
    excluded.sort(key=lambda c: c.candidate_id)

    selected_id = eligible[0].candidate_id if eligible else None
    all_recs = sorted(
        {
            rec
            for c in excluded
            for rec in c.platform_recommendations
        }
    )

    return StackPlan(
        workload_id=workload.id,
        env_fingerprint=snapshot.fingerprint,
        offline_mode=offline_mode,
        wheel_dir=str(wheel_dir) if wheel_dir is not None else None,
        selected_candidate_id=selected_id,
        candidates=eligible,
        excluded_candidates=excluded,
        platform_recommendations=all_recs,
        warnings=warnings,
    )

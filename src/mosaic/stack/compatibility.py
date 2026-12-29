"""Deterministic compatibility checks for AMD ROCm container stacks.

Never guesses unknown fields, never lowers precision, never switches framework,
and never shrinks target GPU counts.
"""

from __future__ import annotations

from mosaic.domain.workload import WorkloadManifest
from mosaic.runtime.capabilities import RuntimeSnapshot
from mosaic.stack.models import DependencyAction, Recipe
from mosaic.stack.sources import normalize_pkg_name


def _matches_prefix(value: str, prefixes: list[str]) -> bool:
    return any(value.startswith(p) for p in prefixes)


def check_recipe_compatibility(
    recipe: Recipe,
    snapshot: RuntimeSnapshot,
    workload: WorkloadManifest,
    *,
    model_family: str | None = None,
    offline_mode: bool = False,
    local_wheels: dict[str, list[str]] | None = None,
) -> tuple[list[str], list[str], list[DependencyAction], list[str]]:
    """Evaluate `recipe` against `snapshot` and `workload`.

    Returns `(exclusion_reasons, unknown_items, dependencies, platform_recommendations)`.
    """
    exclusions: list[str] = []
    unknowns: list[str] = []
    recommendations: list[str] = []
    wheels = local_wheels or {}

    # 1. User-specified framework is a hard constraint.
    if recipe.framework != workload.serving.framework:
        exclusions.append(
            f"Framework mismatch: recipe uses '{recipe.framework}', "
            f"workload requires '{workload.serving.framework}'."
        )

    # 2. User-specified precision is a hard constraint (never auto-downgrade).
    if recipe.precisions and workload.serving.precision not in recipe.precisions:
        exclusions.append(
            f"Precision mismatch: recipe supports {recipe.precisions}, "
            f"workload requires '{workload.serving.precision}'."
        )

    # 3. GPU architecture check (unknown stays provisional, incompatible excludes).
    arches = [a.split(":")[0] for a in snapshot.devices.arch]
    if recipe.gpu_arches:
        if not arches:
            unknowns.append("gpu_arch_unknown")
        elif not any(a in recipe.gpu_arches for a in arches):
            exclusions.append(
                f"GPU architecture mismatch: detected {arches}, recipe requires {recipe.gpu_arches}."
            )
            recommendations.append(
                f"Request a container on {recipe.gpu_arches} hardware for recipe '{recipe.recipe_id}'."
            )

    # 4. ROCm userspace version check.
    rocm_ver = snapshot.base.rocm_version
    if recipe.rocm_prefixes:
        if not rocm_ver:
            unknowns.append("rocm_version_unknown")
        elif not _matches_prefix(rocm_ver, recipe.rocm_prefixes):
            exclusions.append(
                f"ROCm version incompatible: detected '{rocm_ver}', "
                f"recipe supports prefixes {recipe.rocm_prefixes}."
            )
            recommendations.append(
                f"Request a base ROCm container matching {recipe.rocm_prefixes} from the platform."
            )

    # 5. Target workload Python version check.
    wl_py_ver = snapshot.base.workload_python_version
    if recipe.python_prefixes:
        if not wl_py_ver or wl_py_ver == "unknown":
            unknowns.append("workload_python_version_unknown")
        elif not _matches_prefix(wl_py_ver, recipe.python_prefixes):
            exclusions.append(
                f"Python version incompatible: workload Python is '{wl_py_ver}', "
                f"recipe supports prefixes {recipe.python_prefixes}."
            )
            recommendations.append(
                f"Provide a container or workload interpreter matching Python {recipe.python_prefixes}."
            )

    # 6. Confirmed device count check (never use inventory or mask hints as confirmed grant).
    target_gpus = workload.serving.gpu_count
    if target_gpus < recipe.min_gpus:
        exclusions.append(
            f"Target GPU count {target_gpus} is below recipe minimum {recipe.min_gpus}."
        )
    if snapshot.devices.visibility_verified and snapshot.devices.visible is not None:
        effective = snapshot.devices.visible
        if snapshot.devices.assigned is not None:
            effective = min(effective, snapshot.devices.assigned)
        if effective < target_gpus:
            exclusions.append(
                f"Insufficient confirmed GPUs: target={target_gpus}, effective={effective} "
                f"(assigned={snapshot.devices.assigned}, visible={snapshot.devices.visible})."
            )
            recommendations.append(
                f"Request a platform container allocation with at least {target_gpus} GPUs."
            )
    else:
        unknowns.append("runtime_gpu_visibility_unverified")

    # 7. Dependency resolution (existing installed vs approved offline wheels).
    installed_norm = {
        normalize_pkg_name(k): v for k, v in snapshot.base.frameworks.items()
    }
    deps: list[DependencyAction] = []
    for pkg in recipe.required_packages:
        norm = normalize_pkg_name(pkg)
        if norm in installed_norm:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="reuse",
                    installed_version=installed_norm[norm],
                    source="existing_environment",
                    reason="Already installed in target workload environment.",
                )
            )
        elif norm in wheels:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="install",
                    available_wheels=wheels[norm],
                    source="local_wheel_dir",
                    reason="Not installed; approved offline wheel available.",
                )
            )
        elif offline_mode:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="missing",
                    source="offline_required",
                    reason="Missing in workload environment and absent from offline wheel directory.",
                )
            )
            exclusions.append(
                f"Offline mode: required package '{pkg}' is neither installed nor in local wheel_dir."
            )
            recommendations.append(
                f"Provide an approved offline wheel for '{pkg}' matching ROCm/Python."
            )
        else:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="install",
                    source="approved_mirror_required",
                    reason="Not installed; requires approved package index or offline wheel.",
                )
            )
            unknowns.append(f"package_source_unverified:{pkg}")

    for pkg in recipe.optional_packages:
        norm = normalize_pkg_name(pkg)
        if norm in installed_norm:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="reuse",
                    installed_version=installed_norm[norm],
                    source="existing_environment",
                    reason="Optional library already installed; verify runtime backend loading in Task D.",
                )
            )
        else:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="evaluate",
                    available_wheels=wheels.get(norm, []),
                    source="local_wheel_dir" if norm in wheels else "optional",
                    reason="Optional accelerator library; not required for first bring-up.",
                )
            )

    # 8. Model-family specificity note.
    if recipe.model_families:
        fam = (model_family or "").strip().lower()
        if not fam:
            unknowns.append("model_family_unspecified")
        elif not any(fam == mf.lower() or fam.startswith(mf.lower()) for mf in recipe.model_families):
            unknowns.append(f"model_family_not_exact_match:{fam}")

    return exclusions, unknowns, deps, recommendations

"""Deterministic compatibility checks for AMD ROCm container stacks.

Applies unified GPU grant, compute verification, model-family, evidence expiry,
and offline wheel compatibility rules across all candidate strategies.
"""

from __future__ import annotations

from mosaic.domain.workload import WorkloadManifest
from mosaic.runner.redaction import sanitize_text
from mosaic.runtime.capabilities import RuntimeSnapshot
from mosaic.stack.models import DependencyAction, EvidenceLevel, Recipe
from mosaic.stack.sources import WheelArtifact, check_pinned_requires, normalize_pkg_name


def _matches_prefix(value: str, prefixes: list[str]) -> bool:
    return any(value.startswith(p) for p in prefixes)


def check_gpu_eligibility(
    snapshot: RuntimeSnapshot,
    target_gpus: int,
) -> tuple[list[str], list[str], list[str]]:
    """Unified GPU grant & compute-verification check shared by reuse, recipe, and fallback."""
    exclusions: list[str] = []
    unknowns: list[str] = []
    recommendations: list[str] = []
    d = snapshot.devices

    # Known insufficient grant blocks even when probes are disabled (--no-gpu-probes).
    if d.assigned is not None and d.assigned < target_gpus:
        exclusions.append(
            f"Insufficient platform GPU grant: target={target_gpus}, assigned={d.assigned}."
        )
        recommendations.append(
            f"Request a platform container allocation with at least {target_gpus} GPUs."
        )

    # Failed compute verification blocks across all strategies.
    if d.gpu_smoke == "failed":
        exclusions.append(
            f"GPU compute verification failed (verified_count={d.verified_count}, visible={d.visible})."
        )
        recommendations.append(
            "Resolve the failing GPU compute verification before selecting a deployment plan."
        )

    if d.visibility_verified and d.visible is not None:
        effective = d.visible
        if d.assigned is not None:
            effective = min(effective, d.assigned)
        if effective < target_gpus:
            exclusions.append(
                f"Insufficient confirmed GPUs: target={target_gpus}, effective={effective} "
                f"(assigned={d.assigned}, visible={d.visible})."
            )
            recommendations.append(
                f"Request a platform container allocation with at least {target_gpus} GPUs."
            )
    else:
        unknowns.append("runtime_gpu_visibility_unverified")

    return exclusions, unknowns, recommendations


def check_is_amd_compatible_torch(snapshot: RuntimeSnapshot) -> list[str]:
    """Return exclusion reasons if the existing PyTorch/backend build is non-AMD (e.g., CUDA)."""
    exclusions: list[str] = []
    if snapshot.devices.runtime_backend.upper() == "CUDA":
        exclusions.append(
            "Detected runtime backend 'CUDA'; non-AMD build cannot be reused as an AMD ROCm baseline."
        )
    installed = {normalize_pkg_name(k): v for k, v in snapshot.base.frameworks.items()}
    torch_ver = installed.get("torch", "")
    if "+cu" in torch_ver.lower():
        exclusions.append(
            f"Detected CUDA PyTorch build ('{torch_ver}'); cannot reuse as an AMD ROCm baseline."
        )
    return exclusions


def resolve_dependencies(
    required_packages: list[str],
    optional_packages: list[str],
    snapshot: RuntimeSnapshot,
    *,
    offline_mode: bool,
    local_wheels_detailed: dict[str, list[WheelArtifact]],
) -> tuple[list[DependencyAction], list[str], list[str], list[str], dict[str, WheelArtifact]]:
    """Resolve required/optional packages against installed versions and detailed local wheels."""
    installed_norm = {
        normalize_pkg_name(k): v for k, v in snapshot.base.frameworks.items()
    }
    deps: list[DependencyAction] = []
    exclusions: list[str] = []
    unknowns: list[str] = []
    recommendations: list[str] = []
    selected_wheels: dict[str, WheelArtifact] = {}

    for pkg in required_packages:
        norm = normalize_pkg_name(pkg)
        if norm in installed_norm:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="reuse",
                    installed_version=installed_norm[norm],
                    selected_version=installed_norm[norm],
                    source="existing_environment",
                    reason="Already installed in target workload environment.",
                )
            )
            continue

        candidates = local_wheels_detailed.get(norm, [])
        compatible = [w for w in candidates if w.compatible]
        if compatible:
            chosen = compatible[0]
            selected_wheels[norm] = chosen
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="install",
                    selected_version=chosen.version,
                    selected_artifact=chosen.filename,
                    artifact_sha256=chosen.sha256,
                    available_wheels=[w.filename for w in compatible],
                    source="local_wheel_dir",
                    reason="Not installed; compatible offline wheel selected.",
                )
            )
        elif candidates:
            reasons = "; ".join(
                sorted({w.incompatibility_reason or "incompatible tag" for w in candidates})
            )
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="missing",
                    available_wheels=[w.filename for w in candidates],
                    source="local_wheel_dir",
                    reason=sanitize_text(f"Local wheel(s) incompatible: {reasons}"),
                )
            )
            exclusions.append(
                sanitize_text(f"Incompatible offline wheel(s) for '{pkg}': {reasons}")
            )
            recommendations.append(
                f"Provide a Linux/ROCm Python {snapshot.base.workload_python_version}-compatible wheel for '{pkg}'."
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

    # Check pinned Requires-Dist constraints among selected wheels and installed packages.
    req_errors = check_pinned_requires(selected_wheels, installed_norm)
    exclusions.extend(req_errors)

    for pkg in optional_packages:
        norm = normalize_pkg_name(pkg)
        if norm in installed_norm:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="reuse",
                    installed_version=installed_norm[norm],
                    selected_version=installed_norm[norm],
                    source="existing_environment",
                    reason="Optional library already installed; verify runtime backend loading in Task D.",
                )
            )
        else:
            compatible = [w for w in local_wheels_detailed.get(norm, []) if w.compatible]
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="evaluate",
                    available_wheels=[w.filename for w in compatible],
                    source="local_wheel_dir" if compatible else "optional",
                    reason="Optional accelerator library; not required for first bring-up.",
                )
            )

    return deps, exclusions, unknowns, recommendations, selected_wheels


def check_recipe_compatibility(
    recipe: Recipe,
    snapshot: RuntimeSnapshot,
    workload: WorkloadManifest,
    *,
    model_family: str | None = None,
    offline_mode: bool = False,
    local_wheels: dict[str, list[str]] | None = None,
    local_wheels_detailed: dict[str, list[WheelArtifact]] | None = None,
) -> tuple[list[str], list[str], list[DependencyAction], list[str]]:
    """Evaluate `recipe` against `snapshot` and `workload`."""
    exclusions: list[str] = []
    unknowns: list[str] = []
    recommendations: list[str] = []

    # 0. Expired evidence cannot be auto-selected.
    if recipe.evidence_level == EvidenceLevel.EXPIRED:
        exclusions.append(
            f"Recipe '{recipe.recipe_id}' evidence is expired and requires re-validation."
        )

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

    # 3. GPU architecture check.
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

    # 6. Unified GPU grant, compute verification, and confirmed device count check.
    target_gpus = workload.serving.gpu_count
    if target_gpus < recipe.min_gpus:
        exclusions.append(
            f"Target GPU count {target_gpus} is below recipe minimum {recipe.min_gpus}."
        )
    gpu_excl, gpu_unk, gpu_recs = check_gpu_eligibility(snapshot, target_gpus)
    exclusions.extend(gpu_excl)
    unknowns.extend(gpu_unk)
    recommendations.extend(gpu_recs)

    # 7. Non-AMD existing torch build check (when torch is already installed).
    exclusions.extend(check_is_amd_compatible_torch(snapshot))

    # 8. Model-family scoping: mismatched family is EXCLUDED (never wins or blocks fallback).
    if recipe.model_families:
        fam = (model_family or "").strip().lower()
        if not fam:
            unknowns.append("model_family_unspecified")
        elif not any(fam == mf.lower() or fam.startswith(mf.lower()) for mf in recipe.model_families):
            exclusions.append(
                f"Model family mismatch: workload is '{fam}', recipe supports {recipe.model_families}."
            )

    # 9. Dependency resolution with wheel tag/metadata/Requires-Dist checks.
    detailed = local_wheels_detailed if local_wheels_detailed is not None else {}
    if not detailed and local_wheels:
        # Backwards-compat for simple filename-only dicts.
        detailed = {
            normalize_pkg_name(k): [
                WheelArtifact(
                    filename=fn,
                    package=normalize_pkg_name(k),
                    version=fn.split("-")[1] if len(fn.split("-")) > 1 else "0",
                    sha256="",
                )
                for fn in fns
            ]
            for k, fns in local_wheels.items()
        }

    deps, dep_excl, dep_unk, dep_recs, _ = resolve_dependencies(
        recipe.required_packages,
        recipe.optional_packages,
        snapshot,
        offline_mode=offline_mode,
        local_wheels_detailed=detailed,
    )
    exclusions.extend(dep_excl)
    unknowns.extend(dep_unk)
    recommendations.extend(dep_recs)

    return exclusions, unknowns, deps, recommendations

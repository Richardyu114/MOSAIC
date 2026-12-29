"""Deterministic compatibility checks for AMD ROCm container stacks."""

from __future__ import annotations

from typing import Any

from mosaic.domain.workload import WorkloadManifest
from mosaic.runner.redaction import sanitize_text
from mosaic.runtime.capabilities import RuntimeSnapshot
from mosaic.stack.models import DependencyAction, EvidenceLevel, Recipe
from mosaic.stack.sources import (
    WheelArtifact,
    normalize_pkg_name,
    solve_compatible_wheels,
)


def _matches_prefix(value: str, prefixes: list[str]) -> bool:
    return any(value.startswith(p) for p in prefixes)


def check_gpu_eligibility(
    snapshot: RuntimeSnapshot,
    target_gpus: int,
    *,
    required_arches: list[str] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Unified GPU grant, compute-verification, and mixed-architecture count check."""
    exclusions: list[str] = []
    unknowns: list[str] = []
    recommendations: list[str] = []
    d = snapshot.devices

    if d.assigned is not None and d.assigned < target_gpus:
        exclusions.append(
            f"Insufficient platform GPU grant: target={target_gpus}, assigned={d.assigned}."
        )
        recommendations.append(
            f"Request a platform container allocation with at least {target_gpus} GPUs."
        )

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

        if dev_arches_present := (required_arches and d.runtime_devices):
            dev_arches = [
                str(dev.get("arch", "")).split(":")[0]
                for dev in d.runtime_devices
                if isinstance(dev, dict)
            ]
            if any(dev_arches):
                matching_count = sum(1 for a in dev_arches if a in required_arches)
                if d.assigned is not None:
                    matching_count = min(matching_count, d.assigned)
                if matching_count < target_gpus:
                    exclusions.append(
                        f"Insufficient matching-arch GPUs for {required_arches}: "
                        f"matching={matching_count}, target={target_gpus}."
                    )
                    recommendations.append(
                        f"Request at least {target_gpus} GPUs with architecture {required_arches}."
                    )
                return exclusions, unknowns, recommendations
        if required_arches and len({a.split(":")[0] for a in d.arch}) > 1:
            unknowns.append("mixed_gpu_arch_count_unverified")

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
    """Return exclusion reasons if the existing PyTorch/backend build is non-AMD or CPU-only."""
    exclusions: list[str] = []
    if snapshot.devices.runtime_backend.upper() == "CUDA":
        exclusions.append(
            "Detected runtime backend 'CUDA'; non-AMD build cannot be reused as an AMD ROCm baseline."
        )
    installed = {normalize_pkg_name(k): v for k, v in snapshot.base.frameworks.items()}
    torch_ver = installed.get("torch", "").lower()
    if "+cu" in torch_ver:
        exclusions.append(
            f"Detected CUDA PyTorch build ('{installed['torch']}'); cannot reuse as an AMD ROCm baseline."
        )
    if "+cpu" in torch_ver:
        exclusions.append(
            f"Detected CPU-only PyTorch build ('{installed['torch']}'); cannot reuse as an AMD ROCm baseline."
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
    """Resolve required/optional packages using backtracking over compatible offline wheels."""
    installed_norm = {
        normalize_pkg_name(k): v for k, v in snapshot.base.frameworks.items()
    }
    deps: list[DependencyAction] = []
    exclusions: list[str] = []
    unknowns: list[str] = []
    recommendations: list[str] = []

    to_install: list[str] = []
    for pkg in required_packages:
        norm = normalize_pkg_name(pkg)
        if norm in installed_norm:
            if norm == "torch" and ("+cu" in installed_norm[norm].lower() or "+cpu" in installed_norm[norm].lower()):
                # Do NOT mark a CUDA or CPU-only torch build as reusable.
                to_install.append(pkg)
            else:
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
        else:
            to_install.append(pkg)

    selected_wheels: dict[str, WheelArtifact] = {}
    if to_install:
        if offline_mode or any(normalize_pkg_name(p) in local_wheels_detailed for p in to_install):
            solved, solve_errors = solve_compatible_wheels(
                to_install,
                local_wheels_detailed,
                installed_norm,
                python_version=snapshot.base.workload_python_version,
                os_name=snapshot.base.os,
            )
            if solved is not None:
                selected_wheels = solved
                emitted_pkgs: set[str] = set()
                for pkg in to_install:
                    norm = normalize_pkg_name(pkg)
                    emitted_pkgs.add(norm)
                    chosen = solved[norm]
                    deps.append(
                        DependencyAction(
                            package=pkg,
                            action="install",
                            selected_version=chosen.version,
                            selected_artifact=chosen.filename,
                            artifact_sha256=chosen.sha256,
                            available_wheels=[
                                w.filename for w in local_wheels_detailed.get(norm, []) if w.compatible
                            ],
                            source="local_wheel_dir",
                            reason="Not installed; mutually compatible offline wheel selected.",
                        )
                    )
                # Also emit transitive dependencies solved by backtracking.
                for norm, chosen in sorted(solved.items()):
                    if norm in emitted_pkgs:
                        continue
                    deps.append(
                        DependencyAction(
                            package=norm,
                            action="install",
                            selected_version=chosen.version,
                            selected_artifact=chosen.filename,
                            artifact_sha256=chosen.sha256,
                            available_wheels=[
                                w.filename for w in local_wheels_detailed.get(norm, []) if w.compatible
                            ],
                            source="local_wheel_dir",
                            reason="Transitive dependency resolved from local offline wheel set.",
                        )
                    )
            else:
                for pkg in to_install:
                    norm = normalize_pkg_name(pkg)
                    all_w = local_wheels_detailed.get(norm, [])
                    deps.append(
                        DependencyAction(
                            package=pkg,
                            action="missing",
                            available_wheels=[w.filename for w in all_w],
                            source="local_wheel_dir" if all_w else "offline_required",
                            reason="No mutually compatible offline wheel set satisfied all constraints.",
                        )
                    )
                exclusions.extend(sanitize_text(e) for e in solve_errors)
                recommendations.append(
                    f"Provide a mutually compatible Linux/ROCm Python {snapshot.base.workload_python_version} offline wheel set."
                )
        else:
            for pkg in to_install:
                deps.append(
                    DependencyAction(
                        package=pkg,
                        action="install",
                        source="approved_mirror_required",
                        reason="Not installed; requires approved package index or offline wheel.",
                    )
                )
                unknowns.append(f"package_source_unverified:{pkg}")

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
    components: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[str], list[str], list[DependencyAction], list[str]]:
    """Evaluate `recipe` against `snapshot`, `workload`, and component catalog records."""
    exclusions: list[str] = []
    unknowns: list[str] = []
    recommendations: list[str] = []

    if recipe.evidence_level == EvidenceLevel.EXPIRED:
        exclusions.append(
            f"Recipe '{recipe.recipe_id}' evidence is expired and requires re-validation."
        )

    if recipe.framework != workload.serving.framework:
        exclusions.append(
            f"Framework mismatch: recipe uses '{recipe.framework}', "
            f"workload requires '{workload.serving.framework}'."
        )

    if recipe.precisions and workload.serving.precision not in recipe.precisions:
        exclusions.append(
            f"Precision mismatch: recipe supports {recipe.precisions}, "
            f"workload requires '{workload.serving.precision}'."
        )

    # Intersect recipe gpu_arches with referenced framework and REQUIRED library records.
    effective_arches = list(recipe.gpu_arches)
    if components:
        fw_rec = components.get("frameworks", {}).get(recipe.framework)
        if isinstance(fw_rec, dict) and fw_rec.get("supported_arches"):
            fw_arches = [str(a) for a in fw_rec["supported_arches"]]
            effective_arches = (
                [a for a in effective_arches if a in fw_arches]
                if effective_arches
                else fw_arches
            )
            if not effective_arches:
                exclusions.append(
                    f"Framework component '{recipe.framework}' supported_arches {fw_arches} "
                    f"do not overlap recipe gpu_arches {recipe.gpu_arches}."
                )
        for req_pkg in recipe.required_packages:
            lib_rec = components.get("libraries", {}).get(normalize_pkg_name(req_pkg))
            if isinstance(lib_rec, dict) and lib_rec.get("supported_arches"):
                lib_arches = [str(a) for a in lib_rec["supported_arches"]]
                effective_arches = (
                    [a for a in effective_arches if a in lib_arches]
                    if effective_arches
                    else lib_arches
                )
                if not effective_arches:
                    exclusions.append(
                        f"Required library '{req_pkg}' supported_arches {lib_arches} "
                        f"do not overlap recipe gpu_arches {recipe.gpu_arches}."
                    )

    arches = [a.split(":")[0] for a in snapshot.devices.arch]
    if effective_arches:
        if not arches:
            unknowns.append("gpu_arch_unknown")
        elif not any(a in effective_arches for a in arches):
            exclusions.append(
                f"GPU architecture mismatch: detected {arches}, required {effective_arches}."
            )
            recommendations.append(
                f"Request a container on {effective_arches} hardware for recipe '{recipe.recipe_id}'."
            )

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

    target_gpus = workload.serving.gpu_count
    if target_gpus < recipe.min_gpus:
        exclusions.append(
            f"Target GPU count {target_gpus} is below recipe minimum {recipe.min_gpus}."
        )
    gpu_excl, gpu_unk, gpu_recs = check_gpu_eligibility(
        snapshot, target_gpus, required_arches=effective_arches or None
    )
    exclusions.extend(gpu_excl)
    unknowns.extend(gpu_unk)
    recommendations.extend(gpu_recs)

    exclusions.extend(check_is_amd_compatible_torch(snapshot))

    if recipe.model_families:
        fam = (model_family or "").strip().lower()
        if not fam:
            unknowns.append("model_family_unspecified")
        elif not any(fam == mf.lower() or fam.startswith(mf.lower()) for mf in recipe.model_families):
            exclusions.append(
                f"Model family mismatch: workload is '{fam}', recipe supports {recipe.model_families}."
            )

    detailed = local_wheels_detailed if local_wheels_detailed is not None else {}
    if not detailed and local_wheels:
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

"""Deterministic Stack Resolver for AMD ROCm containers.

Pure read-only planning logic: applies unified GPU/compute/AMD/model constraints
across reuse, recipe, and fallback strategies, sanitizes all source references,
and produces stable rankings for identical inputs.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from packaging.requirements import Requirement

from mosaic.domain.workload import WorkloadManifest
from mosaic.probes import execute_python_probe
from mosaic.runner.redaction import sanitize_text
from mosaic.runtime.capabilities import RuntimeSnapshot
from mosaic.stack.catalog import load_component_catalog, load_recipes
from mosaic.stack.compatibility import (
    check_gpu_eligibility,
    check_is_amd_compatible_torch,
    check_recipe_compatibility,
    resolve_dependencies,
)
from mosaic.stack.sources import _marker_active, _parse_requirement, _spec_satisfied
from mosaic.stack.models import (
    EVIDENCE_RANK,
    DependencyAction,
    EvidenceLevel,
    Recipe,
    StackCandidate,
    StackPlan,
    VersionLayerRecord,
)
from mosaic.stack.sources import (
    WheelArtifact,
    normalize_pkg_name,
    scan_local_wheels_detailed,
)


def _strategy_priority(strategy: str) -> int:
    return {"reuse_existing": 3, "recipe_match": 2, "minimal_fallback": 1}.get(strategy, 0)


def _check_installed_requirements(snapshot: RuntimeSnapshot, target_packages: tuple[str, ...]) -> list[str]:
    """Read-only check of Requires-Dist conflicts among installed packages in workload Python."""
    wl_py = snapshot.base.workload_python_executable
    if not wl_py or wl_py == "unknown" or not Path(wl_py).exists():
        return []
    script = (
        "import importlib.metadata, json; "
        "pkgs = {}; reqs = {}; "
        "\nfor d in importlib.metadata.distributions():\n"
        "    n = (d.metadata.get('Name') or '').lower().replace('_', '-')\n"
        "    if n:\n"
        "        pkgs[n] = d.version\n"
        "        r = d.metadata.get_all('Requires-Dist') or []\n"
        "        if r: reqs[n] = list(r)\n"
        "print(json.dumps({'schema_version': 1, 'probe_id': 'req_check', 'status': 'ok', "
        "'observed': {'pkgs': pkgs, 'reqs': reqs}}))"
    )
    res = execute_python_probe(wl_py, "req_check", script)
    if res.status != "ok":
        return []
    pkgs = res.observed.get("pkgs", {})
    reqs = res.observed.get("reqs", {})
    if not isinstance(pkgs, dict) or not isinstance(reqs, dict):
        return []
    errors: list[str] = []
    remaining = [normalize_pkg_name(name) for name in target_packages]
    visited: set[str] = set()
    while remaining:
        norm = remaining.pop()
        if norm in visited:
            continue
        visited.add(norm)
        for raw_req in reqs.get(norm, []):
            try:
                requirement = Requirement(raw_req)
                if requirement.marker and not _marker_active(
                    str(requirement.marker),
                    python_version=snapshot.base.workload_python_version,
                    os_name=snapshot.base.os,
                ):
                    continue
                dep_name, spec, _ = _parse_requirement(raw_req)
                actual = pkgs.get(dep_name)
                if actual is None:
                    errors.append(f"Installed '{norm}' is missing '{dep_name}'.")
                elif spec and not _spec_satisfied(str(actual), spec):
                    errors.append(f"Installed '{norm}' requires {dep_name}{spec}, found {actual}.")
                else:
                    remaining.append(dep_name)
            except ValueError:
                errors.append(f"Could not verify a dependency of '{norm}'.")
    return errors


def _workload_digest(workload: WorkloadManifest) -> str:
    canonical = json.dumps(
        workload.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def _check_existing_reuse(
    snapshot: RuntimeSnapshot,
    workload: WorkloadManifest,
    *,
    model_family: str | None = None,
) -> StackCandidate | None:
    """Emit a `reuse_existing` candidate when the target workload env has the framework."""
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

    # Reject non-AMD (e.g., CUDA/CPU-only) PyTorch builds and broken installed requirements.
    exclusions.extend(check_is_amd_compatible_torch(snapshot))
    exclusions.extend(_check_installed_requirements(snapshot, ("torch", fw)))

    # Apply the same GPU grant & compute-verification rules as recipe/fallback.
    gpu_excl, gpu_unk, gpu_recs = check_gpu_eligibility(snapshot, workload.serving.gpu_count)
    exclusions.extend(gpu_excl)
    unknowns.extend(gpu_unk)
    recommendations.extend(gpu_recs)

    deps: list[DependencyAction] = []
    for pkg in ("torch", fw):
        norm = normalize_pkg_name(pkg)
        if norm in installed_norm:
            deps.append(
                DependencyAction(
                    package=pkg,
                    action="reuse",
                    installed_version=installed_norm[norm],
                    selected_version=installed_norm[norm],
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
                    selected_version=installed_norm[opt],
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
        exclusion_reasons=[sanitize_text(e) for e in exclusions],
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
        platform_recommendations=sorted({sanitize_text(r) for r in recommendations}),
    )


def _synthesize_minimal_fallback(
    snapshot: RuntimeSnapshot,
    workload: WorkloadManifest,
    *,
    offline_mode: bool,
    local_wheels_detailed: dict[str, list[WheelArtifact]],
) -> StackCandidate:
    """Build a minimal fallback candidate enforcing ALL hard GPU/AMD/offline constraints."""
    fw = workload.serving.framework
    required = ["torch", fw] if fw != "custom" else ["torch"]

    deps, dep_excl, dep_unk, dep_recs, _ = resolve_dependencies(
        required,
        [],
        snapshot,
        offline_mode=offline_mode,
        local_wheels_detailed=local_wheels_detailed,
    )
    gpu_excl, gpu_unk, gpu_recs = check_gpu_eligibility(snapshot, workload.serving.gpu_count)
    amd_excl = check_is_amd_compatible_torch(snapshot)

    exclusions = [*amd_excl, *gpu_excl, *dep_excl]
    unknowns = sorted(
        set(["no_exact_recipe_match", "model_loading_unverified", *gpu_unk, *dep_unk])
    )
    recommendations = sorted({sanitize_text(r) for r in [*gpu_recs, *dep_recs]})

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
        exclusion_reasons=[sanitize_text(e) for e in exclusions],
        unknown_items=unknowns,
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
        platform_recommendations=recommendations,
    )


def _infer_model_family(
    workload: WorkloadManifest,
    model_family: str | None,
) -> tuple[str | None, list[str]]:
    """Read local `config.json` `model_type` (read-only) to scope recipes without requiring a hint."""
    warnings: list[str] = []
    detected: str | None = None
    if workload.model.path:
        cfg_path = Path(workload.model.path) / "config.json"
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                raw_type = data.get("model_type")
                if isinstance(raw_type, str) and raw_type.strip():
                    detected = raw_type.strip().lower()
            except (OSError, json.JSONDecodeError, ValueError):
                warnings.append("Could not parse local model config.json for model_type.")

    hint = model_family.strip().lower() if model_family and model_family.strip() else None
    if hint and detected and not (hint == detected or hint.startswith(detected) or detected.startswith(hint)):
        warnings.append(
            f"Model family hint '{hint}' contradicts local config.json model_type '{detected}'; using detected '{detected}'."
        )
        return detected, warnings
    return detected or hint, warnings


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
    components = load_component_catalog(recipes_dir) if recipes is None else {}
    local_wheels_detailed = scan_local_wheels_detailed(
        wheel_dir,
        python_version=snapshot.base.workload_python_version,
        os_name=snapshot.base.os,
    )
    effective_family, fam_warnings = _infer_model_family(workload, model_family)
    wl_digest = _workload_digest(workload)
    warnings: list[str] = [sanitize_text(w) for w in [*snapshot.warnings, *fam_warnings]]

    if offline_mode and wheel_dir is None:
        warnings.append(
            "Offline mode enabled without --wheel-dir; only already-installed packages can be reused."
        )

    eligible: list[StackCandidate] = []
    excluded: list[StackCandidate] = []
    platform_conflict_seen = False

    reuse_cand = _check_existing_reuse(snapshot, workload, model_family=effective_family)
    if reuse_cand is not None:
        # Existing packages still need to satisfy an applicable recipe's hardware
        # and component requirements. No wheel may fill gaps in a reuse plan.
        matches = [r for r in catalog if r.framework == workload.serving.framework]
        reasons: set[str] = set()
        for recipe in matches:
            blocked, pending, _, _ = check_recipe_compatibility(
                recipe, snapshot, workload, model_family=effective_family,
                offline_mode=True, components=components,
            )
            if not blocked:
                reuse_cand.unknown_items = sorted(set(reuse_cand.unknown_items + pending))
                break
            reasons.update(sanitize_text(e) for e in blocked)
        else:
            if matches:
                reuse_cand.exclusion_reasons.extend(sorted(reasons))
                reuse_cand.status = "excluded"
        reuse_cand.versions.declared["model_revision"] = workload.model.revision
        reuse_cand.versions.declared["workload_digest"] = wl_digest
        if reuse_cand.status == "excluded":
            excluded.append(reuse_cand)
        else:
            eligible.append(reuse_cand)

    # Recipe and fallback installs target a fresh isolated environment.
    # The old package inventory is evidence, never an installation input.
    clean = snapshot.model_copy(update={
        "base": snapshot.base.model_copy(update={"frameworks": {}}),
    })
    exact_recipe_matched = False
    for recipe in sorted(catalog, key=lambda r: r.recipe_id):
        excl, unknowns, deps, recs = check_recipe_compatibility(
            recipe,
            clean,
            workload,
            model_family=effective_family,
            offline_mode=offline_mode,
            local_wheels_detailed=local_wheels_detailed,
            components=components,
        )
        if recipe.framework == workload.serving.framework and any(
            kw in e
            for e in excl
            for kw in (
                "ROCm version incompatible",
                "Python version incompatible",
                "GPU architecture mismatch",
                "supported_arches",
                "Insufficient",
                "GPU compute verification failed",
            )
        ):
            platform_conflict_seen = True

        fam = (effective_family or "").strip().lower()
        is_exact_family = bool(
            recipe.model_families
            and fam
            and any(fam == mf.lower() or fam.startswith(mf.lower()) for mf in recipe.model_families)
        )
        if is_exact_family and not excl:
            exact_recipe_matched = True

        needs_install = any(d.action == "install" for d in deps)
        install_count = sum(1 for d in deps if d.action == "install")
        rank_reasons = [
            f"Matched catalog recipe '{recipe.recipe_id}' ({recipe.evidence_level.value})."
        ]
        if is_exact_family:
            rank_reasons.append(f"Model family '{effective_family}' matches recipe scope.")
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
            source=sanitize_text(recipe.source),
            strategy="recipe_match",
            framework=recipe.framework,
            precision=workload.serving.precision,
            gpu_count=workload.serving.gpu_count,
            evidence_level=recipe.evidence_level,
            status="excluded" if excl else ("needs_verification" if unknowns else "eligible"),
            score=score,
            rank_reasons=[sanitize_text(r) for r in rank_reasons],
            exclusion_reasons=[sanitize_text(e) for e in excl],
            unknown_items=sorted(set(unknowns)),
            dependencies=deps,
            versions=VersionLayerRecord(
                declared={
                    "framework": recipe.framework,
                    "precision": workload.serving.precision,
                    "gpu_count": workload.serving.gpu_count,
                    "model_revision": workload.model.revision,
                    "workload_digest": wl_digest,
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
            platform_recommendations=sorted({sanitize_text(r) for r in recs}),
        )
        if cand.status == "excluded":
            excluded.append(cand)
        else:
            eligible.append(cand)

    # Synthesize minimal fallback ONLY when no exact recipe matched AND no platform
    # conflict already excluded all recipes for this framework.
    if not exact_recipe_matched and not eligible and not platform_conflict_seen:
        fallback = _synthesize_minimal_fallback(
            clean,
            workload,
            offline_mode=offline_mode,
            local_wheels_detailed=local_wheels_detailed,
        )
        fallback.versions.declared["model_revision"] = workload.model.revision
        fallback.versions.declared["workload_digest"] = wl_digest
        if fallback.status == "excluded":
            excluded.append(fallback)
        else:
            eligible.append(fallback)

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
    all_recs = sorted({rec for c in excluded for rec in c.platform_recommendations})

    return StackPlan(
        workload_id=workload.id,
        env_fingerprint=snapshot.fingerprint,
        offline_mode=offline_mode,
        wheel_dir=sanitize_text(str(wheel_dir)) if wheel_dir is not None else None,
        selected_candidate_id=selected_id,
        candidates=eligible,
        excluded_candidates=excluded,
        platform_recommendations=all_recs,
        warnings=warnings,
    )

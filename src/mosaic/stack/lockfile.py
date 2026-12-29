"""Immutable per-attempt stack lockfile (`mosaic.lock.json`) with digest and drift diff."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from mosaic.runner.local import LocalProcessRunner
from mosaic.runner.models import ExecutionRequest, ExecutionStatus
from mosaic.runner.redaction import sanitize_text
from mosaic.stack.sources import normalize_pkg_name
from mosaic.runtime.capabilities import RuntimeSnapshot
from mosaic.stack.models import DependencyAction, EvidenceLevel, StackCandidate, VersionLayerRecord


class StackLock(BaseModel):
    schema_version: Literal[1] = 1
    workload_id: str
    allocation_ref: str
    env_fingerprint: str
    rocm_version: str | None = None
    device_arch: list[str] = Field(default_factory=list)
    gpu_count: int
    framework: str
    precision: str
    candidate_id: str
    recipe_id: str | None = None
    source: str
    strategy: str
    evidence_level: EvidenceLevel
    versions: VersionLayerRecord
    dependencies: list[DependencyAction] = Field(default_factory=list)
    artifact_digests: dict[str, str] = Field(default_factory=dict)
    unknown_items: list[str] = Field(default_factory=list)
    created_at: str
    digest: str = ""


def _core_payload(data: dict[str, Any]) -> dict[str, Any]:
    copy = dict(data)
    copy.pop("digest", None)
    return copy


def _compute_digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def build_stack_lock(
    workload_id: str,
    snapshot: RuntimeSnapshot,
    candidate: StackCandidate,
    *,
    created_at: str | None = None,
) -> StackLock:
    artifact_digests = {
        d.package: d.artifact_sha256
        for d in sorted(candidate.dependencies, key=lambda x: x.package)
        if d.artifact_sha256
    }
    raw = {
        "schema_version": 1,
        "workload_id": workload_id,
        "allocation_ref": snapshot.allocation_ref,
        "env_fingerprint": snapshot.fingerprint,
        "rocm_version": snapshot.base.rocm_version,
        "device_arch": sorted(snapshot.devices.arch),
        "gpu_count": candidate.gpu_count,
        "framework": candidate.framework,
        "precision": candidate.precision,
        "candidate_id": candidate.candidate_id,
        "recipe_id": candidate.recipe_id,
        "source": sanitize_text(candidate.source),
        "strategy": candidate.strategy,
        "evidence_level": candidate.evidence_level.value,
        "versions": candidate.versions.model_dump(mode="json"),
        "dependencies": [d.model_dump(mode="json") for d in candidate.dependencies],
        "artifact_digests": artifact_digests,
        "unknown_items": sorted(candidate.unknown_items),
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
    }
    return StackLock(**raw, digest=_compute_digest(raw))


def write_stack_lock(lock: StackLock, lock_path: Path) -> Path:
    """Atomically write an immutable stack lockfile without overwriting existing files."""
    target = Path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(lock.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
        os.link(tmp_path, target)
        return target
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def read_stack_lock(lock_path: Path) -> StackLock:
    """Read and verify the canonical SHA256 digest of a stack lockfile."""
    lock = StackLock.model_validate_json(Path(lock_path).read_text(encoding="utf-8"))
    expected = _compute_digest(_core_payload(lock.model_dump(mode="json")))
    if lock.digest != expected:
        raise ValueError(
            f"Stack lock digest mismatch for '{lock_path}': "
            f"recorded='{lock.digest}', computed='{expected}'."
        )
    return lock


def diff_stack_locks(expected: StackLock, actual: StackLock) -> dict[str, Any]:
    """Compare two stack locks and report semantic drift (ignoring `created_at` and `digest`)."""
    drift: dict[str, Any] = {}
    for field in (
        "allocation_ref",
        "env_fingerprint",
        "rocm_version",
        "device_arch",
        "gpu_count",
        "framework",
        "precision",
        "candidate_id",
        "recipe_id",
        "source",
        "strategy",
        "evidence_level",
    ):
        ev = getattr(expected, field)
        av = getattr(actual, field)
        if ev != av:
            drift[field] = {"expected": ev, "actual": av}

    if expected.versions.declared != actual.versions.declared:
        drift["declared"] = {
            "expected": expected.versions.declared,
            "actual": actual.versions.declared,
        }

    if expected.artifact_digests != actual.artifact_digests:
        drift["artifact_digests"] = {
            "expected": expected.artifact_digests,
            "actual": actual.artifact_digests,
        }

    pkg_drift: dict[str, dict[str, str | None]] = {}
    all_pkgs = sorted(set(expected.versions.installed) | set(actual.versions.installed))
    for pkg in all_pkgs:
        ev = expected.versions.installed.get(pkg)
        av = actual.versions.installed.get(pkg)
        if ev != av:
            pkg_drift[pkg] = {"expected": ev, "actual": av}
    if pkg_drift:
        drift["installed_packages"] = pkg_drift

    backend_drift: dict[str, dict[str, str | None]] = {}
    all_bk = sorted(set(expected.versions.runtime_loaded) | set(actual.versions.runtime_loaded))
    for bk in all_bk:
        ev = expected.versions.runtime_loaded.get(bk)
        av = actual.versions.runtime_loaded.get(bk)
        if ev != av:
            backend_drift[bk] = {"expected": ev, "actual": av}
    if backend_drift:
        drift["runtime_loaded"] = backend_drift

    return drift


def replay_stack_lock(
    lock_path: Path,
    wheel_dir: Path,
    workspace: Path,
    env_name: str,
    *,
    with_pip: bool = True,
) -> dict[str, Any]:
    """Verify a StackLock and reconstruct an offline managed environment from exact pinned wheels.

    Validates the lockfile SHA256 digest and every required artifact's SHA256
    BEFORE creating the managed environment. Returns a structured result dict
    preserving failure diagnostics without overwriting the original lockfile.
    """
    from mosaic.environments import create_managed_environment, install_dependencies

    lock = read_stack_lock(lock_path)
    wdir = Path(wheel_dir).resolve()
    if not wdir.is_dir():
        raise FileNotFoundError(f"Approved wheel directory not found: {wdir}")

    wheel_paths: list[str] = []
    expected: dict[str, str] = {}
    for dep in lock.dependencies:
        if dep.action == "evaluate":
            continue
        if dep.action != "install":
            raise ValueError(
                f"Cannot replay {dep.action} dependency {dep.package!r} into a clean environment. "
                "Select a managed plan with a complete pinned wheel set."
            )
        if not dep.selected_artifact or not dep.artifact_sha256 or not dep.selected_version:
            raise ValueError(
                f"Lock '{lock_path}' lacks concrete artifact/digest for '{dep.package}'; "
                "cannot replay offline deterministically."
            )
        candidate = (wdir / dep.selected_artifact).resolve()
        if candidate.parent != wdir or candidate.name != dep.selected_artifact:
            raise ValueError("Expected a local artifact in the approved wheel directory.")
        expected[normalize_pkg_name(dep.package)] = dep.selected_version
        if not candidate.is_file():
            raise FileNotFoundError(
                f"Required offline wheel missing for '{dep.package}': {candidate}"
            )
        h = hashlib.sha256()
        with candidate.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        actual_sha = h.hexdigest()
        if actual_sha != dep.artifact_sha256:
            raise ValueError(
                f"Artifact digest mismatch for '{candidate.name}': "
                f"expected={dep.artifact_sha256}, actual={actual_sha}."
            )
        wheel_paths.append(str(candidate))

    if not wheel_paths:
        raise ValueError("No pinned artifacts available for offline replay.")

    env_rec = create_managed_environment(workspace, env_name, with_pip=with_pip)
    # Only the files verified above may be installed. Check the resulting
    # inventory against the stack lock, not just the new venv's own inventory.
    res = install_dependencies(env_rec, wheel_paths, no_index=True, no_deps=True)
    error = res.error
    if res.status == "installed":
        installed = {normalize_pkg_name(k): v for k, v in env_rec.packages.items()}
        mismatched = [pkg for pkg, v in expected.items() if installed.get(pkg) != v]
        if mismatched:
            error = f"Installed versions differ from the stack lock: {sorted(mismatched)}"
        else:
            check = LocalProcessRunner().run(ExecutionRequest(
                execution_id="stack-replay-check",
                executable=env_rec.python_executable,
                arguments=["-m", "pip", "--disable-pip-version-check", "check"],
            ))
            if check.status != ExecutionStatus.SUCCEEDED or not check.cleaned_up:
                error = check.error or check.stdout_tail or check.stderr_tail or "pip check failed"
    result = {
        "status": "passed" if res.status == "installed" and not error else "failed",
        "env_name": env_name,
        "lock_digest": lock.digest,
        "install_status": res.status,
        "updated_env_lock_digest": res.updated_lock_digest,
        "error": sanitize_text(error) if error else None,
    }
    if result["status"] == "failed":
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=workspace, prefix="replay-failed-",
            suffix=".json", delete=False,
        ) as report:
            json.dump(result, report, ensure_ascii=False)
            result["diagnostic_path"] = report.name
    return result

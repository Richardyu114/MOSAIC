"""Deterministic unit tests for Task C: Stack Resolver, Recipe Catalog, and Stack Locks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mosaic.cli.app import app
from mosaic.domain.workload import ModelSpec, ServingSpec, WorkloadManifest, WorkloadPoint
from mosaic.runtime import BaseEnvInfo, DeviceInfo, RuntimeSnapshot, WorkspaceInfo
from mosaic.stack import (
    EvidenceLevel,
    build_stack_lock,
    diff_stack_locks,
    load_recipes,
    read_stack_lock,
    resolve_stack,
    scan_local_wheels,
    write_stack_lock,
)

runner = CliRunner()


def _workload(*, framework: str = "sglang", precision: str = "bf16", gpus: int = 8) -> WorkloadManifest:
    return WorkloadManifest(
        id="wl-test",
        model=ModelSpec(access="local_weights", path="/models/example"),
        serving=ServingSpec(framework=framework, gpu_count=gpus, precision=precision),  # type: ignore[arg-type]
        points=[WorkloadPoint(id="short", input_tokens=512, output_tokens=128, concurrency=4)],
    )


def _snapshot(
    tmp_path: Path,
    *,
    rocm_version: str | None = "10.0.0",
    arch: list[str] | None = None,
    visible: int | None = 8,
    assigned: int | None = 8,
    verified: bool = True,
    frameworks: dict[str, str] | None = None,
    py_ver: str = "3.12.3",
) -> RuntimeSnapshot:
    return RuntimeSnapshot(
        allocation_ref="alloc-mi325x",
        fingerprint="fp-test-001",
        workspace=WorkspaceInfo(path=str(tmp_path), exists=True, writable=True),
        base=BaseEnvInfo(
            python_version=py_ver,
            workload_python_version=py_ver,
            rocm_version=rocm_version,
            frameworks=frameworks or {},
        ),
        devices=DeviceInfo(
            assigned=assigned,
            inventory_count=visible,
            visible=visible,
            visibility_verified=verified,
            arch=arch if arch is not None else ["gfx942"],
        ),
    )


def test_load_repo_recipe_catalog() -> None:
    recipes = load_recipes()
    ids = [r.recipe_id for r in recipes]
    assert "sglang-gfx942-qwen-bf16" in ids
    assert "sglang-gfx942-generic-bf16" in ids
    assert all(r.evidence_level == EvidenceLevel.DOCUMENTED for r in recipes)


def test_reuses_existing_environment_without_reinstalling(tmp_path: Path) -> None:
    snap = _snapshot(
        tmp_path,
        frameworks={"torch": "2.11.0+rocm10.0.0", "sglang": "0.5.0", "triton": "3.8.0"},
    )
    plan = resolve_stack(snap, _workload(), model_family="qwen3")
    assert plan.selected_candidate_id == "reuse-existing-sglang"
    selected = plan.candidates[0]
    assert selected.strategy == "reuse_existing"
    assert selected.expected_changes == {"host": "none", "container": "none", "workspace": "none"}
    assert all(d.action == "reuse" for d in selected.dependencies)
    assert selected.versions.runtime_loaded == {}
    assert "runtime_loaded_backend_unverified" in selected.unknown_items


def test_offline_rocm_only_with_local_wheels_is_reproducible(tmp_path: Path) -> None:
    import zipfile

    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    for pkg, ver, tag in (
        ("torch", "2.11.0", "cp312-cp312-linux_x86_64"),
        ("sglang", "0.5.0", "py3-none-any"),
    ):
        whl_path = wheel_dir / f"{pkg}-{ver}-{tag}.whl"
        meta = f"{pkg}-{ver}.dist-info"
        with zipfile.ZipFile(whl_path, "w") as zf:
            zf.writestr(f"{meta}/WHEEL", f"Wheel-Version: 1.0\nTag: {tag}\n")
            zf.writestr(f"{meta}/METADATA", f"Metadata-Version: 2.1\nName: {pkg}\nVersion: {ver}\n")
            zf.writestr(f"{pkg}/__init__.py", "")

    scanned = scan_local_wheels(wheel_dir)
    assert "torch" in scanned and "sglang" in scanned

    snap = _snapshot(tmp_path, frameworks={})
    plan1 = resolve_stack(
        snap, _workload(), model_family="qwen3", offline_mode=True, wheel_dir=wheel_dir
    )
    plan2 = resolve_stack(
        snap, _workload(), model_family="qwen3", offline_mode=True, wheel_dir=wheel_dir
    )
    assert [c.candidate_id for c in plan1.candidates] == [c.candidate_id for c in plan2.candidates]
    assert plan1.selected_candidate_id == "sglang-gfx942-qwen-bf16"
    sel = plan1.candidates[0]
    assert sel.expected_changes["workspace"] == "required"
    assert sel.status == "eligible"
    assert any(d.package == "sglang" and d.action == "install" for d in sel.dependencies)


def test_no_exact_recipe_synthesizes_minimal_fallback_and_excludes_conflicts(tmp_path: Path) -> None:
    # No exact recipe for vllm -> synthesizes minimal fallback keeping user framework & precision.
    snap = _snapshot(tmp_path, frameworks={})
    plan_fb = resolve_stack(snap, _workload(framework="vllm", precision="fp16", gpus=4))
    assert plan_fb.selected_candidate_id == "minimal-fallback-vllm-fp16"
    assert plan_fb.candidates[0].framework == "vllm"
    assert plan_fb.candidates[0].precision == "fp16"
    assert plan_fb.candidates[0].gpu_count == 4

    # Incompatible arch + insufficient GPUs -> all excluded with platform recommendations.
    bad_snap = _snapshot(tmp_path, arch=["gfx90a"], visible=2, assigned=2, frameworks={})
    plan_bad = resolve_stack(bad_snap, _workload(gpus=8), offline_mode=True)
    assert plan_bad.selected_candidate_id is None
    assert plan_bad.platform_recommendations
    assert all(c.exclusion_reasons for c in plan_bad.excluded_candidates)


def test_stack_lock_immutable_digest_and_drift_diff(tmp_path: Path) -> None:
    snap1 = _snapshot(tmp_path, frameworks={"torch": "2.11.0", "sglang": "0.5.0"})
    plan1 = resolve_stack(snap1, _workload())
    lock1 = build_stack_lock("wl-test", snap1, plan1.candidates[0], created_at="2026-12-29T00:00:00Z")

    lock_path = tmp_path / "mosaic.lock.json"
    write_stack_lock(lock1, lock_path)
    with pytest.raises(FileExistsError):
        write_stack_lock(lock1, lock_path)

    loaded = read_stack_lock(lock_path)
    assert loaded.digest == lock1.digest

    # Tampered lockfile fails digest verification.
    raw = json.loads(lock_path.read_text(encoding="utf-8"))
    raw["precision"] = "fp8"
    lock_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="digest mismatch"):
        read_stack_lock(lock_path)

    # Drift diff catches package upgrade and runtime-loaded backend difference.
    snap2 = _snapshot(tmp_path, frameworks={"torch": "2.11.0", "sglang": "0.5.1"})
    plan2 = resolve_stack(snap2, _workload())
    lock2 = build_stack_lock("wl-test", snap2, plan2.candidates[0], created_at="2026-12-29T01:00:00Z")
    drift = diff_stack_locks(lock1, lock2)
    assert drift["installed_packages"]["sglang"] == {"expected": "0.5.0", "actual": "0.5.1"}


def test_cli_plan_with_example_config_and_lock_out(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    cfg = repo_root / "examples" / "mi325x-sglang" / "mosaic.yaml"
    lock_out = tmp_path / "mosaic.lock.json"

    res = runner.invoke(
        app,
        [
            "plan",
            "--config",
            str(cfg),
            "--workspace",
            str(tmp_path),
            "--no-gpu-probes",
            "--model-family",
            "qwen3",
            "--lock-out",
            str(lock_out),
            "--json",
        ],
    )
    assert res.exit_code == 0
    payload = json.loads(res.stdout)
    assert payload["workload_id"] == "example-mi325x-sglang"
    assert payload["selected_candidate_id"] is not None
    assert lock_out.is_file()

    # No-clobber lock_out refuses overwrite.
    res_dup = runner.invoke(
        app,
        [
            "plan",
            "--config",
            str(cfg),
            "--workspace",
            str(tmp_path),
            "--no-gpu-probes",
            "--lock-out",
            str(lock_out),
            "--json",
        ],
    )
    assert res_dup.exit_code == 1
    assert json.loads(res_dup.stdout)["code"] == "lock_exists"


def test_replay_stack_lock_verifies_digests_and_rebuilds_clean_workspaces(
    tmp_path: Path, monkeypatch
) -> None:
    import os, zipfile

    from mosaic.environments import verify_environment
    from mosaic.stack import replay_stack_lock

    monkeypatch.delenv("PIP_CONSTRAINT", raising=False)
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", "")
    wheel_dir = tmp_path / "wheels"
    wheel_dir.mkdir()
    for pkg, ver, body in (("torch", "2.6.0", "V=1\n"), ("sglang", "0.5.0", "V=1\n")):
        whl = wheel_dir / f"{pkg}-{ver}-py3-none-any.whl"
        meta = f"{pkg}-{ver}.dist-info"
        with zipfile.ZipFile(whl, "w") as zf:
            zf.writestr(f"{meta}/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
            zf.writestr(f"{meta}/METADATA", f"Metadata-Version: 2.1\nName: {pkg}\nVersion: {ver}\n")
            zf.writestr(f"{pkg}/__init__.py", body)
            rec = f"{meta}/RECORD"
            zf.writestr(rec, "".join(f"{n},,\n" for n in zf.namelist() + [rec]))

    snap = _snapshot(tmp_path, frameworks={})
    plan = resolve_stack(snap, _workload(), model_family="qwen3", offline_mode=True, wheel_dir=wheel_dir)
    assert plan.selected_candidate_id is not None
    lock = build_stack_lock("wl-test", snap, plan.candidates[0])
    lock_path = write_stack_lock(lock, tmp_path / "mosaic.lock.json")

    # Reconstruct in two clean workspaces.
    r1 = replay_stack_lock(lock_path, wheel_dir, tmp_path / "ws1", "env1")
    r2 = replay_stack_lock(lock_path, wheel_dir, tmp_path / "ws2", "env2")
    assert r1["status"] == "passed", f"r1 failed: {r1.get('error')}"
    assert r2["status"] == "passed", f"r2 failed: {r2.get('error')}"
    assert verify_environment(tmp_path / "ws1", "env1")["status"] == "passed"
    assert verify_environment(tmp_path / "ws2", "env2")["status"] == "passed"

    # Tampered wheel content MUST fail BEFORE creating ws3.
    torch_whl = wheel_dir / "torch-2.6.0-py3-none-any.whl"
    with zipfile.ZipFile(torch_whl, "w") as zf:
        zf.writestr("torch-2.6.0.dist-info/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
        zf.writestr("torch-2.6.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: torch\nVersion: 2.6.0\n")
        zf.writestr("torch/__init__.py", "V=999\n")

    ws3 = tmp_path / "ws3"
    with pytest.raises(ValueError, match="Artifact digest mismatch"):
        replay_stack_lock(lock_path, wheel_dir, ws3, "env3")
    assert not ws3.exists()

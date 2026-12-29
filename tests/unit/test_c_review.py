"""Run from the project root with python -m pytest -q test_c_review.py."""
import json
import zipfile
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from mosaic.cli.app import app
from mosaic.domain.workload import WorkloadManifest
from mosaic.runtime import BaseEnvInfo, DeviceInfo, RuntimeSnapshot, WorkspaceInfo
from mosaic.stack import (EvidenceLevel, build_stack_lock, diff_stack_locks,
                          load_recipes, resolve_stack)

CONFIG = Path("examples/mi325x-sglang/mosaic.yaml")


@pytest.fixture
def inputs(tmp_path):
    w = WorkloadManifest.model_validate(yaml.safe_load(CONFIG.read_text()))
    s = RuntimeSnapshot(
        allocation_ref="grant", fingerprint="fp",
        workspace=WorkspaceInfo(path=str(tmp_path), exists=True, writable=True),
        base=BaseEnvInfo(os="linux", rocm_version="10.0.0", workload_python_version="3.12.3"),
        devices=DeviceInfo(assigned=8, visible=8, visibility_verified=True,
                           arch=["gfx942"], runtime_backend="HIP",
                           gpu_smoke="passed", verified_count=8),
    )
    return s, w


def make_wheel(folder, name, version, tag="py3-none-any", requires="", body=""):
    # Synthetic local archives, no upstream packages or downloads.
    path = folder / f"{name}-{version}-{tag}.whl"
    meta = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as whl:
        whl.writestr(f"{meta}/WHEEL", f"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: {tag}\n")
        info = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        if requires:
            info += f"Requires-Dist: {requires}\n"
        whl.writestr(f"{meta}/METADATA", info)
        whl.writestr(f"{name}/__init__.py", body)
        record = f"{meta}/RECORD"
        whl.writestr(record, "".join(f"{n},,\n" for n in whl.namelist() + [record]))


def test_known_zero_grant_blocks_even_with_probes_disabled(tmp_path):
    target = tmp_path / "mosaic.lock.json"
    res = CliRunner().invoke(app, ["plan", "--config", str(CONFIG), "--json",
                                   "--no-gpu-probes", "--assigned-gpus", "0",
                                   "--lock-out", str(target)])
    assert not json.loads(res.stdout).get("selected_candidate_id")
    assert not target.exists()


@pytest.mark.parametrize("mode", ["reuse", "recipe", "fallback"])
def test_failed_compute_is_respected(inputs, mode):
    s, w = inputs
    s.devices.gpu_smoke = "failed"
    s.devices.verified_count = 1
    if mode == "reuse":
        s.base.frameworks = {"torch": "2.6", "sglang": "0.5"}
    recipes = [] if mode == "fallback" else load_recipes()
    assert resolve_stack(s, w, recipes=recipes).selected_candidate_id is None


@pytest.mark.parametrize("bad", ["tag", "dependency"])
def test_offline_incompatible_artifacts(inputs, tmp_path, bad):
    s, w = inputs
    tag = "cp39-cp39-win_amd64" if bad == "tag" else "py3-none-any"
    make_wheel(tmp_path, "torch", "2.6.0", tag=tag)
    make_wheel(tmp_path, "sglang", "0.5.0", requires="torch==9.9.9" if bad == "dependency" else "")
    plan = resolve_stack(s, w, offline_mode=True, wheel_dir=tmp_path, model_family="qwen3")
    assert plan.selected_candidate_id is None


def test_cuda_build_is_not_the_amd_baseline(inputs):
    s, w = inputs
    s.devices.runtime_backend = "CUDA"
    s.base.frameworks = {"torch": "2.6.0+cu124", "sglang": "0.5.0"}
    plan = resolve_stack(s, w)
    assert not any(c.strategy == "reuse_existing" for c in plan.candidates)


def test_inapplicable_evidence_does_not_win(inputs):
    s, w = inputs
    recipes = load_recipes()
    for recipe in recipes:
        if recipe.model_families:
            recipe.evidence_level = EvidenceLevel.VALIDATED
    p = resolve_stack(s, w, recipes=recipes, model_family="llama")
    assert "qwen" not in (p.selected_candidate_id or "")


def test_expired_evidence_is_not_auto_selected(inputs):
    s, w = inputs
    expired = next(r for r in load_recipes() if r.model_families)
    expired.evidence_level = EvidenceLevel.EXPIRED
    p = resolve_stack(s, w, recipes=[expired], model_family="qwen3")
    assert p.selected_candidate_id != expired.recipe_id


def test_stack_lock_detects_change_of_environment(inputs):
    s, w = inputs
    c = resolve_stack(s, w).candidates[0]
    before = build_stack_lock(w.id, s, c)
    s.fingerprint = "changed-environment"
    after = build_stack_lock(w.id, s, c)
    assert diff_stack_locks(before, after)


def test_offline_lock_binds_artifact_contents(inputs, tmp_path):
    s, w = inputs
    make_wheel(tmp_path, "sglang", "0.5.0")
    def locked(body):
        make_wheel(tmp_path, "torch", "2.6.0", body=body)
        p = resolve_stack(s, w, offline_mode=True, wheel_dir=tmp_path)
        if p.selected_candidate_id is None:
            return None
        return build_stack_lock(w.id, s, p.candidates[0], created_at="2026-12-29T00:00:00Z")
    a, b = locked("BUILD = 1"), locked("BUILD = 2")
    # Use an approved synthetic build when tightening the artifact policy.
    assert a is not None and b is not None
    assert a != b


def test_private_source_query_not_exported(inputs):
    s, w = inputs
    recipe = next(r for r in load_recipes() if r.model_families)
    recipe.source = "https://example.invalid/recipe?token=synthetic-marker"
    p = resolve_stack(s, w, recipes=[recipe], model_family="qwen3")
    assert "synthetic-marker" not in p.model_dump_json()


def test_invalid_recipe_is_a_json_diagnostic(tmp_path):
    (tmp_path / "bad.yaml").write_text("recipe_id: [")
    res = CliRunner().invoke(app, ["plan", "--config", str(CONFIG), "--json",
                                   "--recipes-dir", str(tmp_path), "--no-gpu-probes"])
    assert res.exit_code != 0
    assert json.loads(res.stdout)["code"]


def test_model_specific_recipe_does_not_displace_fallback(inputs):
    s, w = inputs
    only_qwen = next(r for r in load_recipes() if r.model_families)
    plan = resolve_stack(s, w, recipes=[only_qwen], model_family="llama")
    assert plan.selected_candidate_id != only_qwen.recipe_id


def test_duplicate_catalog_ids_are_rejected(tmp_path):
    raw = load_recipes()[0].model_dump(mode="json")
    for name in ("a", "b"):
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump(dict(raw, source=name)))
    with pytest.raises(ValueError):
        load_recipes(tmp_path)


def test_component_arch_is_enforced(inputs, tmp_path):
    import shutil

    snapshot, workload = inputs
    root = tmp_path / "catalog"
    shutil.copytree("recipes", root)
    fw = root / "frameworks" / "sglang.yaml"
    data = yaml.safe_load(fw.read_text())
    data["supported_arches"] = ["gfx950"]
    fw.write_text(yaml.safe_dump(data))
    result = resolve_stack(snapshot, workload, recipes_dir=root / "models", model_family="qwen3")
    assert not any(c.strategy == "recipe_match" for c in result.candidates)


def test_mixed_group(inputs):
    snapshot, workload = inputs
    snapshot.devices.arch = ["gfx942", "gfx90a"]
    snapshot.devices.runtime_devices = [
        {"index": i, "arch": "gfx942" if i == 0 else "gfx90a"} for i in range(8)
    ]
    result = resolve_stack(snapshot, workload, model_family="qwen3")
    assert not any(c.recipe_id and "gfx942" in c.recipe_id for c in result.candidates)


def test_existing_cpu_build(inputs):
    snapshot, workload = inputs
    snapshot.devices.runtime_backend = "unknown"
    snapshot.base.frameworks = {"torch": "2.6.0+cpu", "sglang": "0.5.0"}
    result = resolve_stack(snapshot, workload)
    assert not any(d.package == "torch" and d.action == "reuse"
                   for c in result.candidates for d in c.dependencies)


@pytest.mark.parametrize("bad", ["missing", "range", "marker", "abi", "empty_zip", "cuda"])
def test_unusable_offline_build(inputs, tmp_path, bad):
    snapshot, workload = inputs
    tag = "cp312-cp311-linux_x86_64" if bad == "abi" else "py3-none-any"
    req = {"missing": "fixture-missing==1.0", "range": "torch>=2.7,<3",
           "marker": 'torch==9.9.9; python_version >= "3.9"'}.get(bad, "")
    make_wheel(tmp_path, "torch", "2.6.0+cu124" if bad == "cuda" else "2.6.0", tag=tag)
    if bad == "empty_zip":
        with zipfile.ZipFile(next(tmp_path.glob("torch-*.whl")), "w") as archive:
            archive.writestr("placeholder.txt", "")
    make_wheel(tmp_path, "sglang", "0.5.0", requires=req)
    result = resolve_stack(snapshot, workload, offline_mode=True, wheel_dir=tmp_path)
    assert result.selected_candidate_id is None


@pytest.mark.parametrize("versions,required", [
    (["2.6.0", "2.7.0"], "2.6.0"),
    (["2.9.0", "2.10.0"], "2.10.0"),
])
def test_available_compatible_pair(inputs, tmp_path, versions, required):
    snapshot, workload = inputs
    for version in versions:
        make_wheel(tmp_path, "torch", version)
    make_wheel(tmp_path, "sglang", "0.5.0", requires=f"torch=={required}")
    result = resolve_stack(snapshot, workload, offline_mode=True, wheel_dir=tmp_path)
    assert result.selected_candidate_id is not None
    deps = result.candidates[0].dependencies
    assert next(d.selected_version for d in deps if d.package == "torch") == required


@pytest.mark.parametrize("field,value", [
    ("rocm_version", "5.0.0"), ("workload_python_version", "3.8.10")
])
def test_fallback_preserves_platform_conflict(inputs, tmp_path, field, value):
    snapshot, workload = inputs
    setattr(snapshot.base, field, value)
    make_wheel(tmp_path, "torch", "2.6.0")
    make_wheel(tmp_path, "sglang", "0.5.0")
    result = resolve_stack(snapshot, workload, offline_mode=True, wheel_dir=tmp_path)
    assert result.selected_candidate_id is None


def test_local_model_scopes_evidence_without_hint(inputs, tmp_path):
    snapshot, workload = inputs
    workload.model.path = str(tmp_path)
    (tmp_path / "config.json").write_text(json.dumps({"model_type": "llama"}))
    recipes = load_recipes()
    for recipe in recipes:
        if recipe.model_families:
            recipe.evidence_level = EvidenceLevel.VALIDATED
    result = resolve_stack(snapshot, workload, recipes=recipes)
    assert "qwen" not in (result.selected_candidate_id or "")


def test_lock_tracks_revision_with_stable_workload_id(inputs, tmp_path):
    snapshot, workload = inputs
    make_wheel(tmp_path, "torch", "2.6.0")
    make_wheel(tmp_path, "sglang", "0.5.0")

    def locked(revision):
        workload.model.revision = revision
        plan = resolve_stack(snapshot, workload, offline_mode=True, wheel_dir=tmp_path)
        return build_stack_lock(workload.id, snapshot, plan.candidates[0],
                                created_at="2026-12-29T00:00:00Z")
    assert diff_stack_locks(locked("revision-1"), locked("revision-2"))


def test_required_library_arch(inputs, tmp_path):
    import shutil

    s, w = inputs
    root = tmp_path / "catalog"
    shutil.copytree("recipes", root)
    for path in (root / "models").glob("*.yaml"):
        item = yaml.safe_load(path.read_text())
        item["optional_packages"].remove("aiter")
        item["required_packages"].append("aiter")
        path.write_text(yaml.safe_dump(item))
    for pkg in ("torch", "sglang", "aiter"):
        make_wheel(tmp_path, pkg, "2.6.0")
    def planned():
        return resolve_stack(s, w, recipes_dir=root, model_family="qwen3",
                             offline_mode=True, wheel_dir=tmp_path)

    assert planned().selected_candidate_id
    lib = root / "libraries" / "aiter.yaml"
    data = yaml.safe_load(lib.read_text())
    data["supported_arches"] = ["gfx950"]
    lib.write_text(yaml.safe_dump(data))
    assert not any(c.strategy == "recipe_match" for c in planned().candidates)


def test_unknown_mixed_group_is_not_confirmed(inputs, tmp_path):
    s, w = inputs
    s.devices.arch = ["gfx942", "gfx90a"]
    s.devices.runtime_devices = []
    make_wheel(tmp_path, "torch", "2.6.0")
    make_wheel(tmp_path, "sglang", "0.5.0")
    plan = resolve_stack(s, w, offline_mode=True, wheel_dir=tmp_path, model_family="qwen3")
    assert not any(c.status == "eligible" for c in plan.candidates)


def test_installed_conflict_with_rocm_build(tmp_path):
    import os, subprocess, sys, venv

    target = tmp_path / "workload"
    venv.EnvBuilder(with_pip=False).create(target)
    py = str(target / "bin" / "python")
    make_wheel(tmp_path, "torch", "2.6.0+rocm10.0")
    make_wheel(tmp_path, "sglang", "0.5.0", requires="torch>=2.7")
    clean_env = {k: v for k, v in os.environ.items() if k != "PIP_CONSTRAINT"}
    pip = [sys.executable, "-m", "pip", "--disable-pip-version-check", "--python", py]
    subprocess.run([*pip, "install", "--no-index", "--no-deps",
                    *map(str, tmp_path.glob("*.whl"))], check=True, env=clean_env)
    check = subprocess.run([*pip, "check"], capture_output=True, text=True)
    assert check.returncode == 1 and "torch>=2.7" in check.stdout
    res = CliRunner().invoke(app, ["plan", "--config", str(CONFIG), "--json", "--offline",
                                   "--workload-python", py, "--no-gpu-probes"])
    assert json.loads(res.stdout).get("selected_candidate_id") is None


@pytest.mark.parametrize("case", [
    "control", "transitive", "python", "local_build", "windows_marker", "machine",
])
def test_plan_matches_offline_install(inputs, tmp_path, monkeypatch, case):
    import os, platform, sys
    from mosaic.environments import create_managed_environment, install_dependencies

    assert sys.platform == "linux" and sys.version_info[:2] == (3, 12)
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", "")
    s, w = inputs
    folder = tmp_path / "approved"
    folder.mkdir()
    other = "x86_64" if platform.machine() == "aarch64" else "aarch64"
    tag = f"cp312-cp312-linux_{other}" if case == "machine" else "py3-none-any"
    ver = "2.6.0+rocm6.0" if case == "local_build" else "2.6.0"
    req = {
        "transitive": "mosaic-helper==1.0.0",
        "python": "torch>=2.6\nRequires-Python: >=3.13",
        "local_build": "torch==2.6.0+rocm7.0",
        "windows_marker": 'torch==9.0; sys_platform == "win32"',
    }.get(case, "torch==2.6.0")
    make_wheel(folder, "torch", ver, tag=tag)
    make_wheel(folder, "sglang", "0.5.0", requires=req)
    if case == "transitive":
        make_wheel(folder, "mosaic_helper", "1.0.0", requires="torch>=2.0.0")
    plan = resolve_stack(s, w, offline_mode=True, wheel_dir=folder, model_family="qwen3")
    env = create_managed_environment(tmp_path / "ws", "test", with_pip=True)
    result = install_dependencies(env, ["torch", "sglang"], find_links=folder, no_index=True)
    expected = case in {"control", "transitive", "windows_marker"}
    assert (result.status == "installed") == expected
    assert bool(plan.selected_candidate_id) == expected
    if case == "transitive":
        assert any(d.package.replace("_", "-") == "mosaic-helper" and d.artifact_sha256
                   for d in plan.candidates[0].dependencies)


def test_stack_lock_tracks_workload_shape(inputs, tmp_path):
    s, w = inputs
    make_wheel(tmp_path, "torch", "2.6.0")
    make_wheel(tmp_path, "sglang", "0.5.0")

    def locked():
        plan = resolve_stack(s, w, offline_mode=True, wheel_dir=tmp_path, model_family="qwen3")
        return build_stack_lock(w.id, s, plan.candidates[0], created_at="2026-12-29T00:00:00Z")

    first = locked()
    w.points[0].concurrency += 1
    assert diff_stack_locks(first, locked())


def test_rejected_version_does_not_impose_its_dependencies(inputs, tmp_path):
    s, w = inputs
    make_wheel(tmp_path, "torch", "2.6.0")
    make_wheel(tmp_path, "sglang", "0.5.0", requires="torch==2.6.0")
    make_wheel(tmp_path, "sglang", "0.6.0", requires="mosaic-helper==1.0.0")
    make_wheel(tmp_path, "mosaic_helper", "1.0.0", requires="torch==2.5.0")
    plan = resolve_stack(s, w, offline_mode=True, wheel_dir=tmp_path)
    assert plan.selected_candidate_id
    assert {d.package: d.selected_version for d in plan.candidates[0].dependencies
            if d.action == "install"} == {"torch": "2.6.0", "sglang": "0.5.0"}


def test_incompatible_release_operator(inputs, tmp_path):
    s, w = inputs
    make_wheel(tmp_path, "torch", "2.6.0")
    make_wheel(tmp_path, "sglang", "0.5.0", requires="torch~=2.7.0")
    assert not resolve_stack(s, w, offline_mode=True, wheel_dir=tmp_path).selected_candidate_id


def test_mixed_group_cannot_be_reused(inputs):
    s, w = inputs
    s.base.frameworks = {"torch": "2.6.0", "sglang": "0.5.0"}
    s.devices.arch = ["gfx942", "gfx90a"]
    s.devices.runtime_devices = [
        {"index": i, "arch": "gfx942" if i == 0 else "gfx90a"} for i in range(8)
    ]
    assert not resolve_stack(s, w, offline_mode=True).selected_candidate_id


def test_compatible_clean_plan_survives_bad_installation(inputs, tmp_path):
    s, w = inputs
    s.base.frameworks = {"torch": "2.6.0+cpu", "sglang": "0.5.0"}
    make_wheel(tmp_path, "torch", "2.6.0")
    make_wheel(tmp_path, "sglang", "0.5.0", requires="torch==2.6.0")
    plan = resolve_stack(s, w, offline_mode=True, wheel_dir=tmp_path)
    assert plan.selected_candidate_id
    assert plan.candidates[0].strategy == "recipe_match"
    assert {d.package for d in plan.candidates[0].dependencies if d.action == "install"} == {
        "torch", "sglang"
    }


def test_reuse_only_cannot_report_empty_rebuild(inputs, tmp_path):
    from mosaic.stack import replay_stack_lock, write_stack_lock
    s, w = inputs
    s.base.frameworks = {"torch": "2.6.0", "sglang": "0.5.0"}
    chosen = resolve_stack(s, w, offline_mode=True).candidates[0]
    path = write_stack_lock(build_stack_lock(w.id, s, chosen), tmp_path / "reuse.lock")
    with pytest.raises(ValueError, match="reuse"):
        replay_stack_lock(path, tmp_path, tmp_path / "clean", "copy", with_pip=False)
    assert not (tmp_path / "clean").exists()


def test_clean_replay_matches_selected_versions(inputs, tmp_path, monkeypatch):
    import os
    from mosaic.environments import read_lockfile
    from mosaic.stack import replay_stack_lock, write_stack_lock

    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.delenv("PIP_CONSTRAINT", raising=False)
    s, w = inputs
    s.base.frameworks = {"torch": "2.6.0"}
    make_wheel(tmp_path, "torch", "2.6.0")
    make_wheel(tmp_path, "torch", "2.8.0")
    make_wheel(tmp_path, "sglang", "0.5.0", requires="torch>=2.6")
    chosen = resolve_stack(s, w, offline_mode=True, wheel_dir=tmp_path).candidates[0]
    expected = {d.package: d.selected_version for d in chosen.dependencies if d.selected_version}
    path = write_stack_lock(build_stack_lock(w.id, s, chosen), tmp_path / "planned.lock")
    workspace = tmp_path / "new"
    result = replay_stack_lock(path, tmp_path, workspace, "copy")
    assert result["status"] == "passed"
    actual = read_lockfile(workspace / "locks/copy.json").packages
    assert {pkg: actual.get(pkg) for pkg in expected} == expected

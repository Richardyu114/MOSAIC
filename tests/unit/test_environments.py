"""GPU-free unit tests for workload environment management and lockfiles."""

from __future__ import annotations

import json
import venv
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mosaic.cli.app import app
from mosaic.environments import (
    OWNERSHIP_MARKER,
    create_managed_environment,
    export_environment,
    inspect_existing_environment,
    install_dependencies,
    list_environments,
    read_lockfile,
    remove_managed_environment,
    verify_environment,
)
from mosaic.probes import ProbeCommandOutput

runner = CliRunner()


def test_inspect_existing_environment_without_torch(tmp_path: Path) -> None:
    wl_venv = tmp_path / "rocm-only-venv"
    venv.create(wl_venv, symlinks=True, with_pip=False)
    wl_py = wl_venv / "bin" / "python"

    def fake_runner(cmd: list[str]) -> ProbeCommandOutput:
        script = cmd[2]
        if '"probe_id": "python_info"' in script:
            return ProbeCommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "python_info",
                        "status": "ok",
                        "observed": {
                            "python_version": "3.12.3",
                            "python_executable": str(wl_py),
                            "prefix": str(wl_venv),
                            "base_prefix": "/usr",
                            "is_venv": True,
                        },
                    }
                ),
            )
        if '"probe_id": "package_inventory"' in script:
            return ProbeCommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "package_inventory",
                        "status": "ok",
                        "observed": {"packages": {"numpy": "2.0.0"}},
                    }
                ),
            )
        return ProbeCommandOutput(
            0,
            json.dumps(
                {
                    "schema_version": 1,
                    "probe_id": "torch_info",
                    "status": "missing",
                    "observed": {"installed": False},
                    "warnings": ["PyTorch is not installed."],
                }
            ),
        )

    rec = inspect_existing_environment(str(wl_py), name="rocm-only", runner=fake_runner)
    assert rec.mode == "existing"
    assert rec.torch_version is None
    assert rec.packages == {"numpy": "2.0.0"}

    # Refuses to install dependencies into existing user environment.
    install_res = install_dependencies(rec, ["sglang"])
    assert install_res.status == "refused"


def test_managed_env_lifecycle_ownership_and_lock_integrity(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    # Pre-existing lock blocks creation and stays byte-for-byte untouched.
    pre_lock = ws / "locks" / "collision.json"
    pre_lock.parent.mkdir(parents=True)
    pre_lock.write_text('{"custom": "keep"}\n', encoding="utf-8")
    with pytest.raises(FileExistsError):
        create_managed_environment(ws, "collision", with_pip=False)
    assert pre_lock.read_text(encoding="utf-8") == '{"custom": "keep"}\n'
    pre_lock.unlink()

    rec = create_managed_environment(ws, "baseline", with_pip=False)
    assert rec.mode == "managed"
    assert (ws / "environments" / "baseline" / OWNERSHIP_MARKER).is_file()
    lock_path = ws / "locks" / "baseline.json"
    assert lock_path.is_file()

    assert [lk.name for lk in list_environments(ws)] == ["baseline"]
    assert verify_environment(ws, "baseline", verify_gpu=False)["status"] == "passed"

    # Successful install refreshes lockfile with full inventory and new digest.
    old_digest = read_lockfile(lock_path).digest

    def ok_pip(_: list[str]) -> ProbeCommandOutput:
        return ProbeCommandOutput(0, "Successfully installed demo-pkg-1.0.0\n")

    def fake_probe(cmd: list[str]) -> ProbeCommandOutput:
        if '"probe_id": "python_info"' in cmd[2]:
            return ProbeCommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "python_info",
                        "status": "ok",
                        "observed": {
                            "python_version": rec.python_version,
                            "python_executable": rec.python_executable,
                            "prefix": str(ws / "environments" / "baseline"),
                            "base_prefix": "/usr",
                            "is_venv": True,
                        },
                    }
                ),
            )
        if '"probe_id": "package_inventory"' in cmd[2]:
            return ProbeCommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "package_inventory",
                        "status": "ok",
                        "observed": {"packages": {"demo-pkg": "1.0.0"}},
                    }
                ),
            )
        return ProbeCommandOutput(1, "", "unexpected")

    ok_res = install_dependencies(rec, ["demo-pkg"], runner=ok_pip, probe_runner=fake_probe)
    assert ok_res.status == "installed"
    updated_lock = read_lockfile(lock_path)
    assert updated_lock.digest != old_digest
    assert updated_lock.packages == {"demo-pkg": "1.0.0"}
    assert len(updated_lock.source_provenance) == 1

    # Tampered lock digest is rejected.
    raw = json.loads(lock_path.read_text(encoding="utf-8"))
    raw["python_version"] = "3.9.9"
    lock_path.write_text(json.dumps(raw), encoding="utf-8")
    tampered = verify_environment(ws, "baseline")
    assert tampered["status"] == "failed"
    assert tampered["reason"] == "lockfile_invalid"

    # Restore valid lock; simulate missing ownership marker blocking pip.
    from mosaic.environments.lockfile import write_lockfile

    write_lockfile(rec, lock_path, exclusive=False)
    marker = ws / "environments" / "baseline" / OWNERSHIP_MARKER
    saved_marker = marker.read_text(encoding="utf-8")
    marker.unlink()
    pip_called = False

    def should_not_run(_: list[str]) -> ProbeCommandOutput:
        nonlocal pip_called
        pip_called = True
        return ProbeCommandOutput(0, "")

    refused = install_dependencies(rec, ["x"], runner=should_not_run)
    assert refused.status == "refused"
    assert pip_called is False
    marker.write_text(saved_marker, encoding="utf-8")

    # Failed inventory probe fails verification (never false pass).
    def timeout_runner(_: list[str]) -> ProbeCommandOutput:
        return ProbeCommandOutput(124, "", "timed out")

    failed_probe = verify_environment(ws, "baseline", runner=timeout_runner)
    assert failed_probe["status"] == "failed"

    # Removing managed env makes subsequent verify fail as interpreter_missing.
    assert remove_managed_environment(ws, "baseline") is True
    missing = verify_environment(ws, "baseline")
    assert missing["status"] == "failed"
    assert missing["reason"] == "interpreter_missing"


def test_partial_venv_creation_failure_rolls_back(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "ws"

    def boom(self, env_dir):
        (Path(env_dir) / "partial.txt").write_text("half", encoding="utf-8")
        raise OSError("Simulated disk full")

    monkeypatch.setattr(venv.EnvBuilder, "create", boom)
    with pytest.raises(OSError, match="Simulated disk full"):
        create_managed_environment(ws, "broken", with_pip=False)
    assert not (ws / "environments" / "broken").exists()
    assert not (ws / "locks" / "broken.json").exists()


def test_cli_env_commands(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    out = tmp_path / "out.json"

    res_create = runner.invoke(
        app, ["env", "create", "baseline", "--workspace", str(ws), "--json"]
    )
    assert res_create.exit_code == 0
    assert json.loads(res_create.stdout)["mode"] == "managed"

    res_list = runner.invoke(app, ["env", "list", "--workspace", str(ws), "--json"])
    assert res_list.exit_code == 0
    assert json.loads(res_list.stdout)[0]["name"] == "baseline"

    res_verify = runner.invoke(
        app, ["env", "verify", "baseline", "--workspace", str(ws), "--json"]
    )
    assert res_verify.exit_code == 0
    assert json.loads(res_verify.stdout)["status"] == "passed"

    res_export = runner.invoke(
        app,
        ["env", "export", "baseline", "--workspace", str(ws), "--output", str(out), "--json"],
    )
    assert res_export.exit_code == 0
    assert out.is_file()
    with pytest.raises(FileExistsError):
        export_environment(ws, "baseline", out)


def test_env_verify_never_dispatches_smoke_when_visibility_fails_or_allocation_short(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    create_managed_environment(ws, "gputest", with_pip=False)

    smoke_calls = 0

    def make_runner(vis_status: str, vis_count: int):
        def fake(cmd: list[str]) -> ProbeCommandOutput:
            nonlocal smoke_calls
            s = cmd[2]
            if '"probe_id": "python_info"' in s:
                import platform

                return ProbeCommandOutput(
                    0,
                    json.dumps(
                        {
                            "schema_version": 1,
                            "probe_id": "python_info",
                            "status": "ok",
                            "observed": {
                                "python_version": platform.python_version(),
                                "python_executable": cmd[0],
                                "prefix": str(ws / "environments" / "gputest"),
                                "base_prefix": "/usr",
                                "is_venv": True,
                            },
                        }
                    ),
                )
            if '"probe_id": "package_inventory"' in s:
                return ProbeCommandOutput(
                    0,
                    json.dumps(
                        {
                            "schema_version": 1,
                            "probe_id": "package_inventory",
                            "status": "ok",
                            "observed": {"packages": {}},
                        }
                    ),
                )
            if '"probe_id": "gpu_visibility"' in s:
                return ProbeCommandOutput(
                    0,
                    json.dumps(
                        {
                            "schema_version": 1,
                            "probe_id": "gpu_visibility",
                            "status": vis_status,
                            "observed": {
                                "visible_count": vis_count if vis_status == "ok" else None,
                                "devices": [],
                                "backend": "HIP",
                            },
                        }
                    ),
                )
            if '"probe_id": "gpu_smoke"' in s:
                smoke_calls += 1
                raise AssertionError("gpu_smoke must NOT be called!")
            raise AssertionError(f"Unexpected command: {cmd}")

        return fake

    r_fail = verify_environment(ws, "gputest", verify_gpu=True, runner=make_runner("failed", 2))
    assert r_fail["status"] == "failed"
    assert smoke_calls == 0

    r_short = verify_environment(
        ws, "gputest", verify_gpu=True, assigned_gpus=1, runner=make_runner("ok", 2)
    )
    assert r_short["status"] == "failed"
    assert r_short["gpu_smoke"]["status"] == "skipped"
    assert smoke_calls == 0


def test_install_refuses_missing_pyvenv_cfg_and_redacts_source_urls(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    rec = create_managed_environment(ws, "redact", with_pip=False)
    env_dir = Path(rec.managed_path or "")

    # 1. Missing pyvenv.cfg causes python_info probe to report wrong/non-venv prefix -> refused.
    cfg = env_dir / "pyvenv.cfg"
    saved_cfg = cfg.read_text(encoding="utf-8")
    cfg.unlink()
    pip_called = False

    def should_not_install(_: list[str]) -> ProbeCommandOutput:
        nonlocal pip_called
        pip_called = True
        return ProbeCommandOutput(0, "")

    refused = install_dependencies(rec, ["demo"], runner=should_not_install)
    assert refused.status == "refused"
    assert pip_called is False
    cfg.write_text(saved_cfg, encoding="utf-8")

    # 2. Synthetic credentials and query markers are stripped from result, lock, and export.
    secret_index = "https://user:synthetic-pass@example.invalid/simple?token=synthetic-query-marker"
    secret_pkg = "demo @ https://tok:synthetic-tok@example.invalid/demo.whl?sig=synthetic-sig"

    def ok_pip(_: list[str]) -> ProbeCommandOutput:
        return ProbeCommandOutput(0, f"Using index {secret_index}\n")

    def fake_probe(cmd: list[str]) -> ProbeCommandOutput:
        if '"probe_id": "python_info"' in cmd[2]:
            return ProbeCommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "python_info",
                        "status": "ok",
                        "observed": {
                            "python_version": rec.python_version,
                            "python_executable": rec.python_executable,
                            "prefix": str(env_dir),
                            "base_prefix": "/usr",
                            "is_venv": True,
                        },
                    }
                ),
            )
        return ProbeCommandOutput(
            0,
            json.dumps(
                {
                    "schema_version": 1,
                    "probe_id": "package_inventory",
                    "status": "ok",
                    "observed": {"packages": {"demo": "1.0.0"}},
                }
            ),
        )

    res = install_dependencies(
        rec, [secret_pkg], index_url=secret_index, runner=ok_pip, probe_runner=fake_probe
    )
    assert res.status == "installed"
    exported = export_environment(ws, "redact", tmp_path / "redact-export.json")
    for text in (
        json.dumps(res.model_dump(mode="json")),
        Path(rec.lock_path or "").read_text(encoding="utf-8"),
        exported.read_text(encoding="utf-8"),
    ):
        assert "synthetic-pass" not in text
        assert "synthetic-query-marker" not in text
        assert "synthetic-tok" not in text
        assert "synthetic-sig" not in text


def test_interrupted_lock_write_leaves_no_partial_lock_and_allows_retry(
    tmp_path: Path, monkeypatch
) -> None:
    import os

    from mosaic.environments import lockfile as lf

    ws = tmp_path / "ws"
    real_fdopen = os.fdopen

    class _PartialWriter:
        def __init__(self, f):
            self._f = f

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self._f.__exit__(*args)

        def write(self, data: str):
            self._f.write(data[:15])
            raise OSError("Simulated write interruption")

        def flush(self):
            pass

    monkeypatch.setattr(lf.os, "fdopen", lambda fd, *a, **kw: _PartialWriter(real_fdopen(fd, *a, **kw)))
    with pytest.raises(OSError, match="Simulated write interruption"):
        create_managed_environment(ws, "retryme", with_pip=False)

    assert not (ws / "locks" / "retryme.json").exists()
    assert not (ws / "environments" / "retryme").exists()
    assert list_environments(ws) == []

    monkeypatch.setattr(lf.os, "fdopen", real_fdopen)
    rec = create_managed_environment(ws, "retryme", with_pip=False)
    assert rec.name == "retryme"
    assert [lk.name for lk in list_environments(ws)] == ["retryme"]


@pytest.mark.parametrize("case", ["success", "pip_failure", "inventory_failure"])
def test_long_log_tail_sanitizes_urls_crossing_truncation_boundary(
    tmp_path: Path, case: str
) -> None:
    ws = tmp_path / "ws"
    rec = create_managed_environment(ws, f"longlog-{case}", with_pip=False)
    env_dir = Path(rec.managed_path or "")

    url = "https://user:synthetic-pass@example.invalid/simple?token=synthetic-boundary-marker"
    # Pad tail so the 2,000-character slice starts AFTER "https://", inside the URL.
    tail_pad = "x" * 1965
    long_stream = f"prefix {url} {tail_pad}"
    assert "https://" not in long_stream[-2000:]
    assert "synthetic-boundary-marker" in long_stream[-2000:]

    def fake_pip(_: list[str]) -> ProbeCommandOutput:
        rc = 1 if case == "pip_failure" else 0
        return ProbeCommandOutput(rc, long_stream, long_stream)

    def fake_probe(cmd: list[str]) -> ProbeCommandOutput:
        if '"probe_id": "python_info"' in cmd[2]:
            return ProbeCommandOutput(
                0,
                json.dumps(
                    {
                        "schema_version": 1,
                        "probe_id": "python_info",
                        "status": "ok",
                        "observed": {
                            "python_version": rec.python_version,
                            "python_executable": rec.python_executable,
                            "prefix": str(env_dir),
                            "base_prefix": "/usr",
                            "is_venv": True,
                        },
                    }
                ),
            )
        if case == "inventory_failure":
            return ProbeCommandOutput(124, "", "inventory timed out")
        return ProbeCommandOutput(
            0,
            json.dumps(
                {
                    "schema_version": 1,
                    "probe_id": "package_inventory",
                    "status": "ok",
                    "observed": {"packages": {"demo": "1.0.0"}},
                }
            ),
        )

    res = install_dependencies(rec, ["demo"], runner=fake_pip, probe_runner=fake_probe)
    expected_status = "installed" if case == "success" else "failed"
    assert res.status == expected_status
    for stream in (res.stdout_tail, res.stderr_tail):
        assert "synthetic-boundary-marker" not in stream
        assert "synthetic-pass" not in stream

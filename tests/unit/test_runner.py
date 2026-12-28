"""CPU subprocess integration tests for LocalProcessRunner and migrated call sites.

Covers normal exit, non-zero exit, launch failure, massive dual-stream output,
URL redaction across chunk boundaries, env allowlist isolation, timeout and
cancellation with spawned child processes (verifying full process-group reaping
and that unrelated processes stay alive), and a real offline wheel install into
a managed venv without touching the control environment.
"""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

from mosaic.environments import (
    create_managed_environment,
    export_environment,
    install_dependencies,
    read_lockfile,
    remove_managed_environment,
    verify_environment,
)
from mosaic.probes import execute_python_probe
from mosaic.runner import (
    ExecutionRequest,
    ExecutionStatus,
    LineBufferSanitizer,
    LocalProcessRunner,
    LogPaths,
    ResourceLimits,
    build_subprocess_env,
)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def _wait_pid_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def _build_local_wheel(wheel_dir: Path, name: str = "mosaic_demo_pkg", version: str = "0.1.0") -> Path:
    """Create a minimal pure-Python wheel on disk with zero network or build deps."""
    wheel_dir.mkdir(parents=True, exist_ok=True)
    dist_info = f"{name}-{version}.dist-info"
    whl_path = wheel_dir / f"{name}-{version}-py3-none-any.whl"

    files = {
        f"{name}/__init__.py": f"__version__ = {version!r}\n",
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        ),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: mosaic-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
    }
    record_lines: list[str] = []
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, content in files.items():
            raw = content.encode("utf-8")
            zf.writestr(arcname, raw)
            digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()
            record_lines.append(f"{arcname},sha256={digest},{len(raw)}")
        record_name = f"{dist_info}/RECORD"
        record_lines.append(f"{record_name},,")
        zf.writestr(record_name, ("\n".join(record_lines) + "\n").encode("utf-8"))
    return whl_path


def test_runner_normal_nonzero_and_launch_failure(tmp_path: Path) -> None:
    runner = LocalProcessRunner()

    ok = runner.run(
        ExecutionRequest(
            execution_id="exec-ok",
            executable=sys.executable,
            arguments=["-c", "import sys; print('out-ok'); print('err-ok', file=sys.stderr)"],
            cwd=str(tmp_path),
            logs=LogPaths(
                stdout_log=str(tmp_path / "logs" / "out.log"),
                stderr_log=str(tmp_path / "logs" / "err.log"),
            ),
        )
    )
    assert ok.status == ExecutionStatus.SUCCEEDED
    assert ok.returncode == 0
    assert ok.cleaned_up is True
    assert "out-ok" in ok.stdout_tail
    assert "err-ok" in ok.stderr_tail
    assert (tmp_path / "logs" / "out.log").read_text(encoding="utf-8").strip() == "out-ok"

    fail = runner.run(
        ExecutionRequest(
            execution_id="exec-fail",
            executable=sys.executable,
            arguments=["-c", "import sys; sys.exit(7)"],
        )
    )
    assert fail.status == ExecutionStatus.FAILED
    assert fail.returncode == 7

    missing_exe = runner.run(
        ExecutionRequest(
            execution_id="exec-missing",
            executable=str(tmp_path / "does-not-exist"),
        )
    )
    assert missing_exe.status == ExecutionStatus.LAUNCH_FAILED
    assert missing_exe.error is not None

    bad_cwd = runner.run(
        ExecutionRequest(
            execution_id="exec-bad-cwd",
            executable=sys.executable,
            cwd=str(tmp_path / "no-such-dir"),
        )
    )
    assert bad_cwd.status == ExecutionStatus.LAUNCH_FAILED


def test_runner_massive_dual_stream_output_and_chunk_redaction(tmp_path: Path) -> None:
    # Verify LineBufferSanitizer handles a URL split right across chunk boundaries.
    san = LineBufferSanitizer()
    part1 = san.feed("fetching https://user:secret-pw@example.invalid")
    assert part1 == ""
    part2 = san.feed("/pkg.whl?token=secret-query-123\n")
    assert "secret-pw" not in part2
    assert "secret-query-123" not in part2
    assert "https://example.invalid/pkg.whl" in part2
    assert san.flush() == ""

    runner = LocalProcessRunner()
    secret_url = "https://u:synthetic-pw@example.invalid/index?token=synthetic-tok-999"
    script = (
        "import sys\n"
        f"url = {secret_url!r}\n"
        "for i in range(400):\n"
        "    sys.stdout.write(f'OUT-{i:04d} {url}\\n')\n"
        "    sys.stderr.write(f'ERR-{i:04d} {url}\\n')\n"
    )
    stdout_log = tmp_path / "big.out"
    stderr_log = tmp_path / "big.err"
    res = runner.run(
        ExecutionRequest(
            execution_id="exec-big",
            executable=sys.executable,
            arguments=["-c", script],
            resources=ResourceLimits(timeout_seconds=15.0, max_tail_chars=500),
            logs=LogPaths(stdout_log=str(stdout_log), stderr_log=str(stderr_log)),
        )
    )
    assert res.status == ExecutionStatus.SUCCEEDED
    assert len(res.stdout_tail) <= 500
    assert len(res.stderr_tail) <= 500
    for text in (
        res.stdout_tail,
        res.stderr_tail,
        stdout_log.read_text(encoding="utf-8"),
        stderr_log.read_text(encoding="utf-8"),
    ):
        assert "synthetic-pw" not in text
        assert "synthetic-tok-999" not in text


def test_runner_timeout_and_cancel_reap_child_processes_and_spare_unrelated(
    tmp_path: Path,
) -> None:
    # Start an unrelated process outside Runner's process group.
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        runner = LocalProcessRunner()
        spawn_script = (
            "import pathlib, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "pathlib.Path(sys.argv[1]).write_text(str(child.pid))\n"
            "time.sleep(60)\n"
        )

        # 1. Timeout kills parent + spawned child.
        pid_file_to = tmp_path / "child_timeout.pid"
        res_to = runner.run(
            ExecutionRequest(
                execution_id="exec-timeout",
                executable=sys.executable,
                arguments=["-c", spawn_script, str(pid_file_to)],
                resources=ResourceLimits(timeout_seconds=0.8, grace_period_seconds=0.5),
            )
        )
        assert res_to.status == ExecutionStatus.TIMED_OUT
        assert res_to.cleaned_up is True
        child_pid_to = int(pid_file_to.read_text(encoding="utf-8"))
        assert _wait_pid_gone(child_pid_to), f"Child {child_pid_to} survived timeout!"
        assert _pid_alive(unrelated.pid), "Unrelated process was killed!"

        # 2. Cancel kills parent + spawned child.
        pid_file_ca = tmp_path / "child_cancel.pid"
        cancel_ev = threading.Event()

        def trigger_cancel() -> None:
            deadline = time.monotonic() + 5.0
            while not pid_file_ca.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            cancel_ev.set()

        t = threading.Thread(target=trigger_cancel, daemon=True)
        t.start()
        res_ca = runner.run(
            ExecutionRequest(
                execution_id="exec-cancel",
                executable=sys.executable,
                arguments=["-c", spawn_script, str(pid_file_ca)],
                resources=ResourceLimits(timeout_seconds=30.0, grace_period_seconds=0.5),
            ),
            cancel_event=cancel_ev,
        )
        t.join(timeout=2.0)
        assert res_ca.status == ExecutionStatus.CANCELLED
        assert res_ca.cleaned_up is True
        child_pid_ca = int(pid_file_ca.read_text(encoding="utf-8"))
        assert _wait_pid_gone(child_pid_ca), f"Child {child_pid_ca} survived cancel!"
        assert _pid_alive(unrelated.pid), "Unrelated process was killed!"

        # 3. Same task succeeds on retry after timeout.
        res_retry = runner.run(
            ExecutionRequest(
                execution_id="exec-retry",
                executable=sys.executable,
                arguments=["-c", "print('recovered-ok')"],
                resources=ResourceLimits(timeout_seconds=5.0),
            )
        )
        assert res_retry.status == ExecutionStatus.SUCCEEDED
        assert "recovered-ok" in res_retry.stdout_tail
    finally:
        unrelated.terminate()
        try:
            unrelated.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            unrelated.kill()
            unrelated.wait(timeout=3.0)


def test_env_allowlist_and_probe_env_propagation(monkeypatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-never-leak")
    monkeypatch.setenv("GH_TOKEN", "ghp-should-never-leak")
    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "0,1")

    env = build_subprocess_env()
    assert "OPENAI_API_KEY" not in env
    assert "GH_TOKEN" not in env
    assert env["HIP_VISIBLE_DEVICES"] == "0,1"

    probe = execute_python_probe(
        sys.executable,
        "env_check",
        (
            "import json, os; print(json.dumps({"
            "'schema_version': 1, 'probe_id': 'env_check', 'status': 'ok', "
            "'observed': {'custom': os.environ.get('MOSAIC_CUSTOM'), "
            "'has_api_key': 'OPENAI_API_KEY' in os.environ, "
            "'hip_mask': os.environ.get('HIP_VISIBLE_DEVICES')}}))"
        ),
        env={"MOSAIC_CUSTOM": "passed-in"},
    )
    assert probe.status == "ok"
    assert probe.observed["custom"] == "passed-in"
    assert probe.observed["has_api_key"] is False
    assert probe.observed["hip_mask"] == "0,1"


def test_real_offline_wheel_install_verify_export_and_cleanup(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    wheel_dir = tmp_path / "wheels"
    _build_local_wheel(wheel_dir, name="mosaic_demo_pkg", version="0.1.0")

    rec = create_managed_environment(ws, "offline-b1", with_pip=True)
    lock_path = Path(rec.lock_path or "")
    old_digest = read_lockfile(lock_path).digest

    res = install_dependencies(
        rec,
        ["mosaic_demo_pkg==0.1.0"],
        find_links=wheel_dir,
        no_index=True,
    )
    assert res.status == "installed", f"Offline install failed: {res.error}"
    new_lock = read_lockfile(lock_path)
    assert new_lock.digest != old_digest
    assert new_lock.packages.get("mosaic-demo-pkg") == "0.1.0"

    # Import succeeds in target venv only, NOT in control interpreter.
    imp = LocalProcessRunner().run(
        ExecutionRequest(
            execution_id="check-import",
            executable=rec.python_executable,
            arguments=["-c", "import mosaic_demo_pkg; print(mosaic_demo_pkg.__version__)"],
            capture_stdout_for_parsing=True,
        )
    )
    assert imp.status == ExecutionStatus.SUCCEEDED
    assert (imp.stdout_raw or "").strip() == "0.1.0"

    assert verify_environment(ws, "offline-b1")["status"] == "passed"
    exported = export_environment(ws, "offline-b1", tmp_path / "offline-b1-lock.json")
    assert exported.is_file()
    assert remove_managed_environment(ws, "offline-b1") is True
    assert verify_environment(ws, "offline-b1")["reason"] == "interpreter_missing"

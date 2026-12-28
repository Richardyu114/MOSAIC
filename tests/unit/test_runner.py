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


def test_runner_pre_cancelled_never_spawns_or_creates_logs(tmp_path: Path, monkeypatch) -> None:
    import mosaic.runner.local as local_mod

    called = False

    def fail_popen(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("Popen should never be called when pre-cancelled")

    monkeypatch.setattr(local_mod.subprocess, "Popen", fail_popen)
    ev = threading.Event()
    ev.set()
    log_path = tmp_path / "never.log"
    res = LocalProcessRunner().run(
        ExecutionRequest(
            execution_id="exec-precancel",
            executable=sys.executable,
            arguments=["-c", "print('nope')"],
            logs=LogPaths(stdout_log=str(log_path)),
        ),
        cancel_event=ev,
    )
    assert res.status == ExecutionStatus.CANCELLED
    assert res.pid is None
    assert called is False
    assert not log_path.exists()


def test_runner_log_scoping_collision_and_no_clobber(tmp_path: Path, monkeypatch) -> None:
    ctrl_dir = tmp_path / "ctrl"
    work_dir = tmp_path / "work"
    ctrl_dir.mkdir()
    work_dir.mkdir()
    sentinel = ctrl_dir / "step.log"
    sentinel.write_text("do-not-touch", encoding="utf-8")

    monkeypatch.chdir(ctrl_dir)
    res = LocalProcessRunner().run(
        ExecutionRequest(
            execution_id="exec-rel",
            executable=sys.executable,
            arguments=["-c", "print('in-work')"],
            cwd=str(work_dir),
            logs=LogPaths(stdout_log="step.log"),
        )
    )
    assert res.status == ExecutionStatus.SUCCEEDED
    assert sentinel.read_text(encoding="utf-8") == "do-not-touch"
    assert (work_dir / "step.log").read_text(encoding="utf-8").strip() == "in-work"

    # Existing log file is rejected rather than overwritten.
    res_dup = LocalProcessRunner().run(
        ExecutionRequest(
            execution_id="exec-dup",
            executable=sys.executable,
            arguments=["-c", "print('x')"],
            cwd=str(work_dir),
            logs=LogPaths(stdout_log="step.log"),
        )
    )
    assert res_dup.status == ExecutionStatus.LAUNCH_FAILED

    # Colliding stdout/stderr paths are rejected before launch.
    res_col = LocalProcessRunner().run(
        ExecutionRequest(
            execution_id="exec-col",
            executable=sys.executable,
            arguments=["-c", "print('x')"],
            cwd=str(work_dir),
            logs=LogPaths(stdout_log="same.log", stderr_log="same.log"),
        )
    )
    assert res_col.status == ExecutionStatus.LAUNCH_FAILED


def test_runner_flushed_short_line_visible_while_alive(tmp_path: Path) -> None:
    log_path = tmp_path / "live.log"
    ready_file = tmp_path / "ready"
    script = (
        "import pathlib, sys, time\n"
        "print('READY', flush=True)\n"
        f"pathlib.Path({str(ready_file)!r}).write_text('1')\n"
        "time.sleep(0.8)\n"
    )
    holder: list = []

    def run_bg() -> None:
        holder.append(
            LocalProcessRunner().run(
                ExecutionRequest(
                    execution_id="exec-live",
                    executable=sys.executable,
                    arguments=["-c", script],
                    logs=LogPaths(stdout_log=str(log_path)),
                    resources=ResourceLimits(timeout_seconds=10.0),
                )
            )
        )

    t = threading.Thread(target=run_bg)
    t.start()
    deadline = time.monotonic() + 3.0
    while not ready_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready_file.exists()
    # Wait briefly for reader thread to flush to disk while child is still sleeping.
    seen_live = False
    check_deadline = time.monotonic() + 0.5
    while time.monotonic() < check_deadline:
        if log_path.exists() and "READY" in log_path.read_text(encoding="utf-8"):
            seen_live = True
            break
        time.sleep(0.02)
    assert seen_live is True
    assert t.is_alive(), "Expected child to still be sleeping when READY appeared on disk"
    t.join(timeout=5.0)
    assert holder[0].status == ExecutionStatus.SUCCEEDED


def test_runner_cleanup_on_keyboard_interrupt_and_collector_errors(
    tmp_path: Path, monkeypatch
) -> None:
    import mosaic.runner.local as local_mod

    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        # 1. KeyboardInterrupt during polling still reaps the child process group.
        pid_file = tmp_path / "int.pid"
        real_sleep = time.sleep
        interrupted = False

        def interrupt_once(secs: float) -> None:
            nonlocal interrupted
            if not interrupted and pid_file.exists():
                interrupted = True
                raise KeyboardInterrupt("simulated ctrl-c")
            real_sleep(secs)

        monkeypatch.setattr(local_mod.time, "sleep", interrupt_once)
        script = (
            "import pathlib, subprocess, sys, time\n"
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "pathlib.Path(sys.argv[1]).write_text(str(c.pid))\n"
            "time.sleep(60)\n"
        )
        try:
            LocalProcessRunner().run(
                ExecutionRequest(
                    execution_id="exec-int",
                    executable=sys.executable,
                    arguments=["-c", script, str(pid_file)],
                    resources=ResourceLimits(timeout_seconds=30.0, grace_period_seconds=0.5),
                )
            )
            raise AssertionError("Expected KeyboardInterrupt to propagate")
        except KeyboardInterrupt:
            pass
        assert _wait_pid_gone(int(pid_file.read_text(encoding="utf-8")))
        assert _pid_alive(unrelated.pid)
        monkeypatch.setattr(local_mod.time, "sleep", real_sleep)

        # 2. Failed cleanup after exit 0 fails execution and probe.
        monkeypatch.setattr(local_mod, "_group_alive", lambda _pgid: True)
        monkeypatch.setattr(local_mod, "terminate_process_group", lambda *a, **kw: False)
        res_unclean = LocalProcessRunner().run(
            ExecutionRequest(
                execution_id="exec-unclean",
                executable=sys.executable,
                arguments=["-c", "print('{\"schema_version\":1,\"probe_id\":\"p\",\"status\":\"ok\"}')"],
                capture_stdout_for_parsing=True,
            )
        )
        assert res_unclean.status == ExecutionStatus.FAILED
        assert res_unclean.cleaned_up is False
        probe_res = execute_python_probe(
            sys.executable, "p", "print('{\"schema_version\":1,\"probe_id\":\"p\",\"status\":\"ok\"}')"
        )
        assert probe_res.status == "failed"
    finally:
        unrelated.terminate()
        try:
            unrelated.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            unrelated.kill()
            unrelated.wait(timeout=3.0)


def test_runner_collector_write_error_fails_execution(tmp_path: Path, monkeypatch) -> None:
    import mosaic.runner.local as local_mod

    def fail_emit(self, text: str) -> None:
        if text:
            raise OSError("Simulated disk full in collector")

    monkeypatch.setattr(local_mod._StreamCollector, "_emit_sanitized", fail_emit)
    res = LocalProcessRunner().run(
        ExecutionRequest(
            execution_id="exec-write-err",
            executable=sys.executable,
            arguments=["-c", "print('hello')"],
        )
    )
    assert res.status == ExecutionStatus.FAILED
    assert "collector error" in (res.error or "")


def test_pending_buffer_bounded_without_newlines_or_cr() -> None:
    san = LineBufferSanitizer(max_pending_chars=4096)
    chunk = "a" * 4096
    for _ in range(128):  # 512 KiB with zero newlines
        san.feed(chunk)
        assert san.pending_size <= 4096
    san.feed("progress 50%\r")
    assert san.pending_size == 0


def test_gpu_mask_authority_and_installer_policy() -> None:
    import pytest

    from mosaic.runner import INSTALLER_ENV_ALLOWLIST

    # Inherited mask is narrower than requested gpu_ids -> ValueError.
    with pytest.raises(ValueError, match="exceed inherited"):
        build_subprocess_env(
            {"HIP_VISIBLE_DEVICES": "0", "ROCR_VISIBLE_DEVICES": "0"},
            gpu_ids=["0", "1"],
        )

    # env_overrides cannot widen inherited grant.
    with pytest.raises(ValueError, match="widens inherited"):
        build_subprocess_env(
            {"HIP_VISIBLE_DEVICES": "0"},
            overrides={"HIP_VISIBLE_DEVICES": "0,1"},
        )

    # Custom allowlist still preserves platform device mask.
    env_custom = build_subprocess_env(
        {"HIP_VISIBLE_DEVICES": "0", "SECRET": "no"},
        allowlist=["PATH"],
    )
    assert env_custom["HIP_VISIBLE_DEVICES"] == "0"
    assert "SECRET" not in env_custom

    # Installer allowlist keeps PIP_* while default workload env blocks them.
    base = {
        "PIP_CONFIG_FILE": "/tmp/pip.conf",
        "PIP_NO_INDEX": "1",
        "PIP_FIND_LINKS": "/wheels",
    }
    wl_env = build_subprocess_env(base)
    inst_env = build_subprocess_env(base, allowlist=list(INSTALLER_ENV_ALLOWLIST))
    assert "PIP_NO_INDEX" not in wl_env
    assert inst_env["PIP_NO_INDEX"] == "1"
    assert inst_env["PIP_CONFIG_FILE"] == "/tmp/pip.conf"
    assert inst_env["PIP_FIND_LINKS"] == "/wheels"


def test_raw_capture_excluded_and_truncated_or_stdout_error_sanitized() -> None:
    import json as _json

    marker = "synthetic-raw-marker-999"
    url = f"https://u:pw@example.invalid/x?token={marker}"
    res = LocalProcessRunner().run(
        ExecutionRequest(
            execution_id="exec-raw",
            executable=sys.executable,
            arguments=["-c", f"print({url!r})"],
            capture_stdout_for_parsing=True,
        )
    )
    assert res.stdout_raw is not None and marker in res.stdout_raw
    assert marker not in res.model_dump_json()
    assert marker not in repr(res)

    # Nonzero stdout-only probe error is sanitized.
    err_probe = execute_python_probe(
        sys.executable,
        "err_p",
        f"import sys; print({url!r}); sys.exit(2)",
    )
    assert err_probe.status == "failed"
    assert marker not in (err_probe.error or "")

    # Truncated valid JSON prefix is rejected instead of parsed as ok.
    big_valid = _json.dumps({"schema_version": 1, "probe_id": "t", "status": "ok"}) + (" " * 1024)
    trunc_res = LocalProcessRunner().run(
        ExecutionRequest(
            execution_id="exec-trunc",
            executable=sys.executable,
            arguments=["-c", f"import sys; sys.stdout.write({big_valid!r})"],
            capture_stdout_for_parsing=True,
            resources=ResourceLimits(max_capture_bytes=200),
        )
    )
    assert trunc_res.stdout_truncated is True


def test_runner_reaps_child_when_second_collector_constructor_fails(
    tmp_path: Path, monkeypatch
) -> None:
    import mosaic.runner.local as local_mod

    real_cls = local_mod._StreamCollector
    calls = 0

    class _FailSecond(real_cls):  # type: ignore[misc,valid-type]
        def __init__(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("Simulated second collector constructor failure")
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(local_mod, "_StreamCollector", _FailSecond)
    pid_file = tmp_path / "ctor_fail.pid"
    script = (
        "import os, pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
        "time.sleep(60)\n"
    )
    try:
        LocalProcessRunner().run(
            ExecutionRequest(
                execution_id="exec-ctor-fail",
                executable=sys.executable,
                arguments=["-c", script, str(pid_file)],
                resources=ResourceLimits(timeout_seconds=30.0, grace_period_seconds=0.5),
            )
        )
        raise AssertionError("Expected RuntimeError from second collector constructor")
    except RuntimeError as exc:
        assert "second collector" in str(exc)

    if pid_file.exists():
        assert _wait_pid_gone(int(pid_file.read_text(encoding="utf-8")))


def test_runner_aborts_sleeping_child_promptly_on_fatal_collector_error_with_no_deadline(
    monkeypatch,
) -> None:
    import mosaic.runner.local as local_mod

    def fail_on_ready(self, text: str) -> None:
        if "BOOM" in text:
            raise OSError("Simulated fatal log write failure")

    monkeypatch.setattr(local_mod._StreamCollector, "_emit_sanitized", fail_on_ready)
    start = time.monotonic()
    res = LocalProcessRunner().run(
        ExecutionRequest(
            execution_id="exec-fatal-reader",
            executable=sys.executable,
            arguments=["-c", "import time; print('BOOM', flush=True); time.sleep(60)"],
            resources=ResourceLimits(timeout_seconds=None, grace_period_seconds=0.5),
        )
    )
    elapsed = time.monotonic() - start
    assert elapsed < 5.0, f"Runner waited too long after fatal collector error: {elapsed:.2f}s"
    assert res.status == ExecutionStatus.FAILED
    assert res.cleaned_up is True
    assert "collector error" in (res.error or "")


def test_sanitizer_prefixed_long_line_and_overlong_url_redaction() -> None:
    # 1. Prefixed no-newline line stays strictly bounded (no cut == 0 stall).
    san = LineBufferSanitizer(max_pending_chars=4096)
    san.feed("progress ")
    for _ in range(512):
        san.feed("x" * 4096)
        assert san.pending_size <= 4096
    san.flush()

    # 2. 30,000-char query URL with synthetic marker near the end, followed by normal line.
    san2 = LineBufferSanitizer(max_pending_chars=4096)
    marker = "synthetic-late-query-marker-xyz"
    chunks = [
        "prefix https://user:secret-pw@example.invalid/pkg?",
        *("a" * 3000 for _ in range(10)),
        f"&token={marker}\n",
        "NEXT_LINE_OK\n",
    ]
    out = "".join(san2.feed(c) for c in chunks) + san2.flush()
    assert "secret-pw" not in out
    assert marker not in out
    assert "NEXT_LINE_OK" in out


def test_explicitly_empty_inherited_mask_is_preserved_and_blocks_launch() -> None:
    import pytest

    with pytest.raises(ValueError, match="exceed inherited"):
        build_subprocess_env(
            {"HIP_VISIBLE_DEVICES": "", "ROCR_VISIBLE_DEVICES": ""},
            gpu_ids=["0"],
        )

    with pytest.raises(ValueError, match="widens inherited"):
        build_subprocess_env(
            {"HIP_VISIBLE_DEVICES": "", "ROCR_VISIBLE_DEVICES": ""},
            overrides={"HIP_VISIBLE_DEVICES": "0"},
        )

    # Absent mask remains unrestricted.
    env_unset = build_subprocess_env({}, gpu_ids=["0"])
    assert env_unset["HIP_VISIBLE_DEVICES"] == "0"

    # Runner refuses launch with LAUNCH_FAILED on empty inherited mask.
    res = LocalProcessRunner(
        base_env={"HIP_VISIBLE_DEVICES": "", "ROCR_VISIBLE_DEVICES": ""}
    ).run(
        ExecutionRequest(
            execution_id="exec-empty-grant",
            executable=sys.executable,
            arguments=["-c", "print('should-not-run')"],
            resources=ResourceLimits(gpu_ids=["0"]),
        )
    )
    assert res.status == ExecutionStatus.LAUNCH_FAILED
    assert res.pid is None


def test_sanitizer_systematic_chunk_sizes_and_scheme_split_offsets() -> None:
    max_pending = 1024
    secret_pw = "synthetic-pw-xyz"
    secret_tok = "synthetic-query-tok-xyz"

    # 1. Every possible partial scheme split across the buffer cutoff (1..7 for https://, 1..6 for http://).
    for scheme in ("https://", "http://"):
        for pre_len in range(len(scheme) + 1):
            pad_len = max_pending - pre_len
            payload = (
                '{"pad":"'
                + ("p" * (pad_len - 8))
                + f'{scheme}user:{secret_pw}@example.invalid/a?token={secret_tok}"'
                + ',"status":"KEEP_OK"}'
                + ("z" * (max_pending + 50))
            )
            for chunk_size in (13, 256, max_pending, 4096, len(payload)):
                san = LineBufferSanitizer(max_pending_chars=max_pending)
                parts: list[str] = []
                for i in range(0, len(payload), chunk_size):
                    parts.append(san.feed(payload[i : i + chunk_size]))
                    assert san.pending_size <= max_pending
                parts.append(san.flush())
                out = "".join(parts)
                assert secret_pw not in out, f"pw leaked for {scheme} pre_len={pre_len} chunk={chunk_size}"
                assert secret_tok not in out, f"tok leaked for {scheme} pre_len={pre_len} chunk={chunk_size}"
                assert "KEEP_OK" in out, f"normal text lost for {scheme} pre_len={pre_len} chunk={chunk_size}"

    # 2. Overlong URL followed by space + STATUS=READY in the same read, EOF without newline.
    overlong_log = (
        f"https://user:{secret_pw}@example.invalid/pkg?q="
        + ("a" * 17000)
        + f"&token={secret_tok} STATUS=READY"
    )
    for chunk_size in (7, 64, 512, 4096, 17000, len(overlong_log)):
        san = LineBufferSanitizer(max_pending_chars=16384)
        parts = []
        for i in range(0, len(overlong_log), chunk_size):
            parts.append(san.feed(overlong_log[i : i + chunk_size]))
            assert san.pending_size <= 16384
        parts.append(san.flush())
        out = "".join(parts)
        assert secret_pw not in out
        assert secret_tok not in out
        assert "STATUS=READY" in out, f"STATUS=READY lost for chunk_size={chunk_size}"

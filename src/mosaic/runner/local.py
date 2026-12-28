"""In-container Local Process Runner with process-group cleanup and streaming redaction."""

from __future__ import annotations

import codecs
import os
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import BinaryIO, TextIO

from mosaic.runner.cleanup import _group_alive, terminate_process_group
from mosaic.runner.environment import build_subprocess_env
from mosaic.runner.models import (
    ExecutionRequest,
    ExecutionResult,
    ExecutionStatus,
)
from mosaic.runner.redaction import LineBufferSanitizer, sanitize_text

_READ_CHUNK_SIZE = 4096
_POLL_INTERVAL_SECONDS = 0.02


def _resolve_log_path(raw: str | None, cwd: str | None) -> Path | None:
    if raw is None:
        return None
    p = Path(raw)
    if not p.is_absolute() and cwd is not None:
        p = Path(cwd) / p
    return p.resolve()


def _open_exclusive_log(path: Path) -> TextIO:
    if path.exists():
        raise FileExistsError(f"Log destination already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("x", encoding="utf-8")


class _StreamCollector:
    """Drains one subprocess pipe concurrently with bounded memory, read1, and safe redaction."""

    def __init__(
        self,
        stream: BinaryIO,
        *,
        max_tail_chars: int,
        log_handle: TextIO | None = None,
        capture_raw: bool = False,
        max_capture_bytes: int = 0,
    ) -> None:
        self._stream = stream
        self._max_tail_chars = max_tail_chars
        self._log_handle = log_handle
        self._capture_raw = capture_raw
        self._max_capture_bytes = max_capture_bytes
        self._sanitizer = LineBufferSanitizer()
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._tail = ""
        self._raw_chunks: list[bytes] = []
        self._raw_bytes = 0
        self.truncated = False
        self.error: str | None = None
        self.started = False
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()
        self.started = True

    def _emit_sanitized(self, text: str) -> None:
        if not text:
            return
        if self._log_handle is not None:
            self._log_handle.write(text)
            self._log_handle.flush()
        if self._max_tail_chars > 0:
            self._tail = (self._tail + text)[-self._max_tail_chars :]

    def _read_available(self) -> bytes:
        read1 = getattr(self._stream, "read1", None)
        if callable(read1):
            return read1(_READ_CHUNK_SIZE)
        return self._stream.read(_READ_CHUNK_SIZE)

    def _run(self) -> None:
        try:
            while True:
                chunk = self._read_available()
                if not chunk:
                    break
                if self._capture_raw:
                    remaining = self._max_capture_bytes - self._raw_bytes
                    if remaining > 0:
                        part = chunk[:remaining]
                        self._raw_chunks.append(part)
                        self._raw_bytes += len(part)
                    if len(chunk) > remaining:
                        self.truncated = True
                decoded = self._decoder.decode(chunk, final=False)
                self._emit_sanitized(self._sanitizer.feed(decoded))
            decoded_tail = self._decoder.decode(b"", final=True)
            self._emit_sanitized(self._sanitizer.feed(decoded_tail))
            self._emit_sanitized(self._sanitizer.flush())
        except BaseException as exc:
            self.error = sanitize_text(str(exc)) or type(exc).__name__
        finally:
            try:
                self._stream.close()
            except OSError as exc:
                if self.error is None:
                    self.error = sanitize_text(str(exc))
            if self._log_handle is not None:
                try:
                    self._log_handle.close()
                except OSError as exc:
                    if self.error is None:
                        self.error = sanitize_text(str(exc))

    def close_if_unstarted(self) -> None:
        if self.started:
            return
        try:
            self._stream.close()
        except OSError:
            pass
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass

    def join(self, timeout: float = 5.0) -> bool:
        if not self.started:
            return True
        self._thread.join(timeout=timeout)
        return not self._thread.is_alive()

    @property
    def tail(self) -> str:
        return self._tail

    @property
    def raw_text(self) -> str | None:
        if not self._capture_raw:
            return None
        return b"".join(self._raw_chunks).decode("utf-8", errors="replace")


class LocalProcessRunner:
    """Executes argv-based subprocesses inside the current container in isolated process groups."""

    def __init__(self, base_env: Mapping[str, str] | None = None) -> None:
        self._base_env = base_env

    def run(
        self,
        request: ExecutionRequest,
        *,
        cancel_event: threading.Event | None = None,
    ) -> ExecutionResult:
        cmd = [request.executable, *request.arguments]
        safe_cmd = [sanitize_text(part) for part in cmd]

        # Pre-launch cancellation check: never open logs or spawn Popen if already cancelled.
        if cancel_event is not None and cancel_event.is_set():
            return ExecutionResult(
                execution_id=request.execution_id,
                command=safe_cmd,
                status=ExecutionStatus.CANCELLED,
                cleaned_up=True,
                error=sanitize_text(f"Command '{request.executable}' cancelled before launch"),
            )

        if request.cwd is not None and not Path(request.cwd).is_dir():
            return ExecutionResult(
                execution_id=request.execution_id,
                command=safe_cmd,
                status=ExecutionStatus.LAUNCH_FAILED,
                cleaned_up=True,
                error=sanitize_text(f"Working directory does not exist: {request.cwd}"),
            )

        try:
            env = build_subprocess_env(
                self._base_env,
                allowlist=request.env_allowlist,
                overrides=request.env_overrides,
                gpu_ids=request.resources.gpu_ids or None,
            )
        except ValueError as exc:
            return ExecutionResult(
                execution_id=request.execution_id,
                command=safe_cmd,
                status=ExecutionStatus.LAUNCH_FAILED,
                cleaned_up=True,
                error=sanitize_text(str(exc)),
            )

        stdout_log = _resolve_log_path(request.logs.stdout_log, request.cwd)
        stderr_log = _resolve_log_path(request.logs.stderr_log, request.cwd)
        if stdout_log is not None and stderr_log is not None and stdout_log == stderr_log:
            return ExecutionResult(
                execution_id=request.execution_id,
                command=safe_cmd,
                status=ExecutionStatus.LAUNCH_FAILED,
                cleaned_up=True,
                error=f"stdout_log and stderr_log collide on the same path: {stdout_log}",
            )

        # Open and validate log sinks exclusively BEFORE spawning the subprocess.
        opened_paths: list[Path] = []
        stdout_handle: TextIO | None = None
        stderr_handle: TextIO | None = None
        try:
            if stdout_log is not None:
                stdout_handle = _open_exclusive_log(stdout_log)
                opened_paths.append(stdout_log)
            if stderr_log is not None:
                stderr_handle = _open_exclusive_log(stderr_log)
                opened_paths.append(stderr_log)
        except OSError as exc:
            for h in (stdout_handle, stderr_handle):
                if h is not None:
                    try:
                        h.close()
                    except OSError:
                        pass
            for p in opened_paths:
                p.unlink(missing_ok=True)
            return ExecutionResult(
                execution_id=request.execution_id,
                command=safe_cmd,
                status=ExecutionStatus.LAUNCH_FAILED,
                cleaned_up=True,
                error=sanitize_text(str(exc)),
            )

        start = time.monotonic()
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=request.cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                start_new_session=True,
            )
        except OSError as exc:
            for h in (stdout_handle, stderr_handle):
                if h is not None:
                    try:
                        h.close()
                    except OSError:
                        pass
            for p in opened_paths:
                p.unlink(missing_ok=True)
            return ExecutionResult(
                execution_id=request.execution_id,
                command=safe_cmd,
                status=ExecutionStatus.LAUNCH_FAILED,
                duration_seconds=max(0.0, time.monotonic() - start),
                cleaned_up=True,
                error=sanitize_text(str(exc)),
            )

        # Protect the ENTIRE post-spawn lifetime from the very first line after Popen.
        pgid = proc.pid
        out_collector: _StreamCollector | None = None
        err_collector: _StreamCollector | None = None
        timeout = request.resources.timeout_seconds
        deadline = (start + timeout) if timeout is not None else None
        timed_out = False
        cancelled = False
        collector_aborted = False
        cleaned_up = True
        exited_normally = False
        out_joined = True
        err_joined = True

        try:
            try:
                pgid = os.getpgid(proc.pid)
            except OSError:
                pgid = proc.pid

            assert proc.stdout is not None and proc.stderr is not None
            out_collector = _StreamCollector(
                proc.stdout,
                max_tail_chars=request.resources.max_tail_chars,
                log_handle=stdout_handle,
                capture_raw=request.capture_stdout_for_parsing,
                max_capture_bytes=request.resources.max_capture_bytes,
            )
            stdout_handle = None
            err_collector = _StreamCollector(
                proc.stderr,
                max_tail_chars=request.resources.max_tail_chars,
                log_handle=stderr_handle,
            )
            stderr_handle = None

            out_collector.start()
            err_collector.start()

            while proc.poll() is None:
                if out_collector.error is not None or err_collector.error is not None:
                    collector_aborted = True
                    cleaned_up = terminate_process_group(
                        proc,
                        pgid,
                        grace_period_seconds=request.resources.grace_period_seconds,
                    )
                    break
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    cleaned_up = terminate_process_group(
                        proc,
                        pgid,
                        grace_period_seconds=request.resources.grace_period_seconds,
                    )
                    break
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    cleaned_up = terminate_process_group(
                        proc,
                        pgid,
                        grace_period_seconds=request.resources.grace_period_seconds,
                    )
                    break
                time.sleep(_POLL_INTERVAL_SECONDS)
            else:
                exited_normally = True
                if _group_alive(pgid):
                    cleaned_up = terminate_process_group(
                        proc,
                        pgid,
                        grace_period_seconds=request.resources.grace_period_seconds,
                    )
        except BaseException:
            # Guarantee owned process group cleanup on ANY exception (including
            # constructor errors, start failures, and KeyboardInterrupt) before re-raising.
            terminate_process_group(
                proc,
                pgid,
                grace_period_seconds=request.resources.grace_period_seconds,
            )
            raise
        finally:
            if out_collector is not None:
                out_collector.close_if_unstarted()
                out_joined = out_collector.join(timeout=5.0)
            else:
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                if stdout_handle is not None:
                    try:
                        stdout_handle.close()
                    except OSError:
                        pass
            if err_collector is not None:
                err_collector.close_if_unstarted()
                err_joined = err_collector.join(timeout=5.0)
            else:
                if proc.stderr is not None:
                    try:
                        proc.stderr.close()
                    except OSError:
                        pass
                if stderr_handle is not None:
                    try:
                        stderr_handle.close()
                    except OSError:
                        pass

        duration = max(0.0, time.monotonic() - start)
        errors: list[str] = []
        if cancelled:
            status = ExecutionStatus.CANCELLED
            errors.append(f"Command '{request.executable}' cancelled")
        elif timed_out:
            status = ExecutionStatus.TIMED_OUT
            errors.append(f"Command '{request.executable}' timed out after {timeout}s")
        elif collector_aborted:
            status = ExecutionStatus.FAILED
        elif exited_normally and proc.returncode == 0:
            status = ExecutionStatus.SUCCEEDED
        else:
            status = ExecutionStatus.FAILED

        if not cleaned_up:
            errors.append(f"Process group {pgid} cleanup could not be confirmed")
            if status == ExecutionStatus.SUCCEEDED:
                status = ExecutionStatus.FAILED

        if out_collector.error:
            errors.append(f"stdout collector error: {out_collector.error}")
            if status == ExecutionStatus.SUCCEEDED:
                status = ExecutionStatus.FAILED
        if err_collector.error:
            errors.append(f"stderr collector error: {err_collector.error}")
            if status == ExecutionStatus.SUCCEEDED:
                status = ExecutionStatus.FAILED
        if not out_joined or not err_joined:
            errors.append("Stream collector thread did not finish before join timeout")
            if status == ExecutionStatus.SUCCEEDED:
                status = ExecutionStatus.FAILED

        error_msg = sanitize_text("; ".join(errors)) if errors else None

        return ExecutionResult(
            execution_id=request.execution_id,
            command=safe_cmd,
            status=status,
            returncode=proc.returncode,
            duration_seconds=duration,
            pid=proc.pid,
            pgid=pgid,
            cleaned_up=cleaned_up,
            stdout_tail=out_collector.tail,
            stderr_tail=err_collector.tail,
            stdout_raw=out_collector.raw_text,
            stdout_truncated=out_collector.truncated,
            stdout_log_path=str(stdout_log) if stdout_log is not None else None,
            stderr_log_path=str(stderr_log) if stderr_log is not None else None,
            error=error_msg,
        )

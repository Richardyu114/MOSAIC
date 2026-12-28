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


class _StreamCollector:
    """Drains one subprocess pipe concurrently with bounded memory and safe redaction."""

    def __init__(
        self,
        stream: BinaryIO,
        *,
        max_tail_chars: int,
        log_path: Path | None = None,
        capture_raw: bool = False,
        max_capture_bytes: int = 0,
    ) -> None:
        self._stream = stream
        self._max_tail_chars = max_tail_chars
        self._log_path = log_path
        self._capture_raw = capture_raw
        self._max_capture_bytes = max_capture_bytes
        self._sanitizer = LineBufferSanitizer()
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._tail = ""
        self._raw_chunks: list[bytes] = []
        self._raw_bytes = 0
        self.truncated = False
        self._log_handle: TextIO | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        if self._log_path is not None:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            self._log_handle = self._log_path.open("w", encoding="utf-8")
        self._thread.start()

    def _emit_sanitized(self, text: str) -> None:
        if not text:
            return
        if self._log_handle is not None:
            self._log_handle.write(text)
            self._log_handle.flush()
        if self._max_tail_chars > 0:
            self._tail = (self._tail + text)[-self._max_tail_chars :]

    def _run(self) -> None:
        try:
            while True:
                chunk = self._stream.read(_READ_CHUNK_SIZE)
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
        finally:
            try:
                self._stream.close()
            except OSError:
                pass
            if self._log_handle is not None:
                try:
                    self._log_handle.close()
                except OSError:
                    pass

    def join(self, timeout: float = 5.0) -> None:
        self._thread.join(timeout=timeout)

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

        if request.cwd is not None and not Path(request.cwd).is_dir():
            return ExecutionResult(
                execution_id=request.execution_id,
                command=safe_cmd,
                status=ExecutionStatus.LAUNCH_FAILED,
                cleaned_up=True,
                error=sanitize_text(f"Working directory does not exist: {request.cwd}"),
            )

        env = build_subprocess_env(
            self._base_env,
            allowlist=request.env_allowlist,
            overrides=request.env_overrides,
            gpu_ids=request.resources.gpu_ids or None,
        )

        stdout_log = Path(request.logs.stdout_log) if request.logs.stdout_log else None
        stderr_log = Path(request.logs.stderr_log) if request.logs.stderr_log else None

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
            return ExecutionResult(
                execution_id=request.execution_id,
                command=safe_cmd,
                status=ExecutionStatus.LAUNCH_FAILED,
                duration_seconds=max(0.0, time.monotonic() - start),
                cleaned_up=True,
                error=sanitize_text(str(exc)),
            )

        assert proc.stdout is not None and proc.stderr is not None
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid

        out_collector = _StreamCollector(
            proc.stdout,
            max_tail_chars=request.resources.max_tail_chars,
            log_path=stdout_log,
            capture_raw=request.capture_stdout_for_parsing,
            max_capture_bytes=request.resources.max_capture_bytes,
        )
        err_collector = _StreamCollector(
            proc.stderr,
            max_tail_chars=request.resources.max_tail_chars,
            log_path=stderr_log,
        )
        out_collector.start()
        err_collector.start()

        timeout = request.resources.timeout_seconds
        deadline = (start + timeout) if timeout is not None else None
        timed_out = False
        cancelled = False
        cleaned_up = True

        try:
            while proc.poll() is None:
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
                # Leader exited normally; reap any lingering child processes in our process group.
                if _group_alive(pgid):
                    cleaned_up = terminate_process_group(
                        proc,
                        pgid,
                        grace_period_seconds=request.resources.grace_period_seconds,
                    )
        finally:
            out_collector.join(timeout=5.0)
            err_collector.join(timeout=5.0)

        duration = max(0.0, time.monotonic() - start)
        error: str | None = None
        if cancelled:
            status = ExecutionStatus.CANCELLED
            error = f"Command '{request.executable}' cancelled"
        elif timed_out:
            status = ExecutionStatus.TIMED_OUT
            error = f"Command '{request.executable}' timed out after {timeout}s"
        elif proc.returncode == 0:
            status = ExecutionStatus.SUCCEEDED
        else:
            status = ExecutionStatus.FAILED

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
            error=sanitize_text(error) if error is not None else None,
        )

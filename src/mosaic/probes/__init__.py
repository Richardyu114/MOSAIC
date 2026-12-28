"""Standalone JSON-emitting workload probes executed inside a target Python interpreter."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from mosaic.runner import (
    ExecutionRequest,
    ExecutionStatus,
    LocalProcessRunner,
    ResourceLimits,
    sanitize_text,
)


@dataclass(frozen=True)
class ProbeCommandOutput:
    returncode: int
    stdout: str
    stderr: str = ""


ProbeRunner = Callable[[list[str]], ProbeCommandOutput]


class ProbeResult(BaseModel):
    schema_version: Literal[1] = 1
    probe_id: str = Field(min_length=1)
    probe_version: str = "1"
    status: Literal["ok", "missing", "unavailable", "failed", "skipped"]
    observed: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    error: str | None = None


def _run_via_local_runner(
    cmd: list[str],
    *,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float = 30.0,
) -> ProbeCommandOutput:
    runner = LocalProcessRunner()
    req = ExecutionRequest(
        execution_id="probe",
        executable=cmd[0],
        arguments=cmd[1:],
        env_overrides=dict(env) if env is not None else {},
        capture_stdout_for_parsing=True,
        resources=ResourceLimits(timeout_seconds=timeout_seconds),
    )
    res = runner.run(req)
    if res.status == ExecutionStatus.TIMED_OUT:
        return ProbeCommandOutput(124, "", res.error or "timed out")
    if res.status == ExecutionStatus.LAUNCH_FAILED:
        return ProbeCommandOutput(127, "", res.error or "launch failed")
    if res.status == ExecutionStatus.CANCELLED:
        return ProbeCommandOutput(130, "", res.error or "cancelled")
    if not res.cleaned_up or res.status == ExecutionStatus.FAILED:
        rc = res.returncode if (res.returncode is not None and res.returncode != 0) else 1
        err = res.error or res.stderr_tail or res.stdout_tail
        return ProbeCommandOutput(rc, "", sanitize_text(err))
    if res.stdout_truncated:
        return ProbeCommandOutput(
            125,
            "",
            "Probe output truncated at capture limit; refusing incomplete structured evidence.",
        )
    return ProbeCommandOutput(0, res.stdout_raw or "", res.stderr_tail)


def execute_python_probe(
    workload_python: str,
    probe_id: str,
    script: str,
    *,
    runner: ProbeRunner | None = None,
    env: Mapping[str, str] | None = None,
    timeout_seconds: float = 30.0,
) -> ProbeResult:
    """Execute a self-contained probe script using `workload_python` and parse JSON output.

    When `runner` is not injected, dispatches through `LocalProcessRunner` with
    allowlisted environment filtering and `env` overrides applied.
    """
    # Preserve original symlinked venv path; never resolve().
    exe = os.path.abspath(workload_python)
    cmd = [exe, "-c", script]
    if runner is not None:
        out = runner(cmd)
    else:
        out = _run_via_local_runner(cmd, env=env, timeout_seconds=timeout_seconds)

    if out.returncode != 0:
        err = sanitize_text((out.stderr or out.stdout or "").strip()) or f"exit code {out.returncode}"
        return ProbeResult(
            probe_id=probe_id,
            status="failed",
            error=err,
        )
    try:
        raw = json.loads(out.stdout)
        return ProbeResult.model_validate(raw)
    except Exception as exc:
        return ProbeResult(
            probe_id=probe_id,
            status="failed",
            error=sanitize_text(f"Invalid probe JSON output: {exc}"),
        )


__all__ = ["ProbeCommandOutput", "ProbeResult", "ProbeRunner", "execute_python_probe"]

"""Standalone JSON-emitting workload probes executed inside a target Python interpreter."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field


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


def _default_probe_runner(cmd: list[str]) -> ProbeCommandOutput:
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return ProbeCommandOutput(proc.returncode, proc.stdout, proc.stderr)
    except (OSError, subprocess.SubprocessError) as exc:
        return ProbeCommandOutput(127, "", str(exc))


def execute_python_probe(
    workload_python: str,
    probe_id: str,
    script: str,
    *,
    runner: ProbeRunner | None = None,
    env: Mapping[str, str] | None = None,
) -> ProbeResult:
    """Execute a self-contained probe script using `workload_python` and parse JSON output."""
    _ = env  # reserved for future Runner env propagation
    run_cmd = runner or _default_probe_runner
    # Preserve original symlinked venv path; never resolve().
    exe = os.path.abspath(workload_python)
    out = run_cmd([exe, "-c", script])
    if out.returncode != 0:
        err = (out.stderr or out.stdout or "").strip() or f"exit code {out.returncode}"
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
            error=f"Invalid probe JSON output: {exc}",
        )


__all__ = ["ProbeCommandOutput", "ProbeResult", "ProbeRunner", "execute_python_probe"]

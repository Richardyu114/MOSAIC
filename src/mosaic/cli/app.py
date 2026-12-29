"""Typer CLI entry point for MOSAIC v0.1."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from mosaic import __version__
from mosaic.domain.workload import WorkloadManifest
from mosaic.environments import (
    create_managed_environment,
    export_environment,
    inspect_existing_environment,
    list_environments,
    verify_environment,
)
from mosaic.ledger.db import RunLedger
from mosaic.reports.builder import allocate_export_dir, build_offline_report
from mosaic.runtime.discovery import discover_runtime
from mosaic.stack import build_stack_lock, resolve_stack, write_stack_lock

app = typer.Typer(
    name="mosaic",
    help="In-container AMD inference optimization control plane.",
    no_args_is_help=True,
)
report_app = typer.Typer(help="Export immutable offline HTML reports from the Run Ledger.")
env_app = typer.Typer(help="Inspect and manage isolated workload Python environments.")
app.add_typer(report_app, name="report")
app.add_typer(env_app, name="env")

console = Console()
DEFAULT_STATE_DIR = Path(".mosaic")
DEFAULT_LEDGER_PATH = DEFAULT_STATE_DIR / "mosaic.db"


def _emit_error(message: str, *, code: str, json_output: bool = False) -> None:
    if json_output:
        typer.echo(json.dumps({"error": message, "code": code}, ensure_ascii=False))
    else:
        console.print(f"[red]Error:[/red] {message}")
    raise typer.Exit(code=1)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"mosaic {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show MOSAIC version and exit.",
    ),
) -> None:
    """MOSAIC CLI."""


@app.command()
def doctor(
    workspace: Path = typer.Option(Path("."), "--workspace", help="Workspace directory."),
    workload_python: Path | None = typer.Option(
        None,
        "--workload-python",
        help="Path to the workload Python interpreter (separate from control CLI).",
    ),
    no_gpu_probes: bool = typer.Option(
        False,
        "--no-gpu-probes",
        help="Skip invoking rocminfo/amd-smi and runtime GPU probes (safe while GPUs are busy).",
    ),
    verify_gpu: bool = typer.Option(
        False,
        "--verify-gpu",
        help="Run a lightweight compute smoke test on each visible GPU in the workload interpreter.",
    ),
    assigned_gpus: int | None = typer.Option(
        None,
        "--assigned-gpus",
        min=0,
        help="Optional platform-assigned GPU count declared for this container.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON snapshot to stdout."),
) -> None:
    """Inspect the current ROCm container read-only."""
    if no_gpu_probes and verify_gpu:
        _emit_error(
            "Options --no-gpu-probes and --verify-gpu are mutually exclusive.",
            code="conflicting_options",
            json_output=json_output,
        )
    snapshot = discover_runtime(
        workspace_path=workspace,
        skip_gpu_probes=no_gpu_probes,
        verify_gpu=verify_gpu,
        assigned_gpus=assigned_gpus,
        workload_python=workload_python,
    )
    if json_output:
        typer.echo(json.dumps(snapshot.model_dump(mode="json"), indent=2, ensure_ascii=False))
        if verify_gpu and snapshot.devices.gpu_smoke != "passed":
            raise typer.Exit(code=1)
        return

    table = Table(title="MOSAIC Doctor (In-Container Mode)")
    table.add_column("Check", style="bold")
    table.add_column("Value")
    table.add_row("Runtime", snapshot.runtime)
    table.add_row("Container Detected", str(snapshot.container_detected))
    table.add_row("Fingerprint", snapshot.fingerprint)
    table.add_row("Control Python", snapshot.base.python_version)
    table.add_row(
        "Workload Python",
        f"{snapshot.base.workload_python_version} ({snapshot.base.workload_python_executable})",
    )
    table.add_row(
        "ROCm Userspace",
        f"{snapshot.base.rocm_userspace.value}"
        + (f" ({snapshot.base.rocm_version})" if snapshot.base.rocm_version else ""),
    )
    table.add_row(
        "Frameworks",
        ", ".join(f"{k}={v}" for k, v in snapshot.base.frameworks.items()) or "none",
    )
    table.add_row(
        "Workspace",
        f"{snapshot.workspace.path} (writable={snapshot.workspace.writable})",
    )
    table.add_row(
        "Capabilities",
        f"hipcc={snapshot.capabilities.hip_compiler.value}, "
        f"rocm_profiler={snapshot.capabilities.rocm_profiler.value}, "
        f"package_install={snapshot.capabilities.package_install.value}, "
        f"detached_worker={snapshot.capabilities.detached_worker.value}",
    )
    table.add_row(
        "Policy",
        f"host_mutation={snapshot.policy.host_mutation}, "
        f"container_management={snapshot.policy.container_management}",
    )
    console.print(table)

    gpu_table = Table(title="GPU Allocation")
    gpu_table.add_column("Metric", style="bold")
    gpu_table.add_column("Value")
    d = snapshot.devices
    hint_summary = (
        ", ".join(f"{k}={len(v)}" for k, v in sorted(d.visibility_hints.items()))
        if d.visibility_hints
        else "unknown"
    )
    gpu_table.add_row(
        "Platform Assigned", str(d.assigned) if d.assigned is not None else "unknown"
    )
    gpu_table.add_row(
        "Management Inventory",
        str(d.inventory_count) if d.inventory_count is not None else "unknown",
    )
    gpu_table.add_row("Visibility Hints", hint_summary)
    gpu_table.add_row(
        "Runtime Visible",
        f"{d.visible} (verified={d.visibility_verified})" if d.visible is not None else "unknown",
    )
    gpu_table.add_row(
        "Compute Verified",
        str(d.verified_count) if d.verified_count is not None else "unknown",
    )
    gpu_table.add_row("Architecture", ", ".join(d.arch) or "unknown")
    gpu_table.add_row("Runtime Backend", d.runtime_backend)
    gpu_table.add_row("Verification", d.gpu_smoke.upper())
    console.print(gpu_table)

    for warning in snapshot.warnings:
        console.print(f"[yellow]Warning:[/yellow] {warning}")
    if verify_gpu and snapshot.devices.gpu_smoke != "passed":
        raise typer.Exit(code=1)


@app.command()
def init(
    workspace: Path = typer.Option(Path("."), "--workspace", help="Workspace directory."),
    run_id: str = typer.Option("run-01", "--run-id", help="Initial run ID to register."),
    ledger_path: Path | None = typer.Option(
        None,
        "--ledger",
        help="Path to SQLite Run Ledger (defaults to <workspace>/.mosaic/mosaic.db).",
    ),
    workload_python: Path | None = typer.Option(
        None,
        "--workload-python",
        help="Path to the workload Python interpreter.",
    ),
    no_gpu_probes: bool = typer.Option(
        False,
        "--no-gpu-probes",
        help="Skip invoking rocminfo/amd-smi during initial snapshot.",
    ),
    verify_gpu: bool = typer.Option(
        False,
        "--verify-gpu",
        help="Run a lightweight compute smoke test during initial snapshot.",
    ),
    assigned_gpus: int | None = typer.Option(
        None,
        "--assigned-gpus",
        min=0,
        help="Optional platform-assigned GPU count declared for this container.",
    ),
) -> None:
    """Initialize or safely reopen a workspace Run Ledger."""
    if no_gpu_probes and verify_gpu:
        _emit_error(
            "Options --no-gpu-probes and --verify-gpu are mutually exclusive.",
            code="conflicting_options",
            json_output=False,
        )
    ws = workspace.resolve()
    target_ledger = ledger_path if ledger_path is not None else ws / DEFAULT_LEDGER_PATH
    with RunLedger(target_ledger) as ledger:
        try:
            existing = ledger.get_run(run_id)
            if verify_gpu or assigned_gpus is not None:
                _emit_error(
                    f"Run '{existing.run_id}' already exists; use a new --run-id to record "
                    "fresh verification observations.",
                    code="run_already_exists",
                    json_output=False,
                )
            console.print(
                f"Workspace ledger already initialized at [bold]{target_ledger}[/bold]"
            )
            console.print(
                f"Existing run [bold]{existing.run_id}[/bold] (state={existing.state.value})"
            )
            return
        except KeyError:
            pass

    snapshot = discover_runtime(
        workspace_path=ws,
        skip_gpu_probes=no_gpu_probes,
        verify_gpu=verify_gpu,
        assigned_gpus=assigned_gpus,
        workload_python=workload_python,
    )
    with RunLedger(target_ledger) as ledger:
        record = ledger.create_run(
            run_id,
            phase="intake",
            metadata={"env_fingerprint": snapshot.fingerprint, "runtime": snapshot.runtime},
            runtime_snapshot=snapshot,
        )
        ledger.append_event(
            run_id,
            "runtime_snapshot_recorded",
            {"fingerprint": snapshot.fingerprint, "gpu_smoke": snapshot.devices.gpu_smoke},
        )
    console.print(f"Initialized ledger at [bold]{target_ledger}[/bold]")
    console.print(f"Created run [bold]{record.run_id}[/bold] (state={record.state.value})")
    if verify_gpu and snapshot.devices.gpu_smoke != "passed":
        console.print(
            f"[red]GPU verification did not pass:[/red] gpu_smoke={snapshot.devices.gpu_smoke}"
        )
        raise typer.Exit(code=1)


@app.command()
def status(
    run_id: str | None = typer.Option(None, "--run", help="Show details for a single run."),
    ledger_path: Path = typer.Option(
        DEFAULT_LEDGER_PATH, "--ledger", help="Path to SQLite Run Ledger."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON to stdout."),
) -> None:
    """Show runs recorded in the local Run Ledger."""
    if not ledger_path.exists():
        _emit_error(
            f"Ledger not found: {ledger_path}",
            code="ledger_not_found",
            json_output=json_output,
        )

    with RunLedger(ledger_path) as ledger:
        try:
            runs = [ledger.get_run(run_id)] if run_id else ledger.list_runs()
        except KeyError:
            _emit_error(
                f"Run not found: {run_id}",
                code="run_not_found",
                json_output=json_output,
            )

    if json_output:
        typer.echo(
            json.dumps([r.model_dump(mode="json") for r in runs], indent=2, ensure_ascii=False)
        )
        return

    table = Table(title="MOSAIC Runs")
    table.add_column("Run ID", style="bold")
    table.add_column("State")
    table.add_column("Phase")
    table.add_column("Stop Reason")
    table.add_column("Outcome")
    for r in runs:
        table.add_row(
            r.run_id,
            r.state.value,
            r.phase,
            r.stop_reason.value if r.stop_reason else "-",
            r.outcome.value if r.outcome else "-",
        )
    console.print(table)


@report_app.command("export")
def report_export(
    run_id: str = typer.Option(..., "--run", help="Run ID to export."),
    output: Path | None = typer.Option(
        None,
        "--output",
        help="New output directory. Defaults to reports/<run_id>/export-NNN.",
    ),
    reports_root: Path = typer.Option(
        Path("reports"),
        "--reports-root",
        help="Base directory used when allocating versioned export directories.",
    ),
    ledger_path: Path = typer.Option(
        DEFAULT_LEDGER_PATH, "--ledger", help="Path to SQLite Run Ledger."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON result or error."),
) -> None:
    """Export an immutable offline HTML report into a new directory."""
    if not ledger_path.exists():
        _emit_error(
            f"Ledger not found: {ledger_path}",
            code="ledger_not_found",
            json_output=json_output,
        )

    target_dir = output if output is not None else allocate_export_dir(reports_root, run_id)
    with RunLedger(ledger_path) as ledger:
        try:
            index_path = build_offline_report(ledger, run_id, target_dir)
        except KeyError:
            _emit_error(
                f"Run not found: {run_id}",
                code="run_not_found",
                json_output=json_output,
            )
        except (FileExistsError, ValueError) as exc:
            _emit_error(
                str(exc),
                code="invalid_output_dir",
                json_output=json_output,
            )

    if json_output:
        typer.echo(json.dumps({"report": str(index_path), "run_id": run_id}))
    else:
        console.print(f"Exported offline report: [bold]{index_path}[/bold]")


@env_app.command("inspect")
def env_inspect(
    python_executable: Path | None = typer.Option(
        None,
        "--python",
        help="Path to the Python interpreter to inspect (defaults to current).",
    ),
    name: str = typer.Option("existing", "--name", help="Logical name for the snapshot."),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON snapshot to stdout."),
) -> None:
    """Inspect an existing Python workload environment read-only."""
    import sys

    target = str(python_executable) if python_executable is not None else sys.executable
    record = inspect_existing_environment(target, name=name)
    if json_output:
        typer.echo(json.dumps(record.model_dump(mode="json"), indent=2, ensure_ascii=False))
        return

    table = Table(title=f"Environment: {record.name} ({record.mode})")
    table.add_column("Field", style="bold")
    table.add_column("Value")
    table.add_row("Python", f"{record.python_version} ({record.python_executable})")
    table.add_row("PyTorch", record.torch_version or "not installed")
    table.add_row("HIP", record.hip_version or "unknown")
    table.add_row(
        "Packages",
        ", ".join(f"{k}={v}" for k, v in record.packages.items()) or "none",
    )
    console.print(table)
    for w in record.warnings:
        console.print(f"[yellow]Warning:[/yellow] {w}")


@env_app.command("list")
def env_list(
    workspace: Path = typer.Option(Path("."), "--workspace", help="Workspace directory."),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON list to stdout."),
) -> None:
    """List workload environments with lockfiles in the workspace."""
    locks = list_environments(workspace)
    if json_output:
        typer.echo(
            json.dumps([lk.model_dump(mode="json") for lk in locks], indent=2, ensure_ascii=False)
        )
        return

    table = Table(title="MOSAIC Environments")
    table.add_column("Name", style="bold")
    table.add_column("Mode")
    table.add_column("Python")
    table.add_column("Digest")
    for lk in locks:
        table.add_row(lk.name, lk.mode, lk.python_version, lk.digest)
    console.print(table)


@env_app.command("create")
def env_create(
    name: str = typer.Argument(..., help="Environment name under <workspace>/environments/."),
    workspace: Path = typer.Option(Path("."), "--workspace", help="Workspace directory."),
    system_site_packages: bool = typer.Option(
        False,
        "--system-site-packages",
        help="Allow managed venv to reuse base system packages (read-only).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON record to stdout."),
) -> None:
    """Create a managed isolated Python environment without modifying existing environments."""
    try:
        record = create_managed_environment(
            workspace,
            name,
            system_site_packages=system_site_packages,
        )
    except (FileExistsError, ValueError) as exc:
        _emit_error(str(exc), code="env_create_failed", json_output=json_output)

    if json_output:
        typer.echo(json.dumps(record.model_dump(mode="json"), indent=2, ensure_ascii=False))
    else:
        console.print(
            f"Created managed environment [bold]{record.name}[/bold] at {record.managed_path}"
        )


@env_app.command("verify")
def env_verify(
    name: str = typer.Argument(..., help="Environment name to verify."),
    workspace: Path = typer.Option(Path("."), "--workspace", help="Workspace directory."),
    verify_gpu: bool = typer.Option(
        False, "--verify-gpu", help="Run GPU visibility and smoke probes."
    ),
    assigned_gpus: int | None = typer.Option(
        None,
        "--assigned-gpus",
        min=0,
        help="Optional platform-assigned GPU count declared for this container.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON report to stdout."),
) -> None:
    """Verify a lockfile-backed environment (and optionally run GPU smoke tests)."""
    try:
        report = verify_environment(
            workspace, name, verify_gpu=verify_gpu, assigned_gpus=assigned_gpus
        )
    except FileNotFoundError as exc:
        _emit_error(str(exc), code="env_not_found", json_output=json_output)

    if json_output:
        typer.echo(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        console.print(f"Environment [bold]{name}[/bold]: {report['status'].upper()}")
    if report["status"] != "passed":
        raise typer.Exit(code=1)


@env_app.command("export")
def env_export(
    name: str = typer.Argument(..., help="Environment name to export."),
    output: Path = typer.Option(..., "--output", help="Destination JSON file path."),
    workspace: Path = typer.Option(Path("."), "--workspace", help="Workspace directory."),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON result to stdout."),
) -> None:
    """Export an environment lockfile JSON without overwriting existing files."""
    try:
        out_path = export_environment(workspace, name, output)
    except (FileNotFoundError, FileExistsError, ValueError) as exc:
        _emit_error(str(exc), code="env_export_failed", json_output=json_output)

    if json_output:
        typer.echo(json.dumps({"name": name, "output": str(out_path)}))
    else:
        console.print(f"Exported environment lockfile: [bold]{out_path}[/bold]")


@app.command()
def plan(
    config: Path = typer.Option(..., "--config", help="Path to WorkloadManifest YAML file."),
    workspace: Path = typer.Option(Path("."), "--workspace", help="Workspace directory."),
    workload_python: Path | None = typer.Option(
        None, "--workload-python", help="Target workload Python interpreter."
    ),
    recipes_dir: Path | None = typer.Option(
        None, "--recipes-dir", help="Optional local recipe catalog directory."
    ),
    wheel_dir: Path | None = typer.Option(
        None, "--wheel-dir", help="Optional approved local offline wheel directory."
    ),
    offline: bool = typer.Option(
        False, "--offline", help="Restrict planning strictly to installed packages and --wheel-dir."
    ),
    model_family: str | None = typer.Option(
        None, "--model-family", help="Optional model family hint (e.g. qwen2, qwen3)."
    ),
    no_gpu_probes: bool = typer.Option(
        False, "--no-gpu-probes", help="Skip GPU probes while building the read-only plan."
    ),
    assigned_gpus: int | None = typer.Option(
        None, "--assigned-gpus", min=0, help="Optional platform-assigned GPU count."
    ),
    lock_out: Path | None = typer.Option(
        None, "--lock-out", help="Optional path to write an immutable mosaic.lock.json (no-clobber)."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON plan to stdout."),
) -> None:
    """Resolve and rank candidate AMD inference stacks (read-only; never installs or launches)."""
    import yaml
    from pydantic import ValidationError

    if not config.is_file():
        _emit_error(f"Config file not found: {config}", code="config_not_found", json_output=json_output)

    try:
        raw = yaml.safe_load(config.read_text(encoding="utf-8"))
        workload = WorkloadManifest.model_validate(raw)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        _emit_error(f"Invalid workload config: {exc}", code="invalid_config", json_output=json_output)

    snapshot = discover_runtime(
        workspace_path=workspace,
        skip_gpu_probes=no_gpu_probes,
        assigned_gpus=assigned_gpus,
        workload_python=workload_python,
    )
    try:
        stack_plan = resolve_stack(
            snapshot,
            workload,
            recipes_dir=recipes_dir,
            model_family=model_family,
            offline_mode=offline,
            wheel_dir=wheel_dir,
        )
    except FileNotFoundError as exc:
        _emit_error(str(exc), code="catalog_not_found", json_output=json_output)
    except (OSError, ValueError, yaml.YAMLError, ValidationError) as exc:
        from mosaic.runner.redaction import sanitize_text

        _emit_error(
            sanitize_text(f"Invalid recipe catalog: {exc}"),
            code="invalid_catalog",
            json_output=json_output,
        )

    written_lock: str | None = None
    if lock_out is not None and stack_plan.selected_candidate_id is not None:
        selected = next(
            c for c in stack_plan.candidates if c.candidate_id == stack_plan.selected_candidate_id
        )
        lock = build_stack_lock(workload.id, snapshot, selected)
        try:
            written_lock = str(write_stack_lock(lock, lock_out))
        except FileExistsError as exc:
            _emit_error(str(exc), code="lock_exists", json_output=json_output)

    if json_output:
        payload = stack_plan.model_dump(mode="json")
        if written_lock is not None:
            payload["lock_path"] = written_lock
        typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    table = Table(title="Deployment Plan (Read-Only)")
    table.add_column("Field", style="bold")
    table.add_column("Value")
    table.add_row("Workload", f"{workload.id} ({workload.serving.framework}, {workload.serving.precision}, GPUs={workload.serving.gpu_count})")
    table.add_row("ROCm", snapshot.base.rocm_version or "unknown")
    table.add_row("Arch", ", ".join(snapshot.devices.arch) or "unknown")
    table.add_row("Offline Mode", str(offline))
    table.add_row("Selected Candidate", stack_plan.selected_candidate_id or "NONE")
    if stack_plan.candidates:
        sel = stack_plan.candidates[0]
        table.add_row("Strategy", sel.strategy)
        table.add_row("Source", sel.source)
        table.add_row("Evidence Level", sel.evidence_level.value)
        table.add_row("Host Changes", sel.expected_changes["host"])
        table.add_row("Container Changes", sel.expected_changes["container"])
        table.add_row("Workspace Changes", sel.expected_changes["workspace"])
        dep_str = ", ".join(f"{d.package}:{d.action}" for d in sel.dependencies) or "none"
        table.add_row("Dependencies", dep_str)
        if sel.unknown_items:
            table.add_row("Pending Verification", ", ".join(sel.unknown_items))
    if written_lock:
        table.add_row("Stack Lock", written_lock)
    console.print(table)

    if len(stack_plan.candidates) > 1:
        rank_table = Table(title="Ranked Candidates")
        rank_table.add_column("Rank", style="bold")
        rank_table.add_column("Candidate")
        rank_table.add_column("Strategy")
        rank_table.add_column("Status")
        rank_table.add_column("Source")
        rank_table.add_column("Reason")
        for idx, c in enumerate(stack_plan.candidates, 1):
            rank_table.add_row(
                str(idx),
                c.candidate_id,
                c.strategy,
                c.status,
                c.source,
                c.rank_reasons[0] if c.rank_reasons else "-",
            )
        console.print(rank_table)

    if stack_plan.excluded_candidates:
        excl_table = Table(title="Excluded Candidates")
        excl_table.add_column("Candidate", style="bold")
        excl_table.add_column("Reasons")
        for c in stack_plan.excluded_candidates:
            excl_table.add_row(c.candidate_id, "; ".join(c.exclusion_reasons))
        console.print(excl_table)

    for rec in stack_plan.platform_recommendations:
        console.print(f"[cyan]Platform recommendation:[/cyan] {rec}")
    for w in stack_plan.warnings:
        console.print(f"[yellow]Warning:[/yellow] {w}")

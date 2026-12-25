"""Typer CLI entry point for MOSAIC v0.1."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from mosaic import __version__
from mosaic.ledger.db import RunLedger
from mosaic.reports.builder import build_offline_report
from mosaic.runtime.discovery import discover_runtime

app = typer.Typer(
    name="mosaic",
    help="In-container AMD inference optimization control plane (v0.1 skeleton).",
    no_args_is_help=True,
)
report_app = typer.Typer(help="Export offline HTML reports from the Run Ledger.")
app.add_typer(report_app, name="report")

console = Console()
DEFAULT_STATE_DIR = Path(".mosaic")
DEFAULT_LEDGER_PATH = DEFAULT_STATE_DIR / "mosaic.db"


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
    no_gpu_probes: bool = typer.Option(
        False,
        "--no-gpu-probes",
        help="Skip invoking rocminfo/amd-smi (safe while GPUs are busy).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON snapshot to stdout."),
) -> None:
    """Inspect the current ROCm container read-only."""
    snapshot = discover_runtime(workspace_path=workspace, skip_gpu_probes=no_gpu_probes)
    if json_output:
        typer.echo(json.dumps(snapshot.model_dump(mode="json"), indent=2, ensure_ascii=False))
        return

    table = Table(title="MOSAIC Doctor (In-Container Mode)")
    table.add_column("Check", style="bold")
    table.add_column("Value")
    table.add_row("Runtime", snapshot.runtime)
    table.add_row("Container Detected", str(snapshot.container_detected))
    table.add_row("Fingerprint", snapshot.fingerprint)
    table.add_row("Python", snapshot.base.python_version)
    table.add_row(
        "ROCm Userspace",
        f"{snapshot.base.rocm_userspace.value}"
        + (f" ({snapshot.base.rocm_version})" if snapshot.base.rocm_version else ""),
    )
    table.add_row(
        "Devices",
        f"visible={snapshot.devices.visible if snapshot.devices.visible is not None else 'unknown'}, "
        f"arch={','.join(snapshot.devices.arch) or 'unknown'}, "
        f"smoke={snapshot.devices.gpu_smoke}",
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
    for warning in snapshot.warnings:
        console.print(f"[yellow]Warning:[/yellow] {warning}")


@app.command()
def init(
    run_id: str = typer.Option("run-01", "--run-id", help="Initial run ID to register."),
    ledger_path: Path = typer.Option(
        DEFAULT_LEDGER_PATH, "--ledger", help="Path to SQLite Run Ledger."
    ),
    no_gpu_probes: bool = typer.Option(
        False,
        "--no-gpu-probes",
        help="Skip invoking rocminfo/amd-smi during initial snapshot.",
    ),
) -> None:
    """Initialize a local Run Ledger and record a planned run."""
    snapshot = discover_runtime(workspace_path=Path("."), skip_gpu_probes=no_gpu_probes)
    with RunLedger(ledger_path) as ledger:
        record = ledger.create_run(
            run_id,
            phase="intake",
            metadata={"env_fingerprint": snapshot.fingerprint, "runtime": snapshot.runtime},
        )
        ledger.append_event(
            run_id,
            "runtime_snapshot_recorded",
            {"fingerprint": snapshot.fingerprint, "gpu_smoke": snapshot.devices.gpu_smoke},
        )
    console.print(f"Initialized ledger at [bold]{ledger_path}[/bold]")
    console.print(f"Created run [bold]{record.run_id}[/bold] (state={record.state.value})")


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
        console.print(f"[red]Ledger not found:[/red] {ledger_path}")
        raise typer.Exit(code=1)

    with RunLedger(ledger_path) as ledger:
        runs = [ledger.get_run(run_id)] if run_id else ledger.list_runs()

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
    output: Path = typer.Option(Path("report"), "--output", help="Output directory."),
    ledger_path: Path = typer.Option(
        DEFAULT_LEDGER_PATH, "--ledger", help="Path to SQLite Run Ledger."
    ),
    no_gpu_probes: bool = typer.Option(
        True,
        "--no-gpu-probes/--gpu-probes",
        help="Skip invoking GPU probes while exporting report.",
    ),
) -> None:
    """Export an offline static HTML report from the Run Ledger."""
    if not ledger_path.exists():
        console.print(f"[red]Ledger not found:[/red] {ledger_path}")
        raise typer.Exit(code=1)

    snapshot = discover_runtime(workspace_path=Path("."), skip_gpu_probes=no_gpu_probes)
    with RunLedger(ledger_path) as ledger:
        index_path = build_offline_report(ledger, run_id, output, snapshot=snapshot)
    console.print(f"Exported offline report: [bold]{index_path}[/bold]")

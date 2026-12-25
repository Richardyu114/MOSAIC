"""Build offline, auto-escaped HTML reports from a single RunLedger snapshot."""

from __future__ import annotations

import json
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from mosaic.ledger.artifacts import seal_artifact_dir
from mosaic.ledger.db import RunLedger
from mosaic.runtime.capabilities import RuntimeSnapshot

_TEMPLATE_DIR = Path(__file__).parent / "templates"


def _is_relative_to(path: Path, other: Path) -> bool:
    try:
        path.relative_to(other)
        return True
    except ValueError:
        return False


def _validate_output_path(
    out: Path,
    *,
    overwrite: bool,
    protected_paths: list[Path],
) -> None:
    for protected in protected_paths:
        resolved = protected.resolve()
        if out == resolved or _is_relative_to(resolved, out):
            raise ValueError(
                f"Output directory '{out}' overlaps protected path '{resolved}'."
            )

    if out.exists():
        if not out.is_dir():
            raise FileExistsError(f"Output path exists and is not a directory: {out}")
        if any(out.iterdir()) and not overwrite:
            raise FileExistsError(
                f"Output directory is not empty: {out}. "
                "Choose a new directory or pass overwrite=True."
            )


def build_offline_report(
    ledger: RunLedger,
    run_id: str,
    output_dir: Path,
    *,
    snapshot: RuntimeSnapshot | None = None,
    overwrite: bool = False,
) -> Path:
    """Render an offline HTML report atomically from a single SQLite read snapshot.

    Refuses to write into an occupied directory unless `overwrite=True`. Even
    when `overwrite=True`, only report-owned files (`index.html`, `manifest.json`,
    and `data/{run,events,environment}.json`) are updated, so unrelated files in
    `output_dir` are never deleted. Refuses output directories that overlap the
    ledger database path.
    """
    out = Path(output_dir).resolve()
    _validate_output_path(
        out,
        overwrite=overwrite,
        protected_paths=[ledger.db_path, ledger.db_path.parent],
    )

    ledger_snapshot = ledger.read_snapshot(run_id)
    run = ledger_snapshot.run
    events = ledger_snapshot.events
    last_event_seq = ledger_snapshot.last_event_seq
    effective_snapshot = (
        snapshot if snapshot is not None else ledger_snapshot.runtime_snapshot
    )
    recorded_fingerprint = (
        effective_snapshot.fingerprint
        if effective_snapshot is not None
        else run.metadata.get("env_fingerprint", "unknown")
    )
    exported_at = datetime.now(timezone.utc).isoformat()

    out.parent.mkdir(parents=True, exist_ok=True)
    staging_root = Path(
        tempfile.mkdtemp(prefix=f".{out.name}.staging-", dir=str(out.parent))
    )

    try:
        data_dir = staging_root / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

        env = Environment(
            loader=FileSystemLoader(str(_TEMPLATE_DIR)),
            autoescape=select_autoescape(["html", "j2"]),
        )
        template = env.get_template("index.html.j2")
        html = template.render(
            run=run,
            events=events,
            last_event_seq=last_event_seq,
            snapshot=effective_snapshot,
            recorded_fingerprint=recorded_fingerprint,
            exported_at=exported_at,
        )

        (staging_root / "index.html").write_text(html, encoding="utf-8")

        run_payload = run.model_dump(mode="json")
        run_payload["last_event_seq"] = last_event_seq
        (data_dir / "run.json").write_text(
            json.dumps(run_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (data_dir / "events.json").write_text(
            json.dumps(events, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        if effective_snapshot is not None:
            (data_dir / "environment.json").write_text(
                json.dumps(
                    effective_snapshot.model_dump(mode="json"),
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

        seal_artifact_dir(run_id, data_dir, staging_root / "manifest.json")

        if not out.exists():
            staging_root.rename(out)
            return out / "index.html"

        # Explicit overwrite of an existing directory: replace only report-owned files
        # and remove stale environment.json if this export has none, leaving all
        # unrelated user files untouched.
        target_data = out / "data"
        target_data.mkdir(parents=True, exist_ok=True)
        for name in ("run.json", "events.json", "environment.json"):
            staged = data_dir / name
            dest = target_data / name
            if staged.exists():
                staged.replace(dest)
            elif name == "environment.json" and dest.exists():
                dest.unlink()

        (staging_root / "index.html").replace(out / "index.html")
        (staging_root / "manifest.json").replace(out / "manifest.json")
        return out / "index.html"
    finally:
        if staging_root.exists():
            shutil.rmtree(staging_root)

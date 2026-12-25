"""Build immutable, offline, auto-escaped HTML reports from a single RunLedger snapshot.

Default CLI exports allocate versioned directories under `<reports_root>/<run_id>/export-NNN/`
so prior exports remain immutable historical evidence without overwrite or rollback logic.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from mosaic.ledger.artifacts import seal_artifact_dir
from mosaic.ledger.db import RunLedger
from mosaic.runtime.capabilities import RuntimeSnapshot

_TEMPLATE_DIR = Path(__file__).parent / "templates"
_EXPORT_DIR_RE = re.compile(r"^export-(\d+)$")


def _is_relative_to(path: Path, other: Path) -> bool:
    try:
        path.relative_to(other)
        return True
    except ValueError:
        return False


def allocate_export_dir(reports_root: Path, run_id: str) -> Path:
    """Return the next unused `<reports_root>/<run_id>/export-NNN` path."""
    run_dir = Path(reports_root) / run_id
    if not run_dir.exists():
        return run_dir / "export-001"
    existing_nums = [
        int(match.group(1))
        for entry in run_dir.iterdir()
        if entry.is_dir() and (match := _EXPORT_DIR_RE.match(entry.name))
    ]
    next_num = (max(existing_nums) + 1) if existing_nums else 1
    return run_dir / f"export-{next_num:03d}"


def _validate_output_path(out: Path, *, protected_paths: list[Path]) -> None:
    for protected in protected_paths:
        resolved = protected.resolve()
        if out == resolved or _is_relative_to(resolved, out):
            raise ValueError(
                f"Output directory '{out}' overlaps protected path '{resolved}'."
            )

    if out.exists():
        if not out.is_dir():
            raise FileExistsError(f"Output path exists and is not a directory: {out}")
        if any(out.iterdir()):
            raise FileExistsError(
                f"Output directory already exists and is not empty: {out}. "
                "MOSAIC never overwrites existing report or user directories."
            )


def build_offline_report(
    ledger: RunLedger,
    run_id: str,
    output_dir: Path,
    *,
    snapshot: RuntimeSnapshot | None = None,
) -> Path:
    """Render an immutable offline HTML report into a new directory.

    Renders into a fresh sibling staging directory, seals `data/` and `index.html`
    into `manifest.json`, and atomically renames the completed directory into
    `output_dir`. Existing non-empty directories are always rejected.
    """
    out = Path(output_dir).resolve()
    _validate_output_path(out, protected_paths=[ledger.db_path, ledger.db_path.parent])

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

        seal_artifact_dir(run_id, staging_root, staging_root / "manifest.json")

        if out.exists():
            # `out` was verified empty above; remove so rename works cleanly.
            out.rmdir()
        staging_root.rename(out)
        return out / "index.html"
    finally:
        if staging_root.exists():
            shutil.rmtree(staging_root)

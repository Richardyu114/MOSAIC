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


def build_offline_report(
    ledger: RunLedger,
    run_id: str,
    output_dir: Path,
    *,
    snapshot: RuntimeSnapshot | None = None,
) -> Path:
    """Render an offline HTML report atomically from a single SQLite read snapshot.

    Uses the run's recorded runtime snapshot unless explicitly overridden by
    `snapshot`. Renders into a fresh staging directory so leftover files from a
    previous export can never enter `manifest.json`, and swaps into place so a
    failed export preserves the prior report.
    """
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

    out = Path(output_dir).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    staging_root = Path(
        tempfile.mkdtemp(prefix=f".{out.name}.staging-", dir=str(out.parent))
    )
    backup_dir: Path | None = None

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

        if out.exists():
            backup_dir = out.parent / f".{out.name}.backup-{staging_root.name}"
            out.rename(backup_dir)
        try:
            staging_root.rename(out)
        except BaseException:
            if backup_dir is not None and backup_dir.exists() and not out.exists():
                backup_dir.rename(out)
            raise
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir)
        return out / "index.html"
    except BaseException:
        if staging_root.exists():
            shutil.rmtree(staging_root)
        raise

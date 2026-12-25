"""Build offline, auto-escaped HTML reports from a RunLedger snapshot."""

from __future__ import annotations

import json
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
    """Render an offline HTML report and sealed data manifest into `output_dir`."""
    run = ledger.get_run(run_id)
    events = ledger.list_events(run_id)
    exported_at = datetime.now(timezone.utc).isoformat()

    out = Path(output_dir)
    data_dir = out / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "j2"]),
    )
    template = env.get_template("index.html.j2")
    html = template.render(
        run=run,
        events=events,
        snapshot=snapshot,
        exported_at=exported_at,
    )

    index_path = out / "index.html"
    index_path.write_text(html, encoding="utf-8")

    (data_dir / "run.json").write_text(
        json.dumps(run.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (data_dir / "events.json").write_text(
        json.dumps(events, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    if snapshot is not None:
        (data_dir / "environment.json").write_text(
            json.dumps(snapshot.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    seal_artifact_dir(run_id, data_dir, out / "manifest.json")
    return index_path

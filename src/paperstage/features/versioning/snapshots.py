"""Compact deck snapshots saved next to every render for semantic version diff.

Snapshots intentionally keep only the fields needed to explain what changed
between two versions (slide text, evidence ids and the QA/approval verdict),
so they stay small and can be diffed without loading whole project files.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...domain.models import DeckProject, DeckSpec, QAReport, SlideSpec
from ...workflow.approvals import EXPORT_GATE, OUTLINE_GATE, gate_status
from ...workflow.store import write_json_atomic

logger = logging.getLogger(__name__)

SNAPSHOT_SCHEMA = 1
SNAPSHOT_FILENAME = "deck-snapshot.json"
DIFF_FIELDS = ("title", "key_message", "bullets", "evidence_ids", "layout", "speaker_notes")
_ROUND_DIR = re.compile(r"^round-[0-9]{2,}$")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def mtime_iso(path: Path) -> str | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(timespec="seconds")
    except OSError:
        return None


def snapshot_slide(slide: SlideSpec) -> dict[str, Any]:
    visual = slide.visual
    return {
        "slide_id": slide.slide_id,
        "title": slide.title,
        "key_message": slide.key_message,
        "bullets": list(slide.bullets),
        "evidence_ids": list(slide.evidence_ids),
        "layout": slide.layout.value,
        "speaker_notes": slide.speaker_notes,
        "visual_kind": visual.kind.value if visual else None,
        "visual_evidence_id": visual.evidence_id if visual else None,
    }


def snapshot_qa(qa: QAReport | None) -> dict[str, Any] | None:
    if qa is None:
        return None
    return {
        "passed": qa.passed,
        "blocking": len(qa.blocking),
        "issues": [
            {
                "issue_id": issue.issue_id,
                "slide_id": issue.slide_id,
                "category": issue.category.value,
                "severity": issue.severity.value,
                "message": issue.message,
            }
            for issue in qa.issues
        ],
    }


def snapshot_gates(gates: dict[str, str] | None) -> dict[str, str]:
    return dict(gates or {})


def build_deck_snapshot(
    project: DeckProject,
    *,
    run_id: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    return {
        "schema": SNAPSHOT_SCHEMA,
        "run_id": run_id,
        "created_at": created_at or now_iso(),
        "paper_title": project.paper.title,
        "output_language": project.output_language,
        "stage": project.stage.value,
        "gates": {
            "outline": gate_status(project, OUTLINE_GATE).value,
            "export": gate_status(project, EXPORT_GATE).value,
        },
        "qa": snapshot_qa(project.qa),
        "slides": [snapshot_slide(slide) for slide in project.deck.slides] if project.deck else [],
    }


def build_deck_spec_snapshot(
    deck: DeckSpec,
    *,
    run_id: str | None = None,
    created_at: str | None = None,
    qa: QAReport | None = None,
    gates: dict[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "schema": SNAPSHOT_SCHEMA,
        "run_id": run_id,
        "created_at": created_at or now_iso(),
        "paper_title": deck.paper.title,
        "output_language": deck.output_language,
        "stage": None,
        "gates": snapshot_gates(gates),
        "qa": snapshot_qa(qa),
        "slides": [snapshot_slide(slide) for slide in deck.slides],
    }


def derive_run_id(directory: Path) -> str:
    """Match the run ids listed by the web renders endpoint."""
    parts = Path(directory).resolve().parts
    if len(parts) >= 3 and _ROUND_DIR.match(parts[-1]) and parts[-3] == "renders":
        return f"{parts[-2]}-{parts[-1]}"
    return Path(directory).name


def write_snapshot(data: dict[str, Any], directory: Path) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / SNAPSHOT_FILENAME
    write_json_atomic(path, data)
    return path


def load_deck_snapshot(directory: Path) -> dict[str, Any] | None:
    path = Path(directory) / SNAPSHOT_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("schema") != SNAPSHOT_SCHEMA
        or not isinstance(data.get("slides"), list)
    ):
        return None
    return data


def _safe_write(data: dict[str, Any], directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    try:
        return write_snapshot(data, directory)
    except OSError as exc:  # pragma: no cover - defensive, disk errors are rare
        logger.warning("写入版本快照失败：%s", exc)
        return None


def record_deck_snapshot(project: DeckProject) -> Path | None:
    """Persist a snapshot for the project's current render, if it has one."""
    if project.render is None or project.deck is None:
        return None
    directory = Path(project.render.pptx_path).parent
    run_id = derive_run_id(directory)
    data = build_deck_snapshot(project, run_id=run_id)
    return _safe_write(data, directory)


def record_spec_snapshot(deck: DeckSpec, receipt) -> Path | None:
    """Revision-round hook: snapshot the deck that was just rendered."""
    directory = Path(receipt.pptx_path).parent
    data = build_deck_spec_snapshot(deck, run_id=derive_run_id(directory))
    return _safe_write(data, directory)

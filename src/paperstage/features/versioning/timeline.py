"""Audit timeline derived from existing project files, renders and history."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...domain.models import DeckProject
from ...workflow.approvals import EXPORT_GATE, OUTLINE_GATE
from .snapshots import SNAPSHOT_FILENAME, load_deck_snapshot

_RUN_ID = re.compile(r"^([0-9a-f]{16,32})(?:-(round-[0-9]{2,}))?$")


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _valid_iso(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _creation_ts(project_dir: Path) -> float | None:
    try:
        stat = project_dir.stat()
    except OSError:
        return None
    birth = getattr(stat, "st_birthtime", None)
    return birth if isinstance(birth, (int, float)) and birth > 0 else stat.st_ctime


def _run_directory(project_dir: Path, run_id: str) -> Path | None:
    match = _RUN_ID.match(run_id or "")
    if match is None:
        return None
    directory = project_dir / "renders" / match.group(1)
    if match.group(2):
        directory /= match.group(2)
    return directory if directory.is_dir() else None


def _gate(project: DeckProject, gate_id: str):
    return next((gate for gate in project.approvals if gate.gate_id == gate_id), None)


def _clip(text: str, limit: int = 80) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_timeline(
    project_dir: Path,
    project: DeckProject | None,
    *,
    runs: list[dict[str, Any]] | None = None,
    comments: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return audit events newest first; events without timestamps come last."""
    project_dir = Path(project_dir)
    runs = list(runs or [])
    events: list[dict[str, Any]] = []

    def add(
        kind: str,
        *,
        event_id: str,
        summary: str,
        timestamp: str | None,
        timestamp_source: str = "unknown",
        detail: str = "",
        slide_id: str | None = None,
        run_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> None:
        events.append({
            "id": event_id,
            "kind": kind,
            "summary": summary,
            "detail": detail,
            "timestamp": _valid_iso(timestamp),
            "timestamp_source": timestamp_source if _valid_iso(timestamp) else "unknown",
            "slide_id": slide_id,
            "run_id": run_id,
            "meta": meta or {},
        })

    source_name = ""
    for candidate in sorted(project_dir.glob("paper.*")):
        if candidate.is_file() and candidate.suffix.lower() in {".pdf", ".docx"}:
            source_name = candidate.name
            break
    paper_title = project.paper.title if project is not None else ""
    created_ts = _creation_ts(project_dir)
    add(
        "project_created",
        event_id="project-created",
        summary=f"创建项目：{paper_title}" if paper_title else "创建项目",
        detail=source_name,
        timestamp=_iso(created_ts),
        timestamp_source="file",
        meta={"source": source_name, "paper_title": paper_title},
    )

    if project is None:
        _add_comments(events, comments or [])
        return _sorted_events(events)

    state_path = project_dir / "project.json"
    state_mtime = _mtime(state_path)
    state_iso = _iso(state_mtime)

    if project.outline is not None:
        outline = project.outline
        generated_at = _valid_iso(project.outline_generated_at)
        source = "project"
        if generated_at is None and not runs and state_iso is not None:
            generated_at, source = state_iso, "file"
        add(
            "outline_generated",
            event_id="outline-generated",
            summary=f"生成答辩大纲：{len(outline.slides)} 页，目标 {outline.total_duration_seconds} 秒",
            timestamp=generated_at,
            timestamp_source=source,
            meta={
                "slides": len(outline.slides),
                "target_duration_seconds": outline.target_duration_seconds,
                "audience": outline.audience,
            },
        )
        outline_gate = _gate(project, OUTLINE_GATE)
        if outline_gate is not None and outline_gate.status.value == "approved":
            add(
                "outline_approved",
                event_id="outline-approved",
                summary=(
                    f"批准答辩大纲（审批人：{outline_gate.decided_by}）"
                    if outline_gate.decided_by else "批准答辩大纲"
                ),
                timestamp=_valid_iso(outline_gate.decided_at),
                timestamp_source="project",
                meta={"decided_by": outline_gate.decided_by, "note": outline_gate.note},
            )

    if project.deck is not None:
        render_times = sorted(
            run["created_ts"] for run in runs if isinstance(run.get("created_ts"), (int, float))
        )
        deck_ts = _iso(render_times[0]) if render_times else None
        add(
            "deck_generated",
            event_id="deck-generated",
            summary=f"生成成稿：{len(project.deck.slides)} 页",
            timestamp=deck_ts,
            timestamp_source="derived" if deck_ts else "unknown",
            meta={"slides": len(project.deck.slides)},
        )

    for run in runs:
        run_id = str(run.get("run_id") or "")
        has_snapshot = bool(run.get("has_snapshot"))
        if not has_snapshot:
            directory = _run_directory(project_dir, run_id)
            has_snapshot = bool(directory and (directory / SNAPSHOT_FILENAME).is_file())
        summary = f"渲染版本 {run_id}：{run.get('pages', 0)} 页"
        if run.get("is_current"):
            summary += " · 当前版本"
        add(
            "render",
            event_id=f"render-{run_id}",
            summary=summary,
            timestamp=_valid_iso(run.get("created_at")),
            timestamp_source="file",
            run_id=run_id,
            meta={
                "run_id": run_id,
                "pages": run.get("pages"),
                "has_pptx": bool(run.get("has_pptx")),
                "has_snapshot": has_snapshot,
                "is_current": bool(run.get("is_current")),
            },
        )
        directory = _run_directory(project_dir, run_id)
        snapshot = load_deck_snapshot(directory) if directory is not None else None
        if snapshot and snapshot.get("qa") is not None:
            qa = snapshot["qa"]
            issues = qa.get("issues") or []
            passed = bool(qa.get("passed"))
            add(
                "qa",
                event_id=f"qa-{run_id}",
                summary=(
                    f"质检{'通过' if passed else '未通过'}："
                    f"{qa.get('blocking', 0)} 个阻塞问题，共 {len(issues)} 条"
                ),
                timestamp=_iso(_mtime(directory / SNAPSHOT_FILENAME)),
                timestamp_source="file",
                run_id=run_id,
                meta={
                    "run_id": run_id,
                    "passed": passed,
                    "blocking": qa.get("blocking", 0),
                    "issues": len(issues),
                },
            )

    has_run_qa = any(event["kind"] == "qa" for event in events)
    if project.qa is not None and not has_run_qa:
        issues = project.qa.issues
        passed = project.qa.passed
        add(
            "qa",
            event_id="qa-current",
            summary=(
                f"质检{'通过' if passed else '未通过'}："
                f"{len(project.qa.blocking)} 个阻塞问题，共 {len(issues)} 条"
            ),
            timestamp=state_iso,
            timestamp_source="file",
            meta={
                "passed": passed,
                "blocking": len(project.qa.blocking),
                "issues": len(issues),
            },
        )

    for record in project.revisions:
        round_run = next(
            (
                run for run in runs
                if str(run.get("run_id") or "").endswith(f"round-{record.round:02d}")
            ),
            None,
        )
        slide_names = "、".join(record.slide_ids)
        add(
            "revision",
            event_id=f"revision-{record.round}",
            summary=(
                f"自动修订第 {record.round} 轮：{record.trigger}（{slide_names}），"
                f"阻塞 {record.before_blocking}→{record.after_blocking}"
            ),
            timestamp=_valid_iso(round_run.get("created_at")) if round_run else None,
            timestamp_source="file" if round_run else "unknown",
            run_id=round_run.get("run_id") if round_run else None,
            meta=record.model_dump(),
        )

    if project.deck is not None:
        current_slides = {slide.slide_id: slide for slide in project.deck.slides}
        for slide_id, history in project.slide_review_history.items():
            current = current_slides.get(slide_id)
            edited_at = _valid_iso(history.edited_at)
            source = "project"
            if edited_at is None:
                timestamp_ts = None
                # Prefer the directory of the render that contains this edit.
                for run in runs:
                    if not run.get("is_current"):
                        continue
                    directory = _run_directory(project_dir, str(run.get("run_id") or ""))
                    if directory is not None:
                        timestamp_ts = _mtime(directory)
                    break
                if timestamp_ts is None and history.previous_image_path:
                    timestamp_ts = _mtime(Path(history.previous_image_path))
                if timestamp_ts is not None:
                    edited_at, source = _iso(timestamp_ts), "file"
                else:
                    edited_at, source = state_iso, "file" if state_iso else "unknown"
            before_title = history.previous.title
            after_title = current.title if current is not None else ""
            if after_title and before_title != after_title:
                summary = f"修改单页 {slide_id}：{before_title} → {after_title}"
            elif after_title:
                summary = f"修改单页 {slide_id}：{after_title}"
            else:
                summary = f"修改单页 {slide_id}"
            add(
                "slide_edited",
                event_id=f"slide-edited-{slide_id}",
                summary=summary,
                timestamp=edited_at,
                timestamp_source=source,
                slide_id=slide_id,
                meta={
                    "slide_id": slide_id,
                    "before_title": before_title,
                    "after_title": after_title,
                },
            )

    export_gate = _gate(project, EXPORT_GATE)
    if export_gate is not None and export_gate.status.value == "approved":
        decided_at = _valid_iso(export_gate.decided_at)
        source = "project"
        if decided_at is None:
            decided_at, source = state_iso, "file"
        add(
            "export_approved",
            event_id="export-approved",
            summary=(
                f"批准最终导出（审批人：{export_gate.decided_by}）"
                if export_gate.decided_by else "批准最终导出"
            ),
            timestamp=decided_at,
            timestamp_source=source,
            meta={"decided_by": export_gate.decided_by, "note": export_gate.note},
        )

    pdf_record = _pdf_record(project_dir)
    if pdf_record is not None and _valid_iso(pdf_record.get("exported_at")):
        filename = str(pdf_record.get("filename") or "PDF")
        add(
            "pdf_exported",
            event_id="pdf-exported",
            summary=f"导出 PDF：{filename}",
            timestamp=pdf_record.get("exported_at"),
            timestamp_source="project",
            meta=pdf_record,
        )

    _add_comments(events, comments or [])
    return _sorted_events(events)


def _pdf_record(project_dir: Path) -> dict[str, Any] | None:
    path = project_dir / "exports" / "pdf-export.json"
    if not path.is_file():
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _add_comments(events: list[dict[str, Any]], comments: list[dict[str, Any]]) -> None:
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        comment_id = str(comment.get("id") or "")
        slide_id = str(comment.get("slide_id") or "")
        author = str(comment.get("author") or "")
        text = _clip(str(comment.get("text") or ""))
        events.append({
            "id": f"comment-{comment_id}",
            "kind": "comment",
            "summary": f"{author} 评论 {slide_id}：{text}",
            "detail": "",
            "timestamp": _valid_iso(comment.get("created_at")),
            "timestamp_source": "project" if _valid_iso(comment.get("created_at")) else "unknown",
            "slide_id": slide_id or None,
            "run_id": None,
            "meta": {
                "comment_id": comment_id,
                "author": author,
                "resolved": bool(comment.get("resolved")),
            },
        })
        resolved_at = _valid_iso(comment.get("resolved_at"))
        if comment.get("resolved") and resolved_at:
            resolver = str(comment.get("resolved_by") or "")
            events.append({
                "id": f"comment-resolved-{comment_id}",
                "kind": "comment_resolved",
                "summary": f"{resolver} 将 {slide_id} 的评论标记为已解决" if resolver else f"标记 {slide_id} 的评论已解决",
                "detail": "",
                "timestamp": resolved_at,
                "timestamp_source": "project",
                "slide_id": slide_id or None,
                "run_id": None,
                "meta": {"comment_id": comment_id, "resolved_by": resolver},
            })


def _sorted_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    indexed = list(enumerate(events))
    # Newest first; events without timestamps keep their logical order at the end.
    indexed.sort(key=lambda item: item[0])
    indexed.sort(
        key=lambda item: (item[1]["timestamp"] is not None, item[1]["timestamp"] or ""),
        reverse=True,
    )
    return [event for _, event in indexed]

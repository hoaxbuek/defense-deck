"""Semantic diff between compact deck snapshots and screenshot metadata."""

from __future__ import annotations

import re
from typing import Any

from .snapshots import DIFF_FIELDS

_SLIDE_ID = re.compile(r"^S\d{2}$")


def _normalize_slide(slide: dict[str, Any] | None) -> dict[str, Any]:
    slide = slide or {}
    return {
        "slide_id": slide.get("slide_id"),
        "title": slide.get("title") or "",
        "key_message": slide.get("key_message") or "",
        "bullets": list(slide.get("bullets") or []),
        "evidence_ids": list(slide.get("evidence_ids") or []),
        "layout": slide.get("layout") or "",
        "speaker_notes": slide.get("speaker_notes") or "",
    }


def _field_changes(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    changes = []
    for field in DIFF_FIELDS:
        if before.get(field) != after.get(field):
            changes.append({
                "field": field,
                "before": before.get(field),
                "after": after.get(field),
            })
    return changes


def _slide_entry(slide_id: str, status: str, before, after, changes=None) -> dict[str, Any]:
    return {
        "slide_id": slide_id,
        "status": status,
        "changes": changes or [],
        "before": before,
        "after": after,
    }


def _issue_key(issue: dict[str, Any]) -> tuple:
    return (
        issue.get("issue_id"),
        issue.get("slide_id"),
        issue.get("severity"),
        issue.get("message"),
    )


def diff_qa(before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "available": before is not None and after is not None,
        "changed": False,
        "before": _qa_summary(before),
        "after": _qa_summary(after),
        "changes": [],
        "added_issues": [],
        "removed_issues": [],
    }
    if before is None or after is None:
        return result
    changes = []
    for field in ("passed", "blocking"):
        if before.get(field) != after.get(field):
            changes.append({"field": field, "before": before.get(field), "after": after.get(field)})
    before_issues = before.get("issues") or []
    after_issues = after.get("issues") or []
    before_keys = {_issue_key(issue) for issue in before_issues}
    after_keys = {_issue_key(issue) for issue in after_issues}
    added = [issue for issue in after_issues if _issue_key(issue) not in before_keys]
    removed = [issue for issue in before_issues if _issue_key(issue) not in after_keys]
    if added or removed:
        changes.append({
            "field": "issues",
            "before": len(before_issues),
            "after": len(after_issues),
        })
    result.update(
        changed=bool(changes),
        changes=changes,
        added_issues=added,
        removed_issues=removed,
    )
    return result


def _qa_summary(qa: dict[str, Any] | None) -> dict[str, Any] | None:
    if qa is None:
        return None
    return {
        "passed": qa.get("passed"),
        "blocking": qa.get("blocking", 0),
        "issue_count": len(qa.get("issues") or []),
    }


def diff_approvals(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    gates_before = dict(before.get("gates") or {})
    gates_after = dict(after.get("gates") or {})
    stage_before = before.get("stage")
    stage_after = after.get("stage")
    changes = []
    for gate in sorted(set(gates_before) | set(gates_after)):
        if gates_before.get(gate) != gates_after.get(gate):
            changes.append({"field": gate, "before": gates_before.get(gate), "after": gates_after.get(gate)})
    if stage_before != stage_after:
        changes.append({"field": "stage", "before": stage_before, "after": stage_after})
    return {
        "changed": bool(changes),
        "before": {"gates": gates_before, "stage": stage_before},
        "after": {"gates": gates_after, "stage": stage_after},
        "changes": changes,
    }


def diff_snapshots(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    *,
    slide_id: str | None = None,
    before_partial: bool = False,
) -> dict[str, Any]:
    """Compare two snapshots. ``before_partial`` marks a history-only fallback."""
    if slide_id is not None and not _SLIDE_ID.match(slide_id):
        raise ValueError("单页 ID 不合法")
    before_slides = {
        slide.get("slide_id"): _normalize_slide(slide)
        for slide in (before or {}).get("slides") or []
    }
    after_slides = {
        slide.get("slide_id"): _normalize_slide(slide)
        for slide in (after or {}).get("slides") or []
    }

    order: list[str] = []
    for key in list(after_slides) + list(before_slides):
        if key and key not in order:
            order.append(key)
    if slide_id is not None:
        order = [key for key in order if key == slide_id]

    entries: list[dict[str, Any]] = []
    counts = {"changed": 0, "unchanged": 0, "added": 0, "removed": 0, "unknown": 0}
    for key in order:
        old = before_slides.get(key)
        new = after_slides.get(key)
        if old is not None and new is not None:
            changes = _field_changes(old, new)
            status = "changed" if changes else "unchanged"
            entries.append(_slide_entry(key, status, old, new, changes))
        elif old is None and new is not None:
            if before is None or before_partial:
                entries.append(_slide_entry(key, "unknown", None, new))
            else:
                changes = [
                    {"field": field, "before": None, "after": new.get(field)}
                    for field in DIFF_FIELDS
                ]
                entries.append(_slide_entry(key, "added", None, new, changes))
        elif old is not None and new is None:
            if after is None:
                entries.append(_slide_entry(key, "unknown", old, None))
            else:
                changes = [
                    {"field": field, "before": old.get(field), "after": None}
                    for field in DIFF_FIELDS
                ]
                entries.append(_slide_entry(key, "removed", old, None, changes))
        counts[entries[-1]["status"]] += 1

    text_available = before is not None and after is not None
    return {
        "available": text_available,
        "partial": bool(before_partial),
        "slides": entries,
        "summary": counts,
        "qa": diff_qa((before or {}).get("qa") if before is not None else None,
                      (after or {}).get("qa") if after is not None else None),
        "approvals": (
            diff_approvals(before, after)
            if before is not None and after is not None
            else {"changed": False, "available": False, "before": None, "after": None, "changes": []}
        ),
    }


def _run_meta(run: dict[str, Any] | None) -> dict[str, Any] | None:
    if run is None:
        return None
    return {
        "run_id": run.get("run_id"),
        "created_at": run.get("created_at"),
        "pages": run.get("pages"),
        "has_pptx": run.get("has_pptx"),
        "page_refs": run.get("page_refs"),
    }


def diff_screenshots(older: dict[str, Any] | None, newer: dict[str, Any] | None) -> dict[str, Any]:
    """Screenshot/pagination metadata comparison used when snapshots are missing."""
    before = _run_meta(older)
    after = _run_meta(newer)
    result: dict[str, Any] = {
        "available": bool(before or after),
        "changed": False,
        "pages_changed": False,
        "changed_slides": [],
        "before": before,
        "after": after,
    }
    if older is None or newer is None:
        return result
    pages_before = older.get("pages")
    pages_after = newer.get("pages")
    result["pages_changed"] = pages_before != pages_after
    changed_slides: list[str] = []
    refs_before = older.get("page_refs")
    refs_after = newer.get("page_refs")
    if isinstance(refs_before, list) and isinstance(refs_after, list):
        def parts_by_slide(refs):
            parts: dict[str, set[int]] = {}
            for ref in refs:
                if isinstance(ref, dict) and ref.get("slide_id"):
                    parts.setdefault(str(ref["slide_id"]), set()).add(ref.get("part", 1))
            return parts

        left = parts_by_slide(refs_before)
        right = parts_by_slide(refs_after)
        changed_slides = sorted(
            slide_id for slide_id in set(left) | set(right) if left.get(slide_id) != right.get(slide_id)
        )
    result["changed_slides"] = changed_slides
    result["changed"] = bool(result["pages_changed"] or changed_slides)
    return result

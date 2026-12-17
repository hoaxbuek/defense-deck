"""Per-project, per-slide review comments stored under the project directory.

The file lives at ``<project_dir>/comments.json`` and is always read and
written under the same cross-process file lock used by ``ProjectStore`` so
concurrent API requests cannot drop updates. User-supplied ids are validated
against fixed patterns and never used to build filesystem paths.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ...workflow.store import ProjectStore, write_json_atomic

COMMENTS_FILENAME = "comments.json"
COMMENTS_SCHEMA = 1
MAX_TEXT_LENGTH = 2000
MAX_AUTHOR_LENGTH = 64
SLIDE_ID_PATTERN = re.compile(r"^S\d{2}$")
COMMENT_ID_PATTERN = re.compile(r"^[cr]-[0-9a-f]{12}$")


class CommentError(ValueError):
    """Raised when comment input or storage is invalid."""


class CommentNotFound(LookupError):
    """Raised when a comment id does not exist in the project."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _path(project_dir: Path) -> Path:
    return Path(project_dir) / COMMENTS_FILENAME


def _store(project_dir: Path) -> ProjectStore:
    # ProjectStore.lock() is generic file locking; we only reuse the lock part.
    return ProjectStore(_path(project_dir))


def _empty() -> dict[str, Any]:
    return {"schema": COMMENTS_SCHEMA, "comments": []}


def _clean_text(value: str, field: str = "text") -> str:
    text = str(value or "").strip()
    if not text:
        raise CommentError("评论内容不能为空")
    if len(text) > MAX_TEXT_LENGTH:
        raise CommentError(f"评论内容不能超过 {MAX_TEXT_LENGTH} 个字符")
    return text


def _clean_author(value: str | None, fallback: str = "local") -> str:
    author = str(value or "").strip() or fallback
    if len(author) > MAX_AUTHOR_LENGTH:
        author = author[:MAX_AUTHOR_LENGTH]
    return author


def _validate_slide_id(slide_id: str) -> str:
    if not isinstance(slide_id, str) or not SLIDE_ID_PATTERN.match(slide_id):
        raise CommentError("单页 ID 不合法")
    return slide_id


def _validate_comment_id(comment_id: str) -> str:
    if not isinstance(comment_id, str) or not COMMENT_ID_PATTERN.match(comment_id):
        raise CommentNotFound("评论不存在")
    return comment_id


def _read_unlocked(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _empty()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CommentError(f"评论文件无法读取：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("comments"), list):
        raise CommentError("评论文件格式不正确")
    return data


def _write_unlocked(path: Path, data: dict[str, Any]) -> None:
    payload = {
        "schema": COMMENTS_SCHEMA,
        "comments": data.get("comments", []),
    }
    write_json_atomic(path, payload)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _public(raw: dict[str, Any]) -> dict[str, Any]:
    replies = raw.get("replies") if isinstance(raw.get("replies"), list) else []
    return {
        "id": str(raw.get("id") or ""),
        "slide_id": str(raw.get("slide_id") or ""),
        "author": str(raw.get("author") or ""),
        "text": str(raw.get("text") or ""),
        "created_at": str(raw.get("created_at") or ""),
        "resolved": bool(raw.get("resolved")),
        "resolved_by": raw.get("resolved_by") or None,
        "resolved_at": raw.get("resolved_at") or None,
        "replies": [
            {
                "id": str(reply.get("id") or ""),
                "author": str(reply.get("author") or ""),
                "text": str(reply.get("text") or ""),
                "created_at": str(reply.get("created_at") or ""),
            }
            for reply in replies
            if isinstance(reply, dict)
        ],
    }


def list_comments(project_dir: Path, slide_id: str | None = None) -> list[dict[str, Any]]:
    path = _path(project_dir)
    if slide_id is not None:
        _validate_slide_id(slide_id)
    if not path.exists():
        return []
    with _store(project_dir).lock():
        data = _read_unlocked(path)
    comments = [_public(item) for item in data["comments"] if isinstance(item, dict)]
    if slide_id is not None:
        comments = [comment for comment in comments if comment["slide_id"] == slide_id]
    return comments


def add_comment(
    project_dir: Path,
    slide_id: str,
    text: str,
    author: str | None = None,
) -> dict[str, Any]:
    _validate_slide_id(slide_id)
    text = _clean_text(text)
    author = _clean_author(author)
    path = _path(project_dir)
    with _store(project_dir).lock():
        data = _read_unlocked(path)
        comment = {
            "id": _new_id("c"),
            "slide_id": slide_id,
            "author": author,
            "text": text,
            "created_at": _now(),
            "resolved": False,
            "resolved_by": None,
            "resolved_at": None,
            "replies": [],
        }
        data.setdefault("comments", []).append(comment)
        _write_unlocked(path, data)
        return _public(comment)


def _find(data: dict[str, Any], comment_id: str) -> dict[str, Any]:
    for comment in data.get("comments", []):
        if isinstance(comment, dict) and comment.get("id") == comment_id:
            return comment
    raise CommentNotFound("评论不存在")


def add_reply(
    project_dir: Path,
    comment_id: str,
    text: str,
    author: str | None = None,
) -> dict[str, Any]:
    _validate_comment_id(comment_id)
    text = _clean_text(text)
    author = _clean_author(author)
    path = _path(project_dir)
    if not path.exists():
        raise CommentNotFound("评论不存在")
    with _store(project_dir).lock():
        data = _read_unlocked(path)
        comment = _find(data, comment_id)
        replies = comment.get("replies")
        if not isinstance(replies, list):
            replies = comment["replies"] = []
        replies.append({
            "id": _new_id("r"),
            "author": author,
            "text": text,
            "created_at": _now(),
        })
        _write_unlocked(path, data)
        return _public(comment)


def set_comment_resolved(
    project_dir: Path,
    comment_id: str,
    resolved: bool,
    actor: str | None = None,
) -> dict[str, Any]:
    _validate_comment_id(comment_id)
    path = _path(project_dir)
    if not path.exists():
        raise CommentNotFound("评论不存在")
    with _store(project_dir).lock():
        data = _read_unlocked(path)
        comment = _find(data, comment_id)
        comment["resolved"] = bool(resolved)
        if resolved:
            comment["resolved_by"] = _clean_author(actor, fallback="local")
            comment["resolved_at"] = _now()
        else:
            comment["resolved_by"] = None
            comment["resolved_at"] = None
        _write_unlocked(path, data)
        return _public(comment)


def delete_comment(project_dir: Path, comment_id: str) -> dict[str, Any]:
    _validate_comment_id(comment_id)
    path = _path(project_dir)
    if not path.exists():
        raise CommentNotFound("评论不存在")
    with _store(project_dir).lock():
        data = _read_unlocked(path)
        comments = data.get("comments", [])
        for index, comment in enumerate(comments):
            if isinstance(comment, dict) and comment.get("id") == comment_id:
                removed = comments.pop(index)
                _write_unlocked(path, data)
                return _public(removed)
        raise CommentNotFound("评论不存在")

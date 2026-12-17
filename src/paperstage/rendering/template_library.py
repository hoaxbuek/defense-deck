"""PPTX 模板库：上传校验、元数据检查与持久化存储。

每个模板保存在 `<root>/<template_id>/` 目录下，固定文件名为 `template.pptx`，
元数据写入 `meta.json`。上传时的原始文件名只作为显示名保存，不参与磁盘路径拼接，
避免目录穿越、重名覆盖和 Windows 保留名问题。
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER

from ..workflow.store import write_json_atomic

TEMPLATE_ID = re.compile(r"[0-9a-f]{12}")
MAX_TEMPLATE_BYTES = 50 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 400 * 1024 * 1024
_TOKEN = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
_PPTX_PART = "ppt/presentation.xml"


class TemplateError(ValueError):
    """模板库校验错误的基类。"""


class TemplateNotFound(TemplateError):
    """模板不存在或元数据不可读。"""


class TemplateTooLarge(TemplateError):
    """上传文件超过大小限制。"""


def library_root_for(projects_root: Path | str) -> Path:
    """模板库根目录：优先 PAPERSTAGE_TEMPLATES_DIR，否则 <数据根>/templates。"""
    raw = os.getenv("PAPERSTAGE_TEMPLATES_DIR", "").strip()
    if raw:
        return Path(raw).resolve()
    return (Path(projects_root) / "templates").resolve()


def default_library_root() -> Path:
    """命令行默认模板库：PAPERSTAGE_TEMPLATES_DIR 或 <PAPERSTAGE_WEB_PROJECTS>/templates。"""
    raw = os.getenv("PAPERSTAGE_TEMPLATES_DIR", "").strip()
    if raw:
        return Path(raw).resolve()
    projects = os.getenv("PAPERSTAGE_WEB_PROJECTS", "var/web-projects")
    return (Path(projects) / "templates").resolve()


def safe_template_name(filename: str | None) -> str:
    """把上传文件名收敛成安全的显示名（不用于磁盘路径）。"""
    raw = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    raw = "".join(ch for ch in raw if ch >= " " and ch != "\x7f").strip()
    raw = raw.strip(". ")
    if not raw:
        raw = "template.pptx"
    if len(raw) > 120:
        suffix = Path(raw).suffix
        raw = raw[: 120 - len(suffix)] + suffix
    return raw


def _iter_shapes(shapes):
    for shape in shapes:
        yield shape
        children = getattr(shape, "shapes", None)
        if children is not None:
            yield from _iter_shapes(children)


def _placeholder_kind(shape) -> str | None:
    try:
        placeholder = shape.placeholder_format.type
    except (AttributeError, ValueError):
        return None
    if placeholder in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE):
        return "title"
    if placeholder == PP_PLACEHOLDER.SUBTITLE:
        return "subtitle"
    if placeholder in (PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT):
        return "body"
    return "other"


def _collect_tokens(text: str, tokens: set[str]) -> None:
    for match in _TOKEN.finditer(text or ""):
        tokens.add(match.group(1))


def inspect_presentation(presentation) -> dict:
    """检查母版/版式、页数尺寸、占位符与 token 使用情况。"""
    masters: list[dict] = []
    layouts: list[str] = []
    for index, master in enumerate(presentation.slide_masters):
        names = [layout.name or f"Layout {position + 1}"
                 for position, layout in enumerate(master.slide_layouts)]
        layouts.extend(names)
        masters.append({
            "index": index,
            "name": getattr(master, "name", "") or "",
            "layouts": names,
        })

    slide_layouts: list[str] = []
    tokens: set[str] = set()
    placeholders = {"title": 0, "body": 0, "subtitle": 0, "other": 0}
    for slide in presentation.slides:
        layout = getattr(slide, "slide_layout", None)
        slide_layouts.append(layout.name if layout is not None else "")
        for shape in _iter_shapes(slide.shapes):
            kind = _placeholder_kind(shape)
            if kind:
                placeholders[kind] += 1
            if getattr(shape, "has_text_frame", False):
                _collect_tokens(shape.text_frame.text, tokens)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    for cell in row.cells:
                        _collect_tokens(cell.text, tokens)

    width = int(presentation.slide_width or 0)
    height = int(presentation.slide_height or 0)
    placeholder_count = sum(placeholders.values())
    return {
        "slide_count": len(presentation.slides),
        "slide_width": width,
        "slide_height": height,
        "width_inches": round(width / 914400, 2) if width else 0,
        "height_inches": round(height / 914400, 2) if height else 0,
        "layouts": layouts,
        "slide_layouts": slide_layouts,
        "masters": masters,
        "tokens": sorted(tokens),
        "has_tokens": bool(tokens),
        "placeholders": placeholders,
        "placeholder_count": placeholder_count,
        "has_placeholders": placeholder_count > 0,
    }


def _load_presentation(data: bytes):
    if not data:
        raise TemplateError("模板文件为空")
    stream = io.BytesIO(data)
    try:
        if not zipfile.is_zipfile(stream):
            raise TemplateError("不是有效的 PPTX 文件（需要 .pptx 压缩包）")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            names = set(archive.namelist())
            if _PPTX_PART not in names:
                raise TemplateError("不是有效的 PPTX 文件（缺少 ppt/presentation.xml）")
            if sum(info.file_size for info in archive.infolist()) > MAX_UNCOMPRESSED_BYTES:
                raise TemplateError("PPTX 模板解压后体积过大")
    except zipfile.BadZipFile as exc:
        raise TemplateError("不是有效的 PPTX 文件") from exc
    stream.seek(0)
    try:
        presentation = Presentation(stream)
    except Exception as exc:  # noqa: BLE001 - 第三方解析错误统一成校验失败
        raise TemplateError(f"无法解析 PPTX 模板：{exc}") from exc
    if len(presentation.slides) == 0:
        raise TemplateError("PPTX 模板至少需要 1 页幻灯片")
    return presentation


class TemplateLibrary:
    """文件系统模板库；每个模板一个目录，元数据与文件原子写入。"""

    def __init__(self, root: Path | str):
        self.root = Path(root)

    def _template_dir(self, template_id: str) -> Path:
        if not isinstance(template_id, str) or not TEMPLATE_ID.fullmatch(template_id):
            raise TemplateNotFound("模板不存在")
        return self.root / template_id

    def add(
        self,
        filename: str | None,
        data: bytes,
        *,
        owner: str | None = None,
        max_bytes: int | None = None,
    ) -> dict:
        name = safe_template_name(filename)
        if not name.lower().endswith(".pptx"):
            raise TemplateError("只支持 .pptx 模板文件")
        if not data:
            raise TemplateError("模板文件为空")
        limit = max_bytes if max_bytes is not None else MAX_TEMPLATE_BYTES
        if len(data) > limit:
            megabytes = max(1, limit // (1024 * 1024))
            raise TemplateTooLarge(f"模板文件不能超过 {megabytes} MB")
        presentation = _load_presentation(data)
        inspection = inspect_presentation(presentation)

        template_id = uuid4().hex[:12]
        directory = self.root / template_id
        self.root.mkdir(parents=True, exist_ok=True)
        directory.mkdir(parents=False, exist_ok=False)
        try:
            temporary = directory / "template.pptx.tmp"
            temporary.write_bytes(data)
            os.replace(temporary, directory / "template.pptx")
            meta = {
                "template_id": template_id,
                "name": name,
                "filename": name,
                "size_bytes": len(data),
                "uploaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "owner": owner or None,
                **inspection,
            }
            write_json_atomic(directory / "meta.json", meta)
        except BaseException:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        return meta

    def list(self) -> list[dict]:
        if not self.root.is_dir():
            return []
        items: list[dict] = []
        for directory in self.root.iterdir():
            if not directory.is_dir() or not TEMPLATE_ID.fullmatch(directory.name):
                continue
            if not (directory / "meta.json").is_file() or not (directory / "template.pptx").is_file():
                continue
            try:
                meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            meta["template_id"] = directory.name
            items.append(meta)
        items.sort(key=lambda item: str(item.get("uploaded_at") or ""), reverse=True)
        return items

    def get(self, template_id: str) -> dict:
        directory = self._template_dir(template_id)
        path = directory / "meta.json"
        if not path.is_file():
            raise TemplateNotFound("模板不存在")
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise TemplateNotFound("模板元数据不可读") from exc
        if not isinstance(meta, dict):
            raise TemplateNotFound("模板元数据不可读")
        meta["template_id"] = template_id
        return meta

    def path(self, template_id: str) -> Path:
        directory = self._template_dir(template_id)
        path = directory / "template.pptx"
        if not path.is_file():
            raise TemplateNotFound(f"模板不存在：{template_id}")
        return path

    def delete(self, template_id: str) -> bool:
        directory = self._template_dir(template_id)
        if not directory.is_dir():
            raise TemplateNotFound("模板不存在")
        shutil.rmtree(directory)
        return True

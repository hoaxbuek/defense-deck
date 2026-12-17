"""模板填充渲染器：把每页内容填进现成的 PPTX 模板，而不是从零排版。

支持两种填充方式，优先用占位符：

1. **文本框 token**：模板页里写 `{{title}}`、`{{key_message}}`、`{{bullets}}`、
   `{{footer}}`、`{{slide_id}}`，渲染时整段替换，模板的字体和位置保持不变。
2. **原生占位符**：页面上有标题/正文占位符时，直接写进标题占位符和正文占位符（正文按要点分段）。

约束：
- 模板页数必须 ≥ 答辩稿页数；多出来的模板页在输出里删除。
- 只填文字和备注，不改母版、配色和图片；`{{asset}}` 这类图片占位暂不支持。
- 回执不产生逐框文字几何，因此版式 QA 只看截图和文件，不看字号溢出。
"""

from __future__ import annotations

import re
import time
from pathlib import Path

from pptx import Presentation
from pptx.enum.shapes import PP_PLACEHOLDER
from pptx.util import Pt

from ..domain.models import (
    DeckSpec,
    RenderReceipt,
    SlideReceipt,
    SlideSpec,
)
from ..language import footer_text
from .renderer import FixedTemplateRenderer, record_render_pages

_TOKEN = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")

TOKENS = ("title", "key_message", "bullets", "footer", "slide_id", "notes")


def _bullet_text(bullets: list[str]) -> str:
    return "\n".join(f"• {bullet}" for bullet in bullets) if bullets else ""


def _fill_values(spec: SlideSpec, index: int, language: str) -> dict[str, str]:
    citations = "、".join(spec.citation_labels) if spec.citation_labels else "—"
    return {
        "title": spec.title,
        "key_message": spec.key_message,
        "bullets": _bullet_text(spec.bullets),
        "footer": footer_text(spec.slide_id, citations, language),
        "slide_id": spec.slide_id,
        "notes": spec.speaker_notes,
    }


def _replace_in_paragraph(paragraph, values: dict[str, str]) -> bool:
    """在段落里替换 token，尽量保留 run 的字体设置。"""
    changed = False
    for run in paragraph.runs:
        if not _TOKEN.search(run.text):
            continue
        replaced = _TOKEN.sub(lambda match: values.get(match.group(1), match.group(0)), run.text)
        if replaced != run.text:
            run.text = replaced
            changed = True
    if not _TOKEN.search(paragraph.text):
        return changed
    # token 被拆到多个 run 里：退化为整段替换，用第一个 run 承载。
    values_left = _TOKEN.findall(paragraph.text)
    if not paragraph.runs:
        return changed
    paragraph.runs[0].text = _TOKEN.sub(
        lambda match: values.get(match.group(1), match.group(0)), paragraph.text
    )
    for run in list(paragraph.runs)[1:]:
        run.text = ""
    return changed or bool(values_left)


def _fill_text_frame(text_frame, values: dict[str, str]) -> None:
    for index, paragraph in enumerate(text_frame.paragraphs):
        if index > 0 and _TOKEN.search(paragraph.text) is None:
            continue
        _replace_in_paragraph(paragraph, values)


def _placeholder_type(shape) -> PP_PLACEHOLDER | None:
    try:
        return shape.placeholder_format.type
    except (AttributeError, ValueError):
        return None


def _set_bullets(text_frame, bullets: list[str], size_pt: float | None = None) -> None:
    frame = text_frame
    frame.clear()
    if not bullets:
        return
    first = frame.paragraphs[0]
    for index, bullet in enumerate(bullets):
        paragraph = first if index == 0 else frame.add_paragraph()
        paragraph.text = bullet
        if size_pt:
            for run in paragraph.runs:
                run.font.size = Pt(size_pt)


class TemplateFillerRenderer:
    """用现成 PPTX 模板填充文字，输出同目录下的新文件。"""

    def __init__(
        self,
        template_path: Path,
        *,
        screenshot_exporter=None,
        body_size_pt: float | None = None,
    ) -> None:
        self.template_path = Path(template_path)
        if not self.template_path.is_file():
            raise FileNotFoundError(f"模板不存在：{self.template_path}")
        self.screenshot_exporter = screenshot_exporter
        self.body_size_pt = body_size_pt

    def render(self, deck: DeckSpec, output_dir: Path) -> RenderReceipt:
        started = time.perf_counter()
        presentation = Presentation(self.template_path)
        template_slides = list(presentation.slides)
        if len(template_slides) < len(deck.slides):
            raise ValueError(
                f"模板只有 {len(template_slides)} 页，答辩稿有 {len(deck.slides)} 页。"
                "请准备足够页数的模板，或减少大纲页数。"
            )

        language = deck.output_language
        receipts: list[SlideReceipt] = []
        for index, (spec, slide) in enumerate(zip(deck.slides, template_slides)):
            values = _fill_values(spec, index, language)
            used_placeholder = False
            for shape in slide.shapes:
                if not getattr(shape, "has_text_frame", False):
                    continue
                placeholder = _placeholder_type(shape)
                if placeholder in (PP_PLACEHOLDER.TITLE, PP_PLACEHOLDER.CENTER_TITLE):
                    shape.text_frame.text = spec.title
                    used_placeholder = True
                elif (
                    placeholder in (PP_PLACEHOLDER.BODY, PP_PLACEHOLDER.OBJECT)
                    and spec.bullets
                    and not _TOKEN.search(shape.text_frame.text)
                ):
                    _set_bullets(shape.text_frame, spec.bullets, self.body_size_pt)
                    used_placeholder = True
                elif _TOKEN.search(shape.text_frame.text):
                    _fill_text_frame(shape.text_frame, values)
                    used_placeholder = True
            # 模板页既没有占位符也没有 token 时，至少补一个标题，避免整页没内容。
            if not used_placeholder and spec.title.strip():
                self._add_title(slide, spec.title, presentation.slide_width, presentation.slide_height)
            self._write_notes(slide, spec.speaker_notes)
            receipts.append(
                SlideReceipt(
                    slide_id=spec.slide_id,
                    layout_id=slide.slide_layout.name if slide.slide_layout else None,
                )
            )

        self._drop_extra_slides(presentation, len(deck.slides))

        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        name = FixedTemplateRenderer._safe_filename(deck.paper.title)
        pptx_path = output_dir / f"{name}.pptx"
        presentation.save(pptx_path)

        if self.screenshot_exporter is not None:
            receipts = self._export_screenshots(pptx_path, receipts)

        return record_render_pages(RenderReceipt(
            renderer="TemplateFillerRenderer",
            pptx_path=str(pptx_path),
            slide_count=len(receipts),
            slides=receipts,
            duration_seconds=round(time.perf_counter() - started, 3),
        ))

    @staticmethod
    def _add_title(slide, title: str, width, height) -> None:
        margin = int(width * 0.05)
        box = slide.shapes.add_textbox(
            margin, int(height * 0.06), width - margin * 2, int(height * 0.18)
        )
        frame = box.text_frame
        frame.text = title
        frame.word_wrap = True
        for paragraph in frame.paragraphs:
            for run in paragraph.runs:
                run.font.size = Pt(28)
                run.font.bold = True

    @staticmethod
    def _write_notes(slide, notes: str) -> None:
        if not notes.strip():
            return
        text_frame = slide.notes_slide.notes_text_frame
        text_frame.text = notes

    @staticmethod
    def _drop_extra_slides(presentation, keep: int) -> None:
        xml_slides = presentation.slides._sldIdLst
        for slide_id in list(xml_slides)[keep:]:
            xml_slides.remove(slide_id)

    def _export_screenshots(self, pptx_path: Path, receipts: list[SlideReceipt]) -> list[SlideReceipt]:
        shots_dir = pptx_path.parent / "screenshots"
        try:
            paths = self.screenshot_exporter.export(pptx_path, shots_dir)
        except Exception:  # noqa: BLE001 - 截图失败不阻塞出稿
            return receipts
        return [
            receipt.model_copy(update={"image_path": str(paths[index])})
            if index < len(paths)
            else receipt
            for index, receipt in enumerate(receipts)
        ]

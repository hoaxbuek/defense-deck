"""可选视觉 QA：把渲染截图和该页文案一起交给视觉模型，检查投影可读性和图文一致。

设计约束：
- 只产出 warning/info，不产生 error，因此永远不阻塞导出。
- 模型不可用、单页调用失败或截图缺失时跳过并记录提示，不改动已有质检结论。
- 发送前把截图缩到 max_width，控制 token 消耗。
"""

from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from PIL import Image

from ...domain.models import (
    DeckSpec,
    IssueSeverity,
    QACategory,
    QAIssue,
    QAReport,
    RenderReceipt,
    SlideReceipt,
)
from ...language import is_english
from ...llm.chat import ChatClient

DEFAULT_MAX_SLIDES = 20
MAX_WIDTH = 1280
MAX_ISSUES_PER_SLIDE = 4
MAX_MESSAGE = 400

_SYSTEM_ZH = "你是答辩 PPT 的质检员，只输出严格 JSON。"
_SYSTEM_EN = "You review defense slides and output strict JSON only."

_PROMPT_ZH = (
    "这是一页答辩 PPT 的渲染截图，以及它计划展示的文字。"
    "请只从「投影后评委能不能看清、图和文字对不对得上」的角度检查，不要复述内容。"
    "重点看：文字是否被遮挡或超出边界、字号是否过小、图表坐标或图例是否可读、"
    "截图里的文字和下面列出的要点是否矛盾、留白是否让重点被埋掉。"
    "没有问题时返回空数组。最多给 {limit} 条。只输出 JSON："
    '{{"issues": [{{"severity": "warning|info", "category": "layout|consistency", "message": "具体问题"}}]}}'
    "\n\n页面：{slide_id} · {title}\n关键结论：{key_message}\n要点：{bullets}"
)

_PROMPT_EN = (
    "This is a rendered defense slide plus the text it is meant to show. "
    "Only check whether the audience can read it when projected and whether image and text agree. "
    "Look for: clipped or overlapped text, too-small type, unreadable axes or legends, "
    "contradictions between the slide and the bullets below, and whitespace that hides the point. "
    "Return an empty list when nothing is wrong. At most {limit} items. JSON only: "
    '{{"issues": [{{"severity": "warning|info", "category": "layout|consistency", "message": "..."}}]}}'
    "\n\nSlide: {slide_id} · {title}\nTakeaway: {key_message}\nBullets: {bullets}"
)


@dataclass(frozen=True)
class VisionFinding:
    slide_id: str | None
    severity: IssueSeverity
    category: QACategory
    message: str
    suggestion: str = ""


def _data_url(path: Path, max_width: int) -> str:
    with Image.open(path) as image:
        image = image.convert("RGB")
        if image.width > max_width:
            height = max(1, round(image.height * max_width / image.width))
            image = image.resize((max_width, height), Image.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def _bullets_text(slide, limit: int = 5) -> str:
    return "；".join(slide.bullets[:limit]) if slide.bullets else "—"


def _clean(text: object, limit: int = MAX_MESSAGE) -> str:
    value = " ".join(str(text or "").split())
    return value[:limit]


class VisionQA:
    def __init__(
        self,
        chat: ChatClient,
        *,
        language: str = "zh",
        max_slides: int = DEFAULT_MAX_SLIDES,
        max_width: int = MAX_WIDTH,
    ) -> None:
        self.chat = chat
        self.language = language
        self.max_slides = max(1, max_slides)
        self.max_width = max(320, max_width)

    @property
    def english(self) -> bool:
        return is_english(self.language)

    def review(
        self, deck: DeckSpec, receipt: RenderReceipt
    ) -> tuple[list[VisionFinding], list[str]]:
        slides = {slide.slide_id: slide for slide in deck.slides}
        findings: list[VisionFinding] = []
        warnings: list[str] = []
        visited = 0
        skipped = 0
        for page in receipt.slides:
            slide = slides.get(page.slide_id)
            if slide is None or not page.image_path or not Path(page.image_path).is_file():
                continue
            if visited >= self.max_slides:
                skipped += 1
                continue
            visited += 1
            try:
                findings.extend(self._review_page(slide, page))
            except Exception as exc:  # noqa: BLE001 - 单页失败不影响整份检查
                warnings.append(
                    f"{page.slide_id} 视觉检查未完成：{' '.join(str(exc).split())[:120]}"
                )
        if skipped:
            warnings.append(
                f"视觉检查只看了前 {self.max_slides} 页，还有 {skipped} 页未检查。"
            )
        return findings, warnings

    def _review_page(self, slide, page: SlideReceipt) -> list[VisionFinding]:
        prompt = (_PROMPT_EN if self.english else _PROMPT_ZH).format(
            limit=MAX_ISSUES_PER_SLIDE,
            slide_id=slide.slide_id,
            title=_clean(slide.title, 120),
            key_message=_clean(slide.key_message, 240),
            bullets=_clean(_bullets_text(slide), 400),
        )
        system = _SYSTEM_EN if self.english else _SYSTEM_ZH
        content = self.chat.complete_vision(system, prompt, _data_url(Path(page.image_path), self.max_width))
        return self._parse(slide, page, content)

    def _parse(self, slide, page: SlideReceipt, content: str) -> list[VisionFinding]:
        data = ChatClient.json_object(content)
        raw = data.get("issues")
        if raw is None:
            raw = []
        if not isinstance(raw, list):
            raise ValueError("视觉检查返回的 issues 不是数组")
        findings: list[VisionFinding] = []
        for item in raw[:MAX_ISSUES_PER_SLIDE]:
            if not isinstance(item, dict):
                continue
            message = _clean(item.get("message"))
            if not message:
                continue
            findings.append(
                VisionFinding(
                    slide_id=slide.slide_id,
                    severity=_severity(item.get("severity")),
                    category=_category(item.get("category")),
                    message=message,
                    suggestion=_clean(item.get("suggestion"), 240),
                )
            )
        return findings


def _severity(value: object) -> IssueSeverity:
    text = str(value or "").strip().lower()
    return IssueSeverity.INFO if text == "info" else IssueSeverity.WARNING


def _category(value: object) -> QACategory:
    text = str(value or "").strip().lower()
    return QACategory.CONSISTENCY if text == "consistency" else QACategory.LAYOUT


def merge_findings(qa: QAReport | None, findings: Sequence[VisionFinding]) -> QAReport:
    """把视觉检查结果并进现有质检，分配不冲突的问题 ID，且不引入阻塞项。"""
    existing = list(qa.issues) if qa else []
    used = {issue.issue_id for issue in existing}
    next_id = 901
    for finding in findings:
        while f"QA-{next_id:03d}" in used:
            next_id += 1
        existing.append(
            QAIssue(
                issue_id=f"QA-{next_id:03d}",
                slide_id=finding.slide_id,
                category=finding.category,
                severity=IssueSeverity.INFO if finding.severity == IssueSeverity.INFO else IssueSeverity.WARNING,
                message=finding.message,
                suggestion=finding.suggestion,
            )
        )
        used.add(f"QA-{next_id:03d}")
        next_id += 1
    return QAReport(issues=existing)

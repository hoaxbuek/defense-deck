"""讲稿节奏：按演讲备注长度估算口播时长，和大纲计划时长对照。

规则固定、不调用模型：中文按 4 字/秒，英文按 2.5 词/秒，混排分别计算后相加。
估算只用来提示「这页讲不完」或「这页没内容可讲」，不阻塞导出。
"""

from __future__ import annotations

import math
import re

from ...domain.models import DeckSpec, Outline, SlideSpec

# 常规答辩语速，取保守值：中文 240 字/分，英文 150 词/分。
ZH_CHARS_PER_SECOND = 4.0
EN_WORDS_PER_SECOND = 2.5

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_WORD = re.compile(r"[A-Za-z][A-Za-z'’-]*|\d+(?:[.,]\d+)*%?")
_SENTENCE_END = re.compile(r"[。！？!?；;]")

TIGHT_RATIO = 0.9
SPARSE_RATIO = 0.5

TONE_LABELS = {
    "over": "讲不完",
    "tight": "偏紧",
    "sparse": "内容偏少",
    "ok": "合适",
}


def count_units(text: str) -> tuple[int, int]:
    """返回（中文字数，英文词数）。标点不计入，避免把停顿算成内容。"""
    if not text:
        return 0, 0
    return len(_CJK.findall(text)), len(_WORD.findall(text))


def estimate_speech_seconds(text: str) -> float:
    """按语速估算一段备注的口播时长（秒），句末标点每句加 0.4 秒停顿。"""
    zh_chars, words = count_units(text)
    if not zh_chars and not words:
        return 0.0
    pauses = len(_SENTENCE_END.findall(text or "")) * 0.4
    return round(zh_chars / ZH_CHARS_PER_SECOND + words / EN_WORDS_PER_SECOND + pauses, 1)


def _tone(estimated: float, planned: int | None) -> str:
    if planned is None or planned <= 0:
        return "ok" if estimated > 0 else "sparse"
    if estimated > planned:
        return "over"
    if estimated > planned * TIGHT_RATIO:
        return "tight"
    if estimated < planned * SPARSE_RATIO:
        return "sparse"
    return "ok"


def _slide_entry(slide: SlideSpec, planned: int | None, number: int) -> dict:
    notes = slide.speaker_notes or ""
    zh_chars, words = count_units(notes)
    estimated = estimate_speech_seconds(notes)
    return {
        "slide_id": slide.slide_id,
        "number": number,
        "title": slide.title,
        "notes_chars": zh_chars,
        "notes_words": words,
        "estimated_seconds": estimated,
        "planned_seconds": planned,
        "delta_seconds": (None if planned is None else round(estimated - planned, 1)),
        "tone": _tone(estimated, planned),
    }


def pacing_report(deck: DeckSpec, outline: Outline | None = None) -> dict:
    """逐页节奏预估，附全篇合计与超时页数。"""
    planned = {
        slide.slide_id: slide.duration_seconds for slide in (outline.slides if outline else [])
    }
    slides = [
        _slide_entry(slide, planned.get(slide.slide_id), number)
        for number, slide in enumerate(deck.slides, start=1)
    ]
    total_estimated = round(sum(slide["estimated_seconds"] for slide in slides), 1)
    target = outline.target_duration_seconds if outline else None
    over = [slide["slide_id"] for slide in slides if slide["tone"] == "over"]
    tight = [slide["slide_id"] for slide in slides if slide["tone"] == "tight"]
    sparse = [slide["slide_id"] for slide in slides if slide["tone"] == "sparse"]
    planned_total = sum(planned.values()) if planned else None
    return {
        "language": deck.output_language,
        "rate": {
            "zh_chars_per_second": ZH_CHARS_PER_SECOND,
            "en_words_per_second": EN_WORDS_PER_SECOND,
        },
        "total_estimated_seconds": total_estimated,
        "total_planned_seconds": planned_total,
        "target_duration_seconds": target,
        "total_delta_seconds": (
            None if planned_total is None else round(total_estimated - planned_total, 1)
        ),
        "fits_target": bool(target is None or total_estimated <= target),
        "over_slide_ids": over,
        "tight_slide_ids": tight,
        "sparse_slide_ids": sparse,
        "slides": slides,
    }


def suggested_bullet_budget(seconds: int) -> int:
    """按 45 秒一条要点估算一页能讲透的要点条数，供写作侧参考。"""
    if seconds <= 0:
        return 1
    return max(1, min(5, math.ceil(seconds / 45)))

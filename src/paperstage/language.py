"""Language helpers shared by the outline, writing and review stages."""

import re
from typing import Literal

ZH = "zh"
EN = "en"
OutputLanguage = Literal["zh", "en"]


def normalize(language: str | None) -> OutputLanguage:
    value = (language or "").strip().lower()
    return EN if value.startswith("en") else ZH


def is_english(language: str | None) -> bool:
    return normalize(language) == EN


def detect_paper_language(text: str) -> OutputLanguage:
    chinese = sum(1 for _ in re.finditer(r"[\u3400-\u9fff]", text))
    latin = sum(1 for _ in re.finditer(r"[A-Za-z]", text))
    return EN if latin and latin > chinese * 5 else ZH


def require_english_prose(language: str, *texts: str) -> None:
    if is_english(language) and any(
        re.search(r"[\u3400-\u9fff].*[\u3400-\u9fff]", text) and detect_paper_language(text) != EN
        for text in texts
    ):
        raise ValueError("英文项目的生成内容需使用英文")


def english_source_label(label: str | None) -> str | None:
    if label is None:
        return None
    for prefix, name in (("段落 ", "Paragraph "), ("表 ", "Table "), ("图 ", "Figure ")):
        if label.startswith(prefix):
            return name + label[len(prefix):]
    return label


def bullet_limit(language: str | None) -> int:
    """Character budget for one bullet; English text needs more characters than Chinese."""
    return 120 if is_english(language) else 40


_DANGLING_CJK_TAIL = frozenset("较比于以为对和与及在由至到或而的")


def clip_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    clipped = text[:limit - 1]
    if re.search(r"[\u4e00-\u9fff]", text):
        # 中文空格常用来分隔数字与单位，按最后一个空格切会切出「得 27.3…」这类断句。
        clause_pos = max(clipped.rfind(p) for p in ("，", "、", "；"))
        candidate = clipped[:clause_pos] if clause_pos >= int(limit * 0.72) else clipped
        candidate = candidate.rstrip(" ,.;，。；、")
        while candidate and candidate[-1] in _DANGLING_CJK_TAIL:
            candidate = candidate[:-1].rstrip(" ,.;，。；、")
        if not candidate:
            candidate = clipped.rstrip(" ,.;，。；、")
        # 不在英文单词或数字中间切断（如 BLEU 切成 BLE、2.05 切成 2.0）
        while len(candidate) < len(text) and candidate[-1].isascii() and candidate[-1].isalnum() and text[len(candidate)].isascii() and text[len(candidate)].isalnum():
            candidate = candidate[:-1].rstrip(" ,.;，。；、（(")
        while candidate and candidate[-1] in _DANGLING_CJK_TAIL:
            candidate = candidate[:-1].rstrip(" ,.;，。；、（(")
        if not candidate:
            candidate = clipped.rstrip(" ,.;，。；、（(")
        return candidate + "…"
    boundary = clipped.rfind(" ")
    return (clipped[:boundary] if boundary >= limit * 0.65 else clipped).rstrip(" ,.") + "…"


def bullet_rule(language: str | None) -> str:
    if is_english(language):
        return "2-5 bullets, each under 120 characters"
    return "2-5 条要点，每条不超过 40 字"


def notes_rule(language: str | None) -> str:
    if is_english(language):
        return "speaker_notes: 60-120 words"
    return "speaker_notes 写 80-150 字"


def footer_text(slide_id: str, citations: str, language: str | None) -> str:
    if is_english(language):
        text = f"{slide_id} · Paper defense"
        return f"{text} · Source {citations}" if citations else text
    text = f"{slide_id} · 论文答辩"
    return f"{text} · 来源 {citations}" if citations else text


def preparation_label(language: str | None) -> str:
    return "Defense prep: " if is_english(language) else " 预答辩准备："


def examiner_marker(language: str | None) -> str:
    return "Defense focus: " if is_english(language) else "预答辩关注："

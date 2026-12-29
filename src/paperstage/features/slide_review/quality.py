"""成稿质量评审：照抄检测与逐页评分，供自动修订回路使用。

包含两层：
- ``verbatim_overlap``：用字符/词 n-gram 检测要点与论文原文的重合度，
  把"原文摘录"从感觉变成可测量、可阻断修订的指标。
- ``SlideJudge``：按评委视角给每一页打分（证据忠实/叙事/可读性），
  低分页由 ``RevisionLoop`` 自动进入修订队列。离线规则可独立工作，
  在线模型评审失败时自动回退离线评分。
"""

import json
import os
import re
from typing import Protocol

from pydantic import BaseModel, Field

from ...domain.models import DeckSpec, EvidenceIndex, SlideSpec
from ...language import bullet_limit, is_english
from ...llm.chat import ChatClient

DEFAULT_JUDGE_THRESHOLD = 3.5
_CJK_RATIO = 0.3
_CHAR_GRAMS = 12
_WORD_GRAMS = 5
_OVERLAP_LIMIT = 0.6


def _normalize(text: str) -> str:
    return "".join(str(text).split())


def _is_cjk(text: str) -> bool:
    if not text:
        return False
    cjk = sum(1 for char in text if "\u4e00" <= char <= "\u9fff")
    return cjk / len(text) >= _CJK_RATIO


def _grams(text: str) -> set[str]:
    """CJK 用 12 字窗口，拉丁文用 5 词窗口；过短文本无法判定，返回空集。"""
    if not text:
        return set()
    normalized = _normalize(text)
    if _is_cjk(normalized):
        return {normalized[i:i + _CHAR_GRAMS] for i in range(len(normalized) - _CHAR_GRAMS + 1)}
    # 拉丁文必须在原始文本上分词；去空格会把整句粘成一个"词"。
    words = re.findall(r"[A-Za-z0-9]+", str(text).lower())
    return {
        " ".join(words[i:i + _WORD_GRAMS])
        for i in range(len(words) - _WORD_GRAMS + 1)
    }


def overlap_ratio(unit: str, sources: list[str]) -> float:
    """unit 的 n-gram 出现在任一来源中的比例；无法判定时返回 0。"""
    grams = _grams(unit)
    if not grams:
        return 0.0
    combined: set[str] = set()
    for source in sources:
        combined |= _grams(source)
    if not combined:
        return 0.0
    return sum(gram in combined for gram in grams) / len(grams)


def _slide_sources(slide: SlideSpec, evidence: EvidenceIndex) -> list[str]:
    evidence_ids = set(slide.evidence_ids)
    visual = slide.visual
    if visual and visual.evidence_id:
        evidence_ids.add(visual.evidence_id)
    sources: list[str] = []
    for item in evidence.require(sorted(evidence_ids)):
        # 只对比论文原文（quote）与表格单元格；summary 本身是改写产物，不能当原文基准。
        sources.append(item.quote)
        for row in item.table_rows or []:
            sources.extend(cell for cell in row if cell)
    return [source for source in sources if source]


def verbatim_overlap(slide: SlideSpec, evidence: EvidenceIndex) -> tuple[float, list[str]]:
    """返回这一页文字与论文原文的最大重合率和需要改写的提示。"""
    sources = _slide_sources(slide, evidence)
    if not sources:
        return 0.0, []
    worst = 0.0
    messages: list[str] = []
    units = [("核心结论", slide.key_message), *[("要点", bullet) for bullet in slide.bullets]]
    for label, unit in units:
        ratio = overlap_ratio(unit, sources)
        if not _grams(unit):
            continue
        worst = max(worst, ratio)
        if ratio >= _OVERLAP_LIMIT:
            messages.append(
                f"{label}与论文原文重合度过高（约 {ratio:.0%}），请用自己的话改写，保留数值与术语。"
            )
    return worst, messages


class JudgeVerdict(BaseModel):
    slide_id: str
    faithfulness: float = Field(ge=1, le=5)
    narrative: float = Field(ge=1, le=5)
    readability: float = Field(ge=1, le=5)
    messages: list[str] = Field(default_factory=list)

    @property
    def average(self) -> float:
        return (self.faithfulness + self.narrative + self.readability) / 3


class SlideJudge(Protocol):
    def review(self, deck: DeckSpec, evidence: EvidenceIndex) -> list[JudgeVerdict]: ...


class HeuristicSlideJudge:
    """离线评审：用可测信号（照抄、结构、备注充实度）近似评委视角，保证无模型也能产出分数。"""

    def __init__(self, language: str = "zh") -> None:
        self.language = language

    def review(self, deck: DeckSpec, evidence: EvidenceIndex) -> list[JudgeVerdict]:
        return [self.review_slide(slide, evidence) for slide in deck.slides]

    def review_slide(self, slide: SlideSpec, evidence: EvidenceIndex) -> JudgeVerdict:
        messages: list[str] = []
        overlap, overlap_messages = verbatim_overlap(slide, evidence)
        messages.extend(overlap_messages)
        if overlap >= _OVERLAP_LIMIT:
            faithfulness = 2.0
        elif overlap >= _OVERLAP_LIMIT / 2:
            faithfulness = 3.0
        else:
            faithfulness = 5.0

        english = is_english(self.language)
        limit = bullet_limit(self.language)
        bad_count = not 2 <= len(slide.bullets) <= 5
        too_long = any(len(bullet) > limit for bullet in slide.bullets)
        if bad_count:
            messages.append("要点数量不在 2-5 条之间，投影信息量失衡。")
        if too_long:
            messages.append("存在超长要点，请压缩到可投影长度。")
        readability = 5.0 - (1.0 if bad_count else 0.0) - (1.0 if too_long else 0.0)

        min_notes = 80 if english else 40
        notes_short = len(slide.speaker_notes.strip()) < min_notes
        repeats_title = slide.key_message.strip() == slide.title.strip()
        if notes_short:
            messages.append("演讲备注太短，按评委可能的追问补充讲解思路。")
        if repeats_title:
            messages.append("核心结论只是重复标题，请写出本页真正要下的判断。")
        narrative = 5.0 - (1.0 if notes_short else 0.0) - (1.5 if repeats_title else 0.0)
        if overlap >= _OVERLAP_LIMIT:
            # 照抄页面同时压低叙事与可读性，保证均分必然低于修订阈值。
            narrative = min(narrative, 3.0)
            readability = min(readability, 3.0)
        return JudgeVerdict(
            slide_id=slide.slide_id,
            faithfulness=max(1.0, faithfulness),
            narrative=max(1.0, narrative),
            readability=max(1.0, readability),
            messages=messages,
        )


class LLMSlideJudge:
    """用模型按评委视角逐页打分；两次失败或输出缺页时回退离线评分。"""

    def __init__(self, chat: ChatClient, fallback: SlideJudge | None = None, *, language: str = "zh") -> None:
        self.chat = chat
        self.language = language
        self.fallback = fallback or HeuristicSlideJudge(language)
        self.warnings: list[str] = []

    def take_warnings(self) -> list[str]:
        items, self.warnings = self.warnings, []
        return items

    def review(self, deck: DeckSpec, evidence: EvidenceIndex) -> list[JudgeVerdict]:
        system = self._system()
        user = json.dumps(
            {"slides": [self._payload(slide, evidence) for slide in deck.slides]},
            ensure_ascii=False,
        )
        last_error = ""
        for _ in range(2):
            prompt = user if not last_error else f"{user}\n上次输出不合格：{last_error}\n请只输出修正后的 JSON。"
            try:
                data = ChatClient.json_object(self.chat.complete(system, prompt))
                return self._parse(data, deck, evidence)
            except Exception as exc:
                last_error = str(exc) or type(exc).__name__
        self.warnings.append(f"模型评审两次未通过校验，已回退离线评分：{last_error}")
        return self.fallback.review(deck, evidence)

    def _system(self) -> str:
        system = (
            "你是论文答辩评委。对每一页按三个维度打 1-5 分（可用 0.5 步长）："
            "faithfulness=结论是否被给定证据支撑且没有编造；"
            "narrative=是否结论先行、有信息量、用自己的话而不是照抄论文；"
            "readability=要点是否简洁、适合投影。"
            "messages 用一句话写出这一页最该修改的一点；没有明显问题时给 5 分并留空 messages。"
            '只输出 JSON：{"slides":[{"slide_id":"S01","faithfulness":4,'
            '"narrative":3,"readability":4,"messages":["..."]}]}'
        )
        if is_english(self.language):
            system += " Write messages in English."
        return system

    def _payload(self, slide: SlideSpec, evidence: EvidenceIndex) -> dict:
        sources = _slide_sources(slide, evidence)
        return {
            "slide_id": slide.slide_id,
            "title": slide.title,
            "key_message": slide.key_message,
            "bullets": slide.bullets,
            "speaker_notes": slide.speaker_notes[:400],
            "evidence": [source[:300] for source in sources[:4]],
        }

    def _parse(self, data: dict, deck: DeckSpec, evidence: EvidenceIndex) -> list[JudgeVerdict]:
        rows = data.get("slides")
        if not isinstance(rows, list):
            raise ValueError("slides 必须是数组")
        known = {slide.slide_id for slide in deck.slides}
        verdicts: dict[str, JudgeVerdict] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            slide_id = str(row.get("slide_id", "")).strip()
            if slide_id not in known or slide_id in verdicts:
                continue
            scores = {name: self._score(row.get(name)) for name in
                      ("faithfulness", "narrative", "readability")}
            messages = [str(message).strip() for message in row.get("messages", []) or []
                        if str(message).strip()]
            verdicts[slide_id] = JudgeVerdict(slide_id=slide_id, messages=messages, **scores)
        for slide in deck.slides:
            if slide.slide_id not in verdicts:
                verdicts[slide.slide_id] = self.fallback.review_slide(slide, evidence)
        return [verdicts[slide.slide_id] for slide in deck.slides]

    @staticmethod
    def _score(value) -> float:
        try:
            score = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"评审分数不合法：{value!r}") from exc
        if not 1 <= score <= 5:
            raise ValueError(f"评审分数越界：{score}")
        return score


def judge_enabled() -> bool:
    return os.getenv("PAPERSTAGE_SLIDE_JUDGE", "").strip() == "1"


def build_slide_judge(offline: bool = False, *, language: str = "zh") -> SlideJudge | None:
    """返回逐页评审器；未设置 PAPERSTAGE_SLIDE_JUDGE=1 时返回 None，不改变既有修订行为。"""
    if not judge_enabled():
        return None
    if offline or not os.getenv("LLM_API_KEY") or not os.getenv("LLM_MODEL"):
        return HeuristicSlideJudge(language)
    return LLMSlideJudge(ChatClient(), language=language)

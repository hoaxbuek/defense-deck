import json
import os
from typing import Callable


from ...llm.chat import ChatClient
from ..presets import append_prompt_presets, normalize_focus_prompt, normalize_style

from ...language import clip_text, detect_paper_language, is_english, require_english_prose
from ...domain.models import (
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    Outline,
    OutlineSlide,
    SlideLayout,
)

_KIND_PRIORITY = {
    EvidenceKind.CONTRIBUTION: 0,
    EvidenceKind.RESULT: 1,
    EvidenceKind.METHOD: 2,
    EvidenceKind.LIMITATION: 3,
    EvidenceKind.PROBLEM: 4,
    EvidenceKind.FIGURE: 5,
    EvidenceKind.TABLE: 6,
    EvidenceKind.BACKGROUND: 7,
    EvidenceKind.OTHER: 8,
}

_TEMPLATES_ZH = (
    (
        "研究背景与问题",
        "让评委理解研究领域和核心问题",
        (EvidenceKind.BACKGROUND, EvidenceKind.OTHER, EvidenceKind.PROBLEM),
        SlideLayout.BULLETS,
    ),
    (
        "问题与动机",
        "说明现有方法的不足",
        (EvidenceKind.PROBLEM, EvidenceKind.LIMITATION, EvidenceKind.OTHER),
        SlideLayout.BULLETS,
    ),
    (
        "研究目标与贡献",
        "明确论文目标和创新点",
        (EvidenceKind.CONTRIBUTION, EvidenceKind.METHOD, EvidenceKind.RESULT),
        SlideLayout.BULLETS,
    ),
    (
        "方法框架",
        "说明核心方法结构",
        (EvidenceKind.METHOD,),
        SlideLayout.FIGURE,
    ),
    (
        "关键设计",
        "解释关键模块和取舍",
        (EvidenceKind.METHOD, EvidenceKind.CONTRIBUTION, EvidenceKind.OTHER),
        SlideLayout.TWO_COLUMN,
    ),
    (
        "实验设置",
        "说明数据、基线和评价指标",
        (EvidenceKind.METHOD, EvidenceKind.TABLE, EvidenceKind.RESULT),
        SlideLayout.TABLE,
    ),
    (
        "实验结果",
        "展示主要结果和证据",
        (EvidenceKind.RESULT, EvidenceKind.FIGURE, EvidenceKind.TABLE),
        SlideLayout.FIGURE,
    ),
    (
        "局限与结论",
        "说明边界和下一步工作",
        (EvidenceKind.LIMITATION, EvidenceKind.CONTRIBUTION, EvidenceKind.RESULT),
        SlideLayout.SUMMARY,
    ),
)

_TEMPLATES_EN = (
    (
        "Background and Problem",
        "Introduce the research field and the core problem",
        (EvidenceKind.BACKGROUND, EvidenceKind.OTHER, EvidenceKind.PROBLEM),
        SlideLayout.BULLETS,
    ),
    (
        "Problem and Motivation",
        "Explain the gaps in existing approaches",
        (EvidenceKind.PROBLEM, EvidenceKind.LIMITATION, EvidenceKind.OTHER),
        SlideLayout.BULLETS,
    ),
    (
        "Goals and Contributions",
        "State the goals and the main innovations",
        (EvidenceKind.CONTRIBUTION, EvidenceKind.METHOD, EvidenceKind.RESULT),
        SlideLayout.BULLETS,
    ),
    (
        "Method Overview",
        "Explain the structure of the proposed method",
        (EvidenceKind.METHOD,),
        SlideLayout.FIGURE,
    ),
    (
        "Key Design Choices",
        "Explain the key modules and trade-offs",
        (EvidenceKind.METHOD, EvidenceKind.CONTRIBUTION, EvidenceKind.OTHER),
        SlideLayout.TWO_COLUMN,
    ),
    (
        "Experimental Setup",
        "Describe datasets, baselines and metrics",
        (EvidenceKind.METHOD, EvidenceKind.TABLE, EvidenceKind.RESULT),
        SlideLayout.TABLE,
    ),
    (
        "Results",
        "Present the main results and evidence",
        (EvidenceKind.RESULT, EvidenceKind.FIGURE, EvidenceKind.TABLE),
        SlideLayout.FIGURE,
    ),
    (
        "Limitations and Conclusion",
        "Discuss the boundaries and future work",
        (EvidenceKind.LIMITATION, EvidenceKind.CONTRIBUTION, EvidenceKind.RESULT),
        SlideLayout.SUMMARY,
    ),
)


class HeuristicDirector:
    """不调用模型的大纲生成器，保证解析后立刻可演示。"""

    def __init__(self, language: str = "zh") -> None:
        self.language = language
        self.templates = _TEMPLATES_EN if is_english(language) else _TEMPLATES_ZH

    def plan(
        self,
        evidence: EvidenceIndex,
        audience: str,
        duration_seconds: int,
    ) -> Outline:
        if not evidence.items:
            raise ValueError("没有证据，无法生成答辩大纲")
        if duration_seconds < len(self.templates):
            raise ValueError("目标时长太短，无法生成完整大纲")

        source = evidence
        if is_english(self.language):
            english_items = [item for item in evidence.items if detect_paper_language(item.quote) == "en"]
            if english_items:
                source = evidence.model_copy(update={"items": english_items})
        per_slide = duration_seconds // len(self.templates)
        remainder = duration_seconds % len(self.templates)
        used: set[str] = set()
        slides: list[OutlineSlide] = []

        for index, (title, objective, kinds, layout) in enumerate(self.templates):
            items = self._pick(source, kinds, used)
            if index == 6:
                table = next(
                    (item for item in source.by_kind(EvidenceKind.TABLE) if item.table_rows),
                    None,
                )
                if table and table not in items:
                    items = [items[0], table]
            used.update(item.evidence_id for item in items)
            key_message = self._message(items[0], language=self.language)
            slides.append(
                OutlineSlide(
                    slide_id=f"S{index + 1:02d}",
                    title=title,
                    objective=objective,
                    key_message=key_message,
                    evidence_ids=[item.evidence_id for item in items],
                    duration_seconds=per_slide + (1 if index < remainder else 0),
                    layout=layout,
                )
            )

        outline = Outline(
            audience=audience,
            target_duration_seconds=duration_seconds,
            slides=slides,
        )
        outline.validate_evidence(evidence)
        return outline

    @staticmethod
    def _pick(
        evidence: EvidenceIndex,
        kinds: tuple[EvidenceKind, ...],
        used: set[str],
    ) -> list[EvidenceItem]:
        matching = [item for item in evidence.items if item.kind in kinds]
        candidates = [item for item in matching if item.evidence_id not in used]
        if not candidates:
            candidates = matching
        if not candidates:
            candidates = [
                item for item in evidence.items if item.evidence_id not in used
            ]
        if not candidates:
            candidates = evidence.items[:2]
        return candidates[:2]

    @staticmethod
    def _message(item, language: str = "zh") -> str:
        text = item.summary or item.quote
        text = " ".join(text.split())
        return clip_text(text, 155 if is_english(language) else 160)


class OpenAICompatibleDirector:
    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        max_evidence: int = 120,
        complete: Callable[[str, str], str] | None = None,
        language: str = "zh",
        style: str = "academic",
        client: ChatClient | None = None,
        focus_prompt: str | None = None,
    ) -> None:
        self._client = client or ChatClient(
            model=model,
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            complete=complete,
        )
        self.model = self._client.model
        self.api_key = self._client.api_key
        self.base_url = self._client.base_url
        self.timeout = self._client.timeout
        self.max_evidence = max_evidence
        self.language = language
        self.style = normalize_style(style)
        self.focus_prompt = focus_prompt
        self._complete = complete

    def plan(
        self,
        evidence: EvidenceIndex,
        audience: str,
        duration_seconds: int,
    ) -> Outline:
        if not evidence.items:
            raise ValueError("没有证据，无法生成答辩大纲")

        system = (
            "你是论文答辩导演。根据证据索引设计答辩大纲。"
            "只使用给定的 evidence_id，不要编造论文内容。"
            "展示量化结果时，页面标题写明结果主题，并优先引用支撑该结论的原始表格证据。"
            "证据中 has_visual_asset=true 表示该图/表已抽出可直接展示的原图图片；规划 figure 或 table 版式时，"
            "务必把对应原图/原表证据的 evidence_id 放进该页 evidence_ids，不要给 table 版式只配纯文字证据。"
            "输出 6-12 页，每页有明确目标、单句核心结论和合理时长；"
            "所有页面时长总和不能超过目标时长。"
            "页面按答辩叙事顺序排列，证据不足时宁可少讲，不要虚构。"
            "layout 可选 bullets、two_column、figure、table、summary、timeline；"
            "timeline 只用于按时间或阶段展开的页面，例如研究脉络或技术演进。"
            "版式节奏：相邻页面尽量使用不同版式；机制或优缺点对比用 two_column，"
            "研究脉络与阶段演进用 timeline，总结页用 summary，避免整份都是 bullets。"
            "summary 总结页用于收束核心判断与启示，保持 summary 版式，不要重复绑定前文已展示过的整张大表；"
            "只输出 JSON：{\"slides\": [{\"title\": \"...\", "
            "\"objective\": \"...\", \"key_message\": \"...\", "
            "\"evidence_ids\": [\"EV-001\"], \"duration_seconds\": 120, "
            "\"layout\": \"bullets\"}]}。"
        )
        if is_english(self.language):
            system += (
                " Write every title, objective and key_message in English; "
                "keep the JSON keys exactly as specified."
            )
        else:
            system += "标题、目标和核心结论使用简体中文，即使证据来自英文论文。保留证据编号、专有名词与数据。"
        system = append_prompt_presets(
            system,
            stage="outline",
            style=self.style,
            language=self.language,
            focus_prompt=self.focus_prompt,
        )
        user_payload: dict = {
            "audience": audience,
            "duration_seconds": duration_seconds,
            "evidence": self._payload(evidence),
        }
        focus = normalize_focus_prompt(self.focus_prompt)
        if focus:
            user_payload["focus_prompt"] = focus
        user = json.dumps(user_payload, ensure_ascii=False)

        last_error = ""
        for _ in range(2):
            prompt = user
            if last_error:
                prompt += f"\n上次输出不合格：{last_error}\n请只输出修正后的 JSON。"
            try:
                content = (
                    self._complete(system, prompt)
                    if self._complete
                    else self._chat(system, prompt)
                )
                outline = self._parse(content, evidence, audience, duration_seconds)
                for slide in outline.slides:
                    require_english_prose(self.language, slide.title, slide.objective, slide.key_message)
                return outline
            except Exception as exc:
                last_error = str(exc)
        raise ValueError(f"Director 生成大纲失败：{last_error}")

    def _chat(self, system: str, user: str) -> str:
        return self._client.complete(system, user)

    def _payload(self, evidence: EvidenceIndex) -> list[dict]:
        # 按证据类型轮询选样到 max_evidence：防止 method/result 数量多时把 figure/table 完全挤掉。
        by_kind: dict = {}
        for item in evidence.items:
            by_kind.setdefault(item.kind, []).append(item)
        for group in by_kind.values():
            group.sort(key=lambda item: (item.page or 0, item.evidence_id))
        kinds_order = sorted(by_kind, key=lambda kind: _KIND_PRIORITY.get(kind, 99))
        ordered: list = []
        round_index = 0
        while len(ordered) < self.max_evidence:
            added = False
            for kind in kinds_order:
                group = by_kind[kind]
                if round_index < len(group):
                    ordered.append(group[round_index])
                    added = True
                    if len(ordered) >= self.max_evidence:
                        break
            if not added:
                break
            round_index += 1
        return [
            {
                "evidence_id": item.evidence_id,
                "kind": item.kind.value,
                "section": item.section,
                "page": item.page,
                "locator": item.locator,
                "text": (item.summary or item.quote)[:320],
                "citation": item.citation,
                "has_table_data": item.kind == EvidenceKind.TABLE and bool(item.table_rows),
                "has_visual_asset": bool(item.asset_path),
                "figure_label": item.figure_label,
            }
            for item in ordered
        ]

    @staticmethod
    def _json_object(text: str) -> dict:
        return ChatClient.json_object(text)

    def _parse(
        self,
        content: str,
        evidence: EvidenceIndex,
        audience: str,
        duration_seconds: int,
    ) -> Outline:
        data = self._json_object(content)
        raw_slides = data.get("slides")
        if not isinstance(raw_slides, list):
            raise ValueError("slides 必须是数组")
        if not 6 <= len(raw_slides) <= 12:
            raise ValueError("大纲必须包含 6-12 页")

        slides: list[OutlineSlide] = []
        for index, item in enumerate(raw_slides, start=1):
            if not isinstance(item, dict):
                raise ValueError("每一页必须是对象")
            evidence_ids = item.get("evidence_ids", [])
            if not isinstance(evidence_ids, list) or any(
                not isinstance(evidence_id, str) for evidence_id in evidence_ids
            ):
                raise ValueError("evidence_ids 必须是字符串数组")
            duration = item.get("duration_seconds")
            if isinstance(duration, bool) or not isinstance(duration, int):
                raise ValueError("duration_seconds 必须是整数")
            slides.append(
                OutlineSlide(
                    slide_id=f"S{index:02d}",
                    title=str(item.get("title", "")).strip(),
                    objective=str(item.get("objective", "")).strip(),
                    key_message=str(item.get("key_message", "")).strip(),
                    evidence_ids=evidence_ids,
                    duration_seconds=duration,
                    layout=item.get("layout", SlideLayout.BULLETS.value),
                )
            )

        outline = Outline(
            audience=audience,
            target_duration_seconds=duration_seconds,
            slides=slides,
        )
        outline.validate_evidence(evidence)
        return outline


def build_director(
    offline: bool = False,
    language: str = "zh",
    style: str = "academic",
    focus_prompt: str | None = None,
):
    if offline or not os.getenv("LLM_API_KEY") or not os.getenv("LLM_MODEL"):
        return HeuristicDirector(language=language)
    return OpenAICompatibleDirector(language=language, style=style, focus_prompt=focus_prompt)

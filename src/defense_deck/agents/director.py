import json
import os
from typing import Callable

import httpx

from ..llm.env import model_timeout
from ..domain.models import (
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

_TEMPLATES = (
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


class HeuristicDirector:
    """不调用模型的大纲生成器，保证解析后立刻可演示。"""

    def plan(
        self,
        evidence: EvidenceIndex,
        audience: str,
        duration_seconds: int,
    ) -> Outline:
        if not evidence.items:
            raise ValueError("没有证据，无法生成答辩大纲")
        if duration_seconds < len(_TEMPLATES):
            raise ValueError("目标时长太短，无法生成完整大纲")

        per_slide = duration_seconds // len(_TEMPLATES)
        remainder = duration_seconds % len(_TEMPLATES)
        used: set[str] = set()
        slides: list[OutlineSlide] = []

        for index, (title, objective, kinds, layout) in enumerate(_TEMPLATES):
            items = self._pick(evidence, kinds, used)
            used.update(item.evidence_id for item in items)
            key_message = self._message(items[0])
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
    def _message(item) -> str:
        text = item.summary or item.quote
        text = " ".join(text.split())
        return text[:160] + ("…" if len(text) > 160 else "")


class OpenAICompatibleDirector:
    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        max_evidence: int = 120,
        complete: Callable[[str, str], str] | None = None,
    ) -> None:
        self.model = model or os.getenv("LLM_MODEL", "")
        self.api_key = api_key or os.getenv("LLM_API_KEY", "")
        self.base_url = (
            base_url or os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1"
        ).rstrip("/")
        self.timeout = timeout or model_timeout()
        self.max_evidence = max_evidence
        self._complete = complete
        if complete is None:
            if not self.model:
                raise ValueError("缺少 LLM_MODEL")
            if not self.api_key:
                raise ValueError("缺少 LLM_API_KEY")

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
            "输出 6-12 页，每页有明确目标、单句核心结论和合理时长；"
            "所有页面时长总和不能超过目标时长。"
            "页面按答辩叙事顺序排列，证据不足时宁可少讲，不要虚构。"
            "只输出 JSON：{\"slides\": [{\"title\": \"...\", "
            "\"objective\": \"...\", \"key_message\": \"...\", "
            "\"evidence_ids\": [\"EV-001\"], \"duration_seconds\": 120, "
            "\"layout\": \"bullets\"}]}。"
        )
        user = json.dumps(
            {
                "audience": audience,
                "duration_seconds": duration_seconds,
                "evidence": self._payload(evidence),
            },
            ensure_ascii=False,
        )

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
                return self._parse(content, evidence, audience, duration_seconds)
            except Exception as exc:
                last_error = str(exc)
        raise ValueError(f"Director 生成大纲失败：{last_error}")

    def _chat(self, system: str, user: str) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        # 避免系统代理变量干扰本地兼容网关。
        with httpx.Client(trust_env=False, timeout=self.timeout) as client:
            response = client.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
            )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError("模型返回了空内容")
        return content.strip()

    def _payload(self, evidence: EvidenceIndex) -> list[dict]:
        ordered = sorted(
            evidence.items,
            key=lambda item: (
                _KIND_PRIORITY.get(item.kind, 99),
                item.page or 0,
                item.evidence_id,
            ),
        )[: self.max_evidence]
        return [
            {
                "evidence_id": item.evidence_id,
                "kind": item.kind.value,
                "section": item.section,
                "page": item.page,
                "locator": item.locator,
                "text": (item.summary or item.quote)[:320],
                "citation": item.citation,
            }
            for item in ordered
        ]

    @staticmethod
    def _json_object(text: str) -> dict:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError(f"模型没有返回 JSON：{text[:120]}")
        return json.loads(text[start : end + 1])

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


def build_director(offline: bool = False):
    if offline or not os.getenv("LLM_API_KEY") or not os.getenv("LLM_MODEL"):
        return HeuristicDirector()
    return OpenAICompatibleDirector()

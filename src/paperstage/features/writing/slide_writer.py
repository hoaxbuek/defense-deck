import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from pathlib import Path
from typing import Callable


from ...llm.chat import ChatClient
from ...rendering.layouts import layout_id_for
from .image_generator import build_image_generator
from ..presets import append_prompt_presets, normalize_focus_prompt, normalize_style
from ...language import bullet_limit, bullet_rule, clip_text, is_english, notes_rule, require_english_prose
from .slide_agents import (
    evidence_payload_text,
    HeuristicTextAgent,
    parse_timeline,
    SlideAssembler,
    source_labels,
    SpecialistSlideWriter,
    TableSlideAgent,
    TextSlideAgent,
    VisualSlideAgent,
)
from ...domain.models import (
    DesignTokens,
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    LayoutSpec,
    Outline,
    OutlineSlide,
    SlideLayout,
    SlideSpec,
    VisualKind,
    VisualSpec,
)
from .table_reader import TableReader
from ...workflow.metrics import measure_agent


class HeuristicSlideWriter:
    """不调用模型的逐页写手，先保证内容和证据链可跑通。"""

    def __init__(self, language: str = "zh") -> None:
        self.language = language

    def write(
        self,
        outline: Outline,
        evidence: EvidenceIndex,
        design: DesignTokens,
        layouts: list[LayoutSpec],
        asset_dir: Path | None = None,
    ) -> list[SlideSpec]:
        slides: list[SlideSpec] = []
        for item in outline.slides:
            evidence_items = evidence.require(item.evidence_ids)
            layout = (
                SlideLayout.BULLETS
                if item.layout == SlideLayout.TIMELINE
                else item.layout
            )
            slides.append(
                SlideSpec(
                    slide_id=item.slide_id,
                    title=item.title,
                    key_message=item.key_message,
                    bullets=self._bullets(evidence_items, item.key_message, self.language),
                    visual=self._visual(item, evidence_items, self.language),
                    speaker_notes=(
                        f"{item.objective.rstrip('.')}. Focus: {item.key_message}"
                        if is_english(self.language)
                        else f"{item.objective}。讲解重点：{item.key_message}"
                    ),
                    evidence_ids=item.evidence_ids,
                    citation_labels=source_labels(evidence_items, self.language),
                    layout=layout,
                    layout_id=layout_id_for(layout, layouts),
                )
            )
        return slides

    @staticmethod
    def _bullets(items: list[EvidenceItem], fallback: str, language: str = "zh") -> list[str]:
        limit = bullet_limit(language) if is_english(language) else 100
        bullets: list[str] = []
        for item in items:
            text = " ".join((item.summary or item.quote).split())
            if not text or text in bullets:
                continue
            bullets.append(clip_text(text, limit))
            if len(bullets) == 4:
                break
        return bullets or [fallback]

    @staticmethod
    def _visual(
        outline_slide: OutlineSlide,
        items: list[EvidenceItem],
        language: str = "zh",
    ) -> VisualSpec | None:
        if outline_slide.layout == SlideLayout.TABLE:
            table = next(
                (item for item in items if item.kind == EvidenceKind.TABLE),
                None,
            )
            return VisualSpec(
                kind=VisualKind.TABLE,
                description=(table.summary or table.quote) if table else ("Table evidence" if is_english(language) else "表格证据"),
                evidence_id=table.evidence_id if table else None,
                asset_path=table.asset_path if table else None,
                table_rows=table.table_rows if table else None,
                table_header_rows=table.table_header_rows if table else None,
            )
        if outline_slide.layout == SlideLayout.FIGURE:
            figure = next(
                (item for item in items if item.kind == EvidenceKind.FIGURE),
                None,
            )
            result = next(
                (item for item in items if item.kind == EvidenceKind.RESULT),
                None,
            )
            chosen = figure or result or (items[0] if items else None)
            if chosen is None:
                return None
            kind = (
                VisualKind.FIGURE
                if chosen.kind == EvidenceKind.FIGURE
                else VisualKind.CHART
                if chosen.kind == EvidenceKind.RESULT
                else VisualKind.DIAGRAM
            )
            return VisualSpec(
                kind=kind,
                description=chosen.summary or chosen.quote,
                evidence_id=chosen.evidence_id,
                asset_path=chosen.asset_path,
            )
        if outline_slide.layout == SlideLayout.TWO_COLUMN and items:
            chosen = items[0]
            return VisualSpec(
                kind=VisualKind.DIAGRAM,
                description=chosen.summary or chosen.quote,
                evidence_id=chosen.evidence_id,
                asset_path=chosen.asset_path,
            )
        return None

    @staticmethod
    def _citations(items: list[EvidenceItem]) -> list[str]:
        labels: list[str] = []
        for item in items:
            raw = item.citation.replace("，", ",")
            for label in re.split(r",\s*(?![^\[\(]*[\]\)])", raw):
                label = label.strip()
                if label and label not in labels:
                    labels.append(label)
        return labels[:8]


class OpenAICompatibleSlideWriter:
    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        parallel_workers: int = 1,
        complete: Callable[[str, str], str] | None = None,
        language: str = "zh",
        style: str = "academic",
        client: ChatClient | None = None,
        focus_prompt: str | None = None,
    ) -> None:
        if parallel_workers < 1:
            raise ValueError("parallel_workers 至少为 1")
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
        self.parallel_workers = parallel_workers
        self.language = language
        self.style = normalize_style(style)
        self.focus_prompt = focus_prompt
        self._complete = complete

    def write(
        self,
        outline: Outline,
        evidence: EvidenceIndex,
        design: DesignTokens,
        layouts: list[LayoutSpec],
        asset_dir: Path | None = None,
    ) -> list[SlideSpec]:
        if self.parallel_workers > 1:
            return self._write_parallel(outline, evidence, design, layouts)
        allowed_ids = {
            evidence_id
            for slide in outline.slides
            for evidence_id in slide.evidence_ids
        }
        evidence_payload = [
            {
                "evidence_id": item.evidence_id,
                "kind": item.kind.value,
                "section": item.section,
                "text": evidence_payload_text(item),
                "citation": item.citation,
            }
            for item in evidence.items
            if item.evidence_id in allowed_ids
        ]
        if is_english(self.language):
            system = (
                "You write slides for a thesis defense; your reader is the committee. "
                "Decide what the committee should remember from this slide: state the takeaway "
                "as a judgment, never as filler like “the proposed method achieves good results”. "
                "Lead each bullet with its conclusion and support it with data from the evidence, "
                "paraphrased in your own words—never copy long stretches of the source text "
                "(terms, method names and numbers excepted). "
                "Keep the outline slide_id and order; only cite evidence_ids allowed for that slide; "
                "never invent facts. " + bullet_rule(self.language) + "; " + notes_rule(self.language) + ". "
                "visual may be null or use "
                '{"kind":"figure|table|chart|diagram","description":"...","evidence_id":"EV-001"}. '
                "Output JSON only: {\"slides\": [{\"slide_id\": \"S01\", \"title\": \"...\", "
                "\"key_message\": \"...\", \"bullets\": [\"...\"], \"visual\": null, "
                "\"speaker_notes\": \"...\", \"evidence_ids\": [\"EV-001\"]}]}."
            )
        else:
            system = (
                "你是论文答辩单页写手，读者是答辩委员会。根据大纲和证据写每页内容。"
                "先想清楚这一页要让评委记住什么：核心结论直接给判断，"
                "不要写“本文提出了”“实验表明效果良好”这类空话；"
                "每条要点以结论开头，用证据里的数据或事实支撑，并用自己的话改写——"
                "除术语、方法名和数值外，连续表述不得照抄论文原文。"
                "好要点的风格示例（数字仅为格式示例，禁止照抄）："
                "“多粒度索引把召回率从 71% 提到 79%，代价是索引体积增加 18%”；"
                "坏示例：“实验结果表明所提方法取得了较好的效果”。"
                "必须保持大纲的 slide_id 和顺序；只能引用该页 given evidence_ids；"
                "不要编造论文没有的事实。每页 2-5 条要点，每条不超过 40 字；"
                "speaker_notes 写 80-150 字，按“先结论、再证据、最后回应可能的追问”组织；"
                "visual 可以为 null，或使用 "
                '{"kind":"figure|table|chart|diagram","description":"...",'
                '"evidence_id":"EV-001"}。'
                "时间线页（layout 为 timeline）必须额外给出 timeline：2-5 个时间点，按时间先后排列，"
                '每个写成 {"label": "时间或阶段，不超过 40 字", '
                '"text": "这一阶段发生了什么，不超过 120 字"}；时间点只能来自证据。'
                "只输出 JSON：{\"slides\": [{\"slide_id\": \"S01\", "
                "\"title\": \"...\", \"key_message\": \"...\", "
                "\"bullets\": [\"...\"], \"visual\": null, "
                "\"speaker_notes\": \"...\", \"evidence_ids\": [\"EV-001\"]}]}。"
            )
        system = append_prompt_presets(
            system,
            stage="writer",
            style=self.style,
            language=self.language,
            focus_prompt=self.focus_prompt,
        )
        user_payload: dict = {
            "outline": outline.model_dump(mode="json"),
            "design": design.model_dump(mode="json"),
            "evidence": evidence_payload,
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
                return self._parse(content, outline, evidence, layouts)
            except Exception as exc:
                last_error = str(exc)
        raise ValueError(f"SlideWriter 生成失败：{last_error}")

    def _write_parallel(
        self,
        outline: Outline,
        evidence: EvidenceIndex,
        design: DesignTokens,
        layouts: list[LayoutSpec],
    ) -> list[SlideSpec]:
        narrative = [
            {
                "slide_id": slide.slide_id,
                "title": slide.title,
                "objective": slide.objective,
                "key_message": slide.key_message,
            }
            for slide in outline.slides
        ]
        workers = min(self.parallel_workers, len(outline.slides))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                slide.slide_id: pool.submit(
                    copy_context().run, self._write_one,
                    outline,
                    slide,
                    evidence,
                    design,
                    layouts,
                    narrative,
                )
                for slide in outline.slides
            }
            results: dict[str, SlideSpec] = {}
            for slide in outline.slides:
                try:
                    results[slide.slide_id] = futures[slide.slide_id].result()
                except Exception as exc:
                    raise ValueError(
                        f"并行 SlideWriter 在 {slide.slide_id} 失败：{exc}"
                    ) from exc
        return [results[slide.slide_id] for slide in outline.slides]

    def _write_one(
        self,
        outline: Outline,
        outline_slide,
        evidence: EvidenceIndex,
        design: DesignTokens,
        layouts: list[LayoutSpec],
        narrative: list[dict],
    ) -> SlideSpec:
        allowed_items = evidence.require(outline_slide.evidence_ids)
        evidence_payload = [
            {
                "evidence_id": item.evidence_id,
                "kind": item.kind.value,
                "section": item.section,
                "text": evidence_payload_text(item),
                "citation": item.citation,
            }
            for item in allowed_items
        ]
        if is_english(self.language):
            system = (
                "You write one slide of a thesis defense for the committee, from the full outline, "
                "the current slide objective and the given evidence. State the takeaway as a "
                "judgment; lead each bullet with its conclusion, support it with the evidence's "
                "data and paraphrase in your own words—never copy long stretches of the source "
                "text (terms, method names and numbers excepted). Do not repeat other slides "
                "and never invent facts. "
                + bullet_rule(self.language) + "; " + notes_rule(self.language) + ". "
                "visual may be null or use "
                '{"kind":"figure|table|chart|diagram","description":"...","evidence_id":"EV-001"}. '
                "Output JSON only: {\"slide\": {\"slide_id\": \"...\", \"title\": \"...\", "
                "\"key_message\": \"...\", \"bullets\": [\"...\"], \"visual\": null, "
                "\"speaker_notes\": \"...\", \"evidence_ids\": [\"EV-001\"]}}."
            )
        else:
            system = (
                "你是论文答辩单页写手，读者是答辩委员会。根据整份大纲、当前页目标和给定证据，只写当前这一页。"
                "先想清楚这一页要让评委记住什么：核心结论直接给判断，不要写“本文提出了”这类空话；"
                "每条要点以结论开头，用证据里的数据或事实支撑，并用自己的话改写——"
                "除术语、方法名和数值外，连续表述不得照抄论文原文。"
                "好要点的风格示例（数字仅为格式示例，禁止照抄）："
                "“多粒度索引把召回率从 71% 提到 79%，代价是索引体积增加 18%”；"
                "坏示例：“实验结果表明所提方法取得了较好的效果”。"
                "不要重复其他页面的内容，不要编造论文没有的事实。"
                "2-5 条要点，每条不超过 40 字；speaker_notes 写 80-150 字，"
                "按“先结论、再证据、最后回应可能的追问”组织。"
                "visual 可以为 null，或使用 "
                '{"kind":"figure|table|chart|diagram","description":"...",'
                '"evidence_id":"EV-001"}。只输出 JSON：'
                '{"slide": {"slide_id": "...", "title": "...", '
                '"key_message": "...", "bullets": ["..."], "visual": null, '
                '"speaker_notes": "...", "evidence_ids": ["EV-001"]}}。'
            )
        system = append_prompt_presets(
            system,
            stage="writer",
            style=self.style,
            language=self.language,
            focus_prompt=self.focus_prompt,
        )
        user_payload: dict = {
            "narrative": narrative,
            "design": design.model_dump(mode="json"),
            "slide": outline_slide.model_dump(mode="json"),
            "evidence": evidence_payload,
        }
        focus = normalize_focus_prompt(self.focus_prompt)
        if focus:
            user_payload["focus_prompt"] = focus
        user = json.dumps(
            user_payload,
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
                data = self._json_object(content)
                raw = data.get("slide", data)
                one_outline = Outline(
                    audience=outline.audience,
                    target_duration_seconds=outline.target_duration_seconds,
                    slides=[outline_slide],
                )
                parsed = self._parse(
                    json.dumps({"slides": [raw]}, ensure_ascii=False),
                    one_outline,
                    evidence,
                    layouts,
                )
                return parsed[0]
            except Exception as exc:
                last_error = str(exc)
        raise ValueError(
            f"{outline_slide.slide_id} 并行写作失败：{last_error}"
        )

    def _chat(self, system: str, user: str) -> str:
        return self._client.complete(system, user)

    @staticmethod
    def _json_object(text: str) -> dict:
        return ChatClient.json_object(text)

    def _parse(
        self,
        content: str,
        outline: Outline,
        evidence: EvidenceIndex,
        layouts: list[LayoutSpec],
    ) -> list[SlideSpec]:
        data = self._json_object(content)
        raw_slides = data.get("slides")
        if not isinstance(raw_slides, list):
            raise ValueError("slides 必须是数组")
        by_id = {}
        for raw in raw_slides:
            if not isinstance(raw, dict):
                raise ValueError("每一页必须是对象")
            slide_id = raw.get("slide_id")
            if not isinstance(slide_id, str) or not slide_id:
                raise ValueError("每页必须提供 slide_id")
            if slide_id in by_id:
                raise ValueError(f"重复的 slide_id：{slide_id}")
            by_id[slide_id] = raw

        expected_ids = [slide.slide_id for slide in outline.slides]
        if list(by_id) != expected_ids:
            raise ValueError("模型输出必须与大纲页面顺序一致")

        slides: list[SlideSpec] = []
        for outline_slide in outline.slides:
            raw = by_id[outline_slide.slide_id]
            allowed = set(outline_slide.evidence_ids)
            evidence_ids = raw.get("evidence_ids", outline_slide.evidence_ids)
            if not isinstance(evidence_ids, list) or any(
                not isinstance(evidence_id, str) for evidence_id in evidence_ids
            ):
                raise ValueError("evidence_ids 必须是字符串数组")
            if not set(evidence_ids).issubset(allowed):
                raise ValueError(
                    f"{outline_slide.slide_id} 引用了大纲之外的证据"
                )
            evidence_items = evidence.require(evidence_ids)

            bullets = raw.get("bullets")
            if not isinstance(bullets, list) or not 2 <= len(bullets) <= 5:
                raise ValueError("每页必须有 2-5 条要点")
            clean_bullets = [
                str(bullet).strip() for bullet in bullets if str(bullet).strip()
            ]
            if len(clean_bullets) != len(bullets):
                raise ValueError("要点不能为空")
            if any(len(bullet) > bullet_limit(self.language) for bullet in clean_bullets):
                raise ValueError(f"单条要点不能超过 {bullet_limit(self.language)} 字")

            speaker_notes = str(raw.get("speaker_notes", "")).strip()
            if not speaker_notes:
                raise ValueError("speaker_notes 不能为空")

            visual = self._visual(raw.get("visual"), allowed)
            title = str(raw.get("title") or outline_slide.title).strip()
            key_message = str(raw.get("key_message") or outline_slide.key_message).strip()
            require_english_prose(self.language, title, key_message, speaker_notes, *clean_bullets,
                                  visual.description if visual else "")
            visual = self._attach_asset(visual, evidence_items)
            timeline = (
                parse_timeline(raw.get("timeline"))
                if outline_slide.layout == SlideLayout.TIMELINE
                else ()
            )
            layout = outline_slide.layout
            if visual is not None:
                layout = (
                    SlideLayout.TABLE
                    if visual.kind == VisualKind.TABLE
                    else SlideLayout.FIGURE
                )
            if layout == SlideLayout.TIMELINE and not timeline:
                layout = SlideLayout.BULLETS
            slide = SlideSpec(
                slide_id=outline_slide.slide_id,
                title=title,
                key_message=key_message,
                bullets=clean_bullets,
                visual=visual,
                speaker_notes=speaker_notes,
                evidence_ids=evidence_ids,
                citation_labels=source_labels(evidence_items, self.language),
                timeline=timeline,
                layout=layout,
                layout_id=layout_id_for(layout, layouts),
            )
            slides.append(slide)
        return slides

    @staticmethod
    def _asset_number(text: str) -> str | None:
        match = re.search(
            r"(?:figure|fig\.?|table|图|表)\s*(\d+)",
            text,
            re.I,
        )
        return match.group(1) if match else None

    @classmethod
    def _attach_asset(
        cls,
        visual: VisualSpec | None,
        items: list[EvidenceItem],
    ) -> VisualSpec | None:
        if visual is None:
            return None
        if visual.evidence_id:
            source = next(
                (
                    item
                    for item in items
                    if item.evidence_id == visual.evidence_id
                ),
                None,
            )
            if source and (source.asset_path or (visual.kind == VisualKind.TABLE and source.table_rows)):
                return visual.model_copy(
                    update={
                        "asset_path": visual.asset_path or source.asset_path,
                        "table_rows": visual.table_rows or source.table_rows,
                        "table_header_rows": source.table_header_rows if not visual.table_rows else visual.table_header_rows,
                    }
                )
        if visual.asset_path and (
            visual.kind != VisualKind.TABLE or visual.table_rows
        ):
            return visual
        number = cls._asset_number(visual.description)
        if not number:
            return visual
        for item in items:
            if not item.asset_path:
                continue
            if visual.kind == VisualKind.TABLE and item.kind != EvidenceKind.TABLE:
                continue
            if visual.kind != VisualKind.TABLE and item.kind != EvidenceKind.FIGURE:
                continue
            if cls._asset_number(item.figure_label or item.summary) == number:
                return visual.model_copy(
                    update={
                        "asset_path": visual.asset_path or item.asset_path,
                        "evidence_id": item.evidence_id,
                        "table_rows": visual.table_rows or item.table_rows,
                        "table_header_rows": item.table_header_rows if not visual.table_rows else visual.table_header_rows,
                    }
                )
        return visual

    @staticmethod
    def _visual(raw, allowed: set[str]) -> VisualSpec | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ValueError("visual 必须是对象或 null")
        kind = raw.get("kind")
        if kind not in {item.value for item in VisualKind}:
            raise ValueError("visual.kind 不合法")
        description = str(raw.get("description", "")).strip()
        if not description:
            raise ValueError("visual.description 不能为空")
        evidence_id = raw.get("evidence_id")
        if evidence_id is not None and evidence_id not in allowed:
            raise ValueError("visual 引用了大纲之外的证据")
        return VisualSpec(
            kind=kind,
            description=description,
            evidence_id=evidence_id,
        )


def writing_slides(
    writer: SpecialistSlideWriter | HeuristicSlideWriter | OpenAICompatibleSlideWriter,
    outline: Outline,
    evidence: EvidenceIndex,
    design: DesignTokens,
    layouts: list[LayoutSpec],
    asset_dir: Path | None = None,
):
    """Keep specialist checkpoints until the caller has saved the assembled deck."""
    if isinstance(writer, SpecialistSlideWriter):
        return writer.writing(outline, evidence, design, layouts, asset_dir=asset_dir)
    return nullcontext(measure_agent("writer", writer.write, outline, evidence, design, layouts, asset_dir=asset_dir))


def build_specialist_slide_writer(
    offline: bool = False,
    parallel_workers: int = 3,
    generate_images: bool = False,
    *,
    checkpoint_path: Path | None = None,
    language: str = "zh",
    style: str = "academic",
    focus_prompt: str | None = None,
    table_ocr: bool = False,
):
    if offline or not os.getenv("LLM_API_KEY") or not os.getenv("LLM_MODEL"):
        return SpecialistSlideWriter(
            HeuristicTextAgent(language=language),
            VisualSlideAgent(language=language),
            TableSlideAgent(language=language),
            parallel_workers=parallel_workers,
            checkpoint_path=checkpoint_path,
        )
    image_generator = build_image_generator() if generate_images else None
    if generate_images and image_generator is None:
        raise ValueError("启用生图需要配置 IMAGE_MODEL")
    chat = ChatClient()
    return SpecialistSlideWriter(
        TextSlideAgent(chat, language=language, style=style, focus_prompt=focus_prompt),
        VisualSlideAgent(
            chat,
            image_generator=image_generator,
            generate_images=generate_images,
            language=language,
        ),
        TableSlideAgent(TableReader() if table_ocr else None, language=language),
        parallel_workers=parallel_workers,
        checkpoint_path=checkpoint_path,
    )


def build_slide_writer(
    offline: bool = False,
    parallel_workers: int = 1,
    specialists: bool = False,
    generate_images: bool = False,
    *,
    checkpoint_path: Path | None = None,
    language: str = "zh",
    style: str = "academic",
    focus_prompt: str | None = None,
    table_ocr: bool = False,
):
    if specialists:
        return build_specialist_slide_writer(
            offline,
            parallel_workers,
            generate_images,
            checkpoint_path=checkpoint_path,
            language=language,
            style=style,
            focus_prompt=focus_prompt,
            table_ocr=table_ocr,
        )
    if offline or not os.getenv("LLM_API_KEY") or not os.getenv("LLM_MODEL"):
        return HeuristicSlideWriter(language=language)
    return OpenAICompatibleSlideWriter(
        parallel_workers=parallel_workers,
        language=language,
        style=style,
        focus_prompt=focus_prompt,
    )

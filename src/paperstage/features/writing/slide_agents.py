import re
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import dataclass
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from ...llm.chat import ChatClient
from ...language import bullet_limit, bullet_rule, clip_text, english_source_label, is_english, notes_rule, require_english_prose
from ...domain.results import format_result_statement
from ...rendering.charts import NativeChartPlanner
from ...rendering.layouts import layout_id_for
from .image_generator import ImageGenerator, diagram_prompt
from ...domain.models import (
    DesignTokens,
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    LayoutSpec,
    Outline,
    OutlineSlide,
    ResultClaim,
    ResultFact,
    ResultTable,
    SlideLayout,
    TimelinePoint,
    SlideSpec,
    VisualKind,
    VisualSpec,
)
from .table_reader import TableReader
from .checkpoint import WritingCheckpoint
from ..presets import append_prompt_presets, append_visual_description_preset, normalize_focus_prompt, normalize_style
from ...workflow.metrics import measure_agent


@dataclass(frozen=True)
class TextResult:
    slide_id: str
    title: str
    key_message: str
    bullets: list[str]
    speaker_notes: str
    evidence_ids: list[str]
    claims: tuple[ResultClaim, ...] = ()
    timeline: tuple[TimelinePoint, ...] = ()


def parse_timeline(raw) -> tuple[TimelinePoint, ...]:
    """解析模型给出的时间线；格式不合法时返回空元组，由调用方降级成要点页。"""
    if not isinstance(raw, list) or not 2 <= len(raw) <= 5:
        return ()
    points = []
    for item in raw:
        if not isinstance(item, dict):
            return ()
        label = str(item.get("label", "")).strip()
        content = str(item.get("text", "")).strip()
        if not label or not content:
            return ()
        points.append(TimelinePoint(label=label[:40], text=content[:120]))
    return tuple(points)


@dataclass(frozen=True)
class VisualResult:
    slide_id: str
    visual: VisualSpec | None


@dataclass(frozen=True)
class TableResult:
    slide_id: str
    evidence_id: str
    description: str
    asset_path: str | None
    rows: list[list[str]]
    result_table: ResultTable | None = None
    header_depth: int | None = None
    warning: str | None = None


_ROLE_RESULT_TYPES = {
    "text": TypeAdapter(TextResult),
    "visual": TypeAdapter(VisualResult),
    "table": TypeAdapter(TableResult | None),
}

DEFAULT_EVIDENCE_CHARS = 720
_EVIDENCE_CHAR_LIMITS = {EvidenceKind.RESULT: 1200, EvidenceKind.TABLE: 1200}


def evidence_payload_text(item: EvidenceItem, default_limit: int = DEFAULT_EVIDENCE_CHARS) -> str:
    """证据文本按类别放宽截断：结果与表格数据是论证核心，不与叙述文本同限。"""
    limit = _EVIDENCE_CHAR_LIMITS.get(item.kind, default_limit)
    return (item.summary or item.quote)[:limit]


class TextSlideAgent:
    def __init__(
        self,
        chat: ChatClient,
        language: str = "zh",
        *,
        style: str = "academic",
        focus_prompt: str | None = None,
    ) -> None:
        self.chat = chat
        self.language = language
        self.style = normalize_style(style)
        self.focus_prompt = focus_prompt

    def plan(
        self,
        outline: Outline,
        slide: OutlineSlide,
        evidence: EvidenceIndex,
        design: DesignTokens,
        narrative: list[dict],
        result_table: ResultTable | None = None,
    ) -> TextResult:
        if result_table is not None:
            return self._plan_result(slide, result_table)
        allowed_items = evidence.require(slide.evidence_ids)
        payload = [
            {
                "evidence_id": item.evidence_id,
                "kind": item.kind.value,
                "section": item.section,
                "text": evidence_payload_text(item),
                "citation": item.citation,
            }
            for item in allowed_items
        ]
        system = (
            "你是论文答辩的 Slide Text Agent，读者是答辩委员会。"
            "标题沿用大纲当前页的 title，不要改写；根据整份叙事摘要、"
            "当前页目标和证据写核心结论、要点和演讲备注。"
            "先想清楚这一页要让评委记住什么：核心结论直接给判断，"
            "不要写“本文提出了”“实验表明效果良好”这类空话；"
            "每条要点以结论开头，用证据里的数据或事实支撑，并用自己的话改写——"
            "除术语、方法名和数值外，连续表述不得照抄论文原文。"
            "好要点的风格示例（数字仅为格式示例，禁止照抄）："
            "“多粒度索引把召回率从 71% 提到 79%，代价是索引体积增加 18%”；"
            "坏示例：“实验结果表明所提方法取得了较好的效果”。"
            "不要生成视觉对象，不要编造论文没有的事实。"
            "引用分组实验表格（如按训练设置、数据规模或超参分组的表格）时，必须写明对应分组前提，"
            "不得省略分组条件直接宣称“超越所有先前方法”或普遍最优。"
            f"{bullet_rule(self.language)}. {notes_rule(self.language)}."
            "只输出 JSON："
            '{"slide": {"slide_id": "...", "title": "...", '
            '"key_message": "...", "bullets": ["..."], '
            '"speaker_notes": "...", "evidence_ids": ["EV-001"]}}。'
        )
        if is_english(self.language):
            system += (
                " Write every key_message, bullet and speaker_notes in English, never in Chinese"
                " (method names, terms and numbers keep their original form). Ignore the language"
                " of these instructions and the Chinese examples above; output only English prose. "
                "Lead each bullet with its takeaway, support it with the evidence's data, and paraphrase"
                " in your own words—never copy long stretches of the source text."
                " When citing grouped experiment tables (settings, data-size or hyperparameter groups), "
                "state the group premise and never omit it to claim beating all prior methods overall."
            )
        else:
            system += "核心结论、要点和演讲备注使用简体中文，保留原文中的术语和数据。"
        if slide.layout == SlideLayout.TIMELINE:
            system += (
                " 当前页是时间线页：必须额外给出 timeline（2-5 个时间点，按时间先后排列），"
                '每个时间点写成 {"label": "时间或阶段，不超过 40 字", '
                '"text": "这一阶段发生了什么，不超过 120 字"}；'
                "时间点只能来自给定证据，不得编造年份或阶段。"
            )
        system = append_prompt_presets(
            system,
            stage="writer",
            style=self.style,
            language=self.language,
            focus_prompt=self.focus_prompt,
        )
        user = {
            "narrative": narrative,
            "design": design.model_dump(mode="json"),
            "slide": slide.model_dump(mode="json"),
            "evidence": payload,
        }
        focus = normalize_focus_prompt(self.focus_prompt)
        if focus:
            user["focus_prompt"] = focus
        base_user = _json(user)
        last_error = ""
        for _ in range(2):
            prompt = base_user if not last_error else f"{base_user}\n上次输出不合格：{last_error}\n请只输出修正后的 JSON。"
            try:
                content = self.chat.complete(system, prompt)
                return self._parse(content, slide, allowed_items, self.language)
            except Exception as exc:
                last_error = str(exc)
        raise ValueError(f"{slide.slide_id} TextAgent 失败：{last_error}")

    def _plan_result(self, slide: OutlineSlide, result: ResultTable) -> TextResult:
        system = (
            "你是 Slide Text Agent。根据页面任务与结果表选出最相关的事实。"
            "只输出 JSON。格式为 "
            '{"claims":[{"fact_id":"给定ID","compare_to":"可选的第二个给定ID"}],'
            '"commentary":"可选的一句解读"}。'
            "返回 1-3 条。比较时选择同一列、同一数据集、同一单位的不同方法。"
            "若两项来自不同数据集，分别陈述各自的事实。"
            "指标和数字由程序填写。解读只说明比较的意义，不写新数字、排名、因果或优劣结论。"
        )
        if is_english(self.language):
            system += " Write the optional commentary in English."
        else:
            system += "解读使用简体中文。"
        payload = {
            "slide": slide.model_dump(mode="json"),
            "result_table": result.model_dump(mode="json"),
        }
        last_error = ""
        for _ in range(2):
            attempt_payload = dict(payload)
            if last_error:
                # 错误原因放进 JSON 字段，保持 user 整体仍是合法 JSON（外部 mock/网关按 JSON 解析不会炸）。
                attempt_payload["previous_error"] = last_error
            try:
                raw = ChatClient.json_object(self.chat.complete(system, _json(attempt_payload)))
                claims = raw.get("claims")
                commentary = raw.get("commentary", "")
                if not isinstance(claims, list) or not 1 <= len(claims) <= 3:
                    raise ValueError("结果页需要 1-3 条事实")
                if not isinstance(commentary, str) or re.search(
                    r"\d|[%％]|百分之|[零一二三四五六七八九十百千]+(?:倍|个百分点)",
                    commentary,
                ):
                    raise ValueError("结果页解读不能填写数字")
                selected = tuple(ResultClaim.model_validate(claim) for claim in claims)
                require_english_prose(self.language, commentary)
                return _result_text(slide, result, selected, clip_text(commentary.strip(), 120), language=self.language)
            except Exception as exc:
                last_error = str(exc)
                continue
        return _result_text(slide, result, language=self.language)

    @staticmethod
    def _parse(
        content: str,
        slide: OutlineSlide,
        allowed_items: list[EvidenceItem],
        language: str = "zh",
    ) -> TextResult:
        data = ChatClient.json_object(content)
        raw = data.get("slide", data)
        if not isinstance(raw, dict):
            raise ValueError("TextAgent 返回值必须是对象")
        allowed_ids = {item.evidence_id for item in allowed_items}
        evidence_ids = raw.get("evidence_ids", slide.evidence_ids)
        if not isinstance(evidence_ids, list) or any(
            not isinstance(evidence_id, str) for evidence_id in evidence_ids
        ):
            raise ValueError("evidence_ids 必须是字符串数组")
        if not set(evidence_ids).issubset(allowed_ids):
            raise ValueError("TextAgent 引用了当前页不允许的证据")
        bullets = raw.get("bullets")
        if not isinstance(bullets, list) or not 2 <= len(bullets) <= 5:
            raise ValueError("TextAgent 必须返回 2-5 条要点")
        clean_bullets = []
        for bullet in bullets:
            text = str(bullet).strip()
            if not text:
                raise ValueError("TextAgent 要点不能为空")
            clean_bullets.append(clip_text(text, bullet_limit(language)))
        speaker_notes = str(raw.get("speaker_notes", "")).strip()
        if not speaker_notes:
            raise ValueError("speaker_notes 不能为空")
        key_message = str(raw.get("key_message") or slide.key_message).strip()
        require_english_prose(language, key_message, speaker_notes, *clean_bullets)
        timeline = (
            parse_timeline(raw.get("timeline"))
            if slide.layout == SlideLayout.TIMELINE
            else ()
        )
        return TextResult(
            slide_id=slide.slide_id,
            title=str(raw.get("title") or slide.title).strip(),
            key_message=key_message,
            bullets=clean_bullets,
            speaker_notes=speaker_notes,
            evidence_ids=evidence_ids,
            timeline=timeline,
        )


class HeuristicTextAgent:
    language = "zh"

    def __init__(self, language: str = "zh") -> None:
        self.language = language

    def plan(
        self,
        outline: Outline,
        slide: OutlineSlide,
        evidence: EvidenceIndex,
        design: DesignTokens,
        narrative: list[dict],
        result_table: ResultTable | None = None,
    ) -> TextResult:
        if result_table is not None:
            return _result_text(slide, result_table, language=self.language)
        items = evidence.require(slide.evidence_ids)
        bullets = []
        for item in items:
            text = " ".join((item.summary or item.quote).split())
            if text and text not in bullets:
                bullets.append(clip_text(text, bullet_limit(self.language) if is_english(self.language) else 100))
            if len(bullets) == 4:
                break
        return TextResult(
            slide_id=slide.slide_id,
            title=slide.title,
            key_message=slide.key_message,
            bullets=bullets or [slide.key_message],
            speaker_notes=(f"{slide.objective.rstrip('.')}. Focus: {slide.key_message}"
                           if is_english(self.language) else f"{slide.objective}。讲解重点：{slide.key_message}"),
            evidence_ids=slide.evidence_ids,
        )


class VisualSlideAgent:
    def __init__(
        self,
        chat: ChatClient | None = None,
        image_generator: ImageGenerator | None = None,
        generate_images: bool = False,
        language: str = "zh",
    ) -> None:
        self.chat = chat
        self.image_generator = image_generator
        self.generate_images = generate_images
        self.language = language

    def plan(
        self,
        slide: OutlineSlide,
        evidence: EvidenceIndex,
        design: DesignTokens,
        asset_dir: Path | None = None,
    ) -> VisualResult:
        items = evidence.require(slide.evidence_ids)
        figure = next(
            (
                item
                for item in items
                if item.kind == EvidenceKind.FIGURE and item.asset_path
            ),
            None,
        )
        if figure:
            return VisualResult(
                slide.slide_id,
                VisualSpec(
                    kind=VisualKind.FIGURE,
                    description=figure.summary or figure.quote,
                    evidence_id=figure.evidence_id,
                    asset_path=figure.asset_path,
                ),
            )
        if self.chat is None:
            return VisualResult(slide.slide_id, None)
        system = (
            "你是 Slide Visual Agent，只负责当前页的视觉建议。"
            "根据证据选择 figure/chart/diagram 或返回 null。"
            "chart 表示数据图表，diagram 表示概念示意图；只有 diagram 允许生图。"
            "只能引用给定 evidence_id；不要写正文。"
            '只输出 JSON：{"visual": {"kind": "figure|chart|diagram", '
            '"description": "...", "evidence_id": "EV-001"}} 或 {"visual": null}。'
        )
        if is_english(self.language):
            system += " Write the visual description in English."
        system = append_visual_description_preset(system, language=self.language)
        user = {
            "slide": slide.model_dump(mode="json"),
            "evidence": [
                {
                    "evidence_id": item.evidence_id,
                    "kind": item.kind.value,
                    "text": evidence_payload_text(item),
                }
                for item in items
            ],
            "design": design.model_dump(mode="json"),
        }
        base_user = _json(user)
        last_error = ""
        for _ in range(2):
            prompt = base_user if not last_error else f"{base_user}\n上次输出不合格：{last_error}\n请只输出修正后的 JSON。"
            try:
                content = self.chat.complete(system, prompt)
                data = ChatClient.json_object(content)
                raw = data.get("visual")
                if raw is None:
                    return VisualResult(slide.slide_id, None)
                if not isinstance(raw, dict):
                    raise ValueError("visual 必须是对象或 null")
                kind = raw.get("kind")
                if kind not in {
                    VisualKind.FIGURE.value,
                    VisualKind.CHART.value,
                    VisualKind.DIAGRAM.value,
                }:
                    raise ValueError("visual.kind 不合法")
                evidence_id = raw.get("evidence_id")
                if evidence_id not in {item.evidence_id for item in items}:
                    raise ValueError("VisualAgent 引用了当前页之外的证据")
                description = str(raw.get("description", "")).strip()
                if not description:
                    raise ValueError("visual.description 不能为空")
                require_english_prose(self.language, description)
                source_item = next(item for item in items if item.evidence_id == evidence_id)
                if kind == VisualKind.FIGURE.value:
                    figure_item = (
                        source_item if source_item.asset_path
                        else next((item for item in items if item.asset_path), None)
                    )
                    if figure_item is None:
                        # 模型点了 figure 但本页证据没有任何原图，退回文字要点而不是留空占位框。
                        return VisualResult(slide.slide_id, None)
                    return VisualResult(
                        slide.slide_id,
                        VisualSpec(
                            kind=VisualKind.FIGURE,
                            description=description,
                            evidence_id=figure_item.evidence_id,
                            asset_path=figure_item.asset_path,
                        ),
                    )
                if kind == VisualKind.CHART.value:
                    table_item = (
                        source_item if source_item.table_rows
                        else next((item for item in items if item.table_rows), None)
                    )
                    chart = (
                        NativeChartPlanner.plan(
                            slide.title, table_item.table_rows, table_item.evidence_id,
                            header_depth=table_item.table_header_rows, language=self.language,
                            require_result_page=False,
                        )
                        if table_item is not None else None
                    )
                    if chart is not None:
                        return VisualResult(
                            slide.slide_id,
                            VisualSpec(
                                kind=VisualKind.CHART,
                                description=description,
                                evidence_id=table_item.evidence_id,
                                table_rows=table_item.table_rows,
                                table_header_rows=table_item.table_header_rows,
                                chart=chart,
                            ),
                        )
                visual = VisualSpec(
                    kind=kind,
                    description=description,
                    evidence_id=evidence_id,
                )
                return VisualResult(
                    slide.slide_id,
                    self._generate_image(slide, visual, asset_dir),
                )
            except Exception as exc:
                last_error = str(exc)
        raise ValueError(f"{slide.slide_id} VisualAgent 失败：{last_error}")

    def _generate_image(
        self,
        slide: OutlineSlide,
        visual: VisualSpec,
        asset_dir: Path | None,
    ) -> VisualSpec:
        if (
            not self.generate_images
            or self.image_generator is None
            or asset_dir is None
            or visual.kind != VisualKind.DIAGRAM
        ):
            return visual
        path = Path(asset_dir) / "generated" / f"{slide.slide_id}.png"
        generated = self.image_generator.generate(diagram_prompt(), path)
        return visual.model_copy(update={"asset_path": str(generated)})


class TableSlideAgent:
    def __init__(self, reader: TableReader | None = None, language: str = "zh") -> None:
        self.reader = reader
        self.language = language

    def plan(self, slide: OutlineSlide, evidence: EvidenceIndex) -> TableResult | None:
        items = evidence.require(slide.evidence_ids)
        table = next(
            (
                item
                for item in items
                if item.kind == EvidenceKind.TABLE and (item.table_rows or item.asset_path)
            ),
            None,
        )
        if table is None:
            return None
        rows = table.table_rows
        if not rows and self.reader is not None and table.asset_path:
            try:
                rows = self.reader.read(table.asset_path)
            except (ValueError, OSError) as exc:
                warning = (
                    f"Editable table transcription failed; the original table image is preserved. {exc}"
                    if is_english(self.language)
                    else f"可编辑表格转录失败，已保留原表图片。{exc}"
                )
                return TableResult(
                    slide_id=slide.slide_id,
                    evidence_id=table.evidence_id,
                    description=table.summary or table.quote,
                    asset_path=table.asset_path,
                    rows=[],
                    header_depth=table.table_header_rows,
                    warning=warning,
                )
        if not rows:
            if table.asset_path:
                # 未开启表格 OCR 时直接用论文原表截图，不调用视觉模型也不往备注写转录失败告警。
                return TableResult(
                    slide_id=slide.slide_id,
                    evidence_id=table.evidence_id,
                    description=table.summary or table.quote,
                    asset_path=table.asset_path,
                    rows=[],
                    header_depth=table.table_header_rows,
                )
            return None
        return self.from_rows(slide, table, rows, language=self.language)

    @staticmethod
    def from_rows(slide: OutlineSlide, table: EvidenceItem, rows: list[list[str]], *, language: str = "zh") -> TableResult:
        return TableResult(
            slide_id=slide.slide_id,
            evidence_id=table.evidence_id,
            description=table.summary or table.quote,
            asset_path=table.asset_path,
            rows=rows,
            header_depth=table.table_header_rows,
            result_table=NativeChartPlanner.extract(
                slide.title, rows, table.evidence_id,
                page=table.page,
                table_label=english_source_label(table.figure_label) if is_english(language) else table.figure_label,
                locator=table.locator,
                header_depth=table.table_header_rows,
                language=language,
            ),
        )


def visual_is_renderable(visual: VisualSpec | None) -> bool:
    return bool(visual and (visual.chart or visual.table_rows or visual.asset_path))


def source_labels(items: list[EvidenceItem], language: str = "zh") -> list[str]:
    """页脚出处标签：标出内容出自本论文的哪张图/表/页，而不是正文里引用他人文献的编号角标。"""
    english = is_english(language)
    labels: list[str] = []
    for item in items:
        raw = item.figure_label or item.locator or (f"p.{item.page}" if item.page else item.evidence_id)
        label = str(english_source_label(raw) if english else raw).strip()
        if label and label not in labels:
            labels.append(label)
    return labels[:4]


class SlideAssembler:
    @staticmethod
    def assemble(
        slide: OutlineSlide,
        evidence: EvidenceIndex,
        text: TextResult,
        visual: VisualResult | None,
        table: TableResult | None,
        layouts: list[LayoutSpec],
        *,
        language: str = "zh",
        used_table_evidence_ids: set[str] | None = None,
    ) -> SlideSpec:
        evidence_ids = list(text.evidence_ids)
        visual_spec = None
        layout = slide.layout
        speaker_notes = text.speaker_notes
        if text.claims and not (table and table.result_table):
            raise ValueError(f"{slide.slide_id} 缺少已引用的结果表")
        used_tables = used_table_evidence_ids or set()
        skip_table = table is not None and (
            slide.layout == SlideLayout.SUMMARY
            or (table.evidence_id in used_tables and not text.claims)
        )
        bind_table = None if skip_table else table
        if slide.layout == SlideLayout.SUMMARY and table and table.result_table:
            # 总结页即便有结果论断也照常校验数值来源，但不把表格画上去。
            for claim in text.claims:
                table.result_table.resolve(claim)
        if bind_table and not bind_table.rows:
            if table.asset_path:
                visual_spec = VisualSpec(
                    kind=VisualKind.FIGURE,
                    description=table.description,
                    evidence_id=table.evidence_id,
                    asset_path=table.asset_path,
                )
                layout = SlideLayout.FIGURE
                if table.evidence_id not in evidence_ids:
                    evidence_ids.append(table.evidence_id)
            if table.warning:
                speaker_notes = f"{speaker_notes}\n\n{table.warning}"
        elif bind_table:
            table = bind_table
            result = table.result_table
            if result:
                if (
                    table.slide_id != slide.slide_id
                    or result.evidence_id != table.evidence_id
                    or result.evidence_id not in slide.evidence_ids
                ):
                    raise ValueError(f"{slide.slide_id} 的结果表必须来自当前页证据")
                for claim in text.claims:
                    result.resolve(claim)
                if table.evidence_id not in evidence_ids:
                    evidence_ids.append(table.evidence_id)
            chart = NativeChartPlanner.from_result(result) if result else NativeChartPlanner.plan(
                slide.title, table.rows, table.evidence_id, header_depth=table.header_depth, language=language,
            )
            if chart:
                visual_spec = VisualSpec(
                    kind=VisualKind.CHART,
                    description=table.description,
                    evidence_id=table.evidence_id,
                    table_rows=table.rows,
                    table_header_rows=table.header_depth,
                    chart=chart,
                    result_table=result,
                )
                layout = SlideLayout.FIGURE
            else:
                visual_spec = VisualSpec(
                    kind=VisualKind.TABLE,
                    description=table.description,
                    evidence_id=table.evidence_id,
                    asset_path=table.asset_path,
                    table_rows=table.rows,
                    table_header_rows=table.header_depth,
                )
                layout = SlideLayout.TABLE
        elif visual and visual.visual and slide.layout != SlideLayout.SUMMARY:
            visual_spec = visual.visual
            if visual_is_renderable(visual_spec):
                layout = SlideLayout.FIGURE
        if visual_spec and visual_spec.kind == VisualKind.DIAGRAM:
            visual_spec = visual_spec.model_copy(
                update={"description": _shorten_caption(visual_spec.description)}
            )
        if layout == SlideLayout.TIMELINE and not text.timeline:
            layout = SlideLayout.BULLETS
        if layout in (SlideLayout.FIGURE, SlideLayout.TABLE) and not visual_is_renderable(visual_spec):
            layout = SlideLayout.BULLETS
        return SlideSpec(
            slide_id=slide.slide_id,
            title=slide.title,
            key_message=text.key_message,
            bullets=text.bullets,
            visual=visual_spec,
            speaker_notes=speaker_notes,
            evidence_ids=evidence_ids,
            citation_labels=source_labels(evidence.require(evidence_ids), language),
            result_claims=text.claims,
            timeline=text.timeline,
            layout=layout,
            layout_id=layout_id_for(layout, layouts),
        )


class SpecialistSlideWriter:
    def __init__(
        self,
        text_agent: TextSlideAgent | HeuristicTextAgent,
        visual_agent: VisualSlideAgent,
        table_agent: TableSlideAgent,
        parallel_workers: int = 3,
        *,
        checkpoint_path: Path | None = None,
    ) -> None:
        if parallel_workers < 1:
            raise ValueError("parallel_workers 至少为 1")
        self.text_agent = text_agent
        self.visual_agent = visual_agent
        self.table_agent = table_agent
        self.parallel_workers = parallel_workers
        self.checkpoint_path = checkpoint_path
        self.language = getattr(table_agent, "language", "zh")

    def write(
        self,
        outline: Outline,
        evidence: EvidenceIndex,
        design: DesignTokens,
        layouts: list[LayoutSpec],
        asset_dir: Path | None = None,
    ) -> list[SlideSpec]:
        with self.writing(outline, evidence, design, layouts, asset_dir) as slides:
            return slides

    @contextmanager
    def writing(
        self,
        outline: Outline,
        evidence: EvidenceIndex,
        design: DesignTokens,
        layouts: list[LayoutSpec],
        asset_dir: Path | None = None,
    ) -> Iterator[list[SlideSpec]]:
        if not outline.slides:
            yield []
            return
        checkpoint = self._checkpoint(outline, evidence, design, asset_dir)
        with checkpoint.lock() if checkpoint else nullcontext():
            if checkpoint:
                checkpoint.load()
            yield self._write(outline, evidence, design, layouts, asset_dir, checkpoint)
            if checkpoint:
                checkpoint.finish()

    def _checkpoint(
        self, outline: Outline, evidence: EvidenceIndex, design: DesignTokens, asset_dir: Path | None,
    ) -> WritingCheckpoint | None:
        if self.checkpoint_path is None:
            return None
        assets = {}
        for item in evidence.items:
            if item.asset_path:
                try:
                    stat = Path(item.asset_path).stat()
                    assets[item.evidence_id] = (stat.st_size, stat.st_mtime_ns)
                except OSError:
                    assets[item.evidence_id] = None
        text_chat = getattr(self.text_agent, "chat", None)
        visual_chat = self.visual_agent.chat
        reader = self.table_agent.reader
        image_generator = self.visual_agent.image_generator
        return WritingCheckpoint(self.checkpoint_path, {
            "outline": outline.model_dump(mode="json"),
            "evidence": evidence.model_dump(mode="json"),
            "design": design.model_dump(mode="json"),
            "asset_dir": str(asset_dir.resolve()) if asset_dir is not None else None,
            "source_assets": assets,
            "roles": [
                type(component).__qualname__
                for component in (self.text_agent, self.visual_agent, self.table_agent, reader)
            ],
            "models": [
                [getattr(client, "model", None), getattr(client, "base_url", None)]
                for client in (text_chat, visual_chat, reader, image_generator)
            ],
            "generate_images": self.visual_agent.generate_images,
            "style": getattr(self.text_agent, "style", "academic"),
            "focus_prompt": normalize_focus_prompt(getattr(self.text_agent, "focus_prompt", None)),
            **({"language": self.language} if is_english(self.language) else {}),
            "image_size": getattr(image_generator, "size", None),
        })

    def _write(
        self,
        outline: Outline,
        evidence: EvidenceIndex,
        design: DesignTokens,
        layouts: list[LayoutSpec],
        asset_dir: Path | None,
        checkpoint: WritingCheckpoint | None,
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
        tasks: dict[tuple[str, str], OutlineSlide] = {}
        dependent_text: set[str] = set()
        for slide in outline.slides:
            items = evidence.require(slide.evidence_ids)
            has_table = any(
                item.kind == EvidenceKind.TABLE and (item.table_rows or item.asset_path)
                for item in items
            )
            has_visual = any(
                item.kind == EvidenceKind.FIGURE and item.asset_path
                for item in items
            )
            tasks[(slide.slide_id, "text")] = slide
            if slide.layout == SlideLayout.SUMMARY:
                # 总结页只收束要点，不调度表格/视觉任务去重复展示前页大表。
                continue
            if has_table:
                tasks[(slide.slide_id, "table")] = slide
                if NativeChartPlanner.is_result_page(slide.title, language=self.language):
                    dependent_text.add(slide.slide_id)
            elif (
                has_visual
                or slide.layout in (SlideLayout.FIGURE, SlideLayout.TWO_COLUMN)
                or (
                    self.visual_agent.generate_images
                    and slide.layout == SlideLayout.TABLE
                )
            ):
                tasks[(slide.slide_id, "visual")] = slide

        results = _restore_role_results(checkpoint, tasks)
        for slide_id in dependent_text:
            key = (slide_id, "table")
            saved = results.get(key)
            if saved is not None and saved.rows:
                # 用原始行复核旧检查点，保留已完成的 OCR 和其他页面。
                current = TableSlideAgent.from_rows(tasks[key], evidence.get(saved.evidence_id), saved.rows,
                                                    language=self.language)
                if current == saved:
                    continue
                results[key] = current
                checkpoint.records[f"{slide_id}/table"] = _ROLE_RESULT_TYPES["table"].dump_python(current, mode="json")
            results.pop((slide_id, "text"), None)
            if checkpoint:
                checkpoint.records.pop(f"{slide_id}/text", None)
        failures = {}
        with ThreadPoolExecutor(max_workers=self.parallel_workers) as pool:
            pending = {}

            def submit(key):
                slide_id, role = key
                table = results.get((slide_id, "table"))
                future = pool.submit(
                    copy_context().run, measure_agent, role,
                    self._run_role, role, tasks[key], outline, evidence, design, narrative, asset_dir,
                    table.result_table if table and slide_id in dependent_text else None,
                )
                pending[future] = key

            for slide_id, role in tasks:
                key = (slide_id, role)
                waits_for_table = role == "text" and slide_id in dependent_text
                if key not in results and (not waits_for_table or (slide_id, "table") in results):
                    submit(key)

            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    key = pending.pop(future)
                    slide_id, role = key
                    try:
                        value = future.result()
                    except Exception as exc:
                        failures[key] = exc
                        continue
                    results[key] = value
                    if checkpoint:
                        checkpoint.records[f"{slide_id}/{role}"] = _ROLE_RESULT_TYPES[role].dump_python(value, mode="json")
                        checkpoint.save()
                    if role == "table" and slide_id in dependent_text:
                        submit((slide_id, "text"))

        if failures:
            details = "；".join(
                f"{slide_id} 的 {role} Agent 失败：{exc}"
                for (slide_id, role), exc in sorted(failures.items())
            )
            if checkpoint and results:
                details += f"。已保存 {len(results)}/{len(tasks)} 个角色任务，继续生成可从失败处恢复。"
            raise ValueError(details) from next(iter(failures.values()))

        assembled: list[SlideSpec] = []
        used_table_evidence: set[str] = set()
        for slide in outline.slides:
            spec = SlideAssembler.assemble(
                slide, evidence, results[(slide.slide_id, "text")],
                results.get((slide.slide_id, "visual")), results.get((slide.slide_id, "table")),
                layouts, language=self.language,
                used_table_evidence_ids=used_table_evidence if slide.layout == SlideLayout.SUMMARY else None,
            )
            table_result = results.get((slide.slide_id, "table"))
            if spec.visual is not None and table_result is not None and spec.visual.evidence_id == table_result.evidence_id:
                used_table_evidence.add(table_result.evidence_id)
            assembled.append(spec)
        return assembled

    def _run_role(
        self,
        role: str,
        slide: OutlineSlide,
        outline: Outline,
        evidence: EvidenceIndex,
        design: DesignTokens,
        narrative: list[dict],
        asset_dir: Path | None = None,
        result_table: ResultTable | None = None,
    ):
        if role == "text":
            if result_table is not None:
                return self.text_agent.plan(outline, slide, evidence, design, narrative, result_table)
            return self.text_agent.plan(outline, slide, evidence, design, narrative)
        if role == "visual":
            return self.visual_agent.plan(slide, evidence, design, asset_dir)
        return self.table_agent.plan(slide, evidence)


def _restore_role_results(
    checkpoint: WritingCheckpoint | None, tasks: dict[tuple[str, str], OutlineSlide],
):
    results = {}
    if checkpoint is None:
        return results
    for slide_id, role in tasks:
        record_key = f"{slide_id}/{role}"
        if record_key not in checkpoint.records:
            continue
        try:
            value = _ROLE_RESULT_TYPES[role].validate_python(checkpoint.records[record_key])
        except ValidationError:
            continue
        if value is not None and value.slide_id != slide_id:
            continue
        if isinstance(value, VisualResult) and value.visual and value.visual.asset_path:
            if not Path(value.visual.asset_path).is_file():
                continue
        results[(slide_id, role)] = value
    return results


def _result_text(
    slide: OutlineSlide,
    result: ResultTable,
    claims: tuple[ResultClaim, ...] = (),
    commentary: str = "",
    *,
    language: str = "zh",
) -> TextResult:
    if not claims:
        cells = [fact for fact in result.series[0].cells if fact]
        last = cells[-1]
        partner = next((
            fact for fact in reversed(cells[:-1])
            if fact.dataset == last.dataset and fact.method.casefold() != last.method.casefold()
        ), None)
        claims = (
            ResultClaim(fact_id=partner.fact_id, compare_to=last.fact_id)
            if partner else ResultClaim(fact_id=last.fact_id),
        )
    sentences = []
    facts = {}
    for claim in claims:
        first, second = result.resolve(claim)
        facts[first.fact_id] = first
        if second:
            facts[second.fact_id] = second
        sentences.append(format_result_statement(first, second, language=language))
    if len(facts) > 5:
        raise ValueError("结果页最多展示五个数据点")
    notes = sentences.copy()
    if commentary:
        notes.append(commentary.rstrip("。."))
    source_label = result.table_label or result.locator or result.evidence_id
    if is_english(language):
        source = f"page {result.page}, {source_label}" if result.page else source_label
        cells = ", ".join(f"row {fact.row}, column {fact.column}" for fact in facts.values())
        notes.append(f"Source: {source} ({cells})")
        separator = ". "
        punctuation = "."
    else:
        source = f"论文第 {result.page} 页 {source_label}" if result.page else source_label
        cells = "、".join(f"第 {fact.row} 行第 {fact.column} 列" for fact in facts.values())
        notes.append(f"数据出处为{source}（{cells}）")
        separator = punctuation = "。"
    return TextResult(
        slide_id=slide.slide_id,
        title=slide.title,
        key_message=sentences[0],
        bullets=[format_result_statement(fact, language=language) for fact in facts.values()],
        speaker_notes=separator.join(notes) + punctuation,
        evidence_ids=[result.evidence_id] if result.evidence_id else list(slide.evidence_ids),
        claims=claims,
    )


def _json(value: object) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)


def _citations(items: list[EvidenceItem]) -> list[str]:
    labels: list[str] = []
    for item in items:
        raw = item.citation.replace("，", ",")
        for label in re.split(r",\s*(?![^\[\(]*[\]\)])", raw):
            label = label.strip()
            if label and label not in labels:
                labels.append(label)
    return labels[:8]


def _shorten_caption(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    clipped = text[:limit]
    boundary = clipped.rfind(" ")
    if boundary >= int(limit * 0.6):
        clipped = clipped[:boundary]
    return clipped.rstrip(" ,;:") + "…"

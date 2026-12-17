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
from .image_generator import ImageGenerator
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
    SlideSpec,
    VisualKind,
    VisualSpec,
)
from .table_reader import TableReader
from .checkpoint import WritingCheckpoint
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


_ROLE_RESULT_TYPES = {
    "text": TypeAdapter(TextResult),
    "visual": TypeAdapter(VisualResult),
    "table": TypeAdapter(TableResult | None),
}


class TextSlideAgent:
    def __init__(self, chat: ChatClient, language: str = "zh") -> None:
        self.chat = chat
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
            return self._plan_result(slide, result_table)
        allowed_items = evidence.require(slide.evidence_ids)
        payload = [
            {
                "evidence_id": item.evidence_id,
                "kind": item.kind.value,
                "section": item.section,
                "text": (item.summary or item.quote)[:360],
                "citation": item.citation,
            }
            for item in allowed_items
        ]
        system = (
            "你是 Slide Text Agent，只负责当前页的文字。"
            "标题沿用大纲当前页的 title，不要改写；根据整份叙事摘要、"
            "当前页目标和证据写核心结论、要点和演讲备注。"
            "不要生成视觉对象，不要编造论文没有的事实。"
            f"{bullet_rule(self.language)}. {notes_rule(self.language)}."
            "只输出 JSON："
            '{"slide": {"slide_id": "...", "title": "...", '
            '"key_message": "...", "bullets": ["..."], '
            '"speaker_notes": "...", "evidence_ids": ["EV-001"]}}。'
        )
        if is_english(self.language):
            system += " Write the key message, bullets and speaker notes in English."
        else:
            system += "核心结论、要点和演讲备注使用简体中文，保留原文中的术语和数据。"
        user = {
            "narrative": narrative,
            "design": design.model_dump(mode="json"),
            "slide": slide.model_dump(mode="json"),
            "evidence": payload,
        }
        last_error = ""
        for _ in range(2):
            try:
                content = self.chat.complete(system, _json(user))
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
        for _ in range(2):
            try:
                raw = ChatClient.json_object(self.chat.complete(system, _json(payload)))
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
            except (ValueError, TypeError):
                continue
            except Exception:
                break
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
        return TextResult(
            slide_id=slide.slide_id,
            title=str(raw.get("title") or slide.title).strip(),
            key_message=key_message,
            bullets=clean_bullets,
            speaker_notes=speaker_notes,
            evidence_ids=evidence_ids,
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
        user = {
            "slide": slide.model_dump(mode="json"),
            "evidence": [
                {
                    "evidence_id": item.evidence_id,
                    "kind": item.kind.value,
                    "text": (item.summary or item.quote)[:360],
                }
                for item in items
            ],
            "design": design.model_dump(mode="json"),
        }
        last_error = ""
        for _ in range(2):
            try:
                content = self.chat.complete(system, _json(user))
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
        prompt = (
            f"用于论文答辩 PPT 的概念插图，页面主题：{slide.title}。"
            f"内容：{visual.description}。"
            "风格干净、克制、适合学术投影，蓝绿色和暖灰色，"
            "不要出现文字、水印、logo，16:9 横版。"
        )
        generated = self.image_generator.generate(prompt, path)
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
            rows = self.reader.read(table.asset_path)
        if not rows:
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
    ) -> SlideSpec:
        evidence_ids = list(text.evidence_ids)
        visual_spec = None
        layout = slide.layout
        if text.claims and not (table and table.result_table):
            raise ValueError(f"{slide.slide_id} 缺少已引用的结果表")
        if table:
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
        elif visual and visual.visual:
            visual_spec = visual.visual
            layout = SlideLayout.FIGURE
        if visual_spec and visual_spec.kind == VisualKind.DIAGRAM:
            visual_spec = visual_spec.model_copy(
                update={"description": _shorten_caption(visual_spec.description)}
            )
        return SlideSpec(
            slide_id=slide.slide_id,
            title=slide.title,
            key_message=text.key_message,
            bullets=text.bullets,
            visual=visual_spec,
            speaker_notes=text.speaker_notes,
            evidence_ids=evidence_ids,
            citation_labels=_citations(evidence.require(evidence_ids)),
            result_claims=text.claims,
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
            if key in results:
                saved = results[key]
                if saved is None:
                    continue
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

        return [
            SlideAssembler.assemble(
                slide, evidence, results[(slide.slide_id, "text")],
                results.get((slide.slide_id, "visual")), results.get((slide.slide_id, "table")),
                layouts, language=self.language,
            )
            for slide in outline.slides
        ]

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
        for label in item.citation.replace("，", ",").split(","):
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

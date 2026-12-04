from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from ..llm.chat import ChatClient
from ..rendering.charts import NativeChartPlanner
from ..rendering.layouts import layout_id_for
from .image_generator import ImageGenerator
from ..domain.models import (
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


@dataclass(frozen=True)
class TextResult:
    slide_id: str
    title: str
    key_message: str
    bullets: list[str]
    speaker_notes: str
    evidence_ids: list[str]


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


class TextSlideAgent:
    def __init__(self, chat: ChatClient) -> None:
        self.chat = chat

    def plan(
        self,
        outline: Outline,
        slide: OutlineSlide,
        evidence: EvidenceIndex,
        design: DesignTokens,
        narrative: list[dict],
    ) -> TextResult:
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
            "2-5 条要点，每条不超过 40 字；speaker_notes 写 80-150 字。"
            "只输出 JSON："
            '{"slide": {"slide_id": "...", "title": "...", '
            '"key_message": "...", "bullets": ["..."], '
            '"speaker_notes": "...", "evidence_ids": ["EV-001"]}}。'
        )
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
                return self._parse(content, slide, allowed_items)
            except Exception as exc:
                last_error = str(exc)
        raise ValueError(f"{slide.slide_id} TextAgent 失败：{last_error}")

    @staticmethod
    def _parse(
        content: str,
        slide: OutlineSlide,
        allowed_items: list[EvidenceItem],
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
            clean_bullets.append(text[:39] + "…" if len(text) > 40 else text)
        speaker_notes = str(raw.get("speaker_notes", "")).strip()
        if not speaker_notes:
            raise ValueError("speaker_notes 不能为空")
        return TextResult(
            slide_id=slide.slide_id,
            title=str(raw.get("title") or slide.title).strip(),
            key_message=str(raw.get("key_message") or slide.key_message).strip(),
            bullets=clean_bullets,
            speaker_notes=speaker_notes,
            evidence_ids=evidence_ids,
        )


class HeuristicTextAgent:
    def plan(
        self,
        outline: Outline,
        slide: OutlineSlide,
        evidence: EvidenceIndex,
        design: DesignTokens,
        narrative: list[dict],
    ) -> TextResult:
        items = evidence.require(slide.evidence_ids)
        bullets = []
        for item in items:
            text = " ".join((item.summary or item.quote).split())
            if text and text not in bullets:
                bullets.append(text[:100] + ("…" if len(text) > 100 else ""))
            if len(bullets) == 4:
                break
        return TextResult(
            slide_id=slide.slide_id,
            title=slide.title,
            key_message=slide.key_message,
            bullets=bullets or [slide.key_message],
            speaker_notes=f"{slide.objective}。讲解重点：{slide.key_message}",
            evidence_ids=slide.evidence_ids,
        )


class VisualSlideAgent:
    def __init__(
        self,
        chat: ChatClient | None = None,
        image_generator: ImageGenerator | None = None,
        generate_images: bool = False,
    ) -> None:
        self.chat = chat
        self.image_generator = image_generator
        self.generate_images = generate_images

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
    def __init__(self, reader: TableReader | None = None) -> None:
        self.reader = reader

    def plan(self, slide: OutlineSlide, evidence: EvidenceIndex) -> TableResult | None:
        items = evidence.require(slide.evidence_ids)
        table = next(
            (
                item
                for item in items
                if item.kind == EvidenceKind.TABLE and item.asset_path
            ),
            None,
        )
        if table is None:
            return None
        rows = table.table_rows
        if rows is None and self.reader is not None:
            rows = self.reader.read(table.asset_path)
        if not rows:
            return None
        return TableResult(
            slide_id=slide.slide_id,
            evidence_id=table.evidence_id,
            description=table.summary or table.quote,
            asset_path=table.asset_path,
            rows=rows,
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
    ) -> SlideSpec:
        evidence_items = evidence.require(text.evidence_ids)
        visual_spec = None
        layout = slide.layout
        if table:
            chart = NativeChartPlanner.plan(
                slide.title,
                table.rows,
                table.evidence_id,
            )
            if chart:
                visual_spec = VisualSpec(
                    kind=VisualKind.CHART,
                    description=table.description,
                    evidence_id=table.evidence_id,
                    table_rows=table.rows,
                    chart=chart,
                )
                layout = SlideLayout.FIGURE
            else:
                visual_spec = VisualSpec(
                    kind=VisualKind.TABLE,
                    description=table.description,
                    evidence_id=table.evidence_id,
                    asset_path=table.asset_path,
                    table_rows=table.rows,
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
            evidence_ids=text.evidence_ids,
            citation_labels=_citations(evidence_items),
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
    ) -> None:
        if parallel_workers < 1:
            raise ValueError("parallel_workers 至少为 1")
        self.text_agent = text_agent
        self.visual_agent = visual_agent
        self.table_agent = table_agent
        self.parallel_workers = parallel_workers

    def write(
        self,
        outline: Outline,
        evidence: EvidenceIndex,
        design: DesignTokens,
        layouts: list[LayoutSpec],
        asset_dir: Path | None = None,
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
        tasks: list[tuple[str, OutlineSlide]] = []
        for slide in outline.slides:
            items = evidence.require(slide.evidence_ids)
            has_table = any(
                item.kind == EvidenceKind.TABLE and item.asset_path
                for item in items
            )
            has_visual = any(
                item.kind == EvidenceKind.FIGURE and item.asset_path
                for item in items
            )
            tasks.append(("text", slide))
            if has_table:
                tasks.append(("table", slide))
            elif (
                has_visual
                or slide.layout in (SlideLayout.FIGURE, SlideLayout.TWO_COLUMN)
                or (
                    self.visual_agent.generate_images
                    and slide.layout == SlideLayout.TABLE
                )
            ):
                tasks.append(("visual", slide))

        results: dict[tuple[str, str], object] = {}
        with ThreadPoolExecutor(
            max_workers=min(self.parallel_workers, len(tasks))
        ) as pool:
            futures = {
                (role, slide.slide_id): pool.submit(
                    self._run_role,
                    role,
                    slide,
                    outline,
                    evidence,
                    design,
                    narrative,
                    asset_dir,
                )
                for role, slide in tasks
            }
            for key, future in futures.items():
                try:
                    results[key] = future.result()
                except Exception as exc:
                    raise ValueError(
                        f"专业 Agent {key[0]} 在 {key[1]} 失败：{exc}"
                    ) from exc

        slides = []
        for slide in outline.slides:
            slides.append(
                SlideAssembler.assemble(
                    slide,
                    evidence,
                    results[("text", slide.slide_id)],
                    results.get(("visual", slide.slide_id)),
                    results.get(("table", slide.slide_id)),
                    layouts,
                )
            )
        return slides

    def _run_role(
        self,
        role: str,
        slide: OutlineSlide,
        outline: Outline,
        evidence: EvidenceIndex,
        design: DesignTokens,
        narrative: list[dict],
        asset_dir: Path | None = None,
    ):
        if role == "text":
            return self.text_agent.plan(outline, slide, evidence, design, narrative)
        if role == "visual":
            return self.visual_agent.plan(slide, evidence, design, asset_dir)
        return self.table_agent.plan(slide, evidence)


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

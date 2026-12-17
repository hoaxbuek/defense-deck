import math
import re
import time
from pathlib import Path

from PIL import Image
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Pt

from .layouts import academic_layouts
from ..language import footer_text, is_english
from ..domain.models import (
    DeckSpec,
    DesignTokens,
    LayoutSpec,
    RenderReceipt,
    SlideReceipt,
    SlideSpec,
    SlotKind,
    SlotSpec,
    TextFrameReceipt,
)
from ..workflow.store import write_json_atomic
from .screenshots import ScreenshotExporter
from .tables import TablePage, paginate_table
from .text import estimate_text_height

_RESERVED_FILENAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}


def record_render_pages(receipt: RenderReceipt) -> RenderReceipt:
    pages = {
        Path(page.image_path).name: {"slide_id": page.slide_id, "part": page.part}
        for page in receipt.slides if page.image_path
    }
    if pages:
        directory = Path(receipt.pptx_path).parent
        write_json_atomic(directory / "render-pages.json", pages)
    return receipt


class FixedTemplateRenderer:
    def __init__(
        self,
        screenshot_exporter: ScreenshotExporter | None = None,
        screenshot_width: int = 1280,
        screenshot_height: int = 720,
    ) -> None:
        self.renderer_name = "fixed-template-v1"
        self.screenshot_exporter = screenshot_exporter
        self.screenshot_width = screenshot_width
        self.screenshot_height = screenshot_height

    def render(self, deck: DeckSpec, output_dir: Path) -> RenderReceipt:
        deck.validate_layouts()
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        layouts = deck.layouts or academic_layouts()

        presentation = Presentation()
        presentation.core_properties.language = deck.output_language
        english = is_english(deck.output_language)
        presentation.slide_width = Pt(deck.design.slide_width_pt)
        presentation.slide_height = Pt(deck.design.slide_height_pt)
        blank_layout = presentation.slide_layouts[6]
        receipts: list[SlideReceipt] = []
        warnings = ["固定模板优先使用论文图表资产，缺失时使用占位框"]
        if not deck.layouts:
            warnings.append("Deck 没有显式布局，已使用默认学术布局")

        started = time.perf_counter()
        for slide_spec in deck.slides:
            layout = self.layout_for(slide_spec, layouts)
            pages = self.table_pages(slide_spec, layout, deck.design) or [None]
            for number, page in enumerate(pages, start=1):
                physical_spec = slide_spec
                notes = slide_spec.speaker_notes
                if page and len(pages) > 1:
                    part = f" ({number}/{len(pages)})" if english else f"（{number}/{len(pages)}）"
                    physical_spec = slide_spec.model_copy(update={"title": slide_spec.title + part})
                    locator = self._table_locator(page, english=english)
                    notes = f"{notes}\n{locator}" if number == 1 else locator
                slide = presentation.slides.add_slide(blank_layout)
                self._paint_background(slide, deck.design)
                frames, visuals = self._render_slide(slide, physical_spec, layout, deck.design, page,
                                                     language=deck.output_language)
                slide.notes_slide.notes_text_frame.text = notes
                errors = []
                if page and page.overflow and not page.overflowing_cells:
                    errors.append("单行表格内容超出表格区域")
                receipts.append(SlideReceipt(
                    slide_id=slide_spec.slide_id,
                    part=number,
                    parts=len(pages),
                    table_source=page.source if page else None,
                    overflowing_table_cells=page.overflowing_cells if page else [],
                    layout_id=layout.layout_id,
                    text_frames=frames,
                    visuals=visuals,
                    warnings=warning_for_slide(slide_spec) if not visuals else [],
                    errors=errors,
                ))

        filename = self._safe_filename(deck.paper.title)
        path = output_dir / filename
        presentation.save(path)

        if self.screenshot_exporter is None:
            warnings.append("未启用截图导出")
        else:
            try:
                images = self.screenshot_exporter.export(
                    path,
                    output_dir / "screenshots",
                    self.screenshot_width,
                    self.screenshot_height,
                )
                if len(images) == len(receipts):
                    receipts = [
                        receipt.model_copy(update={"image_path": str(image)})
                        for receipt, image in zip(receipts, images)
                    ]
                else:
                    warnings.append("截图数量与页面数不一致")
            except Exception as exc:
                warnings.append(f"截图导出失败：{exc}")

        duration = time.perf_counter() - started
        return record_render_pages(RenderReceipt(
            renderer=self.renderer_name,
            pptx_path=str(path),
            slide_count=len(receipts),
            slides=receipts,
            duration_seconds=round(duration, 3),
            warnings=warnings,
        ))

    @staticmethod
    def _table_locator(page: TablePage, *, english: bool) -> str:
        source = page.source
        separator = ", " if english else "、"
        rows = separator.join(map(str, source.row_indices))
        columns = separator.join(map(str, source.column_indices))
        inherited = source.inherited_header_columns
        if english:
            locator = f"Original table rows {rows}. Columns {columns}."
            if inherited:
                groups = ", ".join(f"column {target} from column {original}" for target, original in inherited.items())
                locator += f" Grouped headers: {groups}."
            return locator
        locator = f"原表行号 {rows}，列号 {columns}。"
        if inherited:
            groups = "、".join(f"第 {target} 列沿用第 {original} 列" for target, original in inherited.items())
            locator += f"首行分组表头{groups}。"
        return locator

    @staticmethod
    def layout_for(slide: SlideSpec, layouts: list[LayoutSpec]) -> LayoutSpec:
        if slide.layout_id:
            for layout in layouts:
                if layout.layout_id == slide.layout_id:
                    return layout
        for layout in layouts:
            if layout.kind == slide.layout:
                return layout
        raise ValueError(f"找不到幻灯片 {slide.slide_id} 的布局")

    @staticmethod
    def table_pages(slide: SlideSpec, layout: LayoutSpec, design: DesignTokens) -> list[TablePage]:
        visual = slide.visual
        slot = next((slot for slot in layout.slots if slot.kind == SlotKind.TABLE), None)
        if not slot or not visual or visual.chart or not visual.table_rows:
            return []
        return paginate_table(visual.table_rows, slot, min(14, design.body_size_pt),
                              header_depth=visual.table_header_rows)

    @staticmethod
    def _paint_background(slide, design: DesignTokens) -> None:
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = RGBColor.from_string(design.background_color[1:])

    def _render_slide(
        self,
        slide,
        spec: SlideSpec,
        layout: LayoutSpec,
        design: DesignTokens,
        table_page: TablePage | None,
        *,
        language: str = "zh",
    ) -> tuple[list[TextFrameReceipt], list[str]]:
        receipts: list[TextFrameReceipt] = []
        visuals: list[str] = []
        bullets = spec.bullets or [spec.key_message]
        bullets_text = "\n".join(bullets)
        left, right = self._split_bullets(bullets)

        for slot in layout.slots:
            text = self._slot_text(slot, spec, bullets_text, left, right, language=language)
            if text is None:
                continue
            if slot.name == "footer":
                text = footer_text(spec.slide_id, (", " if is_english(language) else "、").join(spec.citation_labels), language)
            if slot.kind in (SlotKind.IMAGE, SlotKind.TABLE):
                asset_path = spec.visual.asset_path if spec.visual else None
                if spec.visual and spec.visual.chart:
                    self._add_native_chart(slide, slot, spec.visual.chart, design)
                    visuals.append("native-chart")
                    continue
                if slot.kind == SlotKind.TABLE and table_page is not None:
                    self._add_native_table(slide, slot, table_page, design)
                    visuals.append("native-table")
                    continue
                if asset_path and Path(asset_path).is_file():
                    resolved = str(Path(asset_path).resolve())
                    self._add_asset(slide, slot, Path(asset_path))
                    visuals.append(resolved)
                    continue
                self._add_placeholder(slide, slot, text, design)
                receipt = self._receipt(
                    slot,
                    text,
                    design.caption_size_pt + 2,
                    1.2,
                    design.body_font,
                )
            else:
                is_title = slot.name == "title"
                is_bullets = slot.kind == SlotKind.BULLETS
                font_size = design.title_size_pt if is_title else design.body_size_pt
                font_name = design.title_font if is_title else design.body_font
                if slot.name == "footer":
                    font_size = design.caption_size_pt
                shape = slide.shapes.add_textbox(
                    Pt(slot.x_pt),
                    Pt(slot.y_pt),
                    Pt(slot.width_pt),
                    Pt(slot.height_pt),
                )
                frame = shape.text_frame
                frame.word_wrap = True
                frame.margin_left = Pt(4)
                frame.margin_right = Pt(4)
                frame.margin_top = Pt(2)
                frame.margin_bottom = Pt(2)
                if is_title or slot.name == "subtitle":
                    frame.vertical_anchor = MSO_ANCHOR.MIDDLE
                lines = text.split("\n")
                frame.clear()
                for index, line in enumerate(lines):
                    paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
                    paragraph.text = f"• {line}" if is_bullets else line
                    paragraph.alignment = (
                        PP_ALIGN.CENTER if is_title else PP_ALIGN.LEFT
                    )
                    paragraph.font.name = font_name
                    paragraph.font.size = Pt(font_size)
                    paragraph.font.bold = is_title
                    paragraph.font.color.rgb = RGBColor.from_string(
                        design.primary_color[1:] if is_title else design.text_color[1:]
                    )
                    paragraph.line_spacing = design.line_spacing
                receipt = self._receipt(
                    slot,
                    text,
                    font_size,
                    design.line_spacing,
                    font_name,
                )
            receipts.append(receipt)
        return receipts, visuals

    @staticmethod
    def _slot_text(
        slot: SlotSpec,
        spec: SlideSpec,
        bullets_text: str,
        left: list[str],
        right: list[str],
        *,
        language: str = "zh",
    ) -> str | None:
        if slot.name == "title":
            return spec.title
        if slot.name == "subtitle":
            return spec.key_message
        if slot.name == "body":
            return bullets_text
        if slot.name == "left_body":
            return "\n".join(left)
        if slot.name == "right_body":
            return "\n".join(right)
        if slot.name in ("visual", "table"):
            if is_english(language):
                label = "Figure" if slot.kind == SlotKind.IMAGE else "Table"
                return f"[{label}] {spec.visual.description}" if spec.visual else f"[{label}] No source visual available"
            if spec.visual:
                label = "图表" if slot.kind == SlotKind.IMAGE else "表格"
                return f"[{label}占位] {spec.visual.description}"
            return f"[{slot.kind.value}占位] 未提供视觉证据"
        if slot.name == "caption":
            return spec.visual.description if spec.visual else spec.key_message
        if slot.name == "footer":
            return ""
        return None

    @staticmethod
    def _split_bullets(bullets: list[str]) -> tuple[list[str], list[str]]:
        midpoint = max(1, math.ceil(len(bullets) / 2))
        return bullets[:midpoint], bullets[midpoint:] or bullets[:midpoint]

    @staticmethod
    def _add_placeholder(slide, slot: SlotSpec, text: str, design: DesignTokens) -> None:
        shape = slide.shapes.add_shape(
            MSO_SHAPE.ROUNDED_RECTANGLE,
            Pt(slot.x_pt),
            Pt(slot.y_pt),
            Pt(slot.width_pt),
            Pt(slot.height_pt),
        )
        shape.fill.solid()
        shape.fill.fore_color.rgb = RGBColor.from_string("F2F5F9")
        shape.line.color.rgb = RGBColor.from_string(design.secondary_color[1:])
        frame = shape.text_frame
        frame.word_wrap = True
        frame.vertical_anchor = MSO_ANCHOR.MIDDLE
        frame.clear()
        frame.paragraphs[0].text = text
        frame.paragraphs[0].alignment = PP_ALIGN.CENTER
        frame.paragraphs[0].font.name = design.body_font
        frame.paragraphs[0].font.size = Pt(design.caption_size_pt + 2)
        frame.paragraphs[0].font.color.rgb = RGBColor.from_string(
            design.muted_text_color[1:]
        )

    @staticmethod
    def _add_native_chart(
        slide,
        slot: SlotSpec,
        spec,
        design: DesignTokens,
    ) -> None:
        chart_data = CategoryChartData()
        chart_data.categories = spec.categories
        for series in spec.series:
            chart_data.add_series(series.name, series.values)

        chart_type = {
            "bar": XL_CHART_TYPE.BAR_CLUSTERED,
            "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
            "line": XL_CHART_TYPE.LINE_MARKERS,
        }.get(spec.chart_type, XL_CHART_TYPE.COLUMN_CLUSTERED)
        graphic_frame = slide.shapes.add_chart(
            chart_type,
            Pt(slot.x_pt),
            Pt(slot.y_pt),
            Pt(slot.width_pt),
            Pt(slot.height_pt),
            chart_data,
        )
        chart = graphic_frame.chart
        chart.has_title = True
        chart.chart_title.text_frame.text = spec.title
        chart.chart_title.text_frame.paragraphs[0].font.size = Pt(12)
        chart.chart_title.text_frame.paragraphs[0].font.bold = True
        chart.chart_title.text_frame.paragraphs[0].font.color.rgb = RGBColor.from_string(
            design.primary_color[1:]
        )
        chart.has_legend = len(spec.series) > 1
        if chart.has_legend:
            chart.legend.position = XL_LEGEND_POSITION.BOTTOM
            chart.legend.include_in_layout = False
        chart.font.name = design.body_font
        chart.font.size = Pt(8)
        chart.category_axis.tick_labels.font.size = Pt(8)
        chart.value_axis.tick_labels.font.size = Pt(8)
        chart.value_axis.has_major_gridlines = True

    @staticmethod
    def _add_native_table(
        slide,
        slot: SlotSpec,
        page: TablePage,
        design: DesignTokens,
    ) -> None:
        column_count = len(page.rows[0])
        row_count = len(page.rows)
        shape = slide.shapes.add_table(
            row_count,
            column_count,
            Pt(slot.x_pt),
            Pt(slot.y_pt),
            Pt(slot.width_pt),
            Pt(sum(page.row_heights)),
        )
        table = shape.table
        for column, width in enumerate(page.column_widths):
            table.columns[column].width = Pt(width)
        for row in range(row_count):
            table.rows[row].height = Pt(page.row_heights[row])
            for column in range(column_count):
                cell = table.cell(row, column)
                cell.text = page.rows[row][column]
                cell.margin_left = Pt(2)
                cell.margin_right = Pt(2)
                cell.margin_top = Pt(1)
                cell.margin_bottom = Pt(1)
                cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                cell.text_frame.word_wrap = True
                cell.fill.solid()
                is_header = row < page.header_rows
                if is_header:
                    cell.fill.fore_color.rgb = RGBColor.from_string(
                        design.primary_color[1:]
                    )
                    color = RGBColor(0xFF, 0xFF, 0xFF)
                else:
                    cell.fill.fore_color.rgb = RGBColor.from_string(
                        "F7F9FC" if row % 2 == 0 else "FFFFFF"
                    )
                    color = RGBColor.from_string(design.text_color[1:])
                for paragraph in cell.text_frame.paragraphs:
                    paragraph.font.name = design.body_font
                    paragraph.font.size = Pt(page.font_size)
                    paragraph.font.bold = is_header
                    paragraph.font.color.rgb = color
                    paragraph.line_spacing = 1.1
                    paragraph.space_after = Pt(0)
                    paragraph.space_before = Pt(0)

    @staticmethod
    def _add_asset(slide, slot: SlotSpec, path: Path) -> None:
        with Image.open(path) as image:
            image_width, image_height = image.size
        if image_width <= 0 or image_height <= 0:
            raise ValueError(f"图表资产尺寸无效：{path}")
        scale = min(slot.width_pt / image_width, slot.height_pt / image_height)
        width = image_width * scale
        height = image_height * scale
        left = slot.x_pt + (slot.width_pt - width) / 2
        top = slot.y_pt + (slot.height_pt - height) / 2
        slide.shapes.add_picture(
            str(path),
            Pt(left),
            Pt(top),
            Pt(width),
            Pt(height),
        )

    @staticmethod
    def _receipt(
        slot: SlotSpec,
        text: str,
        font_size: float,
        line_spacing: float,
        font_name: str,
    ) -> TextFrameReceipt:
        required = estimate_text_height(
            text,
            slot.width_pt,
            font_size,
            line_spacing,
        )
        return TextFrameReceipt(
            slot_name=slot.name,
            text=text,
            x_pt=slot.x_pt,
            y_pt=slot.y_pt,
            width_pt=slot.width_pt,
            height_pt=slot.height_pt,
            font_name=font_name,
            font_size_pt=font_size,
            required_height_pt=round(required, 1),
            overflow=required > slot.height_pt + 0.5,
        )

    @staticmethod
    def _safe_filename(title: str) -> str:
        name = re.sub(r'[\\/:*?"<>|]+', "_", title).strip(" .")
        name = name[:60] or "PaperStage"
        # Windows treats these as device names even with an extension.
        if name.upper() in _RESERVED_FILENAMES or name.upper().split(".")[0] in _RESERVED_FILENAMES:
            name = f"paper-{name}"
        return name + ".pptx"


def warning_for_slide(spec: SlideSpec) -> list[str]:
    warnings = []
    if spec.visual:
        warnings.append("视觉对象使用固定模板占位")
    return warnings

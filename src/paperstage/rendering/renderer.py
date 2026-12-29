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
from ..language import is_english
from ..domain.models import (
    COVER_SLIDE_ID,
    DeckSpec,
    DesignTokens,
    LayoutSpec,
    RenderReceipt,
    SlideLayout,
    SlideReceipt,
    SlideSpec,
    SlotKind,
    SlotSpec,
    TextFrameReceipt,
    VisualKind,
)
from ..workflow.store import write_json_atomic
from .screenshots import ScreenshotExporter
from .tables import CELL_MARGIN_X, CELL_MARGIN_Y, TablePage, paginate_table
from .charts import parse_number
from pptx.oxml import parse_xml
from pptx.oxml.ns import nsdecls, qn
from lxml import etree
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


_HEX_COLOR = re.compile(r"#[0-9A-Fa-f]{6}\b")
_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_HEADER_DIVIDER_Y = 93.0
_TITLE_RULE_GAP_PT = 10.0
_TRAILING_CONJUNCTIONS = {
    "and", "or", "on", "of", "to", "for", "with", "at", "in", "by",
    "the", "a", "an", "from", "into", "as", "than", "between",
}


def _rgb(value: str) -> RGBColor:
    return RGBColor.from_string(value.lstrip("#"))


def _tint(value: str, ratio: float) -> RGBColor:
    """把主题色与白色按 ratio 浓度混合，得到浅色底衬。"""
    raw = value.lstrip("#")
    r, g, b = int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)
    mix = lambda c: round(c * ratio + 255 * (1 - ratio))
    return RGBColor(mix(r), mix(g), mix(b))


def _fit_font(text: str, width: float, height: float, start: float, floor: float, spacing: float) -> float:
    size = start
    while size > floor and estimate_text_height(text, width, size, spacing) > height:
        size = max(floor, size - 1)
    return size


def _split_lead_in(line: str) -> tuple[str, str] | None:
    """识别要点行首的短导语（如“核心矛盾：...”或“EN-DE: ...”），便于加粗强调。"""
    prefix = ""
    body = line
    if body.startswith("• "):
        prefix = "• "
        body = body[2:]
    for sep in ("：", ": "):
        idx = body.find(sep)
        if 2 <= idx <= 24:
            head = body[:idx]
            rest = body[idx + len(sep) :]
            if rest.strip() and not head.lower().endswith(("http", "https")):
                return prefix + body[: idx + len(sep)], rest
    return None


_NUMERIC_BRACKET = re.compile(r"^\[\s*\d+(?:\s*[,，]\s*\d+)*\s*\]$")


def _format_footer_citations(labels: list[str]) -> list[str]:
    """合并旧数据里多个 '[a, b]' 数字角标为一组；非数字标签（图 1 / p.2）原样去重保留。"""
    numbers: list[int] = []
    others: list[str] = []
    for raw in labels:
        label = str(raw).strip()
        if not label:
            continue
        if _NUMERIC_BRACKET.match(label):
            for token in re.findall(r"\d+", label):
                value = int(token)
                if value not in numbers:
                    numbers.append(value)
        elif label not in others:
            others.append(label)
    merged = ([f"[{', '.join(str(n) for n in sorted(numbers))}]"] if numbers else []) + others
    return merged


def _no_theme_shadow(shape) -> None:
    """去掉主题 effectRef 阴影（PowerPoint 会读 p:style 的 effectRef idx=2 忽略空 effectLst）。"""
    shape.shadow.inherit = False
    style = shape._element.find(qn("p:style"))
    if style is not None:
        effect_ref = style.find(qn("a:effectRef"))
        if effect_ref is not None:
            effect_ref.set("idx", "0")


def _measure_lines(text: str, width_pt: float, font_size: float, *, latin_factor: float = 0.60) -> int:
    """按实测字宽估算折行数：拉丁系数 0.60 在真实 PowerPoint 标题折行样本上校准过。"""
    usable = max(1.0, width_pt - 10.0)
    total = 0
    for para in (text.split("\n") or [""]):
        units = sum(1.0 if _CJK_CHAR.match(ch) else latin_factor for ch in para) * font_size
        total += max(1, math.ceil(units / usable))
    return total


def _block_height_for_lines(
    text: str,
    width_pt: float,
    font_size: float,
    design: DesignTokens,
    *,
    latin_factor: float = 0.60,
    max_lines: int | None = None,
) -> float:
    lines = _measure_lines(text, width_pt, font_size, latin_factor=latin_factor)
    if max_lines is not None:
        lines = min(lines, max_lines)
    natural = lines * font_size * 1.2 * design.line_spacing + 8.0
    standard = estimate_text_height(text, width_pt, font_size, design.line_spacing) + 6.0
    return max(natural, standard)


def _fit_caption_lines(text: str, width_pt: float, font_size: float, max_lines: int = 2) -> str:
    """优先句号/分号、其次词/短语边界截断，严格限制在 max_lines 行以内，不留半截连接词。"""
    cleaned = " ".join(text.split()).strip(" ，,;；")

    def fits(s: str) -> bool:
        return _measure_lines(s.strip(), width_pt, font_size, latin_factor=0.56) <= max_lines

    if fits(cleaned):
        return cleaned
    lo, hi = 0, len(cleaned)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(cleaned[:mid]):
            lo = mid
        else:
            hi = mid - 1
    prefix = cleaned[:lo].rstrip(" ，,;；、")
    ends = list(re.finditer(r"[。！？；]|[.;](?=\s|$)", prefix))
    ends = [m for m in ends if m.end() >= max(10, int(len(prefix) * 0.3))]
    if ends:
        candidate = prefix[: ends[-1].end()].rstrip()
        if fits(candidate):
            return candidate

    if _CJK_CHAR.search(prefix):
        cuts = [m.start() for m in re.finditer(r"[，、,]", prefix) if m.start() >= int(len(prefix) * 0.45)]
        candidate = prefix[: cuts[-1]].rstrip(" ，,;；、") if cuts else prefix.rstrip()
        while candidate and not fits(candidate):
            candidate = candidate[:-1].rstrip(" ，,;；、")
        if candidate:
            return candidate

    words = prefix.split()
    while words and words[-1].lower().strip(".,;:…") in _TRAILING_CONJUNCTIONS:
        words.pop()
    while words:
        candidate = " ".join(words).rstrip(" ,;:…") + "…"
        if fits(candidate):
            return candidate
        words.pop()
    first = cleaned.split()[0]
    return first + "…" if fits(first + "…") else first


def _short_overlay_label(bullet: str, max_chars: int = 34) -> str:
    """图下短标签：优先取冒号前的导语，截断长度并保持在词边界。"""
    text = " ".join(str(bullet).split()).strip()
    head = text
    m = re.search(r"[:：]", text)
    if m and 2 <= m.start() <= 32:
        head = text[: m.start()].strip()
    head = head.strip(" ：:，,")
    if len(head) <= max_chars:
        return head
    clipped = head[:max_chars]
    boundary = clipped.rfind(" ")
    if boundary >= int(max_chars * 0.5):
        clipped = clipped[:boundary]
    return clipped.rstrip(" ,;:") + "…"


def _caption_text(spec: SlideSpec, *, width_pt: float = 262.0, font_size: float = 11.5, max_lines: int = 2) -> str:
    """图注标题：清掉十六进制颜色码，按句号/分号或词边界截断并限制最多行数。"""
    raw = spec.visual.description if spec.visual else spec.key_message
    text = _HEX_COLOR.sub("", raw or "")
    return _fit_caption_lines(text, width_pt, font_size, max_lines)


def _decor_rect(slide, x: float, y: float, w: float, h: float, fill_rgb, *, radius_pt: float = 0.0, line_rgb=None, line_pt: float = 1.0):
    """纯装饰形状：一律关闭阴影、不进 TextFrameReceipt。"""
    shape_type = MSO_SHAPE.ROUNDED_RECTANGLE if radius_pt > 0 else MSO_SHAPE.RECTANGLE
    shape = slide.shapes.add_shape(shape_type, Pt(x), Pt(y), Pt(max(0.5, w)), Pt(max(0.5, h)))
    if radius_pt > 0 and hasattr(shape, "adjustments") and len(shape.adjustments):
        shape.adjustments[0] = min(0.45, radius_pt / max(1.0, min(w, h)))
    if fill_rgb is None:
        shape.fill.background()
    else:
        shape.fill.solid()
        shape.fill.fore_color.rgb = fill_rgb
    if line_rgb is None:
        shape.line.fill.background()
    else:
        shape.line.color.rgb = line_rgb
        shape.line.width = Pt(line_pt)
    _no_theme_shadow(shape)
    return shape


def _rule(slide, x: float, y: float, w: float, h: float, color: str) -> None:
    _decor_rect(slide, x, y, w, h, _rgb(color))


def _badge(slide, x: float, y: float, w: float, h: float, label: str, fill_hex: str, design: DesignTokens, *, font_size: float = 12.0) -> None:
    """序号徽标属于装饰元素，不计入文本槽位回执。"""
    shape = _decor_rect(slide, x, y, w, h, _rgb(fill_hex), radius_pt=min(design.corner_radius_pt, h / 2))
    frame = shape.text_frame
    frame.word_wrap = False
    frame.margin_left = frame.margin_right = frame.margin_top = frame.margin_bottom = Pt(0)
    frame.vertical_anchor = MSO_ANCHOR.MIDDLE
    frame.clear()
    paragraph = frame.paragraphs[0]
    paragraph.alignment = PP_ALIGN.CENTER
    run = paragraph.add_run()
    run.text = label
    run.font.name = design.title_font
    run.font.size = Pt(font_size)
    run.font.bold = True
    run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)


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
        cover_layout = self._cover_layout(layouts)
        cover_spec = self._cover_spec(deck, english=english)
        slide = presentation.slides.add_slide(blank_layout)
        self._paint_background(slide, deck.design)
        frames, visuals = self._render_slide(
            slide, cover_spec, cover_layout, deck.design, None, language=deck.output_language
        )
        slide.notes_slide.notes_text_frame.text = ""
        receipts.append(SlideReceipt(
            slide_id=COVER_SLIDE_ID,
            layout_id=cover_layout.layout_id,
            text_frames=frames,
            visuals=visuals,
        ))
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
    def _cover_layout(layouts: list[LayoutSpec]) -> LayoutSpec:
        for candidates in (layouts, academic_layouts()):
            for layout in candidates:
                if layout.kind == SlideLayout.TITLE:
                    return layout
        raise ValueError("找不到封面布局")

    @staticmethod
    def _cover_spec(deck: DeckSpec, *, english: bool) -> SlideSpec:
        paper = deck.paper
        lines = []
        if paper.authors:
            sep = ", " if english else "、"
            if len(paper.authors) > 4:
                author_line = sep.join(paper.authors[:4]) + (", et al." if english else " 等")
            else:
                author_line = sep.join(paper.authors)
            lines.append(author_line)
        meta = [part for part in (paper.institution, paper.degree) if part]
        if meta:
            lines.append(" · ".join(meta))
        return SlideSpec(
            slide_id=COVER_SLIDE_ID,
            title=paper.title,
            key_message="\n".join(lines) or ("Thesis defense" if english else "学位论文答辩"),
        )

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

    def _make_frame(
        self,
        slide,
        name: str,
        text: str,
        x: float,
        y: float,
        width: float,
        height: float,
        font_size: float,
        font_name: str,
        color: str,
        design: DesignTokens,
        *,
        bold: bool = False,
        align=PP_ALIGN.LEFT,
        anchor=MSO_ANCHOR.TOP,
        space_after_pt: float = 0.0,
        margin_top_pt: float = 2.0,
        highlight_lead: bool = False,
    ) -> TextFrameReceipt:
        shape = slide.shapes.add_textbox(Pt(x), Pt(y), Pt(max(1.0, width)), Pt(max(1.0, height)))
        frame = shape.text_frame
        frame.word_wrap = True
        frame.margin_left = Pt(4)
        frame.margin_right = Pt(4)
        frame.margin_top = Pt(margin_top_pt)
        frame.margin_bottom = Pt(2)
        frame.vertical_anchor = anchor
        frame.clear()
        lines = text.split("\n")
        for index, line in enumerate(lines):
            paragraph = frame.paragraphs[0] if index == 0 else frame.add_paragraph()
            paragraph.alignment = align
            paragraph.line_spacing = design.line_spacing
            if space_after_pt:
                paragraph.space_after = Pt(space_after_pt)
            lead_split = _split_lead_in(line) if (highlight_lead and not bold) else None
            if lead_split is not None:
                lead_text, rest_text = lead_split
                lead_run = paragraph.add_run()
                lead_run.text = lead_text
                lead_run.font.name = font_name
                lead_run.font.size = Pt(font_size)
                lead_run.font.bold = True
                lead_run.font.color.rgb = _rgb(design.primary_color)
                rest_run = paragraph.add_run()
                rest_run.text = rest_text
                rest_run.font.name = font_name
                rest_run.font.size = Pt(font_size)
                rest_run.font.bold = False
                rest_run.font.color.rgb = _rgb(color)
            else:
                paragraph.text = line
                paragraph.font.name = font_name
                paragraph.font.size = Pt(font_size)
                paragraph.font.bold = bold
                paragraph.font.color.rgb = _rgb(color)
        return self._receipt_at(name, text, x, y, width, height, font_size, design.line_spacing, font_name)

    def _header_geometry(
        self, spec: SlideSpec, layout: LayoutSpec, design: DesignTokens
    ) -> tuple[SlotSpec, float, float, SlotSpec | None, bool]:
        """单行标题保持原坐标字号；会换行时先适度缩字号，仍两行则下移分割线与 Callout 并留足间距。"""
        base_title = self._slot_or(
            layout, "title", SlotSpec(name="title", kind=SlotKind.TEXT, x_pt=40, y_pt=34, width_pt=880, height_pt=54)
        )
        base_sub = next((s for s in layout.slots if s.name == "subtitle"), None)
        base_fs = _fit_font(spec.title, base_title.width_pt, base_title.height_pt, design.title_size_pt, 18, design.line_spacing)

        fs_start = int(base_fs)
        for fs in range(fs_start, 19, -1):
            if (
                _measure_lines(spec.title, base_title.width_pt, fs, latin_factor=0.60) == 1
                and _block_height_for_lines(spec.title, base_title.width_pt, fs, design, latin_factor=0.60) <= base_title.height_pt
            ):
                return base_title, float(fs), _HEADER_DIVIDER_Y, base_sub, False

        # 20pt 下限仍放不下单行（长标题 2 行）：扩大标题框并下移分割线与 Callout，保证底边到分割线留白。
        sub_base = base_sub or SlotSpec(name="subtitle", kind=SlotKind.TEXT, x_pt=56, y_pt=108, width_pt=852, height_pt=44)
        for fs in (22.0, 21.0, 20.0):
            for sub_h in (sub_base.height_pt, 40.0, 36.0):
                block_h = _block_height_for_lines(spec.title, base_title.width_pt, fs, design, latin_factor=0.60, max_lines=2)
                title_y = 26.0
                divider_y = title_y + block_h + 8.0
                sub_y = divider_y + 8.0
                callout_bottom = sub_y - 4.0 + (sub_h + 8.0)
                if callout_bottom <= 166.0:
                    title_slot = base_title.model_copy(update={"y_pt": title_y, "height_pt": block_h})
                    sub_slot = sub_base.model_copy(update={"y_pt": sub_y, "height_pt": sub_h}) if base_sub is not None else None
                    return title_slot, fs, divider_y, sub_slot, True

        block_h = _block_height_for_lines(spec.title, base_title.width_pt, 20.0, design, latin_factor=0.60, max_lines=2)
        title_slot = base_title.model_copy(update={"y_pt": 26.0, "height_pt": min(block_h, 66.0)})
        divider_y = title_slot.y_pt + title_slot.height_pt + 6.0
        sub_slot = sub_base.model_copy(update={"y_pt": divider_y + 6.0, "height_pt": 36.0}) if base_sub is not None else None
        return title_slot, 20.0, divider_y, sub_slot, True

    def _header_receipts(self, slide, spec, layout: LayoutSpec, design: DesignTokens) -> list[TextFrameReceipt]:
        slot, font_size, divider_y, _, multiline = self._header_geometry(spec, layout, design)
        _rule(slide, 40, 20, 880, 4, design.primary_color)
        _rule(slide, 40, 20, 96, 4, design.accent_color)
        _decor_rect(slide, 40, divider_y, 880, 1.2, _tint(design.secondary_color, 0.3))
        return [
            self._make_frame(
                slide, "title", spec.title, slot.x_pt, slot.y_pt, slot.width_pt, slot.height_pt,
                font_size, design.title_font, design.primary_color, design,
                bold=True, align=PP_ALIGN.LEFT,
                anchor=MSO_ANCHOR.BOTTOM if multiline else MSO_ANCHOR.MIDDLE,
            )
        ]

    def _subtitle_callout(self, slide, spec, layout: LayoutSpec, design: DesignTokens) -> list[TextFrameReceipt]:
        _, _, _, slot, _ = self._header_geometry(spec, layout, design)
        if slot is None or not spec.key_message.strip():
            return []
        box_y = slot.y_pt - 4
        box_h = slot.height_pt + 8
        _decor_rect(slide, 40, box_y, 880, box_h, _tint(design.primary_color, 0.07), radius_pt=design.corner_radius_pt)
        _rule(slide, 40, box_y, 5, box_h, design.accent_color)
        font_size = _fit_font(spec.key_message, slot.width_pt, slot.height_pt, design.body_size_pt, 12, design.line_spacing)
        return [
            self._make_frame(
                slide, "subtitle", spec.key_message, slot.x_pt, slot.y_pt, slot.width_pt, slot.height_pt,
                font_size, design.body_font, design.text_color, design,
                align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.MIDDLE,
            )
        ]

    def _footer_receipts(self, slide, spec, layout: LayoutSpec, design: DesignTokens, *, language: str = "zh", dark: bool = False) -> list[TextFrameReceipt]:
        color = "CBD5E1" if dark else design.muted_text_color
        if not dark:
            _decor_rect(slide, 40, 495, 880, 1, _tint(design.secondary_color, 0.3))
        slot = self._slot_or(layout, "footer", SlotSpec(name="footer", kind=SlotKind.FOOTER, x_pt=40, y_pt=500, width_pt=880, height_pt=28))
        out = [
            self._make_frame(
                slide, "footer", f"{spec.slide_id} · {'Paper defense' if is_english(language) else '论文答辩'}",
                slot.x_pt, slot.y_pt, 280, slot.height_pt,
                design.caption_size_pt, design.body_font, color, design,
                align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.MIDDLE,
            )
        ]
        formatted_citations = _format_footer_citations(spec.citation_labels)
        if formatted_citations:
            separator = ", " if is_english(language) else "、"
            citations = separator.join(formatted_citations)
            label = f"Source {citations}" if is_english(language) else f"来源 {citations}"
            out.append(
                self._make_frame(
                    slide, "footer_source", label, slot.x_pt + 320, slot.y_pt, slot.width_pt - 320, slot.height_pt,
                    design.caption_size_pt, design.body_font, color, design,
                    align=PP_ALIGN.RIGHT, anchor=MSO_ANCHOR.MIDDLE,
                )
            )
        return out

    @staticmethod
    def _split_bullets(bullets: list[str]) -> tuple[list[str], list[str]]:
        midpoint = max(1, math.ceil(len(bullets) / 2))
        return bullets[:midpoint], bullets[midpoint:] or bullets[:midpoint]

    @staticmethod
    def _slot_or(layout: LayoutSpec, name: str, default: SlotSpec) -> SlotSpec:
        return next((s for s in layout.slots if s.name == name), default)

    def _render_cover(
        self,
        slide,
        spec: SlideSpec,
        layout: LayoutSpec,
        design: DesignTokens,
        *,
        language: str = "zh",
    ) -> tuple[list[TextFrameReceipt], list[str]]:
        fill = slide.background.fill
        fill.solid()
        fill.fore_color.rgb = _rgb(design.primary_color)
        _rule(slide, 0, 0, 10, design.slide_height_pt, design.accent_color)
        _rule(slide, 10, 0, 4, design.slide_height_pt, design.secondary_color)
        _rule(slide, 96, 92, 64, 4, design.accent_color)
        tag = "Thesis Defense" if is_english(language) else "学位论文答辩"
        tag_size = design.caption_size_pt + 3
        tag_receipt = self._make_frame(
            slide, "cover_label", tag, 96, 110, 600, 30,
            tag_size, design.body_font, "E2E8F0", design, bold=True, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.MIDDLE,
        )
        title_slot = self._slot_or(layout, "title", SlotSpec(name="title", kind=SlotKind.TEXT, x_pt=96, y_pt=176, width_pt=800, height_pt=120))
        title_size = _fit_font(spec.title, title_slot.width_pt, title_slot.height_pt, design.title_size_pt + 4, 22, design.line_spacing)
        title_receipt = self._make_frame(
            slide, "title", spec.title, title_slot.x_pt, title_slot.y_pt, title_slot.width_pt, title_slot.height_pt,
            title_size, design.title_font, "FFFFFF", design, bold=True, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.MIDDLE,
        )
        _rule(slide, 96, 312, 120, 4, design.accent_color)
        sub_slot = self._slot_or(layout, "subtitle", SlotSpec(name="subtitle", kind=SlotKind.TEXT, x_pt=96, y_pt=340, width_pt=760, height_pt=90))
        sub_size = _fit_font(spec.key_message, sub_slot.width_pt, sub_slot.height_pt, design.body_size_pt, 14, design.line_spacing)
        sub_receipt = self._make_frame(
            slide, "subtitle", spec.key_message, sub_slot.x_pt, sub_slot.y_pt, sub_slot.width_pt, sub_slot.height_pt,
            sub_size, design.body_font, "E2E8F0", design, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP,
        )
        foot = self._footer_receipts(slide, spec, layout, design, language=language, dark=True)
        return [tag_receipt, title_receipt, sub_receipt, *foot], []


    def _render_bullets_cards(
        self,
        slide,
        spec: SlideSpec,
        layout: LayoutSpec,
        design: DesignTokens,
        *,
        language: str = "zh",
    ) -> tuple[list[TextFrameReceipt], list[str]]:
        receipts = [*self._header_receipts(slide, spec, layout, design), *self._subtitle_callout(slide, spec, layout, design)]
        items = (spec.bullets or [spec.key_message])[:5]
        count = len(items)
        top, total_h = 172.0, 298.0
        gap = design.gutter_pt if count <= 4 else min(design.gutter_pt, 8.0)
        card_h = (total_h - gap * (count - 1)) / count
        if count == 1:
            card_h = min(card_h, 200.0)
        for index, item in enumerate(items):
            y = top + index * (card_h + gap)
            _decor_rect(
                slide, 40, y, 880, card_h, _tint(design.secondary_color, 0.07),
                radius_pt=design.corner_radius_pt, line_rgb=_tint(design.secondary_color, 0.22), line_pt=0.75,
            )
            _rule(slide, 40, y, 4, card_h, design.secondary_color if index % 2 == 0 else design.accent_color)
            badge_h = min(30.0, max(22.0, card_h - 20))
            badge_y = y + (card_h - badge_h) / 2
            _badge(slide, 58, badge_y, 36, badge_h, f"{index + 1:02d}", design.primary_color, design, font_size=12 if badge_h >= 26 else 10)
            text_y = y + 6
            text_h = card_h - 12
            font_size = _fit_font(item, 792, text_h, design.body_size_pt, 11, design.line_spacing)
            receipts.append(self._make_frame(
                slide, f"body-{index + 1}", item, 104, text_y, 800, text_h,
                font_size, design.body_font, design.text_color, design, anchor=MSO_ANCHOR.MIDDLE, highlight_lead=True,
            ))
        receipts.extend(self._footer_receipts(slide, spec, layout, design, language=language))
        return receipts, []

    def _render_summary_cards(
        self,
        slide,
        spec: SlideSpec,
        layout: LayoutSpec,
        design: DesignTokens,
        *,
        language: str = "zh",
    ) -> tuple[list[TextFrameReceipt], list[str]]:
        receipts = [*self._header_receipts(slide, spec, layout, design), *self._subtitle_callout(slide, spec, layout, design)]
        items = (spec.bullets or [spec.key_message])[:5]
        count = len(items)
        top, total_h = 172.0, 298.0
        gap = min(design.gutter_pt, 10.0) if count >= 5 else design.gutter_pt
        positions: list[tuple[float, float, float, float]] = []
        if count == 1:
            positions.append((40, top + 20, 880, 250))
        elif count == 2:
            w = (880 - gap) / 2
            positions.extend([(40, top + 14, w, 270), (40 + w + gap, top + 14, w, 270)])
        elif count == 3:
            h = (total_h - gap) / 2
            w = (880 - gap) / 2
            positions.extend([(40, top, w, h), (40 + w + gap, top, w, h), (40, top + h + gap, 880, h)])
        else:
            rows = 2 if count == 4 else 3
            h = (total_h - gap * (rows - 1)) / rows
            w = (880 - gap) / 2
            for r in range(rows):
                y = top + r * (h + gap)
                if count % 2 == 1 and r == rows - 1:
                    positions.append((40, y, 880, h))
                else:
                    positions.append((40, y, w, h))
                    positions.append((40 + w + gap, y, w, h))
        for index, (item, (x, y, w, h)) in enumerate(zip(items, positions, strict=False)):
            accent = design.secondary_color if index % 2 == 0 else design.accent_color
            _decor_rect(
                slide, x, y, w, h, _tint(design.primary_color, 0.05),
                radius_pt=design.corner_radius_pt, line_rgb=_tint(design.primary_color, 0.18), line_pt=0.75,
            )
            _decor_rect(slide, x, y, w, 4, _rgb(accent), radius_pt=0)
            badge_h = 22.0
            _badge(slide, x + 12, y + (h - badge_h) / 2, 32, badge_h, f"{index + 1:02d}", accent, design, font_size=10.5)
            text_x, text_y, text_w, text_h = x + 52, y + 8, w - 64, h - 16
            font_size = _fit_font(item, text_w, text_h, design.body_size_pt, 11, design.line_spacing)
            receipts.append(self._make_frame(
                slide, f"summary-{index + 1}", item, text_x, text_y, text_w, text_h,
                font_size, design.body_font, design.text_color, design, anchor=MSO_ANCHOR.MIDDLE, highlight_lead=True,
            ))
        receipts.extend(self._footer_receipts(slide, spec, layout, design, language=language))
        return receipts, []

    def _render_two_column(
        self,
        slide,
        spec: SlideSpec,
        layout: LayoutSpec,
        design: DesignTokens,
        *,
        language: str = "zh",
    ) -> tuple[list[TextFrameReceipt], list[str]]:
        receipts = [*self._header_receipts(slide, spec, layout, design), *self._subtitle_callout(slide, spec, layout, design)]
        left_slot = self._slot_or(layout, "left_body", SlotSpec(name="left_body", kind=SlotKind.BULLETS, x_pt=48, y_pt=184, width_pt=404, height_pt=274))
        right_slot = self._slot_or(layout, "right_body", SlotSpec(name="right_body", kind=SlotKind.BULLETS, x_pt=508, y_pt=184, width_pt=404, height_pt=274))
        cards = [
            (left_slot, _tint(design.primary_color, 0.05), design.primary_color),
            (right_slot, _tint(design.secondary_color, 0.06), design.secondary_color),
        ]
        for slot, fill_rgb, bar_hex in cards:
            _decor_rect(
                slide, slot.x_pt - 8, slot.y_pt - 8, slot.width_pt + 16, slot.height_pt + 16, fill_rgb,
                radius_pt=design.corner_radius_pt, line_rgb=_tint(bar_hex, 0.2), line_pt=0.75,
            )
            _rule(slide, slot.x_pt - 8, slot.y_pt - 8, slot.width_pt + 16, 4, bar_hex)
        _decor_rect(slide, 479, 196, 1, 248, _tint(design.muted_text_color, 0.25))
        bullets = spec.bullets or [spec.key_message]
        left, right = (bullets, []) if len(bullets) == 1 else self._split_bullets(bullets)
        for slot, items in ((left_slot, left), (right_slot, right)):
            if not items:
                continue
            text = "\n".join(f"• {item}" for item in items)
            font_size = _fit_font(text, slot.width_pt, slot.height_pt, design.body_size_pt, 12, design.line_spacing)
            receipts.append(self._make_frame(
                slide, slot.name, text, slot.x_pt, slot.y_pt, slot.width_pt, slot.height_pt,
                font_size, design.body_font, design.text_color, design, space_after_pt=8, margin_top_pt=6, highlight_lead=True,
            ))
        receipts.extend(self._footer_receipts(slide, spec, layout, design, language=language))
        return receipts, []

    def _render_figure_or_table(
        self,
        slide,
        spec: SlideSpec,
        layout: LayoutSpec,
        design: DesignTokens,
        table_page: TablePage | None,
        *,
        language: str = "zh",
    ) -> tuple[list[TextFrameReceipt], list[str]]:
        receipts = [*self._header_receipts(slide, spec, layout, design), *self._subtitle_callout(slide, spec, layout, design)]
        visuals: list[str] = []
        for slot in layout.slots:
            if slot.kind in (SlotKind.IMAGE, SlotKind.TABLE):
                asset_path = spec.visual.asset_path if spec.visual else None
                if spec.visual and spec.visual.chart:
                    self._add_native_chart(slide, slot, spec.visual.chart, design)
                    visuals.append("native-chart")
                    continue
                if slot.kind == SlotKind.TABLE and table_page is not None:
                    self._add_native_table(slide, slot, table_page, design)
                    visuals.append("native-table")
                    used_h = sum(table_page.row_heights)
                    remaining_h = (slot.y_pt + slot.height_pt) - (slot.y_pt + used_h)
                    if spec.bullets and remaining_h >= 76.0:
                        receipts.extend(
                            self._table_takeaways(
                                slide, slot.x_pt, slot.y_pt + used_h + 12.0,
                                slot.width_pt, remaining_h - 12.0, spec.bullets[:3], design,
                            )
                        )
                    continue
                if asset_path and Path(asset_path).is_file():
                    _decor_rect(slide, slot.x_pt, slot.y_pt, slot.width_pt, slot.height_pt, _rgb("FFFFFF"), radius_pt=design.corner_radius_pt, line_rgb=_tint(design.muted_text_color, 0.35), line_pt=0.75)
                    resolved = str(Path(asset_path).resolve())
                    inner_slot = slot.model_copy(update={
                        "x_pt": slot.x_pt + 8.0, "y_pt": slot.y_pt + 8.0,
                        "width_pt": max(1.0, slot.width_pt - 16.0),
                        "height_pt": max(1.0, slot.height_pt - 16.0),
                    })
                    rect = self._add_asset(slide, inner_slot, Path(asset_path))
                    visuals.append(resolved)
                    if is_generated_diagram(spec.visual):
                        has_caption = any(s.name == "caption" for s in layout.slots)
                        receipts.extend(
                            overlay_bullets(
                                slide, rect, spec.bullets, design,
                                short_labels=has_caption,
                                card_bottom=slot.y_pt + slot.height_pt,
                            )
                        )
                    continue
                placeholder_text = self._placeholder_text(slot, language)
                if slot.kind == SlotKind.TABLE and spec.bullets:
                    banner = slot.model_copy(update={"height_pt": 64.0})
                    self._add_placeholder(slide, banner, placeholder_text, design)
                    receipts.append(self._receipt(banner, placeholder_text, design.caption_size_pt + 1, 1.2, design.body_font))
                    receipts.extend(
                        self._table_takeaways(
                            slide, slot.x_pt, slot.y_pt + 74.0,
                            slot.width_pt, slot.height_pt - 74.0, spec.bullets[:4], design,
                        )
                    )
                else:
                    self._add_placeholder(slide, slot, placeholder_text, design)
                    receipts.append(self._receipt(slot, placeholder_text, design.caption_size_pt + 2, 1.2, design.body_font))
        if any(s.name == "caption" for s in layout.slots):
            receipts.extend(self._caption_card(slide, spec, layout, design))
        receipts.extend(self._footer_receipts(slide, spec, layout, design, language=language))
        return receipts, visuals

    def _table_takeaways(
        self, slide, x: float, y: float, width: float, height: float, points: list[str], design: DesignTokens
    ) -> list[TextFrameReceipt]:
        count = len(points)
        gap = 10.0
        card_w = (width - gap * (count - 1)) / count
        out: list[TextFrameReceipt] = []
        for index, point in enumerate(points):
            cx = x + index * (card_w + gap)
            accent = design.secondary_color if index % 2 == 0 else design.accent_color
            _decor_rect(
                slide, cx, y, card_w, height, _tint(design.secondary_color, 0.06),
                radius_pt=design.corner_radius_pt, line_rgb=_tint(design.secondary_color, 0.2), line_pt=0.75,
            )
            _rule(slide, cx, y, card_w, 3, accent)
            tx, ty, tw, th = cx + 10, y + 8, card_w - 20, height - 14
            font_size = _fit_font(point, tw, th, min(14.0, design.body_size_pt - 4), 10, design.line_spacing)
            out.append(self._make_frame(
                slide, f"table-note-{index + 1}", point, tx, ty, tw, th,
                font_size, design.body_font, design.text_color, design, anchor=MSO_ANCHOR.MIDDLE, highlight_lead=True,
            ))
        return out

    def _caption_card(self, slide, spec: SlideSpec, layout: LayoutSpec, design: DesignTokens) -> list[TextFrameReceipt]:
        slot = next(s for s in layout.slots if s.name == "caption")
        card_x, card_y = slot.x_pt - 14, 172.0
        card_w, card_h = 920 - card_x, 298.0
        _decor_rect(
            slide, card_x, card_y, card_w, card_h, _tint(design.secondary_color, 0.07),
            radius_pt=design.corner_radius_pt, line_rgb=_tint(design.secondary_color, 0.22), line_pt=0.75,
        )
        _rule(slide, card_x, card_y, card_w, 4, design.secondary_color)
        cap_w = card_w - 28
        cap_x = card_x + 14
        cap_size = max(10.5, design.caption_size_pt - 0.5)
        caption = _caption_text(spec, width_pt=cap_w, font_size=cap_size, max_lines=2)
        points = spec.bullets[:4] if spec.bullets else []
        if not points:
            cap_h = card_h - 32
            font_size = _fit_font(caption, cap_w, cap_h, design.caption_size_pt, 11, design.line_spacing)
            return [self._make_frame(slide, "caption", caption, cap_x, card_y + 16, cap_w, cap_h, font_size, design.body_font, design.primary_color, design, bold=True)]
        # 图注最多 2 行，按实际行数给高度；要点区从图注实际底边起算并留 20pt 卡片底部安全边距。
        cap_h = max(28.0, _block_height_for_lines(caption, cap_w, cap_size, design, latin_factor=0.54, max_lines=2))
        out = [self._make_frame(slide, "caption", caption, cap_x, card_y + 12, cap_w, cap_h, cap_size, design.body_font, design.primary_color, design, bold=True)]
        _decor_rect(slide, cap_x, card_y + 12 + cap_h + 4, cap_w, 0.8, _tint(design.secondary_color, 0.25))
        pts_top = card_y + 12 + cap_h + 14
        pts_bottom = card_y + card_h - 20.0
        avail_h = max(40.0, pts_bottom - pts_top)
        count = len(points)
        gap = 6.0
        item_h = (avail_h - gap * (count - 1)) / count
        text_w = cap_w - 16
        start_font = min(14.0, max(12.0, design.body_size_pt - 3))
        font_size = 10.0
        fs = start_font
        while fs >= 10.0:
            if all(_block_height_for_lines(p, text_w, fs, design, latin_factor=0.58) <= item_h for p in points):
                font_size = fs
                break
            fs -= 0.5
        for index, point in enumerate(points):
            y = pts_top + index * (item_h + gap)
            _decor_rect(slide, cap_x, y + item_h / 2 - 2.5, 5, 5, _rgb(design.accent_color))
            out.append(self._make_frame(
                slide, f"caption-point-{index + 1}", point, cap_x + 12, y, cap_w - 12, item_h,
                font_size, design.body_font, design.text_color, design,
                anchor=MSO_ANCHOR.MIDDLE, highlight_lead=True,
            ))
        return out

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
        kind = layout.kind
        if kind == SlideLayout.TITLE:
            return self._render_cover(slide, spec, layout, design, language=language)
        if kind == SlideLayout.BULLETS:
            return self._render_bullets_cards(slide, spec, layout, design, language=language)
        if kind == SlideLayout.SUMMARY:
            return self._render_summary_cards(slide, spec, layout, design, language=language)
        if kind == SlideLayout.TWO_COLUMN:
            return self._render_two_column(slide, spec, layout, design, language=language)
        if kind == SlideLayout.TIMELINE:
            receipts = [*self._header_receipts(slide, spec, layout, design), *self._subtitle_callout(slide, spec, layout, design)]
            visuals: list[str] = []
            for slot in layout.slots:
                if slot.kind == SlotKind.TIMELINE:
                    frames, drawn = self._add_timeline(slide, slot, spec, design, language=language)
                    receipts.extend(frames)
                    if drawn:
                        visuals.append("native-timeline")
            receipts.extend(self._footer_receipts(slide, spec, layout, design, language=language))
            return receipts, visuals
        return self._render_figure_or_table(slide, spec, layout, design, table_page, language=language)

    @staticmethod
    def _placeholder_text(slot: SlotSpec, language: str) -> str:
        if is_english(language):
            label = "Figure" if slot.kind == SlotKind.IMAGE else "Table"
            return f"[{label} placeholder] No visual asset available"
        label = "图表" if slot.kind == SlotKind.IMAGE else "表格"
        return f"[{label}占位] 这一页没有可用的{label}资产"

    @staticmethod
    def _add_placeholder(slide, slot: SlotSpec, text: str, design: DesignTokens) -> None:
        shape = _decor_rect(
            slide, slot.x_pt, slot.y_pt, slot.width_pt, slot.height_pt,
            _tint(design.muted_text_color, 0.05), radius_pt=design.corner_radius_pt,
            line_rgb=_tint(design.secondary_color, 0.45), line_pt=0.75,
        )
        frame = shape.text_frame
        frame.word_wrap = True
        frame.vertical_anchor = MSO_ANCHOR.MIDDLE
        frame.clear()
        paragraph = frame.paragraphs[0]
        paragraph.text = text
        paragraph.alignment = PP_ALIGN.CENTER
        paragraph.font.name = design.body_font
        paragraph.font.size = Pt(design.caption_size_pt + 2)
        paragraph.font.color.rgb = _rgb(design.muted_text_color)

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
        title_para = chart.chart_title.text_frame.paragraphs[0]
        title_para.font.size = Pt(13)
        title_para.font.bold = True
        title_para.font.name = design.body_font
        title_para.font.color.rgb = _rgb(design.primary_color)
        chart.has_legend = len(spec.series) > 1
        if chart.has_legend:
            chart.legend.position = XL_LEGEND_POSITION.BOTTOM
            chart.legend.include_in_layout = False
            chart.legend.font.name = design.body_font
            chart.legend.font.size = Pt(10.5)
        chart.font.name = design.body_font
        chart.font.size = Pt(10.5)

        palette = [design.primary_color, design.secondary_color, design.accent_color, design.muted_text_color]
        is_line = spec.chart_type == "line"
        for index, series in enumerate(chart.series):
            color = _rgb(palette[index % len(palette)])
            if is_line:
                series.format.line.color.rgb = color
                series.format.line.width = Pt(2.25)
                try:
                    series.marker.size = 6
                except ValueError:
                    pass
            else:
                series.format.fill.solid()
                series.format.fill.fore_color.rgb = color

        plot = chart.plots[0]
        if not is_line:
            try:
                plot.has_data_labels = True
                labels = plot.data_labels
                labels.font.name = design.body_font
                labels.font.size = Pt(10)
                labels.font.color.rgb = _rgb(design.text_color)
                labels.number_format = "0.##"
                labels.number_format_is_linked = False
            except ValueError:
                pass

        category_axis = chart.category_axis
        category_axis.tick_labels.font.name = design.body_font
        category_axis.tick_labels.font.size = Pt(11)
        category_axis.tick_labels.font.color.rgb = _rgb(design.text_color)
        category_axis.format.line.color.rgb = _tint(design.muted_text_color, 0.35)
        value_axis = chart.value_axis
        value_axis.tick_labels.font.name = design.body_font
        value_axis.tick_labels.font.size = Pt(10)
        value_axis.tick_labels.font.color.rgb = _rgb(design.muted_text_color)
        value_axis.has_major_gridlines = True
        value_axis.major_gridlines.format.line.color.rgb = _tint(design.muted_text_color, 0.16)
        value_axis.major_gridlines.format.line.width = Pt(0.75)
        value_axis.format.line.fill.background()

        # 去掉图表区外框，避免生硬边框
        try:
            cs = chart._chartSpace
            for existing in cs.findall(qn("c:spPr")):
                cs.remove(existing)
            cs.append(parse_xml(f"<c:spPr {nsdecls('c', 'a')}><a:noFill/><a:ln><a:noFill/></a:ln></c:spPr>"))
        except Exception:
            pass

    @staticmethod
    def _set_cell_borders(cell, *, bottom_color: str, bottom_pt: float) -> None:
        tcPr = cell._tc.get_or_add_tcPr()
        tags = ("lnL", "lnR", "lnT", "lnB")
        for tag in tags:
            for old in tcPr.findall(qn(f"a:{tag}")):
                tcPr.remove(old)
        width_emu = str(int(bottom_pt * 12700))
        border_xml = {
            "lnL": f'<a:lnL {nsdecls("a")} w="0"><a:noFill/></a:lnL>',
            "lnR": f'<a:lnR {nsdecls("a")} w="0"><a:noFill/></a:lnR>',
            "lnT": f'<a:lnT {nsdecls("a")} w="0"><a:noFill/></a:lnT>',
            "lnB": (
                f'<a:lnB {nsdecls("a")} w="{width_emu}" cap="flat" cmpd="sng" algn="ctr">'
                f'<a:solidFill><a:srgbClr val="{bottom_color[1:]}"/></a:solidFill></a:lnB>'
            ),
        }
        # 逆序插到最前，满足 DrawingML tcPr 子元素顺序（lnL/lnR/lnT/lnB 在 fill 之前）
        for tag in reversed(tags):
            tcPr.insert(0, parse_xml(border_xml[tag]))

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

        # 判断数值列：非表头单元格里数字占比 >= 0.6 视为数值列，右对齐
        numeric_columns = []
        for col in range(column_count):
            cells = [row[col].strip() for row in page.rows[page.header_rows:] if col < len(row)]
            non_empty = [c for c in cells if c]
            numeric = sum(1 for c in non_empty if parse_number(c) is not None)
            numeric_columns.append(bool(non_empty) and numeric / len(non_empty) >= 0.6)

        hairline = "#D9DEE7"
        for row in range(row_count):
            table.rows[row].height = Pt(page.row_heights[row])
            for column in range(column_count):
                cell = table.cell(row, column)
                cell.text = page.rows[row][column]
                cell.margin_left = Pt(CELL_MARGIN_X)
                cell.margin_right = Pt(CELL_MARGIN_X)
                cell.margin_top = Pt(CELL_MARGIN_Y)
                cell.margin_bottom = Pt(CELL_MARGIN_Y)
                cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                cell.text_frame.word_wrap = True
                cell.fill.solid()
                is_header = row < page.header_rows
                if is_header:
                    cell.fill.fore_color.rgb = _rgb(design.primary_color)
                    color = "FFFFFF"
                else:
                    cell.fill.fore_color.rgb = _tint(design.secondary_color, 0.05) if row % 2 == 0 else _rgb("FFFFFF")
                    color = design.text_color
                align = PP_ALIGN.RIGHT if numeric_columns[column] else PP_ALIGN.LEFT
                for paragraph in cell.text_frame.paragraphs:
                    paragraph.alignment = align
                    paragraph.font.name = design.body_font
                    paragraph.font.size = Pt(page.font_size)
                    paragraph.font.bold = is_header
                    paragraph.font.color.rgb = _rgb(color)
                    paragraph.line_spacing = 1.1
                    paragraph.space_after = Pt(0)
                    paragraph.space_before = Pt(0)

                if is_header and row == page.header_rows - 1:
                    FixedTemplateRenderer._set_cell_borders(cell, bottom_color=design.primary_color, bottom_pt=1.5)
                elif is_header:
                    FixedTemplateRenderer._set_cell_borders(cell, bottom_color="#CBD5E1", bottom_pt=0.5)
                elif row == row_count - 1:
                    FixedTemplateRenderer._set_cell_borders(cell, bottom_color=design.primary_color, bottom_pt=1.2)
                else:
                    FixedTemplateRenderer._set_cell_borders(cell, bottom_color=hairline, bottom_pt=0.5)

    @staticmethod
    def _add_asset(slide, slot: SlotSpec, path: Path) -> tuple[float, float, float, float]:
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
        return left, top, width, height

    def _add_timeline(
        self,
        slide,
        slot: SlotSpec,
        spec: SlideSpec,
        design: DesignTokens,
        *,
        language: str = "zh",
    ) -> tuple[list[TextFrameReceipt], bool]:
        points = spec.timeline
        if not points:
            label = self._placeholder_text(slot, language)
            self._add_placeholder(slide, slot, label, design)
            return [self._receipt(slot, label, design.caption_size_pt + 2, 1.2, design.body_font)], False

        pad = 8.0
        axis_y = slot.y_pt + 22
        column = slot.width_pt / len(points)
        _rule(slide, slot.x_pt, axis_y - 1.5, slot.width_pt, 3, design.secondary_color)

        card_y = axis_y + 22
        card_h = slot.y_pt + slot.height_pt - card_y
        card_w = column - pad * 2
        label_h = 26.0
        text_top_gap = label_h + 12

        receipts: list[TextFrameReceipt] = []
        for index, point in enumerate(points):
            cx = slot.x_pt + (index + 0.5) * column
            card_x = cx - card_w / 2
            dot_size = 28.0
            _badge(slide, cx - dot_size / 2, axis_y - dot_size / 2, dot_size, dot_size, f"{index + 1:02d}", design.primary_color, design, font_size=11)
            _decor_rect(slide, card_x, card_y, card_w, card_h, _tint(design.primary_color, 0.06), radius_pt=design.corner_radius_pt)
            _rule(slide, card_x, card_y, card_w, 3, design.accent_color if index % 2 else design.secondary_color)

            label_x, label_y, label_w = card_x + 10, card_y + 12, card_w - 20
            label_size = _fit_font(point.label, label_w, label_h, design.caption_size_pt + 1, 10, design.line_spacing)
            receipts.append(self._make_frame(
                slide, f"timeline-label-{index + 1}", point.label, label_x, label_y, label_w, label_h,
                label_size, design.title_font, design.primary_color, design, bold=True, anchor=MSO_ANCHOR.MIDDLE,
            ))
            text_y = label_y + text_top_gap
            text_h = card_y + card_h - 10 - text_y
            content_size = _fit_font(point.text, label_w, text_h, design.body_size_pt - 4, 10, design.line_spacing)
            receipts.append(self._make_frame(
                slide, f"timeline-text-{index + 1}", point.text, label_x, text_y, label_w, text_h,
                content_size, design.body_font, design.text_color, design, align=PP_ALIGN.LEFT,
            ))
        return receipts, True



    @staticmethod
    def _receipt(
        slot: SlotSpec,
        text: str,
        font_size: float,
        line_spacing: float,
        font_name: str,
    ) -> TextFrameReceipt:
        return FixedTemplateRenderer._receipt_at(
            slot.name,
            text,
            slot.x_pt,
            slot.y_pt,
            slot.width_pt,
            slot.height_pt,
            font_size,
            line_spacing,
            font_name,
        )

    @staticmethod
    def _receipt_at(
        name: str,
        text: str,
        x: float,
        y: float,
        width: float,
        height: float,
        font_size: float,
        line_spacing: float,
        font_name: str,
    ) -> TextFrameReceipt:
        required = estimate_text_height(text, width, font_size, line_spacing)
        return TextFrameReceipt(
            slot_name=name,
            text=text,
            x_pt=x,
            y_pt=y,
            width_pt=width,
            height_pt=height,
            font_name=font_name,
            font_size_pt=font_size,
            required_height_pt=round(required, 1),
            overflow=required > height + 0.5,
        )

    @staticmethod
    def _safe_filename(title: str) -> str:
        name = re.sub(r'[\\/:*?"<>|]+', "_", title).strip(" .")
        name = name[:60] or "PaperStage"
        # Windows treats these as device names even with an extension.
        if name.upper() in _RESERVED_FILENAMES or name.upper().split(".")[0] in _RESERVED_FILENAMES:
            name = f"paper-{name}"
        return name + ".pptx"


def is_generated_diagram(visual) -> bool:
    """判断这张图是不是本项目生成的无标注概念图（路径约定 assets/generated/）。"""
    return bool(
        visual is not None
        and visual.kind == VisualKind.DIAGRAM
        and visual.asset_path
        and "generated" in Path(visual.asset_path).parts
    )


def overlay_bullets(
    slide,
    rect: tuple[float, float, float, float],
    bullets: list[str],
    design: DesignTokens,
    *,
    short_labels: bool = False,
    card_bottom: float | None = None,
) -> list[TextFrameReceipt]:
    """在生成的概念图底部留白区叠加标签。

    右侧已展示完整要点时（short_labels=True）只放冒号前的短标签，避免整句重复；
    所有标签统一字号、最多两行，严格收在卡片底边安全边距之内。
    """
    items = bullets[:5]
    if not items:
        return []
    labels = [_short_overlay_label(b) if short_labels else b for b in items]
    if short_labels:
        labels = [label for label in labels if label.strip()]
        if not labels:
            return []

    left, top, width, height = rect
    card_floor = (card_bottom - 14.0) if card_bottom is not None else top + height
    band_top = top + height * 0.56
    band_bottom = min(top + height * 0.98, card_floor)
    if band_bottom - band_top < 32.0:
        band_top = band_bottom - 32.0
    band_height = max(30.0, band_bottom - band_top)

    backing = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE,
        Pt(left),
        Pt(band_top),
        Pt(width),
        Pt(band_height),
    )
    backing.fill.solid()
    backing.fill.fore_color.rgb = RGBColor.from_string("FFFFFF")
    backing.line.fill.background()
    _no_theme_shadow(backing)

    column = width / len(labels)
    pad = 4.0
    box_width = column - pad * 2
    box_height = band_height - pad * 2
    start_font = max(11.0, design.body_size_pt - 4)
    font_size = 8.5
    fs = start_font
    while fs >= 8.5:
        fits = all(
            _measure_lines(label, box_width, fs, latin_factor=0.58) <= 2
            and _block_height_for_lines(label, box_width, fs, design, latin_factor=0.58, max_lines=2) <= box_height
            for label in labels
        )
        if fits:
            font_size = fs
            break
        fs -= 0.5

    receipts: list[TextFrameReceipt] = []
    for index, label in enumerate(labels):
        x = left + index * column + pad
        shape = slide.shapes.add_textbox(Pt(x), Pt(band_top + pad), Pt(box_width), Pt(box_height))
        frame = shape.text_frame
        frame.word_wrap = True
        frame.margin_left = Pt(2)
        frame.margin_right = Pt(2)
        frame.margin_top = Pt(1)
        frame.margin_bottom = Pt(1)
        frame.vertical_anchor = MSO_ANCHOR.MIDDLE
        frame.clear()
        paragraph = frame.paragraphs[0]
        paragraph.text = label
        paragraph.alignment = PP_ALIGN.CENTER
        paragraph.font.name = design.body_font
        paragraph.font.size = Pt(font_size)
        paragraph.font.color.rgb = _rgb(design.text_color)
        paragraph.line_spacing = design.line_spacing
        required = estimate_text_height(label, box_width, font_size, design.line_spacing)
        receipts.append(TextFrameReceipt(
            slot_name=f"overlay-{index + 1}",
            text=label,
            x_pt=x,
            y_pt=band_top + pad,
            width_pt=box_width,
            height_pt=box_height,
            font_name=design.body_font,
            font_size_pt=font_size,
            required_height_pt=round(required, 1),
            overflow=required > box_height + 0.5,
        ))
    return receipts


def warning_for_slide(spec: SlideSpec) -> list[str]:
    warnings = []
    if spec.visual:
        warnings.append("视觉对象使用固定模板占位")
    if spec.layout == SlideLayout.TIMELINE and not spec.timeline:
        warnings.append("时间线页缺少时间点数据，已用占位框代替")
    return warnings

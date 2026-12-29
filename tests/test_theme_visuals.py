from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.enum.text import PP_ALIGN

from paperstage.domain.models import (
    THEME_PRESETS,
    ChartSeries,
    ChartSpec,
    DeckSpec,
    DesignTokens,
    Outline,
    OutlineSlide,
    PaperMeta,
    SlideLayout,
    SlideSpec,
    TimelinePoint,
    VisualKind,
    VisualSpec,
)
from paperstage.rendering.layouts import academic_layouts, layout_id_for
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.renderer import FixedTemplateRenderer
from paperstage.rendering.tables import paginate_table
from paperstage.domain.models import SlotKind, SlotSpec
from pptx import Presentation


def _deck(layouts_kind: list[SlideLayout], *, language: str = "zh", theme: str = "academic") -> DeckSpec:
    layouts = academic_layouts()
    slides = []
    outline = []
    for index, kind in enumerate(layouts_kind, start=1):
        sid = f"S{index:02d}"
        visual = None
        bullets = ["要点一：结论先行的短判断", "要点二：用数据支撑核心观点", "要点三：证据可回溯"]
        timeline = ()
        if kind == SlideLayout.FIGURE:
            visual = VisualSpec(
                kind=VisualKind.CHART, description="图 1 对比柱状图",
                chart=ChartSpec(chart_type="column", title="对比", categories=["A", "B"], series=[ChartSeries(name="M1", values=[10.0, 20.5]), ChartSeries(name="M2", values=[15.0, 25.0])]),
            )
        elif kind == SlideLayout.TABLE:
            visual = VisualSpec(
                kind=VisualKind.TABLE, description="表 1",
                table_rows=[["方法", "分数"], ["A", "91.2"], ["B", "88.5"]], table_header_rows=1,
            )
        elif kind == SlideLayout.TIMELINE:
            timeline = (
                TimelinePoint(label="阶段一", text="搭建证据索引。"),
                TimelinePoint(label="阶段二", text="生成大纲并审批。"),
            )
        slides.append(SlideSpec(
            slide_id=sid, title=f"标题 {index}", key_message="核心结论一句话", bullets=bullets,
            visual=visual, speaker_notes="备注", evidence_ids=["EV-001"], layout=kind,
            layout_id=layout_id_for(kind, layouts), citation_labels=["[1]"], timeline=timeline,
        ))
        outline.append(OutlineSlide(
            slide_id=sid, title=f"标题 {index}", objective="o", key_message="核心结论一句话",
            evidence_ids=["EV-001"], duration_seconds=60, layout=kind,
        ))
    return DeckSpec(
        paper=PaperMeta(title="示例论文", authors=["作者甲"], institution="示例大学"),
        outline=Outline(slides=outline, target_duration_seconds=900),
        slides=slides, design=DesignTokens.for_theme(theme), theme=theme, layouts=layouts, output_language=language,
    )


def test_theme_presets_keep_academic_and_support_named_themes():
    assert DesignTokens().primary_color == "#1F4E79"
    assert DesignTokens.for_theme("academic").model_dump() == DesignTokens().model_dump()
    for name in ("navy", "crimson", "forest", "slate"):
        tokens = DesignTokens.for_theme(name)
        assert tokens.primary_color == THEME_PRESETS[name]["primary_color"]
        assert tokens.theme_name == name
    override = DesignTokens(theme_name="crimson", primary_color="#123456")
    assert override.primary_color == "#123456"
    assert override.secondary_color == THEME_PRESETS["crimson"]["secondary_color"]


def test_summary_layout_differs_from_bullets_layout(tmp_path):
    all_layouts = academic_layouts()
    assert layout_id_for(SlideLayout.SUMMARY, all_layouts) != layout_id_for(SlideLayout.BULLETS, all_layouts)
    layouts = {l.kind: [s.name for s in l.slots] for l in all_layouts}
    assert layouts[SlideLayout.SUMMARY] != layouts[SlideLayout.BULLETS]

    r = FixedTemplateRenderer().render(_deck([SlideLayout.BULLETS, SlideLayout.SUMMARY]), tmp_path)
    names = [[f.slot_name for f in page.text_frames] for page in r.slides[1:]]
    assert [n for n in names[0] if n.startswith("body-")] == ["body-1", "body-2", "body-3"]
    assert [n for n in names[1] if n.startswith("summary-")] == [
        "summary-1", "summary-2", "summary-3",
    ]


def test_native_chart_colors_fonts_and_data_labels(tmp_path):
    deck = _deck([SlideLayout.FIGURE], theme="forest")
    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    pres = Presentation(receipt.pptx_path)
    chart = next(sh.chart for s in pres.slides for sh in s.shapes if sh.has_chart)

    palette = [deck.design.primary_color, deck.design.secondary_color]
    for series, color in zip(chart.series, palette):
        assert series.format.fill.fore_color.rgb == RGBColor.from_string(color[1:])
    assert chart.category_axis.tick_labels.font.size.pt == 11
    assert chart.value_axis.tick_labels.font.size.pt >= 10
    assert chart.plots[0].has_data_labels is True


def test_native_table_margins_alignment_and_academic_borders(tmp_path):
    deck = _deck([SlideLayout.TABLE])
    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    pres = Presentation(receipt.pptx_path)
    table = next(sh.table for s in pres.slides for sh in s.shapes if sh.has_table)

    assert table.cell(1, 0).margin_left.pt == 6
    assert table.cell(1, 0).margin_top.pt == 3
    assert table.cell(1, 0).text_frame.paragraphs[0].alignment == PP_ALIGN.LEFT
    assert table.cell(1, 1).text_frame.paragraphs[0].alignment == PP_ALIGN.RIGHT

    header_tcPr = table.cell(0, 0)._tc.tcPr
    assert header_tcPr.find("{http://schemas.openxmlformats.org/drawingml/2006/main}lnL") is not None
    lnB = header_tcPr.find("{http://schemas.openxmlformats.org/drawingml/2006/main}lnB")
    assert lnB is not None and lnB.find("{http://schemas.openxmlformats.org/drawingml/2006/main}solidFill") is not None


def test_decorations_have_no_shadow_and_stay_out_of_receipts(tmp_path):
    deck = _deck([SlideLayout.BULLETS, SlideLayout.SUMMARY, SlideLayout.TWO_COLUMN, SlideLayout.TIMELINE])
    r = FixedTemplateRenderer().render(deck, tmp_path)
    pres = Presentation(r.pptx_path)
    for page_idx, page in enumerate(r.slides):
        slot_names = [f.slot_name for f in page.text_frames]
        assert len(slot_names) == len(set(slot_names))
        if page_idx > 0:
            assert slot_names[0] == "title"
            assert "subtitle" in slot_names and "footer" in slot_names and slot_names[-1].startswith("footer")
            assert not any(n.startswith("summary-") and "body" in n for n in slot_names)
        assert page.overflow is False
    for s in pres.slides:
        for sh in s.shapes:
            if sh.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE:
                assert sh.shadow.inherit is False


def test_cover_and_footer_labels_follow_output_language(tmp_path):
    deck_zh = _deck([SlideLayout.BULLETS], language="zh")
    deck_en = _deck([SlideLayout.BULLETS], language="en")
    zh = FixedTemplateRenderer().render(deck_zh, tmp_path / "zh")
    en = FixedTemplateRenderer().render(deck_en, tmp_path / "en")

    zh_cover = {f.slot_name: f.text for f in zh.slides[0].text_frames}
    en_cover = {f.slot_name: f.text for f in en.slides[0].text_frames}
    assert zh_cover["cover_label"] == "学位论文答辩"
    assert en_cover["cover_label"] == "Thesis Defense"

    zh_text = [f.text for page in zh.slides for f in page.text_frames]
    en_text = [f.text for page in en.slides for f in page.text_frames]
    assert any("论文答辩" in t for t in zh_text) and not any("Paper defense" in t for t in zh_text)
    assert any("Paper defense" in t for t in en_text) and any("Source" in t for t in en_text)
    assert RenderQA(require_screenshots=False).review(deck_zh, zh).passed
    assert RenderQA(require_screenshots=False).review(deck_en, en).passed


def test_table_takeaways_and_four_caption_bullets_pass_qa(tmp_path):
    deck = _deck([SlideLayout.TABLE, SlideLayout.FIGURE])
    deck.slides[1].bullets = [
        "要点一：第一条支撑数据",
        "要点二：第二条支撑数据",
        "要点三：第三条支撑数据",
        "要点四：第四条支撑数据",
    ]
    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    table_slots = [f.slot_name for f in receipt.slides[1].text_frames]
    figure_slots = [f.slot_name for f in receipt.slides[2].text_frames]
    assert [n for n in table_slots if n.startswith("table-note-")] == [
        "table-note-1", "table-note-2", "table-note-3",
    ]
    assert [n for n in figure_slots if n.startswith("caption-point-")] == [
        "caption-point-1", "caption-point-2", "caption-point-3", "caption-point-4",
    ]
    assert RenderQA(require_screenshots=False).review(deck, receipt).passed


def test_lead_in_emphasis_and_bracket_aware_citations(tmp_path):
    from paperstage.domain.models import EvidenceItem, EvidenceKind
    from paperstage.features.writing.slide_agents import _citations as agent_citations
    from paperstage.features.writing.slide_writer import HeuristicSlideWriter

    deck = _deck([SlideLayout.BULLETS])
    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    pres = Presentation(receipt.pptx_path)
    bullet_runs = [
        run
        for shape in pres.slides[1].shapes
        if shape.has_text_frame
        for para in shape.text_frame.paragraphs
        for run in para.runs
        if run.text == "要点一："
    ]
    assert bullet_runs and bullet_runs[0].font.bold is True

    items = [
        EvidenceItem(
            evidence_id="EV-001",
            kind=EvidenceKind.METHOD,
            section="Method",
            quote="q",
            citation="[35,2,5], [38,24,15], [9]",
        )
    ]
    assert agent_citations(items) == ["[35,2,5]", "[38,24,15]", "[9]"]
    assert HeuristicSlideWriter._citations(items) == ["[35,2,5]", "[38,24,15]", "[9]"]

import json

from pptx import Presentation

from paperstage.domain.models import (
    DesignTokens,
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    Outline,
    OutlineSlide,
    PaperMeta,
    SlideLayout,
    VisualKind,
    VisualSpec,
)
from paperstage.features.writing.slide_agents import (
    SlideAssembler,
    TableSlideAgent,
    TextResult,
    VisualResult,
    VisualSlideAgent,
    source_labels,
)
from paperstage.features.writing.slide_writer import build_specialist_slide_writer
from paperstage.llm.chat import ChatClient
from paperstage.rendering.layouts import academic_layouts
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.renderer import FixedTemplateRenderer
from paperstage.domain.models import DeckSpec, Outline as _Outline
from paperstage.rendering.layouts import layout_id_for


def _evidence(tmp_path, *, with_asset: bool = True, with_rows: bool = False) -> EvidenceIndex:
    asset = None
    if with_asset:
        from PIL import Image
        image_path = tmp_path / "figure.png"
        Image.new("RGB", (400, 240), "#1D4E79").save(image_path)
        asset = str(image_path)
    return EvidenceIndex(
        paper=PaperMeta(title="Attention Is All You Need", language="en"),
        items=[
            EvidenceItem(
                evidence_id="EV-001", kind=EvidenceKind.METHOD, section="3.2", page=4,
                locator="p.4", quote="Multi-head attention allows attending to different positions.",
                citation="[35,2,5], [38,24,15]",
            ),
            EvidenceItem(
                evidence_id="EV-002", kind=EvidenceKind.FIGURE, section="3.2", page=4,
                locator="p.4", figure_label="图 1", quote="Architecture diagram",
                asset_path=asset, citation="[13], [7]",
            ),
            EvidenceItem(
                evidence_id="EV-003", kind=EvidenceKind.TABLE, section="5.1", page=8,
                locator="p.8", figure_label="表 2", quote="BLEU results table",
                asset_path=asset,
                table_rows=[
                    ["Model", "BLEU EN-DE (%)"],
                    ["Base", "28.4"],
                    ["Big", "28.4" if not with_rows else "29.1"],
                ] if with_rows else None,
                table_header_rows=1 if with_rows else None,
            ),
        ],
    )


def _slide(sid: str, evidence_ids: list[str], layout: SlideLayout = SlideLayout.FIGURE, title: str = "Positional Encoding") -> OutlineSlide:
    return OutlineSlide(
        slide_id=sid, title=title, objective="Explain mechanism", key_message="Core claim",
        evidence_ids=evidence_ids, duration_seconds=90, layout=layout,
    )


def _text(slide: OutlineSlide) -> TextResult:
    return TextResult(
        slide_id=slide.slide_id, title=slide.title, key_message=slide.key_message,
        bullets=["Mechanism insight: concise claim", "Evidence detail: grounded result"],
        speaker_notes="Notes", evidence_ids=slide.evidence_ids,
    )


def test_table_agent_without_ocr_reader_uses_original_image_without_warning(tmp_path):
    evidence = _evidence(tmp_path)
    slide = _slide("S01", ["EV-003"], SlideLayout.TABLE)

    result = TableSlideAgent(reader=None).plan(slide, evidence)

    assert result is not None
    assert result.rows == []
    assert not result.warning
    assert result.asset_path == evidence.items[2].asset_path

    assembled = SlideAssembler.assemble(slide, evidence, _text(slide), None, result, academic_layouts(), language="en")
    assert assembled.visual.kind == VisualKind.FIGURE
    assert assembled.visual.asset_path == result.asset_path
    assert assembled.layout == SlideLayout.FIGURE
    assert "transcription failed" not in assembled.speaker_notes.lower()
    assert "转录失败" not in assembled.speaker_notes


def test_specialist_builder_only_creates_table_reader_when_ocr_enabled(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_VISION_MODEL", "test-vision")

    writer_off = build_specialist_slide_writer(offline=False, table_ocr=False)
    assert writer_off.table_agent.reader is None

    writer_on = build_specialist_slide_writer(offline=False, table_ocr=True)
    assert writer_on.table_agent.reader is not None


def test_visual_agent_figure_proposal_attaches_real_asset_and_falls_back_without_asset(tmp_path):
    evidence = _evidence(tmp_path)
    slide = _slide("S01", ["EV-001", "EV-002"])

    def complete_fig(system: str, user: str) -> str:
        return json.dumps({"visual": {"kind": "figure", "description": "Transformer architecture", "evidence_id": "EV-002"}})

    result = VisualSlideAgent(ChatClient(complete=complete_fig), language="en").plan(slide, evidence, DesignTokens())
    assert result.visual is not None
    assert result.visual.kind == VisualKind.FIGURE
    assert result.visual.asset_path == evidence.items[1].asset_path

    # 引用的文字证据没有原图、本页也没有其他图片资产时，返回 None 而不是空 FIGURE
    text_only = evidence.model_copy(update={"items": [evidence.items[0]]})
    only_text_slide = _slide("S02", ["EV-001"])
    result_none = VisualSlideAgent(
        ChatClient(complete=lambda s, u: json.dumps({"visual": {"kind": "figure", "description": "Arch", "evidence_id": "EV-001"}})),
        language="en",
    ).plan(only_text_slide, text_only, DesignTokens())
    assert result_none.visual is None


def test_visual_agent_chart_proposal_uses_real_table_rows_when_available(tmp_path):
    evidence = _evidence(tmp_path, with_rows=True)
    # 标题不含“结果/performance”关键词，显式 chart 提案仍应从本页表格数据生成原生图
    slide = _slide("S01", ["EV-001", "EV-003"], SlideLayout.BULLETS, title="Model Capacity Scaling")

    def complete_chart(system: str, user: str) -> str:
        return json.dumps({"visual": {"kind": "chart", "description": "BLEU comparison", "evidence_id": "EV-003"}})

    result = VisualSlideAgent(ChatClient(complete=complete_chart), language="en").plan(slide, evidence, DesignTokens())
    assert result.visual is not None
    assert result.visual.kind == VisualKind.CHART
    assert result.visual.chart is not None
    assert result.visual.asset_path is None

    assembled = SlideAssembler.assemble(slide, evidence, _text(slide), result, None, academic_layouts(), language="en")
    assert assembled.layout == SlideLayout.FIGURE
    assert assembled.visual.chart is not None


def test_unbacked_chart_or_table_visual_downgrades_to_bullets_not_placeholder(tmp_path):
    evidence = _evidence(tmp_path, with_asset=False)
    layouts = academic_layouts()
    slides = []
    outline_slides = []
    for index, layout in enumerate((SlideLayout.FIGURE, SlideLayout.TABLE), start=1):
        slide = _slide(f"S{index:02d}", ["EV-001"], layout)
        visual = VisualResult(slide.slide_id, VisualSpec(kind=VisualKind.CHART, description="Suggested line chart"))
        spec = SlideAssembler.assemble(slide, evidence, _text(slide), visual, None, layouts, language="en")
        assert spec.layout == SlideLayout.BULLETS
        assert spec.layout_id == layout_id_for(SlideLayout.BULLETS, layouts)
        slides.append(spec)
        outline_slides.append(slide)

    deck = DeckSpec(
        paper=evidence.paper,
        outline=Outline(slides=outline_slides, target_duration_seconds=900),
        slides=slides,
        design=DesignTokens(),
        layouts=layouts,
        output_language="en",
    )
    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    pres = Presentation(receipt.pptx_path)
    all_text = [
        shape.text_frame.text
        for s in pres.slides
        for shape in s.shapes
        if shape.has_text_frame
    ]
    assert not any("placeholder" in t.lower() and "visual asset" in t.lower() for t in all_text)
    assert not any("没有可用" in t for t in all_text)
    assert RenderQA(require_screenshots=False).review(deck, receipt).passed


def test_citation_labels_use_paper_provenance_and_footer_merges_legacy_brackets(tmp_path):
    items = [
        EvidenceItem(
            evidence_id="EV-001", kind=EvidenceKind.METHOD, section="3.2", page=4, locator="p.4",
            quote="q", citation="[35,2,5], [38,24,15]",
        ),
        EvidenceItem(
            evidence_id="EV-002", kind=EvidenceKind.FIGURE, section="3.2", page=4, locator="p.4",
            figure_label="图 1", quote="fig", citation="[13], [7]",
        ),
    ]
    assert source_labels(items, "zh") == ["p.4", "图 1"]
    assert source_labels(items, "en") == ["p.4", "Figure 1"]

    evidence = _evidence(tmp_path)
    slide = _slide("S01", ["EV-001", "EV-002"], SlideLayout.BULLETS)
    spec = SlideAssembler.assemble(slide, evidence, _text(slide), None, None, academic_layouts(), language="zh")
    assert spec.citation_labels == ["p.4", "图 1"]
    assert not any("35" in label for label in spec.citation_labels)

    # 旧项目存的 [5, 2, 35]、[10] 混排标签在渲染页脚时合并成单个括号
    spec.citation_labels = ["[5, 2, 35]", "[10]", "图 2"]
    deck = DeckSpec(
        paper=evidence.paper,
        outline=_Outline(slides=[slide], target_duration_seconds=900),
        slides=[spec],
        design=DesignTokens(),
        layouts=academic_layouts(),
        output_language="zh",
    )
    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    frames = {f.slot_name: f.text for f in receipt.slides[-1].text_frames}
    assert frames["footer_source"] == "来源 [2, 5, 10, 35]、图 2"


def test_long_english_bullets_on_generated_diagram_never_overflow_or_hit_footer(tmp_path):
    from PIL import Image as _Image

    evidence = _evidence(tmp_path)
    generated_dir = tmp_path / "assets" / "generated"
    generated_dir.mkdir(parents=True, exist_ok=True)
    img_path = generated_dir / "S02.png"
    _Image.new("RGB", (1536, 1024), "#FFFFFF").save(img_path)

    slide = _slide("S02", ["EV-001"], SlideLayout.FIGURE)
    text = _text(slide). __class__(
        slide_id=slide.slide_id, title=slide.title,
        key_message="Convolutional models stack layers",
        bullets=[
            "Convolutional route: Extended Neural GPU, ByteNet and ConvS2S cut sequential computation with CNNs",
            "Local kernels: width-k layers (k < n) connect only nearby positions",
            "Connectivity price: spanning all position pairs demands O(n/k) stacked convolutional layers",
            "Attention so far: only a supplement to recurrence or convolution, never the sole mechanism",
        ],
        speaker_notes="notes", evidence_ids=slide.evidence_ids,
    )
    spec = SlideAssembler.assemble(slide, evidence, text, None, None, academic_layouts(), language="en")
    spec.layout = SlideLayout.FIGURE
    spec.layout_id = layout_id_for(SlideLayout.FIGURE, academic_layouts())
    spec.visual = VisualSpec(
        kind=VisualKind.DIAGRAM, description="Conceptual pipeline",
        asset_path=str(img_path),
    )
    deck = DeckSpec(
        paper=evidence.paper,
        outline=Outline(slides=[slide], target_duration_seconds=900),
        slides=[spec], design=DesignTokens(), layouts=academic_layouts(), output_language="en",
    )
    receipt = FixedTemplateRenderer().render(deck, tmp_path / "out")
    page = receipt.slides[-1]
    overlays = [f for f in page.text_frames if f.slot_name.startswith("overlay-")]
    assert len(overlays) == 4
    # 右侧图注卡已展示完整 4 条要点，图下只放冒号前的短标题，不重复整句全文。
    assert [f.text for f in overlays] == [
        "Convolutional route", "Local kernels", "Connectivity price", "Attention so far",
    ]
    assert all(not f.overflow for f in overlays)
    assert all(f.y_pt + f.height_pt < 456.0 for f in overlays)
    assert page.overflow is False
    assert RenderQA(require_screenshots=False).review(deck, receipt).passed

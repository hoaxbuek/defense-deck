from pathlib import Path

from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.oxml.ns import qn

from paperstage.domain.models import (
    DeckSpec,
    DesignTokens,
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    Outline,
    OutlineSlide,
    PaperMeta,
    SlideLayout,
    SlideSpec,
    VisualKind,
    VisualSpec,
)
from paperstage.features.writing.slide_agents import (
    HeuristicTextAgent,
    SlideAssembler,
    SpecialistSlideWriter,
    TableSlideAgent,
    VisualSlideAgent,
)
from paperstage.features.writing.slide_writer import HeuristicSlideWriter
from paperstage.llm.chat import ChatClient
from paperstage.features.writing.slide_agents import TextSlideAgent
from paperstage.rendering.layouts import academic_layouts, layout_id_for
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.renderer import FixedTemplateRenderer, _caption_text, _measure_lines


def _find_divider_y(pres, slide_index: int) -> float:
    """找标题下方宽 880pt、高 1.2pt 的水平分割线 y 坐标。"""
    slide = pres.slides[slide_index]
    candidates = [
        sh.top / 12700.0
        for sh in slide.shapes
        if abs(sh.width / 12700.0 - 880.0) < 1.0 and abs(sh.height / 12700.0 - 1.2) < 0.3
        and 60.0 < sh.top / 12700.0 < 130.0
    ]
    assert candidates, "未找到标题下方的水平分割线"
    return candidates[0]


def test_two_line_and_long_titles_keep_clear_gap_above_divider(tmp_path):
    layouts = academic_layouts()
    long_titles = [
        "Results: 28.4 BLEU EN-DE, 41.8 BLEU EN-FR at a Fraction of Cost (Table 2)",
        "Ablations: Key Size Matters, Positional Encoding Choice Does Not (Table 3)",
        "背景研究：一个非常非常长的中文标题用来测试折行情况下的分割线留白与自适应高度问题",
    ]
    single_title = "Short Title"
    slides, outline = [], []
    for i, title in enumerate([single_title, *long_titles], start=1):
        slides.append(SlideSpec(
            slide_id=f"S{i:02d}", title=title, key_message="核心结论一句话",
            bullets=["要点一：结论先行", "要点二：数据支撑"], speaker_notes="n",
            evidence_ids=["EV-001"], layout=SlideLayout.BULLETS,
            layout_id=layout_id_for(SlideLayout.BULLETS, layouts), citation_labels=["p.2"],
        ))
        outline.append(OutlineSlide(
            slide_id=f"S{i:02d}", title=title, objective="o", key_message="核心结论一句话",
            evidence_ids=["EV-001"], duration_seconds=60, layout=SlideLayout.BULLETS,
        ))
    deck = DeckSpec(
        paper=PaperMeta(title="T"), outline=Outline(slides=outline, target_duration_seconds=900),
        slides=slides, design=DesignTokens(), layouts=layouts, output_language="en",
    )
    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    pres = Presentation(receipt.pptx_path)

    single_page = next(s for s in receipt.slides if s.slide_id == "S01")
    single_title_frame = next(f for f in single_page.text_frames if f.slot_name == "title")
    assert single_title_frame.font_size_pt == DesignTokens().title_size_pt
    assert single_title_frame.y_pt == 34.0 and single_title_frame.height_pt == 54.0
    assert abs(_find_divider_y(pres, 1) - 93.0) < 0.1

    for idx, sid in enumerate(("S02", "S03", "S04"), start=2):
        page = next(s for s in receipt.slides if s.slide_id == sid)
        tf = next(f for f in page.text_frames if f.slot_name == "title")
        sf = next(f for f in page.text_frames if f.slot_name == "subtitle")
        divider_y = _find_divider_y(pres, idx)
        assert tf.overflow is False
        assert not page.overflow
        assert tf.y_pt + tf.height_pt <= sf.y_pt  # 标题框不压 Callout 文本
        # 文本底边（BOTTOM 锚点时框底减内边距）与分割线之间留白 >= 0.08 英寸（5.76pt）
        assert divider_y - (tf.y_pt + tf.height_pt - 2.0) >= 6.0

    assert RenderQA(require_screenshots=False).review(deck, receipt).passed


def test_shadow_theme_effect_ref_zero_and_thin_borders(tmp_path):
    layouts = academic_layouts()
    slide = SlideSpec(
        slide_id="S01", title="Title", key_message="km", bullets=["a", "b", "c"],
        speaker_notes="n", evidence_ids=["EV-001"], layout=SlideLayout.SUMMARY,
        layout_id=layout_id_for(SlideLayout.SUMMARY, layouts),
    )
    deck = DeckSpec(
        paper=PaperMeta(title="T"), outline=Outline(slides=[OutlineSlide(
            slide_id="S01", title="Title", objective="o", key_message="km",
            evidence_ids=["EV-001"], duration_seconds=60, layout=SlideLayout.SUMMARY,
        )], target_duration_seconds=900),
        slides=[slide], design=DesignTokens(), layouts=layouts,
    )
    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    pres = Presentation(receipt.pptx_path)
    auto_shapes = [sh for s in pres.slides for sh in s.shapes if sh.shape_type == MSO_SHAPE_TYPE.AUTO_SHAPE]
    assert auto_shapes
    for sh in auto_shapes:
        assert sh.shadow.inherit is False
        style = sh._element.find(qn("p:style"))
        if style is not None:
            eff = style.find(qn("a:effectRef"))
            if eff is not None:
                assert eff.get("idx") == "0"


def test_caption_two_lines_boundary_no_dangling_conjunction_and_bottom_margin(tmp_path):
    layouts = academic_layouts()
    desc = (
        "Table 2: The Transformer achieves better BLEU scores than previous state-of-the-art "
        "models on the English-to-German and English-to-French newstest2014 tests at a fraction of the training cost."
    )
    visual = VisualSpec(kind=VisualKind.FIGURE, description=desc)
    spec = SlideSpec(
        slide_id="S01", title="Title", key_message="km",
        bullets=[
            "State of the art on both pairs: 28.4 BLEU EN-DE, 41.8 BLEU EN-FR (newstest2014).",
            "EN-DE: 28.4 exceeds ConvS2S by 3.2 BLEU.",
            "EN-FR: 41.8 beats every published single model.",
            "Even the base model clears all prior EN-DE systems.",
        ],
        visual=visual, speaker_notes="n", evidence_ids=["EV-001"], layout=SlideLayout.FIGURE,
        layout_id=layout_id_for(SlideLayout.FIGURE, layouts),
    )
    cap = _caption_text(spec, width_pt=262, font_size=11.5, max_lines=2)
    assert _measure_lines(cap, 262, 11.5, latin_factor=0.54) <= 2
    tail = cap.split()[-1].lower().rstrip("…")
    assert tail not in {"and", "or", "on", "of", "to", "for", "with"}
    assert "and…" not in cap and "and..." not in cap

    deck = DeckSpec(
        paper=PaperMeta(title="T"), outline=Outline(slides=[OutlineSlide(
            slide_id="S01", title="Title", objective="o", key_message="km",
            evidence_ids=["EV-001"], duration_seconds=60, layout=SlideLayout.FIGURE,
        )], target_duration_seconds=900),
        slides=[spec], design=DesignTokens(), layouts=layouts, output_language="en",
    )
    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    page = receipt.slides[-1]
    points = [f for f in page.text_frames if f.slot_name.startswith("caption-point-")]
    assert len(points) == 4
    assert all(not f.overflow for f in points)
    # 卡片底边在 172 + 298 = 470pt，最后一条要点框底边至少离卡片底边 15pt 安全距离
    assert max(f.y_pt + f.height_pt for f in points) <= 455.0
    fonts = {round(f.font_size_pt, 2) for f in points}
    assert len(fonts) == 1  # 同一组要点统一字号
    assert RenderQA(require_screenshots=False).review(deck, receipt).passed


def _table_evidence(tmp_path: Path) -> EvidenceIndex:
    img = tmp_path / "table.png"
    Image.new("RGB", (600, 300), "#FFFFFF").save(img)
    return EvidenceIndex(
        paper=PaperMeta(title="T"),
        items=[
            EvidenceItem(
                evidence_id="EV-001", kind=EvidenceKind.TABLE, section="Results", page=5,
                quote="实验对比结果表", asset_path=str(img), figure_label="表 1",
                table_rows=[["方法", "BLEU (%)"], ["基线", "24.6"], ["本文", "28.4"]],
                table_header_rows=1,
            ),
        ],
    )


def test_summary_slide_does_not_rebind_previous_table_visual(tmp_path):
    evidence = _table_evidence(tmp_path)
    layouts = academic_layouts()
    s1 = OutlineSlide(
        slide_id="S01", title="实验结果", objective="展示结果", key_message="本文提升 BLEU",
        evidence_ids=["EV-001"], duration_seconds=120, layout=SlideLayout.FIGURE,
    )
    s2 = OutlineSlide(
        slide_id="S02", title="总结与展望", objective="收束结论", key_message="方法有效且可推广",
        evidence_ids=["EV-001"], duration_seconds=120, layout=SlideLayout.SUMMARY,
    )
    outline = Outline(slides=[s1, s2], target_duration_seconds=900)

    table_calls: list[str] = []
    table_agent = TableSlideAgent(None)
    orig_plan = table_agent.plan

    def counted_plan(slide, ev):
        table_calls.append(slide.slide_id)
        return orig_plan(slide, ev)

    table_agent.plan = counted_plan
    writer = SpecialistSlideWriter(
        HeuristicTextAgent(), VisualSlideAgent(), table_agent, parallel_workers=2,
    )
    slides = writer.write(outline, evidence, DesignTokens(), layouts, asset_dir=tmp_path)
    by_id = {s.slide_id: s for s in slides}

    assert by_id["S01"].visual is not None  # 前页正常绑定表格视觉
    summary = by_id["S02"]
    assert summary.layout == SlideLayout.SUMMARY
    assert summary.layout_id == layout_id_for(SlideLayout.SUMMARY, layouts)
    assert summary.visual is None
    assert "S02" not in table_calls  # summary 页根本不调用表格角色

    # 直接调用 assemble 并传入前页已用的表格 ID，summary 同样不绑定
    direct = SlideAssembler.assemble(
        s2, evidence, HeuristicTextAgent().plan(outline, s2, evidence, DesignTokens(), []),
        None, table_agent.plan(s1, evidence), layouts, language="zh",
        used_table_evidence_ids={"EV-001"},
    )
    assert direct.layout == SlideLayout.SUMMARY and direct.visual is None

    deck = DeckSpec(
        paper=evidence.paper, outline=outline, slides=slides,
        design=DesignTokens(), layouts=layouts,
    )
    receipt = FixedTemplateRenderer().render(deck, tmp_path / "render")
    pres = Presentation(receipt.pptx_path)
    last_slide = pres.slides[-1]
    assert not any(sh.has_table for sh in last_slide.shapes)
    summary_frames = [f for f in receipt.slides[-1].text_frames if f.slot_name.startswith("summary-")]
    assert summary_frames
    assert RenderQA(require_screenshots=False).review(deck, receipt).passed


def test_prompts_cover_grouped_tables_and_focus_priority_in_user_not_system():
    captured: list[tuple[str, str]] = []
    evidence = EvidenceIndex(
        paper=PaperMeta(title="T"),
        items=[EvidenceItem(evidence_id="EV-001", kind=EvidenceKind.METHOD, section="M", quote="m")],
    )
    slide = OutlineSlide(
        slide_id="S01", title="方法", objective="o", key_message="k",
        evidence_ids=["EV-001"], duration_seconds=60, layout=SlideLayout.SUMMARY,
    )

    def complete(system: str, user: str) -> str:
        captured.append((system, user))
        import json
        return json.dumps({"slide": {
            "slide_id": "S01", "title": "方法", "key_message": "核心判断",
            "bullets": ["要点一：支撑结论", "要点二：补充证据"], "speaker_notes": "备注",
            "evidence_ids": ["EV-001"],
        }}, ensure_ascii=False)

    agent = TextSlideAgent(ChatClient(complete=complete), focus_prompt="重点关注" * 200)
    agent.plan(Outline(slides=[slide], target_duration_seconds=900), slide, evidence, DesignTokens(), [])
    system, user = captured[0]
    assert "分组前提" in system and "超越所有先前方法" in system
    # focus_prompt 限长 600 后放入 user JSON，原文不出现在 system 中
    import json
    fp = json.loads(user)["focus_prompt"]
    assert len(fp) == 600
    assert fp not in system
    assert "论文证据真实性" in system and "JSON 格式" in system and "答辩规范" in system and "用户偏好" in system


def test_clip_text_chinese_never_cuts_at_number_space_or_dangling_conjunction():
    import re
    from paperstage.language import clip_text

    # 长度始终不超上限（与 40 字要点限制测试兼容）
    assert len(clip_text("这是一条明显超过四十个字的要点" * 3, 40)) <= 40

    # 旧逻辑会切在数字旁空格上产出「得 27.3…」
    s1 = "算力效率：base 仅 3.3×10¹⁸ FLOPs 得 27.3 BLEU，在能效上显著领先所有基线模型"
    out1 = clip_text(s1, 40)
    assert len(out1) <= 40 and out1.endswith("…")
    assert not re.search(r"得\s*[\d.]+…$", out1)

    # 旧逻辑截断点落在悬空介词「较」后面
    s2 = "这是一段足够长的中文前缀用来占位凑齐字数限制边界" + "，对基线较" + "后面还有比较对象的补充说明文字"
    out2 = clip_text(s2, 40)
    assert len(out2) <= 40 and out2.endswith("…")
    assert not out2[:-1].endswith("较")

    # 不在英文单词或小数中间切断
    s3 = "1. EN-DE 新纪录：newstest2014 上 big 达 28.4 BLEU 刷新纪录，超越此前包含集成在内的全部模型"
    out3 = clip_text(s3, 40)
    assert len(out3) <= 40 and "BLE…" not in out3

    s4 = "这是一段用来凑足中文字数限制的实验对比说明文字，最终结论超过基线模型的参数" + "的额外意义说明"
    out4 = clip_text(s4, 40)
    assert len(out4) <= 40 and not out4[:-1].endswith("的")

    en = clip_text("alpha beta gamma delta epsilon", 15)
    assert en == "alpha beta…"


def test_director_payload_keeps_figure_and_table_assets_under_cap():
    from paperstage.features.outline.director import OpenAICompatibleDirector

    items = []
    for i in range(1, 61):
        items.append(EvidenceItem(evidence_id=f"EV-{i:03d}", kind=EvidenceKind.METHOD, section="M", quote=f"方法段落 {i}"))
    for i in range(61, 121):
        items.append(EvidenceItem(evidence_id=f"EV-{i:03d}", kind=EvidenceKind.RESULT, section="R", quote=f"结果段落 {i}"))
    items.append(EvidenceItem(
        evidence_id="EV-121", kind=EvidenceKind.FIGURE, section="F", page=4,
        quote="图 1 语言模型发展路径", figure_label="图 1", asset_path="fig1.png",
    ))
    items.append(EvidenceItem(
        evidence_id="EV-122", kind=EvidenceKind.TABLE, section="T", page=3,
        quote="表 1 已有大型语言模型对比", figure_label="表 1", asset_path="tab1.png",
    ))
    evidence = EvidenceIndex(paper=PaperMeta(title="T", language="zh"), items=items)
    director = OpenAICompatibleDirector(complete=lambda s, u: "{}", language="zh", max_evidence=20)

    payload = director._payload(evidence)
    by_id = {row["evidence_id"]: row for row in payload}
    assert len(payload) == 20
    assert "EV-121" in by_id and "EV-122" in by_id
    assert by_id["EV-121"]["has_visual_asset"] is True and by_id["EV-121"]["figure_label"] == "图 1"
    assert by_id["EV-122"]["has_visual_asset"] is True and by_id["EV-122"]["figure_label"] == "表 1"

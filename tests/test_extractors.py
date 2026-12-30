import pytest

from paperstage.features.outline.paper import LocalPaperExtractor
from paperstage.domain.models import EvidenceKind


def test_extract_docx_sections_and_table(tmp_path) -> None:
    docx = pytest.importorskip("docx")
    document = docx.Document()
    document.core_properties.title = "多 Agent 论文测试"
    document.core_properties.author = "张三"
    document.add_heading("1 研究背景", level=1)
    document.add_paragraph(
        "复杂任务需要多种能力协同完成，单 Agent 容易出现上下文拥挤和职责冲突。"
    )
    document.add_heading("3 方法", level=1)
    document.add_paragraph(
        "本文采用主管、执行、审核三层结构，将规划与执行分离。"
    )
    document.add_heading("5 实验结果", level=1)
    document.add_paragraph(
        "实验结果表明，相比基线任务通过率提升了 18.6%。"
    )
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "方法"
    table.cell(0, 1).text = "通过率"
    table.cell(1, 0).text = "本文方法"
    table.cell(1, 1).text = "78.6%"
    path = tmp_path / "paper.docx"
    document.save(path)

    index = LocalPaperExtractor().extract(path)

    kinds = {item.kind for item in index.items}
    assert index.paper.title == "多 Agent 论文测试"
    assert index.paper.authors == ["张三"]
    assert EvidenceKind.BACKGROUND in kinds
    assert EvidenceKind.METHOD in kinds
    assert EvidenceKind.RESULT in kinds
    assert EvidenceKind.TABLE in kinds
    assert all(item.page is None for item in index.items)
    assert any(item.locator.startswith("段落") for item in index.items)
    assert any(item.figure_label == "表 1" for item in index.items)
    assert any("18.6%" in item.summary for item in index.items)
    assert any("DOCX" in warning for warning in index.warnings)


def test_extract_docx_keeps_full_table_caption(tmp_path) -> None:
    docx = pytest.importorskip("docx")
    document = docx.Document()
    caption = (
        "Table 2: The Transformer achieves better BLEU scores than previous "
        "state-of-the-art models on the English-to-German and English-to-French "
        "newstest2014 tests at a fraction of the training cost."
    )
    document.add_paragraph(caption)
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Model"
    table.cell(0, 1).text = "BLEU"
    table.cell(1, 0).text = "Transformer"
    table.cell(1, 1).text = "28.4"
    path = tmp_path / "caption.docx"
    document.save(path)

    index = LocalPaperExtractor().extract(path)

    item = next(
        item
        for item in index.items
        if item.figure_label == "表 2" and item.summary.startswith("Table 2:")
    )
    assert item.summary == caption


@pytest.mark.parametrize("marked", [False, True], ids=["merged", "marked"])
def test_extract_docx_preserves_numeric_header_structure(tmp_path, marked):
    from docx import Document
    from docx.oxml import OxmlElement

    from paperstage.rendering.charts import NativeChartPlanner

    document = Document()
    table = document.add_table(rows=4, cols=3)
    for row, values in zip(table.rows, [
        ["方法", "准确率", "准确率"], ["", "2023", "2024"], ["A", "91", "93"], ["B", "92", "94"],
    ], strict=True):
        for cell, text in zip(row.cells, values, strict=True):
            cell.text = text
    if marked:
        for row in table.rows[:2]:
            row._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    else:
        table.cell(0, 1).merge(table.cell(0, 2)).text = "准确率"
    path = tmp_path / "grouped.docx"
    document.save(path)

    item = LocalPaperExtractor().extract(path).by_kind(EvidenceKind.TABLE)[0]
    assert item.table_header_rows == 2
    result = NativeChartPlanner.extract("实验结果", item.table_rows, header_depth=item.table_header_rows)
    assert [series.name for series in result.series] == ["准确率 2023", "准确率 2024"]
    assert [fact.row for fact in result.series[0].cells] == [3, 4]


def test_single_merged_header_keeps_first_result_in_chart(tmp_path):
    from docx import Document

    from paperstage.rendering.charts import NativeChartPlanner

    document = Document()
    table = document.add_table(rows=4, cols=3)
    table.cell(0, 0).text = "方法"
    table.cell(0, 1).merge(table.cell(0, 2)).text = "准确率"
    for index, name in enumerate(("Baseline", "A", "B"), start=1):
        for cell, text in zip(table.rows[index].cells, [name, str(index * 10), str(index * 20)], strict=True):
            cell.text = text
    path = tmp_path / "single-header.docx"
    document.save(path)

    item = LocalPaperExtractor().extract(path).by_kind(EvidenceKind.TABLE)[0]
    assert item.table_header_rows == 1
    result = NativeChartPlanner.extract("实验结果", item.table_rows, header_depth=item.table_header_rows)
    assert result.categories == ("Baseline", "A", "B")
    assert result.series[0].cells[0].row == 2


def test_extract_pdf_pages_and_sections(tmp_path) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    document = pymupdf.open()
    document.set_metadata({"title": "PDF 多 Agent 测试"})
    page = document.new_page()
    page.insert_text((72, 72), "1 Introduction", fontsize=14)
    page.insert_text(
        (72, 100),
        "Single agent systems struggle with long tasks and conflicting responsibilities.",
        fontsize=11,
    )
    page = document.new_page()
    page.insert_text((72, 72), "3 Method", fontsize=14)
    page.insert_text(
        (72, 100),
        "We propose a three-layer framework that separates planning, execution and review.",
        fontsize=11,
    )
    page = document.new_page()
    page.insert_text((72, 72), "5 Results", fontsize=14)
    page.insert_text(
        (72, 100),
        "The experiment shows accuracy improved by 18 percent.",
        fontsize=11,
    )
    path = tmp_path / "paper.pdf"
    document.save(path)
    document.close()

    index = LocalPaperExtractor().extract(path)

    assert index.paper.title == "PDF 多 Agent 测试"
    assert index.paper.page_count == 3
    assert len(index.items) >= 3
    assert any(item.page == 1 for item in index.items)
    assert any(item.kind == EvidenceKind.METHOD for item in index.items)
    assert any(item.kind == EvidenceKind.RESULT for item in index.items)


def test_caption_summary_keeps_complete_caption() -> None:
    caption = (
        "Table 2: The Transformer achieves better BLEU scores than previous "
        "state-of-the-art models on the English-to-German and English-to-French "
        "newstest2014 tests at a fraction of the training cost."
    )

    summary = LocalPaperExtractor._summary(caption, caption=True)

    assert summary == caption
    assert not summary.endswith("…")


def test_summary_truncates_at_word_boundary() -> None:
    text = "word " * 80

    summary = LocalPaperExtractor._summary(text)

    assert summary.endswith("…")
    assert summary[:-1].endswith("word")


def test_visual_label_rejects_reference_sentence() -> None:
    assert LocalPaperExtractor._visual_label("Table 2: Results") == (
        "表 2",
        EvidenceKind.TABLE,
    )
    assert LocalPaperExtractor._visual_label("Table 2 summarizes the results") == (
        None,
        None,
    )


def test_extract_rejects_unsupported_format(tmp_path) -> None:
    path = tmp_path / "paper.txt"
    path.write_text("hello", encoding="utf-8")

    with pytest.raises(ValueError, match="只支持 PDF 和 DOCX"):
        LocalPaperExtractor().extract(path)


def test_metadata_from_text_collects_all_institutions_and_authors() -> None:
    text = "\n".join([
        "Provided proper attribution is provided, Google hereby grants permission to",
        "reproduce the tables and figures in this paper.",
        "Attention Is All You Need",
        "Ashish Vaswani∗",
        "Google Brain",
        "avaswani@google.com",
        "Noam Shazeer∗",
        "Google Brain",
        "noam@google.com",
        "Niki Parmar∗",
        "Google Research",
        "nikip@google.com",
        "Aidan N. Gomez∗†",
        "University of Toronto",
        "aidan@cs.toronto.edu",
        "Łukasz Kaiser∗",
        "Google Brain",
        "lukaszkaiser@google.com",
        "Abstract",
        "The dominant sequence transduction models are based on recurrent networks.",
    ])
    warnings: list[str] = []
    meta = LocalPaperExtractor()._metadata_from_text(
        text, title="", author="", source_name="attention.pdf",
        page_count=15, warnings=warnings, title_hint="Attention Is All You Need",
    )

    assert set(meta.institution.split("; ")) == {
        "Google Brain", "Google Research", "University of Toronto",
    }
    assert meta.authors == [
        "Ashish Vaswani", "Noam Shazeer", "Niki Parmar",
        "Aidan N. Gomez", "Łukasz Kaiser",
    ]
    assert not any("@" in a for a in meta.authors)
    assert not any("Brain" in a or "University" in a for a in meta.authors)


def test_metadata_from_text_leaves_institution_empty_when_unrecognized() -> None:
    text = "\n".join([
        "Some Paper Title",
        "Zhang San*",
        "Li Si",
        "zhang@example.com",
        "lisi@example.com",
        "Abstract",
        "正文内容",
        "University of Somewhere Else Cited Later",
    ])
    meta = LocalPaperExtractor()._metadata_from_text(
        text, title="Some Paper Title", author="", source_name="p.pdf",
        page_count=3, warnings=[], title_hint="Some Paper Title",
    )
    assert meta.institution == ""
    assert meta.authors == ["Zhang San", "Li Si"]


def test_chinese_journal_bilingual_front_matter_and_sowise_author() -> None:
    text = "\n".join([
        "计算机研究与发展",
        "61（2）：351−361，2024",
        "大型语言模型：原理、实现与发展",
        "舒文韬 李睿潇 孙天祥 黄萱菁 邱锡鹏",
        "（复旦大学计算机科学技术学院 上海 200433）",
        "（wtshu20@fudan.edu.cn）",
        "Large Language Models: Principles, Implementation, and Progress",
        "Shu Wentao, Li Ruixiao, Sun Tianxiang",
        "（School of Computer Science, Fudan University, Shanghai 200433）",
        "Abstract In recent years, large language models have emerged.",
        "关键词 自然语言处理；神经网络；大型语言模型",
    ])
    meta = LocalPaperExtractor()._metadata_from_text(
        text, title="大型语言模型：原理、实现与发展", author="SoWise",
        source_name="paper.pdf", page_count=11, warnings=[], title_hint="大型语言模型：原理、实现与发展",
    )
    assert meta.authors == ["舒文韬", "李睿潇", "孙天祥", "黄萱菁", "邱锡鹏"]
    assert meta.institution == "复旦大学计算机科学技术学院"
    assert meta.keywords == ["自然语言处理", "神经网络", "大型语言模型"]


def test_chinese_caption_vs_inline_reference_and_balanced_truncation(tmp_path) -> None:
    extractor = LocalPaperExtractor()
    assert extractor._visual_label("图1 展示了语言模型的发展路径") == (None, None)
    assert extractor._visual_label("表 1 列出了已有模型") == (None, None)
    assert extractor._visual_label("图 1 语言模型发展路径") == ("图 1", EvidenceKind.FIGURE)
    assert extractor._visual_label("表 1 已有大型语言模型对比") == ("表 1", EvidenceKind.TABLE)

    import docx
    document = docx.Document()
    document.core_properties.author = "张三"
    document.add_heading("3 方法", level=1)
    for i in range(8):
        document.add_paragraph(f"第 {i} 种模型方法设计细节与框架描述，用于支撑主要方法论述与对比分析 {i * 17}。")
    document.add_heading("5 局限与不足", level=1)
    document.add_paragraph("本研究仍存在局限与不足，样本覆盖范围有限，未来工作需要补充验证。")
    table = document.add_table(rows=3, cols=2)
    for r, row in enumerate([["方法", "分数"], ["A", "10"], ["B", "12"]]):
        for c, value in enumerate(row):
            table.cell(r, c).text = value
    path = tmp_path / "zh-balance.docx"
    document.save(path)

    idx = LocalPaperExtractor(max_items=5).extract(path)
    kinds = {item.kind for item in idx.items}
    assert EvidenceKind.METHOD in kinds
    assert EvidenceKind.LIMITATION in kinds
    assert EvidenceKind.TABLE in kinds


def test_vector_figure_export_prefers_full_cluster_over_sparse_frame(tmp_path) -> None:
    from pathlib import Path
    import pymupdf
    from PIL import Image as _Image

    pdf_path = tmp_path / "vector-fig.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((55, 90), "这是一个中文测试论文标题", fontname="china-s", fontsize=16)
    page.insert_text((55, 120), "张三 李四 王五", fontname="china-s", fontsize=11)
    # 正文段落（下方保留较长间隔）
    page.insert_text((55, 160), "我们研究一种模型方法并对比结果性能。" * 4, fontname="china-s", fontsize=10)
    # 图内大外框（旧 _drawing_rect 只会抓这个框）+ 三根细柱（宽 15 < 40 旧规则抓不到）
    page.draw_rect(pymupdf.Rect(185, 300, 315, 430), color=(0, 0, 0), width=1)
    for x in (200, 230, 260):
        page.draw_rect(pymupdf.Rect(x, 360, x + 15, 428), fill=(0.2, 0.4, 0.7))
    # 坐标轴刻度与模型名文本标签（纯文字，不在 drawing path 里）
    for y, label in ((310, "100"), (370, "50"), (425, "0")):
        page.insert_text((160, y), label, fontsize=9)
    for x, label in ((195, "模型甲"), (230, "模型乙"), (265, "模型丙")):
        page.insert_text((x, 446), label, fontname="china-s", fontsize=9)
    # 英文图注在上、中文图注在下
    page.insert_text((190, 466), "Fig. 1 Comparison of model scores", fontsize=9)
    page.insert_text((205, 480), "图 1 模型得分对比", fontname="china-s", fontsize=10)
    # 下方正文
    page.insert_text((55, 560), "实验结果表明该模型方法有效。" * 4, fontname="china-s", fontsize=10)
    doc.save(str(pdf_path))
    doc.close()

    idx = LocalPaperExtractor().extract(pdf_path, asset_dir=tmp_path / "assets")
    figs = [item for item in idx.items if item.kind == EvidenceKind.FIGURE and item.asset_path]
    assert figs, "矢量图证据未绑定导出图片"
    png = Path(figs[0].asset_path)
    assert png.is_file()
    with _Image.open(png) as im:
        w, h = im.size
    # 裁图宽度必须覆盖左侧刻度与 3 个模型名（约 145pt 以上），而非只裁内框（约 130pt）
    # 200dpi 下 145pt 约 400px；窄内框裁剪宽度会明显更小
    assert w >= 360, f"图宽度 {w} 异常偏小，疑似只裁了外框"


def test_normalize_and_summary_strip_xml_illegal_c0_control_chars(tmp_path) -> None:
    from pptx import Presentation
    from pptx.util import Inches

    raw = "Thought\x03\x14Action\x00\x1fResult\x7f\nLine\t2\x0b\x0cEnd"
    normalized = LocalPaperExtractor._normalize(raw)
    assert normalized == "Thought Action Result\nLine 2 End"
    assert not any(ord(ch) < 32 and ch not in "\n\t\r" for ch in normalized)
    assert "\x7f" not in normalized

    summary = LocalPaperExtractor._summary("Metric\x03is\x1492.4%.")
    assert summary == "Metric is 92.4%."
    assert LocalPaperExtractor._clip("Alpha\x03Beta\x14Gamma") == "Alpha Beta Gamma"

    # 端到端验证：经 _normalize 清洗后写入 PPTX，不再被 python-pptx 转义为 _x0003_ 等字面乱码。
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1))
    box.text_frame.text = normalized
    out = tmp_path / "clean-control.pptx"
    deck.save(out)
    reloaded = Presentation(out)
    rendered_text = reloaded.slides[0].shapes[0].text_frame.text
    assert "_x00" not in rendered_text
    assert "Thought Action Result" in rendered_text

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

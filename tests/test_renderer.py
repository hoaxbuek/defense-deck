import os
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from paperstage.fixtures.demo import build_demo_project
from paperstage.domain.models import (
    ChartSeries,
    ChartSpec,
    SlideLayout,
    VisualKind,
    VisualSpec,
)
from paperstage.rendering.renderer import FixedTemplateRenderer, estimate_text_height
from paperstage.rendering.qa import RenderQA


class FakeScreenshotExporter:
    def export(self, pptx_path, output_dir, width=1280, height=720):
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for index in range(1, 4):
            path = output_dir / f"slide-{index:02d}.png"
            Image.new("RGB", (width, height), "white").save(path)
            paths.append(path)
        return paths


@pytest.mark.skipif(
    os.getenv("PAPERSTAGE_ACCEPTANCE_POWERPOINT") != "1", reason="requires PowerPoint",
)
def test_powerpoint_export_preserves_open_original(tmp_path) -> None:
    from pptx import Presentation

    path = tmp_path / "original.pptx"
    output = tmp_path / "screenshots"
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    deck.save(path)
    original_bytes = path.read_bytes()
    # Keep the caller's PowerPoint document open in a separate COM client.
    script = r"""
$ErrorActionPreference = 'Stop'
$app = New-Object -ComObject PowerPoint.Application
$original = $null
try {
    $original = $app.Presentations.Open($env:PAPERSTAGE_TEST_ORIGINAL, -1, 0, 0)
    $count = $app.Presentations.Count
    $alerts = $app.DisplayAlerts
    $export = @'
import os
from pathlib import Path
from paperstage.rendering.screenshots import PowerPointScreenshotExporter
output = Path(os.environ['PAPERSTAGE_TEST_OUTPUT'])
original = Path(os.environ['PAPERSTAGE_TEST_ORIGINAL'])
assert PowerPointScreenshotExporter().export(original, output) == [output / 'slide-01.png']
'@
    & $env:PAPERSTAGE_TEST_PYTHON -B -c $export
    if ($LASTEXITCODE -ne 0) { throw 'Screenshot exporter failed' }
    if ($original.Slides.Count -ne 1 -or $app.Presentations.Count -ne $count -or $app.DisplayAlerts -ne $alerts) {
        throw 'Screenshot exporter changed the original presentation or PowerPoint state'
    }
} finally {
    if ($null -ne $original) {
        $original.Close()
        [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($original)
    }
    [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($app)
}
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", script],
        env={
            **os.environ,
            "PAPERSTAGE_TEST_ORIGINAL": str(path),
            "PAPERSTAGE_TEST_OUTPUT": str(output),
            "PAPERSTAGE_TEST_PYTHON": sys.executable,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        },
        capture_output=True, encoding="utf-8", errors="replace", timeout=150,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert path.read_bytes() == original_bytes
    images = list(output.iterdir())
    assert images == [output / "slide-01.png"]
    with Image.open(images[0]) as image:
        assert image.format == "PNG"


def test_estimate_text_height_grows_with_text() -> None:
    short = estimate_text_height("短文本", 400, 18, 1.2)
    long = estimate_text_height("长文本" * 100, 400, 18, 1.2)
    assert long > short


def test_fixed_template_renderer_writes_pptx(tmp_path) -> None:
    pptx = pytest.importorskip("pptx")
    project = build_demo_project()
    deck = project.require_deck()

    receipt = FixedTemplateRenderer().render(deck, tmp_path)

    assert Path(receipt.pptx_path).is_file()
    assert receipt.slide_count == 3
    assert len(receipt.slides) == 3
    assert receipt.passed
    presentation = pptx.Presentation(receipt.pptx_path)
    assert len(presentation.slides) == 3
    assert "问题" in presentation.slides[0].notes_slide.notes_text_frame.text


def test_fixed_template_renderer_attaches_screenshots(tmp_path) -> None:
    project = build_demo_project()
    deck = project.require_deck()

    receipt = FixedTemplateRenderer(
        screenshot_exporter=FakeScreenshotExporter()
    ).render(deck, tmp_path)

    assert len(receipt.slides) == 3
    assert all(slide.image_path for slide in receipt.slides)
    assert all(Path(slide.image_path).is_file() for slide in receipt.slides)


def test_fixed_template_renderer_creates_native_chart(tmp_path) -> None:
    pptx = pytest.importorskip("pptx")
    project = build_demo_project()
    deck = project.require_deck().model_copy(deep=True)
    slide = deck.slides[2]
    slide.layout = SlideLayout.FIGURE
    slide.layout_id = None
    slide.visual = VisualSpec(
        kind=VisualKind.CHART,
        description="BLEU 对比",
        chart=ChartSpec(
            chart_type="column",
            title="主实验结果",
            categories=["Base", "Missing", "Zero", "Ours"],
            series=[ChartSeries(name="BLEU", values=[24.6, None, 0.0, 28.4])],
        ),
    )

    receipt = FixedTemplateRenderer().render(deck, tmp_path)

    assert receipt.slides[2].visuals == ["native-chart"]
    presentation = pptx.Presentation(receipt.pptx_path)
    chart = next(shape.chart for shape in presentation.slides[2].shapes if shape.has_chart)
    assert chart.series[0].values == (24.6, None, 0.0, 28.4)


def test_fixed_template_renderer_creates_native_table(tmp_path) -> None:
    pptx = pytest.importorskip("pptx")
    project = build_demo_project()
    deck = project.require_deck().model_copy(deep=True)
    slide = deck.slides[2]
    slide.layout = SlideLayout.TABLE
    slide.layout_id = None
    slide.visual = VisualSpec(
        kind=VisualKind.TABLE,
        description="Table 1",
        table_rows=[["Layer", "Complexity"], ["Self-Attention", "O(n2)"]],
    )

    receipt = FixedTemplateRenderer().render(deck, tmp_path)

    assert receipt.slides[2].visuals == ["native-table"]
    presentation = pptx.Presentation(receipt.pptx_path)
    assert any(
        shape.has_table
        for shape in presentation.slides[2].shapes
    )


def test_long_table_cell_gets_more_width_and_can_pass_qa(tmp_path):
    from pptx import Presentation

    long_text = "实验设置保持一致" * 23
    rows = [["方法", "备注", *(f"指标 {i}" for i in range(6))],
            ["A", long_text, *(["90"] * 6)], ["B", "注", *(["93"] * 6)]]
    deck = build_demo_project().require_deck()
    slide = deck.slides[2]
    slide.layout = SlideLayout.TABLE
    slide.layout_id = None
    slide.visual = VisualSpec(kind=VisualKind.TABLE, description="实验表格", table_rows=rows)

    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    assert RenderQA(require_screenshots=False).review(deck, receipt).passed
    presentation = Presentation(receipt.pptx_path)
    table = next(shape.table for shape in presentation.slides[2].shapes if shape.has_table)
    assert table.cell(1, 1).text == long_text
    assert table.columns[1].width.pt > table.columns[0].width.pt


@pytest.mark.parametrize("labels", [[f"指标 {i}" for i in range(1, 13)], [str(year) for year in range(2013, 2025)]])
def test_grouped_table_headers_repeat_with_original_column_references(tmp_path, labels):
    from pptx import Presentation

    rows = [
        ["模型", "总体指标", *([""] * 11)],
        ["名称", *labels],
        *[[f"模型 {row}", *(str(row * 100 + col) for col in range(1, 13))] for row in range(1, 20)],
    ]
    deck = build_demo_project().require_deck()
    slide = deck.slides[2]
    slide.layout = SlideLayout.TABLE
    slide.layout_id = None
    slide.visual = VisualSpec(kind=VisualKind.TABLE, description="分组表格", table_rows=rows)
    receipt = FixedTemplateRenderer().render(deck, tmp_path)
    presentation = Presentation(receipt.pptx_path)

    seen = set()
    for index, part in enumerate(receipt.slides):
        if part.slide_id != slide.slide_id:
            continue
        source = part.table_source
        assert source.row_indices[:2] == [1, 2]
        table = next(shape.table for shape in presentation.slides[index].shapes if shape.has_table)
        assert table.cell(1, 1).text_frame.paragraphs[0].font.bold
        for i, row in enumerate(source.row_indices):
            for j, col in enumerate(source.column_indices):
                original_col = source.inherited_header_columns.get(col, col) if row == 1 else col
                assert table.cell(i, j).text == rows[row - 1][original_col - 1]
                seen.add((row, col))
        assert table.cell(0, 1).text == "总体指标"
    assert len(seen) == 21 * 13
    assert receipt.slides[-1].table_source.inherited_header_columns


def test_missing_first_row_label_does_not_make_a_second_header(tmp_path):
    deck = build_demo_project().require_deck()
    slide = deck.slides[-1]
    slide.layout = SlideLayout.TABLE
    slide.layout_id = None
    rows = [["方法", "数据集", "备注"], ["", "验证集", "首次实验"]]
    rows.extend([[f"方法 {number}", "测试集", "复测"] for number in range(25)])
    slide.visual = VisualSpec(kind=VisualKind.TABLE, description="实验表格", table_rows=rows)

    parts = [page for page in FixedTemplateRenderer().render(deck, tmp_path).slides if page.slide_id == slide.slide_id]
    assert len(parts) > 1
    assert 2 in parts[0].table_source.row_indices
    assert all(2 not in page.table_source.row_indices for page in parts[1:])


def test_fixed_template_renderer_detects_overflow(tmp_path) -> None:
    project = build_demo_project()
    deck = project.require_deck().model_copy(deep=True)
    deck.slides[0].bullets = ["超长内容" * 300]

    receipt = FixedTemplateRenderer().render(deck, tmp_path)

    assert receipt.overflow_slides
    assert not receipt.passed

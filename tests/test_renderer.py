from pathlib import Path

import pytest
from PIL import Image

from defense_deck.fixtures.demo import build_demo_project
from defense_deck.domain.models import (
    ChartSeries,
    ChartSpec,
    SlideLayout,
    VisualKind,
    VisualSpec,
)
from defense_deck.rendering.renderer import FixedTemplateRenderer, estimate_text_height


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
            categories=["Base", "Ours"],
            series=[ChartSeries(name="BLEU", values=[24.6, 28.4])],
        ),
    )

    receipt = FixedTemplateRenderer().render(deck, tmp_path)

    assert receipt.slides[2].visuals == ["native-chart"]
    presentation = pptx.Presentation(receipt.pptx_path)
    assert any(shape.has_chart for shape in presentation.slides[2].shapes)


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


def test_fixed_template_renderer_detects_overflow(tmp_path) -> None:
    project = build_demo_project()
    deck = project.require_deck().model_copy(deep=True)
    deck.slides[0].bullets = ["超长内容" * 300]

    receipt = FixedTemplateRenderer().render(deck, tmp_path)

    assert receipt.overflow_slides
    assert not receipt.passed

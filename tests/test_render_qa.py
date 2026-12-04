from pathlib import Path

from PIL import Image, ImageDraw

from defense_deck.fixtures.demo import build_demo_project
from defense_deck.domain.models import (
    QACategory,
    RenderReceipt,
    SlideReceipt,
    TextFrameReceipt,
)
from defense_deck.rendering.qa import RenderQA


def _image(path: Path, mode: str) -> None:
    image = Image.new("RGB", (1280, 720), "white")
    draw = ImageDraw.Draw(image)
    if mode == "normal":
        draw.rectangle([120, 120, 700, 360], fill="#1F4E79")
    elif mode == "edge":
        draw.rectangle([0, 0, 80, 80], fill="#1F4E79")
    image.save(path)


def test_render_qa_detects_blank_and_edge_screenshots(tmp_path) -> None:
    project = build_demo_project()
    deck = project.require_deck()
    image_paths = []
    for index, mode in enumerate(("normal", "blank", "edge"), start=1):
        path = tmp_path / f"slide-{index:02d}.png"
        _image(path, mode)
        image_paths.append(path)

    receipt = RenderReceipt(
        renderer="test",
        pptx_path="deck.pptx",
        slide_count=3,
        slides=[
            SlideReceipt(slide_id=f"S{index:02d}", image_path=str(path))
            for index, path in enumerate(image_paths, start=1)
        ],
    )

    report = RenderQA().review(deck, receipt)
    categories = [issue.category for issue in report.issues]

    assert QACategory.LAYOUT in categories
    assert any("空白" in issue.message for issue in report.issues)
    assert any("边缘" in issue.message for issue in report.issues)
    assert report.blocking


def test_render_qa_detects_overflow_and_overlap(tmp_path) -> None:
    project = build_demo_project()
    deck = project.require_deck()
    frame = TextFrameReceipt(
        slot_name="body",
        text="内容",
        x_pt=40,
        y_pt=140,
        width_pt=800,
        height_pt=100,
        font_name="Microsoft YaHei",
        font_size_pt=18,
        overflow=True,
    )
    overlapping = TextFrameReceipt(
        slot_name="caption",
        text="说明",
        x_pt=100,
        y_pt=150,
        width_pt=300,
        height_pt=100,
        font_name="Microsoft YaHei",
        font_size_pt=12,
    )
    receipt = RenderReceipt(
        renderer="test",
        pptx_path="deck.pptx",
        slide_count=3,
        slides=[
            SlideReceipt(
                slide_id=f"S{index:02d}",
                text_frames=[frame, overlapping],
            )
            for index in range(1, 4)
        ],
    )

    report = RenderQA(require_screenshots=False).review(deck, receipt)

    messages = [issue.message for issue in report.issues]
    assert any("溢出" in message for message in messages)
    assert any("重叠" in message for message in messages)
    assert report.blocking

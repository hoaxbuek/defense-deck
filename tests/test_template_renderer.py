"""模板填充渲染器：占位符/token 填充、删多余页、页数不足报错、命令行接线。"""

import sys
from pathlib import Path

import pytest
from PIL import Image
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.util import Inches

from paperstage.app import cli
from paperstage.domain.models import ChartSeries, ChartSpec, VisualKind, VisualSpec
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.template import TemplateFillerRenderer, _fill_values


def _deck():
    return build_demo_project().require_deck()


def _template_with_layouts(path, count: int):
    """N 页「标题 + 正文占位符」的标准模板。"""
    presentation = Presentation()
    layout = presentation.slide_layouts[1]
    for _ in range(count):
        slide = presentation.slides.add_slide(layout)
        slide.shapes.title.text = "模板标题"
        slide.placeholders[1].text = "模板正文"
    # 删掉 python-pptx 默认模板自带的空首页，保证页数就是 count
    xml_slides = presentation.slides._sldIdLst
    for slide_id in list(xml_slides)[:-count]:
        xml_slides.remove(slide_id)
    presentation.save(path)
    return path


def _template_with_tokens(path, count: int):
    presentation = Presentation()
    layout = presentation.slide_layouts[6]  # 空白版式
    for _ in range(count):
        slide = presentation.slides.add_slide(layout)
        box = slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(8), Inches(5))
        frame = box.text_frame
        frame.text = "{{title}}"
        for token in ("{{key_message}}", "{{bullets}}", "{{footer}}"):
            frame.add_paragraph().text = token
    presentation.save(path)
    return path


class TestPlaceholders:
    def test_fills_title_body_and_notes(self, tmp_path):
        template = _template_with_layouts(tmp_path / "template.pptx", 5)
        deck = _deck()
        out = tmp_path / "out"

        receipt = TemplateFillerRenderer(template).render(deck, out)

        assert receipt.renderer == "TemplateFillerRenderer"
        assert receipt.slide_count == len(deck.slides)
        assert [slide.slide_id for slide in receipt.slides] == [s.slide_id for s in deck.slides]
        assert receipt.passed is True
        assert receipt.slides[0].text_frames == []

        presentation = Presentation(receipt.pptx_path)
        assert len(presentation.slides) == len(deck.slides), "多余的模板页应被删除"
        first = presentation.slides[0]
        assert first.shapes.title.text == deck.slides[0].title
        body = first.placeholders[1].text_frame.text
        assert deck.slides[0].bullets[0] in body
        assert first.notes_slide.notes_text_frame.text == deck.slides[0].speaker_notes

    def test_keeps_template_styling(self, tmp_path):
        template = _template_with_layouts(tmp_path / "template.pptx", 3)

        receipt = TemplateFillerRenderer(template).render(_deck(), tmp_path / "out")

        presentation = Presentation(receipt.pptx_path)
        assert presentation.slide_width == Presentation(template).slide_width
        assert presentation.slides[0].slide_layout.name == Presentation(template).slides[0].slide_layout.name


class TestTokens:
    def test_replaces_every_token(self, tmp_path):
        template = _template_with_tokens(tmp_path / "template.pptx", 3)
        deck = _deck()

        receipt = TemplateFillerRenderer(template).render(deck, tmp_path / "out")

        presentation = Presentation(receipt.pptx_path)
        texts = [
            paragraph.text
            for slide in presentation.slides
            for shape in slide.shapes
            if shape.has_text_frame
            for paragraph in shape.text_frame.paragraphs
        ]
        joined = "\n".join(texts)
        assert "{{" not in joined
        assert deck.slides[0].title in joined
        assert deck.slides[0].key_message in joined
        assert "• " + deck.slides[0].bullets[0] in joined
        assert deck.slides[0].slide_id in joined

    def test_token_split_across_runs_is_filled(self, tmp_path):
        presentation = Presentation()
        for index in range(len(_deck().slides)):
            slide = presentation.slides.add_slide(presentation.slide_layouts[6])
            frame = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(2)).text_frame
            paragraph = frame.paragraphs[0]
            paragraph.text = "{{ti"
            paragraph.add_run().text = "tle}}"
        path = tmp_path / "split.pptx"
        presentation.save(path)

        receipt = TemplateFillerRenderer(path).render(_deck(), tmp_path / "out")

        rendered = Presentation(receipt.pptx_path)
        text = rendered.slides[0].shapes[0].text_frame.text
        assert "{{" not in text

    def test_preserves_one_run_after_paragraph_fallback(self, tmp_path):
        presentation = Presentation()
        for index in range(len(_deck().slides)):
            slide = presentation.slides.add_slide(presentation.slide_layouts[6])
            frame = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(2)).text_frame
            paragraph = frame.paragraphs[0]
            paragraph.text = "{{bul"
            paragraph.add_run().text = "lets}}"
        path = tmp_path / "runs.pptx"
        presentation.save(path)

        receipt = TemplateFillerRenderer(path).render(_deck(), tmp_path / "out")

        rendered = Presentation(receipt.pptx_path)
        paragraph = rendered.slides[0].shapes[0].text_frame.paragraphs[0]
        assert len([run for run in paragraph.runs if run.text]) <= 1


class TestGuards:
    def test_too_few_template_slides(self, tmp_path):
        template = _template_with_layouts(tmp_path / "template.pptx", 1)

        with pytest.raises(ValueError, match="模板只有 1 页"):
            TemplateFillerRenderer(template).render(_deck(), tmp_path / "out")

    def test_missing_template_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            TemplateFillerRenderer(tmp_path / "nope.pptx")

    def test_slide_without_placeholders_or_tokens_gets_a_title(self, tmp_path):
        presentation = Presentation()
        for index in range(len(_deck().slides)):
            slide = presentation.slides.add_slide(presentation.slide_layouts[6])
            box = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(5), Inches(1))
            box.text_frame.text = "static template text"
        path = tmp_path / "plain.pptx"
        presentation.save(path)
        deck = _deck()

        receipt = TemplateFillerRenderer(path).render(deck, tmp_path / "out")

        rendered = Presentation(receipt.pptx_path)
        for index, slide in enumerate(rendered.slides):
            texts = [shape.text for shape in slide.shapes if shape.has_text_frame]
            assert deck.slides[index].title in texts

    def test_empty_title_placeholder_is_filled(self, tmp_path):
        presentation = Presentation()
        for _ in range(len(_deck().slides)):
            slide = presentation.slides.add_slide(presentation.slide_layouts[1])
            slide.shapes.title.text = ""
            slide.placeholders[1].text = "template body"
        xml_slides = presentation.slides._sldIdLst
        for slide_id in list(xml_slides)[: -len(_deck().slides)]:
            xml_slides.remove(slide_id)
        path = tmp_path / "empty-title.pptx"
        presentation.save(path)
        deck = _deck()

        receipt = TemplateFillerRenderer(path).render(deck, tmp_path / "out")

        rendered = Presentation(receipt.pptx_path)
        assert rendered.slides[0].shapes.title.text == deck.slides[0].title

    def test_values_include_footer_and_slide_id(self):
        deck = _deck()
        values = _fill_values(deck.slides[0], 0, "zh")
        assert values["slide_id"] == deck.slides[0].slide_id
        assert values["slide_id"] in values["footer"]
        assert values["bullets"].startswith("• ")


class TestWebTemplateConfig:
    def test_missing_configured_template_raises(self, tmp_path, monkeypatch):
        from paperstage.app import web

        missing = tmp_path / "missing.pptx"
        monkeypatch.setenv("PAPERSTAGE_TEMPLATE", str(missing))

        with pytest.raises(FileNotFoundError, match="PAPERSTAGE_TEMPLATE"):
            web._template_path()
        with pytest.raises(FileNotFoundError, match="PAPERSTAGE_TEMPLATE"):
            web._build_renderer(screenshots=False)

    def test_startup_rejects_missing_configured_template(self, tmp_path, monkeypatch):
        from fastapi.testclient import TestClient
        from paperstage.app import web

        monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
        monkeypatch.setenv("PAPERSTAGE_TEMPLATE", str(tmp_path / "missing.pptx"))

        with pytest.raises(FileNotFoundError, match="PAPERSTAGE_TEMPLATE"):
            with TestClient(web.app):
                pass

    def test_valid_configured_template_uses_filler_renderer(self, tmp_path, monkeypatch):
        from paperstage.app import web

        template = _template_with_layouts(tmp_path / "template.pptx", 3)
        monkeypatch.setenv("PAPERSTAGE_TEMPLATE", str(template))

        assert isinstance(web._build_renderer(screenshots=False), TemplateFillerRenderer)


class TestCli:
    def test_template_requires_render(self, tmp_path, monkeypatch):
        template = _template_with_layouts(tmp_path / "template.pptx", 3)
        monkeypatch.setattr(sys, "argv", ["paperstage", "--template", str(template)])

        with pytest.raises(SystemExit) as excinfo:
            cli.main()

        assert excinfo.value.code == 2

    def test_missing_template_is_rejected(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            sys, "argv", ["paperstage", "--render", str(tmp_path / "out"), "--template", str(tmp_path / "nope.pptx")]
        )

        with pytest.raises(SystemExit) as excinfo:
            cli.main()

        assert excinfo.value.code == 2



def _template_with_asset_token(path, count: int, *, shared: bool = False):
    presentation = Presentation()
    layout = presentation.slide_layouts[6]
    for _ in range(count):
        slide = presentation.slides.add_slide(layout)
        title = slide.shapes.add_textbox(Inches(0.5), Inches(0.3), Inches(8), Inches(0.8))
        title.text_frame.text = "{{title}}"
        asset = slide.shapes.add_textbox(Inches(0.5), Inches(1.5), Inches(8), Inches(4))
        asset.text_frame.text = "{{asset}} {{key_message}}" if shared else "{{asset}}"
    xml_slides = presentation.slides._sldIdLst
    for slide_id in list(xml_slides)[:-count]:
        xml_slides.remove(slide_id)
    presentation.save(path)
    return path


def _deck_with_visual(visual):
    deck = _deck().model_copy(deep=True)
    deck.slides[0].visual = visual
    return deck


class _FakeImageGenerator:
    def __init__(self):
        self.prompts = []

    def generate(self, prompt, output_path):
        self.prompts.append(prompt)
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (640, 360), "#1F4E79").save(path)
        return path


class TestVisuals:
    def test_inserts_native_chart(self, tmp_path):
        template = _template_with_asset_token(tmp_path / "template.pptx", 3)
        deck = _deck_with_visual(VisualSpec(
            kind=VisualKind.CHART,
            description="BLEU 对比",
            chart=ChartSpec(
                chart_type="column",
                title="主实验结果",
                categories=["Base", "Ours"],
                series=[ChartSeries(name="BLEU", values=[24.6, 28.4])],
            ),
        ))

        receipt = TemplateFillerRenderer(template).render(deck, tmp_path / "out")

        assert receipt.slides[0].visuals == ["native-chart"]
        assert receipt.slides[0].warnings == []
        presentation = Presentation(receipt.pptx_path)
        assert any(shape.has_chart for shape in presentation.slides[0].shapes)

    def test_inserts_native_table(self, tmp_path):
        template = _template_with_asset_token(tmp_path / "template.pptx", 3)
        deck = _deck_with_visual(VisualSpec(
            kind=VisualKind.TABLE,
            description="表 1",
            table_rows=[["方法", "准确率"], ["A", "90"], ["B", "92"]],
        ))

        receipt = TemplateFillerRenderer(template).render(deck, tmp_path / "out")

        assert receipt.slides[0].visuals == ["native-table"]
        presentation = Presentation(receipt.pptx_path)
        table = next(shape.table for shape in presentation.slides[0].shapes if shape.has_table)
        assert table.cell(2, 1).text == "92"

    def test_inserts_existing_image_asset(self, tmp_path):
        template = _template_with_asset_token(tmp_path / "template.pptx", 3)
        asset = tmp_path / "figure.png"
        Image.new("RGB", (800, 600), "#2E75B6").save(asset)
        deck = _deck_with_visual(VisualSpec(
            kind=VisualKind.FIGURE, description="图 1", asset_path=str(asset)
        ))

        receipt = TemplateFillerRenderer(template).render(deck, tmp_path / "out")

        assert receipt.slides[0].visuals == [str(asset.resolve())]
        presentation = Presentation(receipt.pptx_path)
        assert any(shape.shape_type == MSO_SHAPE_TYPE.PICTURE for shape in presentation.slides[0].shapes)

    def test_generates_diagram_when_image_model_is_available(self, tmp_path):
        template = _template_with_asset_token(tmp_path / "template.pptx", 3)
        generator = _FakeImageGenerator()
        deck = _deck_with_visual(VisualSpec(kind=VisualKind.DIAGRAM, description="三层协作结构"))
        deck.slides[0].bullets = ["主管拆分任务", "执行专注子任务", "审核独立验收"]

        receipt = TemplateFillerRenderer(
            template, image_generator=generator, asset_dir=tmp_path / "assets"
        ).render(deck, tmp_path / "out")

        generated = tmp_path / "assets" / "generated" / "S01.png"
        assert generated.is_file()
        assert receipt.slides[0].visuals == [str(generated.resolve())]
        # 提示词刻意不带页面描述：图像模型会把描述里的词画成伪汉字标签
        assert "三层协作结构" not in generator.prompts[0]
        assert "3 个圆角方块" in generator.prompts[0]
        assert "下方 40%" in generator.prompts[0]

        overlays = receipt.slides[0].text_frames
        assert [frame.slot_name for frame in overlays] == ["overlay-1", "overlay-2", "overlay-3"]
        assert [frame.text for frame in overlays] == deck.slides[0].bullets
        assert not any(frame.overflow for frame in overlays)

    def test_placeholder_when_visual_has_nothing_to_insert(self, tmp_path):
        template = _template_with_asset_token(tmp_path / "template.pptx", 3)
        deck = _deck_with_visual(None)

        receipt = TemplateFillerRenderer(template).render(deck, tmp_path / "out")

        assert receipt.slides[0].visuals == []
        assert receipt.slides[0].warnings == ["S01 的模板视觉槽位没有可插入的视觉对象"]

    def test_asset_token_sharing_a_frame_is_skipped_with_warning(self, tmp_path):
        template = _template_with_asset_token(tmp_path / "template.pptx", 3, shared=True)
        deck = _deck_with_visual(VisualSpec(
            kind=VisualKind.FIGURE, description="图 1", asset_path=str(tmp_path / "missing.png")
        ))

        receipt = TemplateFillerRenderer(template).render(deck, tmp_path / "out")

        assert receipt.slides[0].visuals == []
        assert "共用一个文本框" in receipt.slides[0].warnings[0]
        presentation = Presentation(receipt.pptx_path)
        assert "{{asset}}" not in presentation.slides[0].shapes[1].text_frame.text

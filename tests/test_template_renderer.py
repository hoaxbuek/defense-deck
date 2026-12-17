"""模板填充渲染器：占位符/token 填充、删多余页、页数不足报错、命令行接线。"""

import sys

import pytest
from pptx import Presentation
from pptx.util import Inches

from paperstage.app import cli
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


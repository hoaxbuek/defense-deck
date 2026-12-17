"""讲稿手册导出：Markdown 文本、可打印 HTML 和下载端点。"""

import pytest
from fastapi.testclient import TestClient

from paperstage.app import web
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.handout import (
    handout_filename,
    handout_html,
    handout_markdown,
)
from paperstage.workflow.store import ProjectStore

PROJECT_ID = "abcdef123456"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _save(project) -> None:
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True, exist_ok=True)
    ProjectStore(directory / "project.json").save(project)
    (directory / "options.json").write_text('{"offline": true}', encoding="utf-8")


class TestMarkdown:
    def test_covers_cover_page_and_every_slide(self):
        project = build_demo_project()
        text = handout_markdown(project)

        assert text.startswith("# 面向复杂任务的多 Agent 协作方法研究 · 答辩讲稿")
        assert "- 作者：示例作者" in text
        assert "- 单位：示例大学" in text
        assert "- 页数：3 页" in text
        assert "- 目标时长：15:00（900 秒）" in text
        for number, slide in enumerate(project.require_deck().slides, start=1):
            assert f"## S{number:02d} · {slide.title}" in text
            assert slide.key_message in text
        assert text.count("<!-- pagebreak -->") == 3

    def test_includes_timing_notes_bullets_and_evidence(self):
        project = build_demo_project()
        text = handout_markdown(project)
        first = project.require_deck().slides[0]

        assert "建议时长 03:00" in text
        assert "**演讲备注**" in text
        assert first.speaker_notes in text
        for bullet in first.bullets:
            assert bullet in text
        assert "[EV-001]" in text
        assert "第 2 页 · 1.1 研究背景" in text

    def test_lists_examiner_questions_on_their_slide(self):
        project = build_demo_project()
        text = handout_markdown(project)
        question = project.examiner.questions[0].question

        assert "**可能被问到**" in text
        assert question in text

    def test_empty_notes_and_bullets_are_handled(self):
        project = build_demo_project()
        slides = [
            slide.model_copy(update={"speaker_notes": "", "bullets": []})
            for slide in project.require_deck().slides
        ]
        project.deck = project.require_deck().model_copy(update={"slides": slides})

        text = handout_markdown(project)

        assert "（这一页还没有演讲备注）" in text
        assert "**要点**" not in text


class TestHtml:
    def test_escapes_user_text(self):
        project = build_demo_project()
        deck = project.require_deck()
        slides = list(deck.slides)
        slides[0] = slides[0].model_copy(update={"title": "<script>alert(1)</script>危险标题"})
        project.deck = deck.model_copy(update={"slides": slides})

        page = handout_html(project)

        assert "<script>alert(1)</script>" not in page
        assert "&lt;script&gt;alert(1)&lt;/script&gt;危险标题" in page
        assert page.count("<section class=\"slide\">") == 3

    def test_can_link_to_markdown_version(self):
        project = build_demo_project()
        page = handout_html(project, markdown_url="/api/projects/x/handout?format=md")

        assert 'href="/api/projects/x/handout?format=md"' in page
        assert "下载 Markdown 版本" in page

    def test_print_styles_present(self):
        page = handout_html(build_demo_project())
        assert "@media print" in page
        assert "page-break-inside: avoid" in page


class TestEnglishHandout:
    @staticmethod
    def _project():
        project = build_demo_project()
        project.output_language = "en"
        project.deck = project.require_deck().model_copy(update={"output_language": "en"})
        return project

    def test_markdown_localizes_headings_and_metadata(self):
        text = handout_markdown(self._project())

        assert text.startswith("# 面向复杂任务的多 Agent 协作方法研究 · Defense speaker handout")
        assert "- Authors: 示例作者" in text
        assert "- Institution: 示例大学" in text
        assert "- Degree: 硕士" in text
        assert "- Slides: 3 pages" in text
        assert "- Target duration: 15:00 (900 s)" in text
        assert "- Estimated delivery:" in text
        assert "- Audience: 答辩委员会" in text
        assert "Suggested 03:00 · Estimated " in text
        assert "**Key message**" in text
        assert "**Key points**" in text
        assert "**Speaker notes**" in text
        assert "**Evidence**" in text
        assert "**Likely questions**" in text
        assert "[EV-001] Page 2 · 1.1 研究背景" in text
        for chinese_label in (
            "答辩讲稿", "作者：", "单位：", "学位：", "页数：", "目标时长",
            "预计口播", "建议时长", "**关键结论**", "**要点**", "**演讲备注**",
            "**证据出处**", "**可能被问到**", "第 2 页",
        ):
            assert chinese_label not in text

    def test_empty_notes_fall_back_in_english(self):
        project = self._project()
        slides = [
            slide.model_copy(update={"speaker_notes": ""})
            for slide in project.require_deck().slides
        ]
        project.deck = project.require_deck().model_copy(update={"slides": slides})

        assert "(No speaker notes on this slide yet.)" in handout_markdown(project)

    def test_html_localizes_document_and_sections(self):
        project = self._project()
        page = handout_html(project, markdown_url="/api/projects/x/handout?format=md")

        assert '<html lang="en">' in page
        assert "· Defense speaker handout</title>" in page
        assert "Download Markdown" in page
        assert "Print in your browser to save as PDF" in page
        assert "<h3>Key points</h3>" in page
        assert "<h3>Speaker notes</h3>" in page
        assert "<h3>Evidence</h3>" in page
        assert "<h3>Likely questions</h3>" in page
        for chinese_label in (
            "答辩讲稿", "下载 Markdown 版本", "浏览器「打印」",
            "<h3>要点</h3>", "<h3>演讲备注</h3>", "<h3>证据出处</h3>", "<h3>可能被问到</h3>",
        ):
            assert chinese_label not in page

    def test_filename_uses_english_suffix(self):
        project = self._project()
        project.paper.title = "A/B: Test Paper?"
        assert handout_filename(project) == "A_B_ Test Paper_-speaker-handout"
        project.paper.title = "   "
        assert handout_filename(project) == "paperstage-speaker-handout"


class TestFilename:
    @pytest.mark.parametrize(
        ("title", "expected"),
        [
            ("面向复杂任务的多 Agent 协作方法研究", "面向复杂任务的多 Agent 协作方法研究-答辩讲稿"),
            ("A/B: 测试*论文?", "A_B_ 测试_论文_-答辩讲稿"),
            ("   ", "paperstage-答辩讲稿"),
        ],
    )
    def test_sanitizes_path_characters(self, title, expected):
        project = build_demo_project()
        project.paper.title = title
        assert handout_filename(project) == expected


class TestEndpoint:
    def test_markdown_download_has_attachment_header(self, client):
        _save(build_demo_project())

        response = client.get(f"/api/projects/{PROJECT_ID}/handout", params={"format": "md"})

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/markdown")
        disposition = response.headers["content-disposition"]
        assert disposition.startswith("attachment;")
        assert ".md" in disposition
        assert "面向复杂任务的多 Agent 协作方法研究" in response.text

    def test_html_preview_is_inline(self, client):
        _save(build_demo_project())

        response = client.get(f"/api/projects/{PROJECT_ID}/handout", params={"format": "html"})

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert response.headers["content-disposition"].startswith("inline;")
        assert f"/api/projects/{PROJECT_ID}/handout?format=md" in response.text

    def test_markdown_is_the_default_format(self, client):
        _save(build_demo_project())
        assert client.get(f"/api/projects/{PROJECT_ID}/handout").headers["content-type"].startswith(
            "text/markdown"
        )

    def test_english_project_gets_english_handout_and_filename(self, client):
        project = build_demo_project()
        project.output_language = "en"
        project.deck = project.require_deck().model_copy(update={"output_language": "en"})
        _save(project)

        response = client.get(f"/api/projects/{PROJECT_ID}/handout", params={"format": "md"})

        assert response.status_code == 200
        assert "Defense speaker handout" in response.text
        assert "**Key message**" in response.text
        assert "speaker-handout.md" in response.headers["content-disposition"]

    def test_rejects_unknown_format(self, client):
        _save(build_demo_project())
        response = client.get(f"/api/projects/{PROJECT_ID}/handout", params={"format": "pdf"})
        assert response.status_code == 422

    def test_requires_a_deck(self, client):
        project = build_demo_project()
        project.deck = None
        _save(project)

        response = client.get(f"/api/projects/{PROJECT_ID}/handout")

        assert response.status_code == 409
        assert "成稿" in response.json()["detail"]

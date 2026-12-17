"""视觉 QA：截图 + 文案交给视觉模型，只产出不阻塞的提示。"""

import base64
import json

import pytest
from PIL import Image

from paperstage.domain.models import (
    DeckSpec,
    IssueSeverity,
    QACategory,
    QAIssue,
    QAReport,
    RenderReceipt,
    SlideReceipt,
)
from paperstage.features.slide_review.vision_qa import (
    VisionFinding,
    VisionQA,
    merge_findings,
)
from paperstage.fixtures.demo import build_demo_project
from paperstage.llm.chat import ChatClient


def _deck() -> DeckSpec:
    return build_demo_project().require_deck()


def _receipt(tmp_path, slide_ids=("S01", "S02", "S03"), *, missing=(), size=(1600, 900)):
    slides = []
    for slide_id in slide_ids:
        image = tmp_path / f"{slide_id}.png"
        if slide_id not in missing:
            Image.new("RGB", size, (250, 250, 250)).save(image)
        slides.append(SlideReceipt(slide_id=slide_id, image_path=str(image)))
    return RenderReceipt(
        renderer="test",
        pptx_path=str(tmp_path / "deck.pptx"),
        slide_count=len(slides),
        slides=slides,
    )


def _chat(payload, *, calls=None):
    def complete(system, user):
        if calls is not None:
            calls.append((system, user))
        return json.dumps(payload, ensure_ascii=False) if not isinstance(payload, str) else payload

    return ChatClient(complete=complete)


class TestReview:
    def test_collects_findings_per_slide(self, tmp_path):
        calls = []
        chat = _chat({"issues": [{"severity": "warning", "category": "layout", "message": "标题被裁切"}]}, calls=calls)
        qa = VisionQA(chat, max_slides=2)

        findings, warnings = qa.review(_deck(), _receipt(tmp_path))

        assert len(findings) == 2
        assert {finding.slide_id for finding in findings} == {"S01", "S02"}
        assert all(finding.message == "标题被裁切" for finding in findings)
        assert findings[0].severity == IssueSeverity.WARNING
        assert findings[0].category == QACategory.LAYOUT
        assert warnings and "未检查" in warnings[0]
        assert len(calls) == 2
        assert "S01" in calls[0][1]

    def test_skips_missing_screenshots(self, tmp_path):
        qa = VisionQA(_chat({"issues": []}), max_slides=8)

        findings, warnings = qa.review(_deck(), _receipt(tmp_path, missing=("S02",)))

        assert [finding.slide_id for finding in findings] == []
        assert warnings == []
        assert qa.chat  # 至少访问过一次模型

    def test_page_failure_becomes_a_warning(self, tmp_path):
        def boom(system, user):
            raise RuntimeError("网关超时")

        qa = VisionQA(ChatClient(complete=boom), max_slides=8)
        findings, warnings = qa.review(_deck(), _receipt(tmp_path))

        assert findings == []
        assert len(warnings) == 3
        assert "S01 视觉检查未完成" in warnings[0]
        assert "网关超时" in warnings[0]

    def test_empty_issues_is_a_pass(self, tmp_path):
        findings, warnings = VisionQA(_chat({"issues": []})).review(_deck(), _receipt(tmp_path, slide_ids=("S01",)))
        assert findings == []
        assert warnings == []

    def test_severity_and_category_are_normalised(self, tmp_path):
        payload = {
            "issues": [
                {"severity": "error", "category": "consistency", "message": "图和文字矛盾"},
                {"severity": "info", "category": "something", "message": "留白偏多"},
                {"severity": "warning", "category": "layout", "message": ""},
                "not-an-object",
            ]
        }
        findings, _ = VisionQA(_chat(payload)).review(_deck(), _receipt(tmp_path, slide_ids=("S01",)))

        assert [(f.severity, f.category) for f in findings] == [
            (IssueSeverity.WARNING, QACategory.CONSISTENCY),
            (IssueSeverity.INFO, QACategory.LAYOUT),
        ]

    def test_limits_issues_per_slide(self, tmp_path):
        payload = {"issues": [{"message": f"问题 {index}"} for index in range(10)]}
        findings, _ = VisionQA(_chat(payload)).review(_deck(), _receipt(tmp_path, slide_ids=("S01",)))
        assert len(findings) == 4

    def test_rejects_non_array_issues(self, tmp_path):
        findings, warnings = VisionQA(_chat({"issues": "oops"})).review(
            _deck(), _receipt(tmp_path, slide_ids=("S01",))
        )
        assert findings == []
        assert "issues 不是数组" in warnings[0]

    def test_english_deck_gets_english_prompt(self, tmp_path):
        calls = []
        deck = _deck()
        deck.output_language = "en"
        VisionQA(_chat({"issues": []}, calls=calls), language="en").review(
            deck, _receipt(tmp_path, slide_ids=("S01",))
        )
        assert calls[0][0].startswith("You review")
        assert "Slide: S01" in calls[0][1]

    def test_image_is_downscaled_before_sending(self, tmp_path):
        captured = {}

        class Chat:
            def complete_vision(self, system, prompt, data_url):
                captured["url"] = data_url
                return '{"issues": []}'

        VisionQA(Chat(), max_width=640).review(
            _deck(), _receipt(tmp_path, slide_ids=("S01",), size=(1600, 900))
        )

        header, _, payload = captured["url"].partition(",")
        assert header == "data:image/png;base64"
        image = Image.open(__import__("io").BytesIO(base64.b64decode(payload)))
        assert image.width == 640


class TestMerge:
    def test_assigns_free_ids_and_never_blocks(self):
        existing = QAReport(issues=[QAIssue(issue_id="QA-901", category=QACategory.LAYOUT, severity=IssueSeverity.WARNING, message="旧问题")])
        merged = merge_findings(
            existing,
            [
                VisionFinding(
                    slide_id="S01",
                    severity=IssueSeverity.WARNING,
                    category=QACategory.LAYOUT,
                    message="标题被裁切",
                ),
                VisionFinding(
                    slide_id="S02",
                    severity=IssueSeverity.INFO,
                    category=QACategory.CONSISTENCY,
                    message="留白偏多",
                    suggestion="收紧版式",
                ),
            ],
        )

        ids = [issue.issue_id for issue in merged.issues]
        assert ids == ["QA-901", "QA-902", "QA-903"]
        assert merged.passed is True
        assert merged.blocking == []
        assert merged.issues[1].suggestion == ""
        assert merged.issues[2].suggestion == "收紧版式"
        assert merged.issues[2].slide_id == "S02"

    def test_works_without_previous_report(self):
        merged = merge_findings(
            None,
            [VisionFinding(slide_id=None, severity=IssueSeverity.INFO, category=QACategory.LAYOUT, message="整体偏暗")],
        )
        assert merged.issues[0].issue_id == "QA-901"
        assert merged.issues[0].slide_id is None

    def test_empty_findings_keeps_report(self):
        existing = QAReport(issues=[])
        assert merge_findings(existing, []) == existing

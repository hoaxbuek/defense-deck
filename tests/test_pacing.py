"""讲稿节奏：备注字数 → 口播时长估算，以及与大纲计划时长的对照。"""

import pytest
from fastapi.testclient import TestClient

from paperstage.app import web
from paperstage.features.slide_review.pacing import (
    EN_WORDS_PER_SECOND,
    ZH_CHARS_PER_SECOND,
    count_units,
    estimate_speech_seconds,
    pacing_report,
    suggested_bullet_budget,
)
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.store import ProjectStore

PROJECT_ID = "abcdef123456"


def _zh(count: int) -> str:
    return "字" * count


class TestEstimate:
    def test_empty_notes_cost_nothing(self):
        assert estimate_speech_seconds("") == 0.0
        assert estimate_speech_seconds("   \n\t ") == 0.0

    def test_chinese_uses_four_chars_per_second(self):
        assert estimate_speech_seconds(_zh(100)) == round(100 / ZH_CHARS_PER_SECOND, 1)
        assert estimate_speech_seconds(_zh(40)) == 10.0

    def test_english_uses_words_per_second(self):
        assert estimate_speech_seconds("hello world") == round(2 / EN_WORDS_PER_SECOND, 1)

    def test_sentence_marks_add_pauses(self):
        assert estimate_speech_seconds("你好。世界。") == pytest.approx(1.0 + 0.8)

    def test_mixed_text_counts_both_scripts(self):
        zh_chars, words = count_units("本文提出 Transformer 架构")
        assert (zh_chars, words) == (6, 1)
        assert estimate_speech_seconds("本文提出 Transformer 架构") == pytest.approx(1.5 + 0.4)

    def test_numbers_and_percentages_count_as_words(self):
        _, words = count_units("通过率提升 18.6%，延迟降低 3%")
        assert words == 2


class TestPacingReport:
    def _deck_with_notes(self, notes_by_slide):
        project = build_demo_project()
        slides = [
            slide.model_copy(update={"speaker_notes": notes_by_slide.get(slide.slide_id, "")})
            for slide in project.require_deck().slides
        ]
        deck = project.require_deck().model_copy(update={"slides": slides})
        return deck, project.outline

    def test_flags_over_tight_ok_and_sparse(self):
        # 示例大纲的计划时长：S01 180 秒，S02/S03 各 360 秒。
        deck, outline = self._deck_with_notes(
            {"S01": _zh(800), "S02": _zh(1300), "S03": _zh(100)}
        )
        report = pacing_report(deck, outline)
        by_id = {slide["slide_id"]: slide for slide in report["slides"]}

        assert by_id["S01"]["estimated_seconds"] == 200.0
        assert by_id["S01"]["planned_seconds"] == 180
        assert by_id["S01"]["tone"] == "over"

        assert by_id["S02"]["estimated_seconds"] == 325.0
        assert by_id["S02"]["planned_seconds"] == 360
        assert by_id["S02"]["tone"] == "tight"

        assert by_id["S03"]["estimated_seconds"] == 25.0
        assert by_id["S03"]["tone"] == "sparse"

        assert report["over_slide_ids"] == ["S01"]
        assert report["tight_slide_ids"] == ["S02"]
        assert report["sparse_slide_ids"] == ["S03"]

    def test_slide_within_budget_is_ok(self):
        deck, outline = self._deck_with_notes({"S01": _zh(400)})
        report = pacing_report(deck, outline)
        first = report["slides"][0]
        assert first["estimated_seconds"] == 100.0
        assert first["delta_seconds"] == -80.0
        assert first["tone"] == "ok"

    def test_totals_and_target(self):
        deck, outline = self._deck_with_notes({"S01": _zh(200), "S02": _zh(400), "S03": _zh(200)})
        report = pacing_report(deck, outline)
        assert report["total_estimated_seconds"] == 200.0
        assert report["total_planned_seconds"] == 900
        assert report["target_duration_seconds"] == 900
        assert report["total_delta_seconds"] == -700.0
        assert report["fits_target"] is True
        assert report["language"] == "zh"
        assert report["rate"]["zh_chars_per_second"] == ZH_CHARS_PER_SECOND

    def test_over_target_is_reported(self):
        deck, outline = self._deck_with_notes({"S01": _zh(2000), "S02": _zh(2000), "S03": _zh(2000)})
        report = pacing_report(deck, outline)
        assert report["total_estimated_seconds"] == 1500.0
        assert report["fits_target"] is False
        assert len(report["over_slide_ids"]) == 3

    def test_slide_without_notes_is_sparse(self):
        deck, outline = self._deck_with_notes({})
        report = pacing_report(deck, outline)
        assert {slide["tone"] for slide in report["slides"]} == {"sparse"}
        assert report["total_estimated_seconds"] == 0.0

    def test_outline_is_optional(self):
        deck, _ = self._deck_with_notes({"S01": _zh(200)})
        report = pacing_report(deck, None)
        assert report["total_planned_seconds"] is None
        assert report["target_duration_seconds"] is None
        assert report["slides"][0]["planned_seconds"] is None
        assert report["slides"][0]["tone"] == "ok"


class TestBulletBudget:
    @pytest.mark.parametrize(
        ("seconds", "expected"),
        [(0, 1), (30, 1), (45, 1), (90, 2), (180, 4), (360, 5), (900, 5)],
    )
    def test_budget_scales_with_time(self, seconds, expected):
        assert suggested_bullet_budget(seconds) == expected


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def test_project_status_exposes_pacing(client):
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True)
    project = build_demo_project()
    slides = [
        slide.model_copy(update={"speaker_notes": _zh(800) if slide.slide_id == "S01" else ""})
        for slide in project.require_deck().slides
    ]
    project.deck = project.require_deck().model_copy(update={"slides": slides})
    ProjectStore(directory / "project.json").save(project)

    data = client.get(f"/api/projects/{PROJECT_ID}").json()
    pacing = data["pacing"]

    assert pacing["slides"][0]["slide_id"] == "S01"
    assert pacing["slides"][0]["tone"] == "over"
    assert pacing["over_slide_ids"] == ["S01"]
    assert pacing["total_planned_seconds"] == 900


def test_project_status_without_deck_has_no_pacing(client):
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True)
    project = build_demo_project()
    project.deck = None
    ProjectStore(directory / "project.json").save(project)

    assert client.get(f"/api/projects/{PROJECT_ID}").json()["pacing"] is None

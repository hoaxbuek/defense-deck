"""模拟答辩成绩单：跨页覆盖度、未练页面和复练建议。"""

import pytest
from fastapi.testclient import TestClient

from paperstage.app import web
from paperstage.features.slide_review.rehearsal import (
    Feedback,
    RehearsalAttempt,
    RehearsalTurn,
    SlideRehearsalState,
    summarize_states,
)
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.store import ProjectStore

PROJECT_ID = "aacdef123456"


def _turn(improvement="把证据说具体", *, needs=True, follow_up="下一问", evidence=("EV-001",)):
    return RehearsalTurn(
        question="这一页讲了什么？",
        answer="讲了三点。",
        feedback=Feedback(
            observation="回答覆盖了要点。",
            improvement=improvement,
            evidence_ids=list(evidence),
            follow_up=follow_up,
            needs_practice=needs,
        ),
        mode="checklist",
    )


def _attempt(turns, *, question="追问？", fingerprint="fp"):
    return RehearsalAttempt(
        attempt_id="a1" * 16, fingerprint=fingerprint, question=question, turns=turns
    )


def _state(number, *, attempt=None, slide_id=None):
    return SlideRehearsalState(
        slide_id=slide_id or f"S{number:02d}",
        number=number,
        title=f"第 {number} 页",
        question_count=number % 3,
        attempt=attempt,
    )


class TestSummarize:
    def test_empty_project_is_not_ready(self):
        summary = summarize_states([])
        assert summary["total_slides"] == 0
        assert summary["coverage"] == 0.0
        assert summary["ready"] is False

    def test_counts_practiced_completed_and_stalled(self):
        finished = _attempt([_turn(follow_up=None)] * 3, question=None)
        stalled = _attempt([_turn()], question="还有两问")
        summary = summarize_states([_state(1, attempt=finished), _state(2, attempt=stalled), _state(3)])

        assert summary["total_slides"] == 3
        assert summary["practiced_slides"] == 2
        assert summary["completed_slides"] == 1
        assert summary["stalled_slides"] == 1
        assert summary["unpracticed_slides"] == 1
        assert summary["total_rounds"] == 4
        assert summary["average_rounds"] == 2.0
        assert summary["coverage"] == 0.667
        assert summary["ready"] is False
        assert [item["slide_id"] for item in summary["unpracticed"]] == ["S03"]
        assert [item["slide_id"] for item in summary["stalled"]] == ["S02"]

    def test_all_finished_is_ready(self):
        finished = _attempt([_turn()] * 3, question=None)
        summary = summarize_states([_state(1, attempt=finished), _state(2, attempt=finished)])

        assert summary["ready"] is True
        assert summary["unpracticed_slides"] == 0
        assert summary["stalled_slides"] == 0
        assert "练完了" in summary["hint"]

    def test_collects_improvements_once_and_skips_unneeded(self):
        turns = [
            _turn("补充实验条件"),
            _turn("补充实验条件"),
            _turn("说明局限", needs=False),
        ]
        summary = summarize_states([_state(1, attempt=_attempt(turns))])

        assert summary["improvements"] == ["补充实验条件"]

    def test_cites_evidence_across_rounds(self):
        turns = [_turn(evidence=("EV-001",)), _turn(evidence=("EV-002", "EV-004")), _turn(evidence=("EV-001",))]
        summary = summarize_states([_state(1, attempt=_attempt(turns))])

        assert summary["slides"][0]["evidence_cited"] == ["EV-001", "EV-002", "EV-004"]

    def test_round_limit_is_reported_per_slide(self):
        summary = summarize_states([_state(1, attempt=_attempt([_turn()]))])
        row = summary["slides"][0]
        assert row["rounds"] == 1
        assert row["round_count"] == 3
        assert row["practiced"] is True
        assert row["completed"] is False

    def test_language_and_follow_up_count(self):
        turns = [_turn(follow_up="继续问"), _turn(follow_up=None)]
        summary = summarize_states([_state(1, attempt=_attempt(turns))], language="en")
        assert summary["language"] == "en"
        assert summary["follow_up_questions"] == 1


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _save_demo() -> None:
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True, exist_ok=True)
    ProjectStore(directory / "project.json").save(build_demo_project())
    (directory / "options.json").write_text('{"offline": true}', encoding="utf-8")


def _summary_url() -> str:
    return f"/api/projects/{PROJECT_ID}/rehearsal-summary"


def test_summary_reports_unpracticed_slides(client):
    _save_demo()

    summary = client.get(_summary_url()).json()

    assert summary["total_slides"] == 3
    assert summary["practiced_slides"] == 0
    assert summary["unpracticed_slides"] == 3
    assert summary["ready"] is False
    assert "3 页没练过" in summary["hint"]
    assert [item["slide_id"] for item in summary["unpracticed"]] == ["S01", "S02", "S03"]
    assert summary["slides"][1]["question_count"] == 1


def test_summary_tracks_a_started_practice(client):
    _save_demo()
    slide = f"/api/projects/{PROJECT_ID}/slides/S03"
    version = client.get(slide).json()["version"]
    attempt = client.post(f"{slide}/rehearsal", json={"version": version}).json()["attempt"]

    client.post(
        f"{slide}/rehearsal/answer",
        json={"attempt_id": attempt["attempt_id"], "round": 1, "answer": "本文提升 78.6%。"},
    ).raise_for_status()

    summary = client.get(_summary_url()).json()

    assert summary["practiced_slides"] == 1
    assert summary["stalled_slides"] == 1
    assert summary["total_rounds"] == 1
    assert summary["average_rounds"] == 1.0
    assert summary["slides"][2]["practiced"] is True
    assert summary["slides"][2]["completed"] is False
    assert summary["unpracticed_slides"] == 2
    assert summary["improvements"]


def test_summary_needs_a_deck(client):
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True)
    project = build_demo_project()
    project.deck = None
    ProjectStore(directory / "project.json").save(project)

    response = client.get(_summary_url())

    assert response.status_code == 409
    assert "成稿" in response.json()["detail"]

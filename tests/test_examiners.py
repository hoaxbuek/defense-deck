import json

import pytest

from paperstage.fixtures.demo import build_demo_project
from paperstage.features.slide_review.examiner import (
    HeuristicExaminer,
    OpenAICompatibleExaminer,
    build_examiner,
)


def test_heuristic_examiner_covers_key_topics() -> None:
    project = build_demo_project()
    report = HeuristicExaminer().examine(
        project.require_deck(),
        project.require_evidence(),
    )

    text = " ".join(question.question for question in report.questions)
    assert len(report.questions) == 5
    assert all(topic in text for topic in ("方法", "结果", "局限", "贡献"))
    assert report.weak_points
    assert all(question.answer_points for question in report.questions)
    assert all(question.related_slide_ids for question in report.questions)


def test_llm_examiner_parses_json() -> None:
    project = build_demo_project()
    payload = json.dumps(
        {
            "questions": [
                {
                    "question": "为什么这个方法有效？",
                    "rationale": "考察方法依据",
                    "related_slide_ids": ["S02"],
                    "evidence_ids": ["EV-003"],
                    "difficulty": "hard",
                    "answer_points": ["职责隔离"],
                },
                {
                    "question": "结果是否显著？",
                    "rationale": "考察结果",
                    "related_slide_ids": ["S03"],
                    "evidence_ids": ["EV-004"],
                    "difficulty": "medium",
                    "answer_points": ["通过率提升"],
                },
                {
                    "question": "局限是什么？",
                    "rationale": "考察边界",
                    "related_slide_ids": ["S03"],
                    "evidence_ids": ["EV-005"],
                    "difficulty": "easy",
                    "answer_points": ["真实环境验证不足"],
                },
            ],
            "weak_points": ["真实环境验证不足"],
        },
        ensure_ascii=False,
    )
    examiner = OpenAICompatibleExaminer(complete=lambda system, user: payload)

    report = examiner.examine(project.require_deck(), project.require_evidence())

    assert len(report.questions) == 3
    assert report.questions[0].question_id == "Q-01"
    assert report.questions[0].difficulty.value == "hard"
    assert report.weak_points == ["真实环境验证不足"]


def test_llm_examiner_retries_invalid_slide() -> None:
    project = build_demo_project()
    calls = 0
    payload = json.dumps(
        {
            "questions": [
                {
                    "question": "测试问题？",
                    "rationale": "测试",
                    "related_slide_ids": ["S99"],
                    "evidence_ids": ["EV-001"],
                    "difficulty": "medium",
                    "answer_points": ["测试"],
                }
            ] * 3,
            "weak_points": [],
        },
        ensure_ascii=False,
    )

    def complete(system: str, user: str) -> str:
        nonlocal calls
        calls += 1
        return payload

    with pytest.raises(ValueError, match="Examiner 生成失败"):
        OpenAICompatibleExaminer(complete=complete).examine(
            project.require_deck(),
            project.require_evidence(),
        )
    assert calls == 2


def test_build_examiner_offline() -> None:
    assert isinstance(build_examiner(offline=True), HeuristicExaminer)

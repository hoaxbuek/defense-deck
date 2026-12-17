import json

import pytest

from paperstage.fixtures.demo import build_demo_project
from paperstage.features.outline.director import (
    HeuristicDirector,
    OpenAICompatibleDirector,
    build_director,
)
from paperstage.domain.models import EvidenceIndex, PaperMeta


def test_heuristic_director_builds_valid_outline() -> None:
    index = build_demo_project().require_evidence()
    outline = HeuristicDirector().plan(index, "答辩委员会", 900)

    assert 6 <= len(outline.slides) <= 12
    assert outline.total_duration_seconds == 900
    assert len({slide.slide_id for slide in outline.slides}) == len(outline.slides)
    assert all(slide.evidence_ids for slide in outline.slides)
    outline.validate_evidence(index)


def test_heuristic_director_rejects_empty_evidence() -> None:
    index = EvidenceIndex(paper=PaperMeta(title="空论文"), items=[])

    with pytest.raises(ValueError, match="没有证据"):
        HeuristicDirector().plan(index, "答辩委员会", 900)


def test_llm_director_parses_json_outline() -> None:
    index = build_demo_project().require_evidence()
    slides = [
        {
            "title": f"第 {i} 页",
            "objective": "说明该页目标",
            "key_message": "该页的核心结论",
            "evidence_ids": ["EV-001"],
            "duration_seconds": 100,
            "layout": "bullets",
        }
        for i in range(1, 7)
    ]
    payload = json.dumps({"slides": slides}, ensure_ascii=False)

    director = OpenAICompatibleDirector(complete=lambda system, user: payload)
    outline = director.plan(index, "答辩委员会", 900)

    assert len(outline.slides) == 6
    assert outline.slides[0].slide_id == "S01"
    assert outline.total_duration_seconds == 600
    outline.validate_evidence(index)


def test_english_director_retries_when_model_returns_chinese():
    index = build_demo_project().require_evidence()
    slides = [
        {"title": f"Slide {i}", "objective": "Explain the result", "key_message": "The method uses independent review.",
         "evidence_ids": ["EV-001"], "duration_seconds": 100}
        for i in range(6)
    ]
    wrong_language = [{**slide, "title": "实验结果"} for slide in slides]
    outputs = iter([wrong_language, slides])
    prompts = []

    def complete(system, user):
        prompts.append(system)
        return json.dumps({"slides": next(outputs)}, ensure_ascii=False)

    result = OpenAICompatibleDirector(complete=complete, language="en").plan(index, "Committee", 900)
    assert len(prompts) == 2 and all("in English" in prompt for prompt in prompts)
    assert result.slides[0].title == "Slide 0"


def test_llm_director_retries_after_invalid_evidence() -> None:
    index = build_demo_project().require_evidence()
    calls = 0
    slides = [
        {
            "title": f"第 {i} 页",
            "objective": "说明该页目标",
            "key_message": "该页的核心结论",
            "evidence_ids": ["EV-999"],
            "duration_seconds": 100,
            "layout": "bullets",
        }
        for i in range(1, 7)
    ]
    payload = json.dumps({"slides": slides}, ensure_ascii=False)

    def complete(system: str, user: str) -> str:
        nonlocal calls
        calls += 1
        return payload

    with pytest.raises(ValueError, match="Director 生成大纲失败"):
        OpenAICompatibleDirector(complete=complete).plan(index, "答辩委员会", 900)
    assert calls == 2


def test_build_director_offline() -> None:
    assert isinstance(build_director(offline=True), HeuristicDirector)

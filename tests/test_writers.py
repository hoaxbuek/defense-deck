import json
import threading

import pytest

from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.layouts import academic_layouts
from paperstage.domain.models import DesignTokens, EvidenceIndex, PaperMeta
from paperstage.features.writing.slide_writer import (
    HeuristicSlideWriter,
    OpenAICompatibleSlideWriter,
    build_slide_writer,
)


def test_heuristic_slide_writer_keeps_outline_and_evidence() -> None:
    project = build_demo_project()
    evidence = project.require_evidence()
    outline = project.require_outline()
    layouts = academic_layouts()

    slides = HeuristicSlideWriter().write(
        outline,
        evidence,
        DesignTokens(),
        layouts,
    )

    assert [slide.slide_id for slide in slides] == ["S01", "S02", "S03"]
    assert all(slide.bullets for slide in slides)
    assert all(slide.layout_id for slide in slides)
    assert all(slide.evidence_ids for slide in slides)
    assert slides[1].visual is not None
    assert slides[2].visual is not None


def test_llm_slide_writer_parses_json() -> None:
    project = build_demo_project()
    evidence = project.require_evidence()
    outline = project.require_outline()
    layouts = academic_layouts()
    raw_slides = []
    for slide in outline.slides:
        raw_slides.append(
            {
                "slide_id": slide.slide_id,
                "title": slide.title,
                "key_message": slide.key_message,
                "bullets": ["第一条要点", "第二条要点"],
                "visual": None,
                "speaker_notes": "这一页先讲结论，再解释证据。",
                "evidence_ids": slide.evidence_ids,
            }
        )
    payload = json.dumps({"slides": raw_slides}, ensure_ascii=False)

    writer = OpenAICompatibleSlideWriter(complete=lambda system, user: payload)
    slides = writer.write(outline, evidence, DesignTokens(), layouts)

    assert len(slides) == 3
    assert slides[0].slide_id == "S01"
    assert slides[0].bullets == ["第一条要点", "第二条要点"]
    assert slides[0].layout_id == "L02"
    assert slides[0].evidence_ids == outline.slides[0].evidence_ids


def test_llm_slide_writer_switches_layout_for_visual() -> None:
    project = build_demo_project()
    evidence = project.require_evidence()
    outline = project.require_outline()
    layouts = academic_layouts()
    raw_slides = [
        {
            "slide_id": slide.slide_id,
            "title": slide.title,
            "key_message": slide.key_message,
            "bullets": ["第一条要点", "第二条要点"],
            "visual": {"kind": "diagram", "description": "结构图", "evidence_id": slide.evidence_ids[0]},
            "speaker_notes": "这一页先讲结论，再解释证据。",
            "evidence_ids": slide.evidence_ids,
        }
        for slide in outline.slides
    ]
    payload = json.dumps({"slides": raw_slides}, ensure_ascii=False)

    slides = OpenAICompatibleSlideWriter(complete=lambda system, user: payload).write(
        outline,
        evidence,
        DesignTokens(),
        layouts,
    )

    assert slides[0].layout.value == "figure"
    assert slides[0].layout_id == "L04"


def test_parallel_slide_writer_runs_workers_concurrently() -> None:
    project = build_demo_project()
    evidence = project.require_evidence()
    outline = project.require_outline()
    layouts = academic_layouts()
    barrier = threading.Barrier(3)

    def complete(system: str, user: str) -> str:
        payload = json.loads(user)
        slide = payload["slide"]
        barrier.wait(timeout=2)
        return json.dumps(
            {
                "slide": {
                    "slide_id": slide["slide_id"],
                    "title": slide["title"],
                    "key_message": slide["key_message"],
                    "bullets": ["第一条要点", "第二条要点"],
                    "visual": None,
                    "speaker_notes": "并行写手返回的演讲备注。",
                    "evidence_ids": slide["evidence_ids"],
                }
            },
            ensure_ascii=False,
        )

    writer = OpenAICompatibleSlideWriter(
        parallel_workers=3,
        complete=complete,
    )
    slides = writer.write(outline, evidence, DesignTokens(), layouts)

    assert [slide.slide_id for slide in slides] == ["S01", "S02", "S03"]
    assert all(slide.bullets == ["第一条要点", "第二条要点"] for slide in slides)


def test_llm_slide_writer_retries_invalid_evidence() -> None:
    project = build_demo_project()
    evidence = project.require_evidence()
    outline = project.require_outline()
    layouts = academic_layouts()
    calls = 0
    raw_slides = [
        {
            "slide_id": slide.slide_id,
            "title": slide.title,
            "key_message": slide.key_message,
            "bullets": ["第一条要点", "第二条要点"],
            "visual": None,
            "speaker_notes": "这一页先讲结论，再解释证据。",
            "evidence_ids": ["EV-999"],
        }
        for slide in outline.slides
    ]
    payload = json.dumps({"slides": raw_slides}, ensure_ascii=False)

    def complete(system: str, user: str) -> str:
        nonlocal calls
        calls += 1
        return payload

    with pytest.raises(ValueError, match="SlideWriter 生成失败"):
        OpenAICompatibleSlideWriter(complete=complete).write(
            outline,
            evidence,
            DesignTokens(),
            layouts,
        )
    assert calls == 2


def test_heuristic_slide_writer_rejects_empty_evidence() -> None:
    project = build_demo_project()
    outline = project.require_outline()
    empty = EvidenceIndex(paper=PaperMeta(title="空论文"), items=[])

    with pytest.raises(KeyError, match="不存在的证据"):
        HeuristicSlideWriter().write(
            outline,
            empty,
            DesignTokens(),
            academic_layouts(),
        )


def test_build_slide_writer_offline() -> None:
    assert isinstance(build_slide_writer(offline=True), HeuristicSlideWriter)

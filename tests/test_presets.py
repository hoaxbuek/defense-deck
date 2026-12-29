import json

import pytest

from paperstage.features.outline.director import OpenAICompatibleDirector, build_director
from paperstage.features.presets import (
    MAX_FOCUS_PROMPT_CHARS,
    append_prompt_presets,
    append_visual_description_preset,
    normalize_focus_prompt,
    normalize_style,
)
from paperstage.features.writing.slide_agents import TextSlideAgent
from paperstage.features.writing.slide_writer import OpenAICompatibleSlideWriter, build_slide_writer
from paperstage.fixtures.demo import build_demo_project
from paperstage.llm.chat import ChatClient


def test_outline_preset_enforces_structure_and_layout_variety() -> None:
    prompt = append_prompt_presets("BASE", stage="outline", style="academic", language="zh")
    assert "9–11 页" in prompt
    assert "two_column" in prompt
    assert "timeline" in prompt
    assert "table 或 figure" in prompt
    assert "【风格预设：学术答辩 academic】" in prompt


def test_writer_preset_enforces_density_and_notes_depth() -> None:
    prompt = append_prompt_presets("BASE", stage="writer", style="review", language="zh")
    assert "20–34 个汉字" in prompt
    assert "100–150 字" in prompt
    assert "短标签：" in prompt
    assert "#HEX" in prompt
    assert "内部评审 review" in prompt


def test_english_presets_and_focus_prompt_injection() -> None:
    prompt = append_prompt_presets(
        "BASE",
        stage="outline",
        style="unknown_style",
        language="en",
        focus_prompt="  Emphasize   ablation results   and latency trade-offs. ",
    )
    assert "9-11 slides" in prompt
    assert "[Style preset: academic]" in prompt
    assert "Priority order" in prompt
    assert "Emphasize ablation results and latency trade-offs." not in prompt


def test_normalize_focus_prompt_clips_long_text_and_handles_none() -> None:
    assert normalize_focus_prompt(None) == ""
    assert normalize_focus_prompt("   \n\t  ") == ""
    long_text = "x" * (MAX_FOCUS_PROMPT_CHARS + 50)
    assert len(normalize_focus_prompt(long_text)) == MAX_FOCUS_PROMPT_CHARS


def test_invalid_stage_and_style_fallback() -> None:
    assert normalize_style("PITCH") == "pitch"
    assert normalize_style("missing") == "academic"
    with pytest.raises(ValueError, match="未知的提示词阶段"):
        append_prompt_presets("BASE", stage="examiner")


def test_visual_description_preset_blocks_render_instructions() -> None:
    zh = append_visual_description_preset("BASE", language="zh")
    en = append_visual_description_preset("BASE", language="en")
    assert "#HEX" in zh and "图注摘要" in zh
    assert "#HEX" in en and "caption sentence" in en


def test_focus_prompt_flows_through_director_writer_and_text_agent(monkeypatch) -> None:
    project = build_demo_project()
    evidence = project.require_evidence()
    outline = project.require_outline()
    deck = project.require_deck()
    focus = "重点突出消融实验与延迟开销权衡"

    # 1. OpenAICompatibleDirector
    director_systems: list[str] = []
    director_users: list[str] = []

    def director_complete(system: str, user: str) -> str:
        director_systems.append(system)
        director_users.append(user)
        # 在线 Director 的契约是 6-12 页（demo 大纲只有 3 页），循环补足 8 页且不超目标时长。
        per_slide_seconds = max(30, outline.target_duration_seconds // 8)
        return json.dumps(
            {
                "slides": [
                    {
                        "title": f"{outline.slides[i % len(outline.slides)].title} {i + 1}",
                        "objective": outline.slides[i % len(outline.slides)].objective,
                        "key_message": outline.slides[i % len(outline.slides)].key_message,
                        "evidence_ids": outline.slides[i % len(outline.slides)].evidence_ids,
                        "duration_seconds": per_slide_seconds,
                        "layout": outline.slides[i % len(outline.slides)].layout.value,
                    }
                    for i in range(8)
                ]
            },
            ensure_ascii=False,
        )

    OpenAICompatibleDirector(complete=director_complete, focus_prompt=focus).plan(
        evidence, outline.audience, outline.target_duration_seconds
    )
    assert director_systems and all(focus not in s for s in director_systems)
    assert "JSON" in director_systems[0] and "优先级" in director_systems[0]
    assert json.loads(director_users[0])["focus_prompt"] == focus

    # 2. OpenAICompatibleSlideWriter (single & parallel)
    writer_systems: list[str] = []
    writer_users: list[str] = []

    def writer_complete(system: str, user: str) -> str:
        writer_systems.append(system)
        writer_users.append(user)
        return json.dumps(
            {
                "slides": [
                    {
                        "slide_id": slide.slide_id,
                        "title": slide.title,
                        "key_message": slide.key_message,
                        "bullets": ["核心结论：要点一支撑结论", "补充证据：要点二验证效果"],
                        "visual": None,
                        "speaker_notes": "先给结论，再结合证据说明并回应评委可能追问的细节。",
                        "evidence_ids": slide.evidence_ids,
                    }
                    for slide in outline.slides
                ]
            },
            ensure_ascii=False,
        )

    OpenAICompatibleSlideWriter(complete=writer_complete, focus_prompt=focus).write(
        outline, evidence, deck.design, deck.layouts
    )
    assert writer_systems and all(focus not in s for s in writer_systems)
    assert json.loads(writer_users[0])["focus_prompt"] == focus

    parallel_systems: list[str] = []
    parallel_users: list[str] = []

    def parallel_complete(system: str, user: str) -> str:
        parallel_systems.append(system)
        parallel_users.append(user)
        req = json.loads(user)["slide"]
        return json.dumps(
            {
                "slide": {
                    "slide_id": req["slide_id"],
                    "title": req["title"],
                    "key_message": req["key_message"],
                    "bullets": ["核心结论：要点一支撑结论", "补充证据：要点二验证效果"],
                    "visual": None,
                    "speaker_notes": "先给结论，再结合证据说明并回应评委可能追问的细节。",
                    "evidence_ids": req["evidence_ids"],
                }
            },
            ensure_ascii=False,
        )

    OpenAICompatibleSlideWriter(
        parallel_workers=2, complete=parallel_complete, focus_prompt=focus
    ).write(outline, evidence, deck.design, deck.layouts)
    assert parallel_systems and all(focus not in s for s in parallel_systems)
    assert all(json.loads(u)["focus_prompt"] == focus for u in parallel_users)

    # 3. TextSlideAgent
    agent_systems: list[str] = []
    agent_users: list[str] = []
    first_slide = outline.slides[0]

    def agent_complete(system: str, user: str) -> str:
        agent_systems.append(system)
        agent_users.append(user)
        return json.dumps(
            {
                "slide": {
                    "slide_id": first_slide.slide_id,
                    "title": first_slide.title,
                    "key_message": "核心结论明确",
                    "bullets": ["核心结论：要点一支撑结论", "补充证据：要点二验证效果"],
                    "speaker_notes": "先给结论，再结合证据说明并回应评委可能追问的细节。",
                    "evidence_ids": first_slide.evidence_ids,
                }
            },
            ensure_ascii=False,
        )

    TextSlideAgent(ChatClient(complete=agent_complete), focus_prompt=focus).plan(
        outline, first_slide, evidence, deck.design, []
    )
    assert agent_systems and all(focus not in s for s in agent_systems)
    assert json.loads(agent_users[0])["focus_prompt"] == focus

    # 4. Factory functions preserve focus_prompt
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    assert build_director(focus_prompt=focus).focus_prompt == focus
    assert build_slide_writer(focus_prompt=focus).focus_prompt == focus
    specialist = build_slide_writer(specialists=True, focus_prompt=focus)
    assert specialist.text_agent.focus_prompt == focus

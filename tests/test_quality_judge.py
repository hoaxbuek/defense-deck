import json

from paperstage.domain.models import DesignTokens, EvidenceItem, EvidenceKind
from paperstage.features.slide_review.quality import (
    DEFAULT_JUDGE_THRESHOLD,
    HeuristicSlideJudge,
    JudgeVerdict,
    LLMSlideJudge,
    build_slide_judge,
    overlap_ratio,
    verbatim_overlap,
)
from paperstage.features.slide_review.revision import RevisionLoop
from paperstage.features.writing.slide_agents import evidence_payload_text
from paperstage.features.writing.slide_writer import OpenAICompatibleSlideWriter
from paperstage.fixtures.demo import build_demo_project
from paperstage.llm.chat import ChatClient
from paperstage.rendering.layouts import academic_layouts
from paperstage.rendering.qa import RenderQA


class FakeRenderer:
    def render(self, deck, output_dir):
        from pathlib import Path

        from paperstage.domain.models import RenderReceipt, SlideReceipt

        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        return RenderReceipt(
            renderer="fake",
            pptx_path=str(output_dir / "deck.pptx"),
            slide_count=len(deck.slides),
            slides=[
                SlideReceipt(slide_id=slide.slide_id, image_path=str(output_dir / f"{slide.slide_id}.png"))
                for slide in deck.slides
            ],
        )


def test_overlap_flags_copied_bullet_and_passes_rewrite():
    project = build_demo_project()
    evidence = project.require_evidence()
    deck = project.require_deck().model_copy(deep=True)
    quote = "单 Agent 在长流程中容易出现上下文拥挤和职责冲突。"

    copied = deck.slides[0].model_copy(update={"bullets": [quote, quote]})
    ratio, messages = verbatim_overlap(copied, evidence)
    assert ratio >= 0.6
    assert messages and "改写" in messages[0]

    rewritten = copied.model_copy(update={"bullets": ["长流程里单智能体会互相抢上下文，错误也更难定位。"]})
    ratio, messages = verbatim_overlap(rewritten, evidence)
    assert ratio < 0.6
    assert not messages


def test_overlap_handles_english_word_grams():
    source = "the proposed method achieves significant improvements over all baselines"
    copied = "the proposed method achieves significant improvements over baselines"
    rewritten = "our approach clearly outperforms every baseline system we compared against"
    assert overlap_ratio(copied, [source]) >= 0.6
    assert overlap_ratio(rewritten, [source]) < 0.6


def test_heuristic_judge_scores_copying_slide_below_threshold():
    project = build_demo_project()
    evidence = project.require_evidence()
    deck = project.require_deck().model_copy(deep=True)
    quote = "单 Agent 在长流程中容易出现上下文拥挤和职责冲突。"
    deck.slides[0] = deck.slides[0].model_copy(update={"bullets": [quote, quote]})

    verdicts = HeuristicSlideJudge().review(deck, evidence)
    assert [verdict.slide_id for verdict in verdicts] == ["S01", "S02", "S03"]
    assert verdicts[0].average < DEFAULT_JUDGE_THRESHOLD
    assert any("重合" in message for message in verdicts[0].messages)
    assert all(verdict.average >= 4.0 for verdict in verdicts[1:])


def test_llm_judge_parses_model_scores_and_fills_missing_slides():
    project = build_demo_project()
    payload = json.dumps(
        {"slides": [
            {"slide_id": "S01", "faithfulness": 5, "narrative": 5, "readability": 5, "messages": []}
        ]},
        ensure_ascii=False,
    )
    judge = LLMSlideJudge(ChatClient(complete=lambda system, user: payload))

    verdicts = judge.review(project.require_deck(), project.require_evidence())

    assert [verdict.slide_id for verdict in verdicts] == ["S01", "S02", "S03"]
    assert verdicts[0].average == 5.0
    assert 1 <= verdicts[1].faithfulness <= 5
    assert judge.warnings == []


def test_llm_judge_falls_back_after_invalid_output():
    project = build_demo_project()
    judge = LLMSlideJudge(ChatClient(complete=lambda system, user: "这不是 JSON"))

    verdicts = judge.review(project.require_deck(), project.require_evidence())

    assert [verdict.slide_id for verdict in verdicts] == ["S01", "S02", "S03"]
    assert judge.warnings and "离线评分" in judge.warnings[0]


def test_revision_loop_turns_low_judge_scores_into_revisions(tmp_path):
    project = build_demo_project()

    class RecordingReviser:
        def __init__(self):
            self.requests = []

        def revise(self, slide, requirement):
            self.requests.append(requirement)
            return slide.model_copy(update={"speaker_notes": slide.speaker_notes + "\n按评审意见改写。"})

    class FlagS02Judge:
        def review(self, deck, evidence):
            return [
                JudgeVerdict(slide_id="S01", faithfulness=5, narrative=5, readability=5),
                JudgeVerdict(slide_id="S02", faithfulness=2, narrative=2, readability=3, messages=["要点照抄原文。"]),
                JudgeVerdict(slide_id="S03", faithfulness=5, narrative=5, readability=5),
            ]

    reviser = RecordingReviser()
    outcome = RevisionLoop(
        reviser,
        FakeRenderer(),
        RenderQA(require_screenshots=False),
        max_rounds=2,
        judge=FlagS02Judge(),
    ).run(
        project.require_deck().model_copy(deep=True),
        tmp_path,
        evidence=project.require_evidence(),
    )

    assert outcome.revisions and outcome.revisions[0].trigger == "Judge"
    assert outcome.revisions[0].slide_ids == ["S02"]
    assert reviser.requests[0].slide_id == "S02"
    assert any("照抄" in message for message in reviser.requests[0].messages)
    assert outcome.judge_scores["S02"] < DEFAULT_JUDGE_THRESHOLD
    # 第二轮同一批 Judge 请求被去重，不会无限重写。
    assert len(outcome.revisions) == 1


def test_build_slide_judge_env_gate(monkeypatch):
    monkeypatch.delenv("PAPERSTAGE_SLIDE_JUDGE", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)

    assert build_slide_judge() is None

    monkeypatch.setenv("PAPERSTAGE_SLIDE_JUDGE", "1")
    assert isinstance(build_slide_judge(offline=False), HeuristicSlideJudge)
    assert isinstance(build_slide_judge(offline=True), HeuristicSlideJudge)


def test_evidence_payload_gives_result_and_table_more_room():
    def item(kind):
        return EvidenceItem(evidence_id="EV-001", kind=kind, section="5.2 实验结果", quote="数据" * 600)

    assert len(evidence_payload_text(item(EvidenceKind.BACKGROUND))) == 720
    assert len(evidence_payload_text(item(EvidenceKind.RESULT))) == 1200
    assert len(evidence_payload_text(item(EvidenceKind.TABLE))) == 1200


def test_writer_prompt_demands_committee_view_and_rewrite():
    project = build_demo_project()
    outline = project.require_outline()
    evidence = project.require_evidence()
    layouts = academic_layouts()
    raw_slides = [
        {
            "slide_id": slide.slide_id,
            "title": slide.title,
            "key_message": slide.key_message,
            "bullets": ["第一条要点", "第二条要点"],
            "visual": None,
            "speaker_notes": "这一页先讲结论，再解释证据。",
            "evidence_ids": slide.evidence_ids,
        }
        for slide in outline.slides
    ]
    payload = json.dumps({"slides": raw_slides}, ensure_ascii=False)
    systems = []

    OpenAICompatibleSlideWriter(
        complete=lambda system, user: systems.append(system) or payload
    ).write(outline, evidence, DesignTokens(), layouts)

    [system] = systems
    assert "答辩委员会" in system
    assert "照抄" in system
    assert "结论开头" in system
    assert "好要点" in system


def test_writer_prompt_english_demands_own_words():
    project = build_demo_project()
    outline = project.require_outline()
    evidence = project.require_evidence()
    layouts = academic_layouts()
    raw_slides = [
        {
            "slide_id": slide.slide_id,
            "title": "Background and Problem",
            "key_message": "Complex tasks need multi-agent collaboration.",
            "bullets": ["First takeaway", "Second takeaway"],
            "visual": None,
            "speaker_notes": "State the conclusion, then the evidence.",
            "evidence_ids": slide.evidence_ids,
        }
        for slide in outline.slides
    ]
    payload = json.dumps({"slides": raw_slides}, ensure_ascii=False)
    systems = []

    OpenAICompatibleSlideWriter(
        complete=lambda system, user: systems.append(system) or payload, language="en"
    ).write(outline, evidence, DesignTokens(), layouts)

    [system] = systems
    assert "committee" in system
    assert "own words" in system
    assert "never copy long stretches" in system

from pathlib import Path

from paperstage.features.slide_review.revision import (
    HeuristicSlideReviser,
    RevisionLoop,
)
from paperstage.domain.models import (
    DeckSpec,
    DefenseQuestion,
    ExaminerReport,
    QuestionDifficulty,
    RenderReceipt,
    SlideReceipt,
    TextFrameReceipt,
)
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.qa import RenderQA


class FakeRenderer:
    def render(self, deck: DeckSpec, output_dir: Path) -> RenderReceipt:
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        slides = []
        for slide in deck.slides:
            overflow = any(len(bullet) > 30 for bullet in slide.bullets)
            slides.append(
                SlideReceipt(
                    slide_id=slide.slide_id,
                    text_frames=[
                        TextFrameReceipt(
                            slot_name="body",
                            text="\n".join(slide.bullets),
                            x_pt=40,
                            y_pt=140,
                            width_pt=880,
                            height_pt=100,
                            font_name="Microsoft YaHei",
                            font_size_pt=18,
                            required_height_pt=200 if overflow else 80,
                            overflow=overflow,
                        )
                    ],
                )
            )
        return RenderReceipt(
            renderer="fake",
            pptx_path=str(output_dir / "deck.pptx"),
            slide_count=len(deck.slides),
            slides=slides,
        )


def _long_deck() -> DeckSpec:
    deck = build_demo_project().require_deck().model_copy(deep=True)
    deck.slides[0].bullets = ["这是一个明显超过单行投影长度的超长要点" * 3]
    return deck


def test_revision_loop_repairs_overflow(tmp_path) -> None:
    loop = RevisionLoop(
        HeuristicSlideReviser(),
        FakeRenderer(),
        RenderQA(require_screenshots=False),
        max_rounds=1,
    )

    outcome = loop.run(_long_deck(), tmp_path)

    assert outcome.qa.passed
    assert outcome.renders == 2
    assert outcome.deck.slides[0].bullets[0].endswith("…")
    assert outcome.revisions[0].slide_ids == ["S01"]
    assert outcome.revisions[0].before_blocking == 1
    assert outcome.revisions[0].after_blocking == 0


def test_revision_loop_can_use_examiner_question(tmp_path) -> None:
    deck = build_demo_project().require_deck().model_copy(deep=True)
    examiner = ExaminerReport(
        questions=[
            DefenseQuestion(
                question_id="Q-01",
                question="为什么选择这套方法？",
                related_slide_ids=["S01"],
                difficulty=QuestionDifficulty.HARD,
            )
        ]
    )
    loop = RevisionLoop(
        HeuristicSlideReviser(),
        FakeRenderer(),
        RenderQA(require_screenshots=False),
        max_rounds=3,
        use_examiner=True,
    )

    outcome = loop.run(deck, tmp_path, examiner=examiner)

    assert outcome.revisions
    assert outcome.revisions[0].trigger == "Examiner"
    assert "预答辩准备" in outcome.deck.slides[0].speaker_notes
    assert outcome.renders == 2
    assert len(outcome.revisions) == 1


def test_revision_loop_can_be_disabled(tmp_path) -> None:
    loop = RevisionLoop(
        HeuristicSlideReviser(),
        FakeRenderer(),
        RenderQA(require_screenshots=False),
        max_rounds=0,
    )

    outcome = loop.run(_long_deck(), tmp_path)

    assert outcome.renders == 1
    assert outcome.revisions == []

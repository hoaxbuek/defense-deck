from pathlib import Path

import pytest

from defense_deck.workflow.approvals import OUTLINE_GATE, approve_gate
from defense_deck.fixtures.demo import build_demo_project
from defense_deck.domain.models import ApprovalStatus, RenderReceipt, SlideReceipt
from defense_deck.workflow.pipeline import DefenseDeckPipeline


class StubExtractor:
    def __init__(self, project):
        self.project = project

    def extract(self, source_path: Path, paper=None, asset_dir=None):
        return self.project.require_evidence()


class StubDirector:
    def __init__(self, project):
        self.project = project

    def plan(self, evidence, audience: str, duration_seconds: int):
        return self.project.require_outline()


class StubWriter:
    def __init__(self, project):
        self.project = project

    def write(self, outline, evidence, design, layouts):
        return self.project.require_deck().slides


class StubRenderer:
    def render(self, deck, output_dir: Path) -> RenderReceipt:
        return RenderReceipt(
            renderer="stub",
            pptx_path=str(output_dir / "defense-deck.pptx"),
            slide_count=len(deck.slides),
            slides=[
                SlideReceipt(slide_id=slide.slide_id)
                for slide in deck.slides
            ],
        )


class StubReviewer:
    def __init__(self, project):
        self.project = project

    def review(self, deck):
        return self.project.qa


class StubExaminer:
    def __init__(self, project):
        self.project = project

    def examine(self, deck, evidence):
        return self.project.examiner


def test_pipeline_plan_then_compose() -> None:
    demo = build_demo_project()
    pipeline = DefenseDeckPipeline(
        evidence_extractor=StubExtractor(demo),
        director=StubDirector(demo),
        slide_writer=StubWriter(demo),
        renderer=StubRenderer(),
        reviewer=StubReviewer(demo),
        examiner=StubExaminer(demo),
    )

    planned = pipeline.plan(
        demo.paper,
        Path("paper.pdf"),
        audience="答辩委员会",
        duration_seconds=900,
    )
    assert planned.stage.value == "outline_ready"
    assert planned.deck is None
    assert any(
        gate.gate_id == OUTLINE_GATE
        and gate.status == ApprovalStatus.PENDING
        for gate in planned.approvals
    )

    with pytest.raises(ValueError, match="未通过"):
        pipeline.compose(planned)

    approved = approve_gate(planned, OUTLINE_GATE, "tester")
    completed = pipeline.compose(approved)
    assert completed.stage.value == "reviewed"
    assert len(completed.require_deck().slides) == 3
    assert completed.qa is not None
    assert completed.examiner is not None

    output = pipeline.render(completed, Path("out"))
    assert output.pptx_path.endswith("defense-deck.pptx")

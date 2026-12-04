from dataclasses import dataclass
from pathlib import Path

from .approvals import OUTLINE_GATE, default_gates
from ..rendering.layouts import academic_layouts
from ..domain.models import (
    DeckProject,
    DeckSpec,
    DesignTokens,
    LayoutSpec,
    PaperMeta,
    ProjectStage,
    RenderReceipt,
)
from .ports import (
    DeckRenderer,
    DeckReviewer,
    Director,
    EvidenceExtractor,
    Examiner,
    SlideWriter,
)


@dataclass
class DefenseDeckPipeline:
    evidence_extractor: EvidenceExtractor
    director: Director
    slide_writer: SlideWriter
    renderer: DeckRenderer
    reviewer: DeckReviewer
    examiner: Examiner

    def plan(
        self,
        paper: PaperMeta | None,
        source_path: Path,
        audience: str,
        duration_seconds: int,
        asset_dir: Path | None = None,
    ) -> DeckProject:
        evidence = self.evidence_extractor.extract(source_path, paper, asset_dir)
        outline = self.director.plan(evidence, audience, duration_seconds)
        outline.validate_evidence(evidence)
        project = DeckProject(
            paper=evidence.paper,
            evidence=evidence,
            outline=outline,
            stage=ProjectStage.OUTLINE_READY,
            approvals=default_gates(),
        )
        project.validate()
        return project

    def compose(
        self,
        project: DeckProject,
        design: DesignTokens | None = None,
        layouts: list[LayoutSpec] | None = None,
    ) -> DeckProject:
        evidence = project.require_evidence()
        outline = project.require_outline()
        project.require_approval(OUTLINE_GATE)
        design = design or DesignTokens()
        layouts = layouts or academic_layouts()
        slides = self.slide_writer.write(outline, evidence, design, layouts)
        deck = DeckSpec(
            paper=project.paper,
            outline=outline,
            slides=slides,
            design=design,
            layouts=layouts,
        )
        deck.validate_outline()
        deck.validate_layouts()
        deck.validate_evidence(evidence)
        qa = self.reviewer.review(deck)
        examiner = self.examiner.examine(deck, evidence)
        result = DeckProject(
            paper=project.paper,
            evidence=evidence,
            outline=outline,
            deck=deck,
            qa=qa,
            examiner=examiner,
            stage=ProjectStage.REVIEWED,
            approvals=project.approvals,
        )
        result.validate()
        return result

    def build(
        self,
        paper: PaperMeta | None,
        source_path: Path,
        audience: str,
        duration_seconds: int,
        design: DesignTokens | None = None,
        layouts: list[LayoutSpec] | None = None,
        asset_dir: Path | None = None,
    ) -> DeckProject:
        return self.compose(
            self.plan(
                paper,
                source_path,
                audience,
                duration_seconds,
                asset_dir=asset_dir,
            ),
            design=design,
            layouts=layouts,
        )

    def render(self, project: DeckProject, output_dir: Path) -> RenderReceipt:
        return self.renderer.render(project.require_deck(), output_dir)

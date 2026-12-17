from pathlib import Path
from typing import Protocol

from ..domain.models import (
    DeckSpec,
    DesignTokens,
    EvidenceIndex,
    ExaminerReport,
    LayoutSpec,
    Outline,
    PaperMeta,
    QAReport,
    RenderReceipt,
    SlideSpec,
)


class EvidenceExtractor(Protocol):
    def extract(
        self,
        source_path: Path,
        paper: PaperMeta | None = None,
        asset_dir: Path | None = None,
    ) -> EvidenceIndex: ...


class Director(Protocol):
    def plan(
        self,
        evidence: EvidenceIndex,
        audience: str,
        duration_seconds: int,
    ) -> Outline: ...


class SlideWriter(Protocol):
    def write(
        self,
        outline: Outline,
        evidence: EvidenceIndex,
        design: DesignTokens,
        layouts: list[LayoutSpec],
    ) -> list[SlideSpec]: ...


class DeckRenderer(Protocol):
    def render(self, deck: DeckSpec, output_dir: Path) -> RenderReceipt: ...


class DeckReviewer(Protocol):
    def review(self, deck: DeckSpec) -> QAReport: ...


class Examiner(Protocol):
    def examine(self, deck: DeckSpec, evidence: EvidenceIndex) -> ExaminerReport: ...

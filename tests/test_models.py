import pytest
from pydantic import ValidationError

from defense_deck.fixtures.demo import build_demo_project
from defense_deck.domain.models import (
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    IssueSeverity,
    Outline,
    OutlineSlide,
    PaperMeta,
    QACategory,
    QAIssue,
    QAReport,
    SlideSpec,
)


def test_demo_project_is_valid() -> None:
    project = build_demo_project()

    assert project.stage.value == "reviewed"
    assert len(project.require_evidence().items) == 5
    assert len(project.require_outline().slides) == 3
    assert len(project.require_deck().slides) == 3
    assert project.qa is not None and project.qa.passed
    assert project.examiner is not None
    assert len(project.examiner.questions) == 1


def test_duplicate_evidence_ids_are_rejected() -> None:
    paper = PaperMeta(title="测试论文")
    item = EvidenceItem(
        evidence_id="EV-001",
        kind=EvidenceKind.METHOD,
        section="方法",
        page=1,
        quote="示例",
    )

    with pytest.raises(ValidationError, match="证据 ID 不能重复"):
        EvidenceIndex(paper=paper, items=[item, item])


def test_outline_rejects_unknown_evidence() -> None:
    paper = PaperMeta(title="测试论文")
    evidence = EvidenceIndex(paper=paper, items=[])
    outline = Outline(
        slides=[
            OutlineSlide(
                slide_id="S01",
                title="方法",
                objective="说明方法",
                key_message="方法有效",
                evidence_ids=["EV-999"],
                duration_seconds=60,
            )
        ]
    )

    with pytest.raises(ValueError, match="不存在的证据"):
        outline.validate_evidence(evidence)


def test_qa_passed_only_without_errors() -> None:
    warning = QAIssue(
        issue_id="QA-001",
        slide_id="S01",
        category=QACategory.LAYOUT,
        severity=IssueSeverity.WARNING,
        message="建议缩短文字",
    )
    error = QAIssue(
        issue_id="QA-002",
        slide_id="S01",
        category=QACategory.EVIDENCE,
        severity=IssueSeverity.ERROR,
        message="引用缺失",
    )

    assert QAReport(issues=[warning]).passed
    assert not QAReport(issues=[warning, error]).passed


def test_slide_id_pattern() -> None:
    with pytest.raises(ValidationError):
        SlideSpec(
            slide_id="slide-1",
            title="测试",
            key_message="测试",
        )

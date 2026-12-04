import pytest
from pydantic import ValidationError

from defense_deck.workflow.approvals import OUTLINE_GATE, approve_gate, default_gates, gate_status
from defense_deck.fixtures.demo import build_demo_project
from defense_deck.domain.models import (
    ApprovalGate,
    ApprovalStatus,
    DeckProject,
    DesignTokens,
    LayoutSpec,
    PaperMeta,
    ProjectStage,
    RenderReceipt,
    SlideReceipt,
    SlotKind,
    SlotSpec,
    TextFrameReceipt,
)


def test_design_tokens_validate_colors() -> None:
    tokens = DesignTokens()
    assert tokens.primary_color == "#1F4E79"

    with pytest.raises(ValidationError):
        DesignTokens(primary_color="blue")


def test_layout_slots_must_be_unique() -> None:
    slot = SlotSpec(
        name="title",
        kind=SlotKind.TEXT,
        x_pt=40,
        y_pt=40,
        width_pt=800,
        height_pt=80,
    )

    with pytest.raises(ValidationError, match="槽位名称不能重复"):
        LayoutSpec(
            layout_id="L01",
            name="标题布局",
            kind="title",
            slots=[slot, slot],
        )


def test_deck_rejects_unknown_layout() -> None:
    project = build_demo_project()
    deck = project.require_deck().model_copy(deep=True)
    deck.layouts = [
        LayoutSpec(
            layout_id="L01",
            name="标题布局",
            kind="title",
            slots=[
                SlotSpec(
                    name="title",
                    kind=SlotKind.TEXT,
                    x_pt=40,
                    y_pt=40,
                    width_pt=800,
                    height_pt=100,
                )
            ],
        )
    ]
    deck.slides[0].layout_id = "L99"

    with pytest.raises(ValueError, match="不存在的布局"):
        deck.validate_layouts()


def test_render_receipt_detects_overflow_and_slide_count_mismatch() -> None:
    frame = TextFrameReceipt(
        slot_name="body",
        text="内容",
        x_pt=40,
        y_pt=120,
        width_pt=800,
        height_pt=80,
        font_name="Microsoft YaHei",
        font_size_pt=18,
        required_height_pt=120,
        overflow=True,
    )
    slides = [
        SlideReceipt(
            slide_id=f"S{index:02d}",
            text_frames=[frame] if index == 1 else [],
        )
        for index in range(1, 4)
    ]
    receipt = RenderReceipt(
        renderer="test-renderer",
        pptx_path="deck.pptx",
        slide_count=3,
        slides=slides,
    )

    assert len(receipt.overflow_slides) == 1
    assert not receipt.passed

    with pytest.raises(ValidationError, match="slide_count"):
        RenderReceipt(
            renderer="test-renderer",
            pptx_path="deck.pptx",
            slide_count=2,
            slides=slides,
        )


def test_approval_gate_blocks_unapproved_stage() -> None:
    approved = ApprovalGate(
        gate_id="GATE-OUTLINE",
        title="确认答辩大纲",
        required_stage=ProjectStage.OUTLINE_READY,
        status=ApprovalStatus.APPROVED,
        decided_by="student",
    )
    pending = ApprovalGate(
        gate_id="GATE-DESIGN",
        title="确认设计方向",
        required_stage=ProjectStage.DECK_READY,
    )
    project = build_demo_project().model_copy(
        update={"approvals": [approved, pending]}
    )

    assert project.require_approval("GATE-OUTLINE").status == ApprovalStatus.APPROVED
    with pytest.raises(ValueError, match="未通过"):
        project.require_approval("GATE-DESIGN")


def test_duplicate_approval_gate_is_rejected() -> None:
    gate = ApprovalGate(
        gate_id="GATE-OUTLINE",
        title="确认答辩大纲",
        required_stage=ProjectStage.OUTLINE_READY,
    )

    with pytest.raises(ValidationError, match="审批门禁 ID 不能重复"):
        DeckProject(paper=PaperMeta(title="测试"), approvals=[gate, gate])


def test_approve_gate_updates_status_and_approver() -> None:
    project = DeckProject(
        paper=PaperMeta(title="测试"),
        approvals=default_gates(),
    )
    assert gate_status(project, OUTLINE_GATE) == ApprovalStatus.PENDING

    approved = approve_gate(project, OUTLINE_GATE, "tester", "内容确认")

    assert gate_status(approved, OUTLINE_GATE) == ApprovalStatus.APPROVED
    gate = approved.require_approval(OUTLINE_GATE)
    assert gate.decided_by == "tester"
    assert gate.note == "内容确认"

    with pytest.raises(ValueError, match="不存在"):
        approve_gate(project, "GATE-MISSING", "tester")

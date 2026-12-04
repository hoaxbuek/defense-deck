import json

from defense_deck.llm.chat import ChatClient
from defense_deck.fixtures.demo import build_demo_project
from defense_deck.rendering.layouts import academic_layouts
from defense_deck.domain.models import (
    DesignTokens,
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    OutlineSlide,
    PaperMeta,
    VisualKind,
    VisualSpec,
)
from defense_deck.agents.slide_agents import (
    SlideAssembler,
    SpecialistSlideWriter,
    TableResult,
    TableSlideAgent,
    TextResult,
    TextSlideAgent,
    VisualResult,
    VisualSlideAgent,
)


def _chat_for_specialists():
    def complete(system: str, user: str) -> str:
        payload = json.loads(user)
        if "Text Agent" in system:
            slide = payload["slide"]
            return json.dumps(
                {
                    "slide": {
                        "slide_id": slide["slide_id"],
                        "title": slide["title"],
                        "key_message": slide["key_message"],
                        "bullets": ["第一条要点", "第二条要点"],
                        "speaker_notes": "专业文字 Agent 生成的演讲备注。",
                        "evidence_ids": slide["evidence_ids"],
                    }
                },
                ensure_ascii=False,
            )
        return json.dumps({"visual": None})

    return ChatClient(complete=complete)


def test_text_agent_returns_structured_text() -> None:
    project = build_demo_project()
    result = TextSlideAgent(_chat_for_specialists()).plan(
        project.require_outline(),
        project.require_outline().slides[0],
        project.require_evidence(),
        DesignTokens(),
        [{"slide_id": "S01", "title": "背景", "objective": "说明", "key_message": "结论"}],
    )

    assert result.slide_id == "S01"
    assert result.bullets == ["第一条要点", "第二条要点"]
    assert result.evidence_ids == project.require_outline().slides[0].evidence_ids


def test_text_agent_clips_overlong_bullets() -> None:
    project = build_demo_project()
    outline = project.require_outline()

    def complete(system: str, user: str) -> str:
        payload = json.loads(user)
        return json.dumps(
            {
                "slide": {
                    "slide_id": payload["slide"]["slide_id"],
                    "title": payload["slide"]["title"],
                    "key_message": payload["slide"]["key_message"],
                    "bullets": ["这是一条明显超过四十个字的要点" * 3, "第二条要点"],
                    "speaker_notes": "备注。",
                    "evidence_ids": payload["slide"]["evidence_ids"],
                }
            },
            ensure_ascii=False,
        )

    result = TextSlideAgent(ChatClient(complete=complete)).plan(
        outline,
        outline.slides[0],
        project.require_evidence(),
        DesignTokens(),
        [],
    )

    assert all(len(bullet) <= 40 for bullet in result.bullets)


def test_visual_agent_prefers_existing_figure_asset() -> None:
    paper = PaperMeta(title="测试")
    evidence = EvidenceIndex(
        paper=paper,
        items=[
            EvidenceItem(
                evidence_id="EV-001",
                kind=EvidenceKind.FIGURE,
                section="图",
                page=1,
                quote="架构图",
                asset_path="figure.png",
            )
        ],
    )
    slide = OutlineSlide(
        slide_id="S01",
        title="方法",
        objective="说明方法",
        key_message="方法有效",
        evidence_ids=["EV-001"],
        duration_seconds=60,
    )

    result = VisualSlideAgent().plan(slide, evidence, DesignTokens())

    assert result.visual is not None
    assert result.visual.kind == VisualKind.FIGURE
    assert result.visual.asset_path == "figure.png"


def test_table_agent_uses_existing_rows() -> None:
    paper = PaperMeta(title="测试")
    evidence = EvidenceIndex(
        paper=paper,
        items=[
            EvidenceItem(
                evidence_id="EV-001",
                kind=EvidenceKind.TABLE,
                section="表",
                page=1,
                quote="结果表",
                asset_path="table.png",
                table_rows=[["Model", "BLEU"], ["Transformer", "28.4"]],
            )
        ],
    )
    slide = OutlineSlide(
        slide_id="S01",
        title="结果",
        objective="展示结果",
        key_message="结果提升",
        evidence_ids=["EV-001"],
        duration_seconds=60,
    )

    result = TableSlideAgent().plan(slide, evidence)

    assert result is not None
    assert result.rows[1][1] == "28.4"


def test_slide_assembler_builds_native_table_slide() -> None:
    project = build_demo_project()
    slide = project.require_outline().slides[0]
    text = TextResult(
        slide_id=slide.slide_id,
        title=slide.title,
        key_message=slide.key_message,
        bullets=["第一条", "第二条"],
        speaker_notes="备注",
        evidence_ids=slide.evidence_ids,
    )
    table = TableResult(
        slide_id=slide.slide_id,
        evidence_id=slide.evidence_ids[0],
        description="结果表",
        asset_path="table.png",
        rows=[["Model", "BLEU"], ["Transformer", "28.4"]],
    )

    result = SlideAssembler.assemble(
        slide,
        project.require_evidence(),
        text,
        None,
        table,
        academic_layouts(),
    )

    assert result.layout.value == "table"
    assert result.visual is not None
    assert result.visual.table_rows == table.rows


def test_slide_assembler_preserves_outline_title_and_shortens_diagram_caption() -> None:
    project = build_demo_project()
    slide = project.require_outline().slides[0]
    text = TextResult(
        slide_id=slide.slide_id,
        title="模型改写的标题",
        key_message=slide.key_message,
        bullets=["第一条", "第二条"],
        speaker_notes="备注",
        evidence_ids=slide.evidence_ids,
    )
    visual = VisualResult(
        slide.slide_id,
        VisualSpec(
            kind=VisualKind.DIAGRAM,
            description="A very long English diagram prompt " * 20,
        ),
    )

    result = SlideAssembler.assemble(
        slide,
        project.require_evidence(),
        text,
        visual,
        None,
        academic_layouts(),
    )

    assert result.title == slide.title
    assert len(result.visual.description) <= 161
    project = build_demo_project()
    slide = project.require_outline().slides[0].model_copy(
        update={"title": "主实验结果"}
    )
    text = TextResult(
        slide_id=slide.slide_id,
        title=slide.title,
        key_message=slide.key_message,
        bullets=["第一条", "第二条"],
        speaker_notes="备注",
        evidence_ids=slide.evidence_ids,
    )
    table = TableResult(
        slide_id=slide.slide_id,
        evidence_id=slide.evidence_ids[0],
        description="结果表",
        asset_path="table.png",
        rows=[
            ["Model", "BLEU"],
            ["Base", "24.6"],
            ["Ours", "28.4"],
        ],
    )

    result = SlideAssembler.assemble(
        slide,
        project.require_evidence(),
        text,
        None,
        table,
        academic_layouts(),
    )

    assert result.layout.value == "figure"
    assert result.visual is not None
    assert result.visual.chart is not None
    assert result.visual.chart.series[0].name == "BLEU"


def test_specialist_writer_merges_roles() -> None:
    project = build_demo_project()
    writer = SpecialistSlideWriter(
        TextSlideAgent(_chat_for_specialists()),
        VisualSlideAgent(_chat_for_specialists()),
        TableSlideAgent(),
        parallel_workers=3,
    )

    slides = writer.write(
        project.require_outline(),
        project.require_evidence(),
        DesignTokens(),
        academic_layouts(),
    )

    assert [slide.slide_id for slide in slides] == ["S01", "S02", "S03"]
    assert all(slide.bullets == ["第一条要点", "第二条要点"] for slide in slides)

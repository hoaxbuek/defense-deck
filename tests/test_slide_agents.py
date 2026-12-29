import json
import pytest

from paperstage.llm.chat import ChatClient
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.layouts import academic_layouts
from paperstage.domain.models import (
    DesignTokens,
    SlideLayout,
    TimelinePoint,
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    Outline,
    OutlineSlide,
    PaperMeta,
    ResultClaim,
    VisualKind,
    VisualSpec,
)
from paperstage.features.writing.slide_agents import (
    parse_timeline,
    SlideAssembler,
    HeuristicTextAgent,
    SpecialistSlideWriter,
    TableResult,
    TableSlideAgent,
    TextResult,
    TextSlideAgent,
    VisualResult,
    VisualSlideAgent,
)
from paperstage.rendering.charts import NativeChartPlanner
from paperstage.features.slide_review.checks import unsupported_new_numbers


def test_resume_refreshes_old_metrics_and_accepts_only_supported_percentages(tmp_path, monkeypatch):
    rows = [["序号", "模型", "准确率 (%)"], ["1", "A", "90"], ["2", "B", "92"], ["3", "C", "95"]]
    table = EvidenceItem(evidence_id="EV-001", kind=EvidenceKind.TABLE, section="实验",
                         quote="实验数据", table_rows=rows)
    evidence = EvidenceIndex(paper=PaperMeta(title="测试"), items=[table])
    slide = OutlineSlide(slide_id="S01", title="实验结果", objective="报告准确率",
                         key_message="实验", duration_seconds=60, evidence_ids=["EV-001"])
    path = tmp_path / "writing.json"
    writer = SpecialistSlideWriter(HeuristicTextAgent(), VisualSlideAgent(), TableSlideAgent(), checkpoint_path=path)
    args = (Outline(slides=[slide]), evidence, DesignTokens(), academic_layouts())
    with pytest.raises(OSError):
        with writer.writing(*args):
            raise OSError("模拟保存失败")

    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["results"]["S01/table"]["result_table"]["series"][0]["name"] = "序号"
    saved["results"]["S01/text"]["key_message"] = "错误的序号对比"
    path.write_text(json.dumps(saved), encoding="utf-8")
    monkeypatch.setattr(writer.table_agent, "plan", lambda *args: pytest.fail("应复用已识别的表格行"))
    [page] = writer.write(*args)
    assert page.visual.chart.series[0].name == "准确率 (%)"
    assert "92% 和 95%" in page.key_message
    assert "90%" not in page.key_message
    amended = page.model_copy(update={"key_message": "A 的准确率为 90%"})
    assert unsupported_new_numbers(page, amended, evidence) == []
    unsupported = page.model_copy(update={"key_message": "A 的准确率为 91%"})
    assert unsupported_new_numbers(page, unsupported, evidence) == ["91%"]


@pytest.mark.parametrize("dataset_first", [False, True])
def test_row_datasets_constrain_result_claims_and_offline_text(dataset_first):
    rows = [["方法", "数据集", "Recall EN-DE (%)"], ["A", "甲", "92"], ["B", "乙", "95"]]
    if dataset_first:
        rows = [[dataset, name, value] for name, dataset, value in rows]
    result = NativeChartPlanner.extract("实验结果", rows)
    first, second = result.series[0].cells
    assert (first.method, first.dataset, second.method, second.dataset) == ("A", "甲 / EN-DE", "B", "乙 / EN-DE")
    assert result.categories == ("A（甲）", "B（乙）")
    assert "分数据集结果" in result.title
    with pytest.raises(ValueError, match="数据集"):
        result.resolve(ResultClaim(fact_id=first.fact_id, compare_to=second.fact_id))

    slide = OutlineSlide(slide_id="S01", title="实验结果", objective="报告召回率",
                         key_message="实验结果", duration_seconds=60, evidence_ids=["EV-001"])

    def offline_text(table):
        return HeuristicTextAgent().plan(
            Outline(slides=[slide]), slide, EvidenceIndex(paper=PaperMeta(title="实验"), items=[]),
            DesignTokens(), [], table,
        )

    text = offline_text(result)
    assert text.claims == (ResultClaim(fact_id=second.fact_id),)
    assert "乙 / EN-DE" in text.key_message

    rows.append(["乙", "C", "97"] if dataset_first else ["C", "乙", "97"])
    same_dataset = NativeChartPlanner.extract("实验结果", rows)
    claim, = offline_text(same_dataset).claims
    assert [fact.method for fact in same_dataset.resolve(claim)] == ["B", "C"]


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


def test_table_agent_preserves_original_image_when_transcription_fails() -> None:
    class BrokenReader:
        def read(self, path):
            raise ValueError("invalid rows")

    evidence = EvidenceIndex(
        paper=PaperMeta(title="测试"),
        items=[EvidenceItem(
            evidence_id="EV-001",
            kind=EvidenceKind.TABLE,
            section="实验",
            quote="原始结果表",
            asset_path="table.png",
        )],
    )
    slide = OutlineSlide(
        slide_id="S01",
        title="实验结果",
        objective="展示原表",
        key_message="保留原始证据",
        evidence_ids=["EV-001"],
        duration_seconds=60,
    )

    table = TableSlideAgent(BrokenReader()).plan(slide, evidence)

    assert table is not None and table.rows == []
    assert "已保留原表图片" in table.warning
    text = TextResult(
        slide_id="S01",
        title=slide.title,
        key_message=slide.key_message,
        bullets=["原表已保留", "转录不可用"],
        speaker_notes="备注",
        evidence_ids=[],
    )
    result = SlideAssembler.assemble(
        slide, evidence, text, None, table, academic_layouts(),
    )
    assert result.visual.kind == VisualKind.FIGURE
    assert result.visual.asset_path == "table.png"
    assert result.evidence_ids == ["EV-001"]
    assert "已保留原表图片" in result.speaker_notes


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


def test_specialist_discards_checkpoint_when_outline_changes(tmp_path) -> None:
    project = build_demo_project()
    outline = project.require_outline()
    evidence = project.require_evidence()
    design = DesignTokens()
    layouts = academic_layouts()
    path = tmp_path / "writing.json"
    calls = []

    class TextAgent(HeuristicTextAgent):
        def __init__(self, reject_last):
            self.reject_last = reject_last

        def plan(self, outline, slide, *args):
            calls.append(slide.slide_id)
            if self.reject_last and slide.slide_id == "S03":
                raise TimeoutError("文字生成超时")
            return super().plan(outline, slide, *args)

    def writer(reject_last):
        return SpecialistSlideWriter(
            TextAgent(reject_last), VisualSlideAgent(), TableSlideAgent(), checkpoint_path=path,
        )

    with pytest.raises(ValueError, match="S03 的 text Agent"):
        writer(True).write(outline, evidence, design, layouts)
    assert path.is_file()

    changed = outline.slides[0].model_copy(update={"title": "修改后的研究背景"})
    outline = outline.model_copy(update={"slides": [changed, *outline.slides[1:]]})
    slides = writer(False).write(outline, evidence, design, layouts)

    assert calls.count("S01") == 2
    assert calls.count("S02") == 2
    assert slides[0].title == changed.title
    assert not path.exists()


@pytest.mark.parametrize("invalid", ["unknown", "different_dataset", "different_unit"])
def test_specialist_result_uses_one_table_for_text_and_chart(invalid) -> None:
    paper = PaperMeta(title="方法比较")
    evidence = EvidenceIndex(
        paper=paper,
        items=[EvidenceItem(
            evidence_id="EV-001",
            kind=EvidenceKind.TABLE,
            section="实验",
            page=8,
            figure_label="表 2",
            quote="模型对比表",
            asset_path="result.png",
        )],
    )
    slide = OutlineSlide(
        slide_id="S01", title="实验结果", objective="比较两种方法",
        key_message="草稿里未经核对的 99%", evidence_ids=["EV-001"], duration_seconds=60,
    )
    reads = []
    calls = []

    class Reader:
        def read(self, path):
            reads.append(path)
            if invalid == "different_unit":
                return [
                    ["方法", "Latency", ""], ["", "CPU (ms)", "GPU (s)"],
                    ["基线", "90", "0.10"], ["方法 A", "92", "0.11"],
                ]
            return [
                ["方法", "Recall EN-DE (%)", "Recall EN-FR (%)"],
                ["基线", "90", "93"], ["方法 A", "92", "91"],
            ]

    def complete(system, user):
        table = json.loads(user)["result_table"]
        calls.append(table)
        first, second = table["series"][0]["cells"]
        assert table["page"] == 8
        assert table["table_label"] == "表 2"
        comparison = first["fact_id"]
        if len(calls) == 1:
            if invalid == "different_dataset":
                comparison = table["series"][1]["cells"][0]["fact_id"]
            else:
                comparison = "EV-999-R3-C2" if invalid == "unknown" else "EV-001-R3-C3"
        return json.dumps({"claims": [{"fact_id": second["fact_id"], "compare_to": comparison}]})

    writer = SpecialistSlideWriter(
        TextSlideAgent(ChatClient(complete=complete)), VisualSlideAgent(), TableSlideAgent(Reader()),
    )
    [result] = writer.write(Outline(slides=[slide]), evidence, DesignTokens(), academic_layouts())

    assert reads == ["result.png"]
    assert len(calls) == 2
    assert result.visual.chart.series[0].values == [90, 92]
    assert result.visual.result_table.series[0].cells[1].row in {3, 4}
    assert result.visual.result_table.series[0].cells[1].column == 2
    assert "99%" not in result.key_message
    assert "论文第 8 页 表 2" in result.speaker_notes
    assert result.key_message.startswith("方法 A与基线")
    expected = "92 ms 和 90 ms" if invalid == "different_unit" else "92% 和 90%"
    assert expected in result.key_message


def test_parse_timeline_accepts_two_to_five_points():
    points = parse_timeline([
        {"label": "2017", "text": "提出 Transformer"},
        {"label": "2019", "text": "BERT 刷新 11 项任务"},
    ])

    assert [(point.label, point.text) for point in points] == [
        ("2017", "提出 Transformer"),
        ("2019", "BERT 刷新 11 项任务"),
    ]


@pytest.mark.parametrize("raw", [
    None,
    [{"label": "2017", "text": "只有一个点"}],
    [{"label": "2017"}, {"label": "2019", "text": "缺 label 或 text"}],
    [{"label": "2017", "text": "a"}, {"label": "b", "text": "c"}, {"label": "c", "text": "d"},
     {"label": "d", "text": "e"}, {"label": "e", "text": "f"}, {"label": "f", "text": "g"}],
])
def test_parse_timeline_rejects_malformed_payloads(raw):
    assert parse_timeline(raw) == ()


def test_assembler_keeps_timeline_layout_when_points_exist():
    project = build_demo_project()
    outline = project.require_outline()
    slide = outline.slides[1].model_copy(update={"layout": SlideLayout.TIMELINE})
    text = TextResult(
        slide_id=slide.slide_id,
        title=slide.title,
        key_message=slide.key_message,
        bullets=["要点一", "要点二"],
        speaker_notes="备注",
        evidence_ids=slide.evidence_ids,
        timeline=(TimelinePoint(label="2017", text="提出 Transformer"), TimelinePoint(label="2019", text="BERT")),
    )

    spec = SlideAssembler.assemble(
        slide, project.require_evidence(), text, None, None, academic_layouts()
    )

    assert spec.layout == SlideLayout.TIMELINE
    assert spec.layout_id == "L07"
    assert len(spec.timeline) == 2


def test_assembler_downgrades_timeline_without_points():
    project = build_demo_project()
    outline = project.require_outline()
    slide = outline.slides[1].model_copy(update={"layout": SlideLayout.TIMELINE})
    text = TextResult(
        slide_id=slide.slide_id,
        title=slide.title,
        key_message=slide.key_message,
        bullets=["要点一", "要点二"],
        speaker_notes="备注",
        evidence_ids=slide.evidence_ids,
    )

    spec = SlideAssembler.assemble(
        slide, project.require_evidence(), text, None, None, academic_layouts()
    )

    assert spec.layout == SlideLayout.BULLETS
    assert spec.layout_id == "L02"
    assert spec.timeline == ()


def test_resume_regenerates_text_when_restored_table_has_no_rows(tmp_path) -> None:
    rows = [["模型", "准确率 (%)"], ["A", "90"], ["B", "92"]]
    table = EvidenceItem(evidence_id="EV-001", kind=EvidenceKind.TABLE, section="实验",
                         quote="实验数据", table_rows=rows)
    evidence = EvidenceIndex(paper=PaperMeta(title="测试"), items=[table])
    slide = OutlineSlide(slide_id="S01", title="实验结果", objective="报告准确率",
                         key_message="实验", duration_seconds=60, evidence_ids=["EV-001"])
    path = tmp_path / "writing.json"
    calls = []

    class TextAgent(HeuristicTextAgent):
        def plan(self, outline, slide, *args):
            calls.append(slide.slide_id)
            return super().plan(outline, slide, *args)

    writer = SpecialistSlideWriter(TextAgent(), VisualSlideAgent(), TableSlideAgent(), checkpoint_path=path)
    args = (Outline(slides=[slide]), evidence, DesignTokens(), academic_layouts())
    with pytest.raises(OSError):
        with writer.writing(*args):
            raise OSError("模拟保存失败")
    assert calls == ["S01"]

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["results"]["S01/text"]["claims"]
    saved["results"]["S01/table"]["rows"] = []
    saved["results"]["S01/table"]["result_table"] = None
    path.write_text(json.dumps(saved), encoding="utf-8")

    calls.clear()
    [page] = writer.write(*args)

    assert calls == ["S01"]
    assert page.result_claims == ()


def test_text_agent_english_prompt_explicitly_forbids_chinese_output():
    project = build_demo_project()
    outline = project.require_outline()
    slide = outline.slides[0].model_copy(update={"layout": SlideLayout.BULLETS})
    seen: list[str] = []

    def complete(system: str, user: str) -> str:
        seen.append(system)
        return json.dumps({"slide": {
            "slide_id": slide.slide_id, "title": slide.title,
            "key_message": "Multi-role collaboration resolves context crowding.",
            "bullets": ["Complex tasks require several capabilities.", "One agent crowds its context."],
            "speaker_notes": "Explain why complex tasks need several roles working together and where a single agent runs out of context.",
            "evidence_ids": slide.evidence_ids,
        }})

    agent = TextSlideAgent(ChatClient(complete=complete), language="en")
    agent.plan(outline, slide, project.require_evidence(), DesignTokens(), [])

    assert "in English, never in Chinese" in seen[0]

from ..domain.models import (
    DeckProject,
    DeckSpec,
    DefenseQuestion,
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    ExaminerReport,
    IssueSeverity,
    Outline,
    OutlineSlide,
    PaperMeta,
    ProjectStage,
    QACategory,
    QAIssue,
    QAReport,
    QuestionDifficulty,
    SlideLayout,
    SlideSpec,
    VisualKind,
    VisualSpec,
)


def build_demo_project() -> DeckProject:
    paper = PaperMeta(
        title="面向复杂任务的多 Agent 协作方法研究",
        authors=["示例作者"],
        institution="示例大学",
        degree="硕士",
        source_name="demo-paper.pdf",
        page_count=48,
        keywords=["多 Agent", "任务编排", "证据追踪"],
    )

    evidence = EvidenceIndex(
        paper=paper,
        items=[
            EvidenceItem(
                evidence_id="EV-001",
                kind=EvidenceKind.BACKGROUND,
                section="1.1 研究背景",
                page=2,
                quote="复杂任务往往需要多种能力协同完成。",
                summary="复杂任务需要多种能力协同。",
            ),
            EvidenceItem(
                evidence_id="EV-002",
                kind=EvidenceKind.PROBLEM,
                section="1.2 问题定义",
                page=3,
                quote="单 Agent 在长流程中容易出现上下文拥挤和职责冲突。",
                summary="单 Agent 存在上下文和职责问题。",
            ),
            EvidenceItem(
                evidence_id="EV-003",
                kind=EvidenceKind.METHOD,
                section="3.1 方法框架",
                page=12,
                quote="本文采用主管—执行—审核三层协作结构。",
                summary="主管、执行、审核三层结构。",
                figure_label="图 3-1",
            ),
            EvidenceItem(
                evidence_id="EV-004",
                kind=EvidenceKind.RESULT,
                section="5.2 实验结果",
                page=31,
                quote="相比单 Agent 基线，任务通过率提升了 18.6%。",
                summary="任务通过率提升 18.6%。",
                figure_label="表 5-2",
            ),
            EvidenceItem(
                evidence_id="EV-005",
                kind=EvidenceKind.LIMITATION,
                section="6.2 局限性",
                page=45,
                quote="当前实验主要在离线数据集上完成，真实环境验证仍然有限。",
                summary="缺少真实环境验证。",
            ),
        ],
    )

    outline = Outline(
        audience="答辩委员会",
        target_duration_seconds=900,
        slides=[
            OutlineSlide(
                slide_id="S01",
                title="研究背景与问题",
                objective="让评委快速理解研究问题",
                key_message="复杂任务需要多角色协作，但单 Agent 存在上下文与职责冲突。",
                evidence_ids=["EV-001", "EV-002"],
                duration_seconds=180,
                layout=SlideLayout.BULLETS,
            ),
            OutlineSlide(
                slide_id="S02",
                title="方法框架",
                objective="说明论文的核心方法",
                key_message="用主管—执行—审核三层结构隔离规划、执行和验收。",
                evidence_ids=["EV-003"],
                duration_seconds=360,
                layout=SlideLayout.FIGURE,
            ),
            OutlineSlide(
                slide_id="S03",
                title="实验结果与局限",
                objective="给出主要证据和边界",
                key_message="方法提升任务通过率，但真实环境验证仍有限。",
                evidence_ids=["EV-004", "EV-005"],
                duration_seconds=360,
                layout=SlideLayout.TWO_COLUMN,
            ),
        ],
    )

    slides = [
        SlideSpec(
            slide_id="S01",
            title="研究背景与问题",
            key_message="复杂任务需要多角色协作，单 Agent 容易出现上下文拥挤。",
            bullets=[
                "复杂任务需要规划、执行和审核等多种能力",
                "单 Agent 在长流程中上下文容易拥挤",
                "职责冲突会导致错误难以定位",
            ],
            speaker_notes="先说明问题，再引出为什么需要多 Agent。",
            evidence_ids=["EV-001", "EV-002"],
            layout=SlideLayout.BULLETS,
        ),
        SlideSpec(
            slide_id="S02",
            title="主管—执行—审核三层框架",
            key_message="通过职责隔离，让规划、执行和验收各自拥有清晰边界。",
            bullets=["主管负责任务拆分", "执行 Agent 专注子任务", "审核 Agent 独立验收"],
            visual=VisualSpec(
                kind=VisualKind.DIAGRAM,
                description="三层协作结构示意图",
                evidence_id="EV-003",
            ),
            speaker_notes="重点解释为什么审核要独立于执行。",
            evidence_ids=["EV-003"],
            layout=SlideLayout.FIGURE,
        ),
        SlideSpec(
            slide_id="S03",
            title="实验结果与局限",
            key_message="任务通过率提升 18.6%，但真实环境验证仍然有限。",
            bullets=["任务通过率提升 18.6%", "主要实验来自离线数据集", "后续需要真实场景验证"],
            visual=VisualSpec(
                kind=VisualKind.CHART,
                description="基线与方法通过率对比柱状图",
                evidence_id="EV-004",
            ),
            speaker_notes="先讲结果，再主动说明局限，避免评委追问时被动。",
            evidence_ids=["EV-004", "EV-005"],
            layout=SlideLayout.TWO_COLUMN,
        ),
    ]

    deck = DeckSpec(paper=paper, outline=outline, slides=slides)

    qa = QAReport(
        issues=[
            QAIssue(
                issue_id="QA-001",
                slide_id="S03",
                category=QACategory.LAYOUT,
                severity=IssueSeverity.WARNING,
                message="第三页同时包含图表和三条结论，需要确认投影后可读。",
                suggestion="优先保留两条结论，把第三条移到演讲备注。",
            )
        ]
    )

    examiner = ExaminerReport(
        questions=[
            DefenseQuestion(
                question_id="Q-01",
                question="为什么需要独立的审核 Agent，而不是让执行 Agent 自检？",
                rationale="考察职责隔离的必要性。",
                related_slide_ids=["S02"],
                evidence_ids=["EV-003"],
                difficulty=QuestionDifficulty.HARD,
                answer_points=[
                    "自检容易沿用同一上下文和盲区",
                    "独立审核有不同提示词和验收标准",
                    "审核结果可以形成可追踪的失败记录",
                ],
            )
        ],
        weak_points=["真实环境验证不足"],
    )

    project = DeckProject(
        paper=paper,
        evidence=evidence,
        outline=outline,
        deck=deck,
        qa=qa,
        examiner=examiner,
        stage=ProjectStage.REVIEWED,
    )
    project.validate()
    return project

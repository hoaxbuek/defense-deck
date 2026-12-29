from enum import Enum
from itertools import groupby
from typing import Literal

from pydantic import BaseModel, Field, model_validator


COVER_SLIDE_ID = "S00"


class EvidenceKind(str, Enum):
    BACKGROUND = "background"
    PROBLEM = "problem"
    METHOD = "method"
    RESULT = "result"
    FIGURE = "figure"
    TABLE = "table"
    LIMITATION = "limitation"
    CONTRIBUTION = "contribution"
    OTHER = "other"


class SlideLayout(str, Enum):
    TITLE = "title"
    BULLETS = "bullets"
    TWO_COLUMN = "two_column"
    FIGURE = "figure"
    TABLE = "table"
    TIMELINE = "timeline"
    SUMMARY = "summary"


class VisualKind(str, Enum):
    FIGURE = "figure"
    TABLE = "table"
    CHART = "chart"
    DIAGRAM = "diagram"


class QACategory(str, Enum):
    EVIDENCE = "evidence"
    LAYOUT = "layout"
    CONSISTENCY = "consistency"
    DURATION = "duration"
    CONTENT = "content"
    RENDER = "render"


class IssueSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class QuestionDifficulty(str, Enum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


class ProjectStage(str, Enum):
    DRAFT = "draft"
    EVIDENCE_READY = "evidence_ready"
    OUTLINE_READY = "outline_ready"
    DECK_READY = "deck_ready"
    RENDERED = "rendered"
    REVIEWED = "reviewed"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class SlotKind(str, Enum):
    TEXT = "text"
    BULLETS = "bullets"
    IMAGE = "image"
    CHART = "chart"
    TABLE = "table"
    TIMELINE = "timeline"
    FOOTER = "footer"


class PaperMeta(BaseModel):
    title: str = Field(min_length=1)
    authors: list[str] = Field(default_factory=list)
    institution: str = ""
    degree: str = ""
    language: str = "zh"
    source_name: str = ""
    page_count: int | None = Field(default=None, ge=1)
    keywords: list[str] = Field(default_factory=list)


class EvidenceItem(BaseModel):
    evidence_id: str = Field(pattern=r"^EV-\d{3,}$")
    kind: EvidenceKind
    section: str
    page: int | None = Field(default=None, ge=1)
    locator: str = ""
    quote: str = Field(min_length=1)
    summary: str = ""
    citation: str = ""
    figure_label: str | None = None
    asset_path: str | None = None
    table_rows: list[list[str]] | None = None
    table_header_rows: int | None = Field(default=None, ge=1)


class EvidenceIndex(BaseModel):
    paper: PaperMeta
    items: list[EvidenceItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> "EvidenceIndex":
        ids = [item.evidence_id for item in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("证据 ID 不能重复")
        return self

    @property
    def ids(self) -> set[str]:
        return {item.evidence_id for item in self.items}

    def get(self, evidence_id: str) -> EvidenceItem:
        for item in self.items:
            if item.evidence_id == evidence_id:
                return item
        raise KeyError(f"不存在的证据：{evidence_id}")

    def require(self, evidence_ids: list[str]) -> list[EvidenceItem]:
        return [self.get(evidence_id) for evidence_id in evidence_ids]

    def by_kind(self, kind: EvidenceKind) -> list[EvidenceItem]:
        return [item for item in self.items if item.kind == kind]


class OutlineSlide(BaseModel):
    slide_id: str = Field(pattern=r"^S\d{2}$")
    title: str = Field(min_length=1)
    objective: str = Field(min_length=1)
    key_message: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)
    duration_seconds: int = Field(gt=0)
    layout: SlideLayout = SlideLayout.BULLETS


class Outline(BaseModel):
    audience: str = "答辩委员会"
    target_duration_seconds: int = Field(default=900, gt=0)
    slides: list[OutlineSlide]

    @model_validator(mode="after")
    def _validate_slides(self) -> "Outline":
        ids = [slide.slide_id for slide in self.slides]
        if len(ids) != len(set(ids)):
            raise ValueError("页面 ID 不能重复")
        total = sum(slide.duration_seconds for slide in self.slides)
        if total > self.target_duration_seconds:
            raise ValueError("页面时长总和不能超过目标时长")
        return self

    @property
    def total_duration_seconds(self) -> int:
        return sum(slide.duration_seconds for slide in self.slides)

    def validate_evidence(self, index: EvidenceIndex) -> None:
        for slide in self.slides:
            for evidence_id in slide.evidence_ids:
                if evidence_id not in index.ids:
                    raise ValueError(
                        f"幻灯片 {slide.slide_id} 引用了不存在的证据 {evidence_id}"
                    )


class ChartSeries(BaseModel):
    name: str = Field(min_length=1)
    values: list[float | None]


class ChartSpec(BaseModel):
    chart_type: str = "bar"
    title: str = Field(min_length=1)
    categories: list[str] = Field(min_length=1)
    series: list[ChartSeries] = Field(min_length=1)


class ResultFact(BaseModel, frozen=True):
    fact_id: str
    method: str
    dataset: str | None = None
    metric: str
    value: float = Field(allow_inf_nan=False)
    unit: str = ""
    cell_text: str
    row: int = Field(ge=1)
    column: int = Field(ge=1)

    @property
    def display_value(self) -> str:
        if not self.unit or self.cell_text.endswith(("%", "％")):
            return self.cell_text.replace("％", "%")
        separator = "" if self.unit == "%" else " "
        return f"{self.cell_text}{separator}{self.unit}"


class ResultSeries(BaseModel, frozen=True):
    name: str
    cells: tuple[ResultFact | None, ...]


class ResultClaim(BaseModel, frozen=True, extra="forbid"):
    fact_id: str
    compare_to: str | None = None


class ResultTable(BaseModel, frozen=True):
    evidence_id: str | None = None
    page: int | None = None
    table_label: str | None = None
    locator: str = ""
    title: str
    categories: tuple[str, ...]
    series: tuple[ResultSeries, ...]

    def resolve(self, claim: ResultClaim) -> tuple[ResultFact, ResultFact | None]:
        facts = {fact.fact_id: fact for series in self.series for fact in series.cells if fact}
        fact = facts.get(claim.fact_id)
        if fact is None:
            raise ValueError(f"当前页没有事实 {claim.fact_id}")
        if claim.compare_to is None:
            return fact, None
        other = facts.get(claim.compare_to)
        if other is None:
            raise ValueError(f"当前页没有事实 {claim.compare_to}")
        if (
            fact.column != other.column
            or (fact.metric, fact.dataset, fact.unit) != (other.metric, other.dataset, other.unit)
            or fact.method.casefold() == other.method.casefold()
        ):
            raise ValueError("比较需要同一列中指标、数据集和单位一致的两种方法")
        return fact, other


class VisualSpec(BaseModel):
    kind: VisualKind
    description: str = Field(min_length=1)
    evidence_id: str | None = None
    asset_path: str | None = None
    table_rows: list[list[str]] | None = None
    table_header_rows: int | None = Field(default=None, ge=1)
    chart: ChartSpec | None = None
    result_table: ResultTable | None = None


THEME_PRESETS: dict[str, dict[str, str]] = {
    # academic 是默认主题，配色完全保持原样（这里不覆盖任何字段）
    "academic": {},
    # 深蓝经典（主色更深的学院蓝 + 金棕点缀）
    "navy": {
        "primary_color": "#14345B",
        "secondary_color": "#2B5B84",
        "accent_color": "#B08D57",
        "text_color": "#1E293B",
        "muted_text_color": "#64748B",
    },
    # 深红院系风（院系深红 + 暗金点缀）
    "crimson": {
        "primary_color": "#7A1F2B",
        "secondary_color": "#A6414E",
        "accent_color": "#B07D2B",
        "text_color": "#27272A",
        "muted_text_color": "#71717A",
    },
    # 极简墨绿（墨绿 + 暖橙点缀）
    "forest": {
        "primary_color": "#1E4D3B",
        "secondary_color": "#3B7A5E",
        "accent_color": "#C26D2D",
        "text_color": "#1F2937",
        "muted_text_color": "#6B7280",
    },
    # 深灰商务（深灰蓝 + 砖橙点缀）
    "slate": {
        "primary_color": "#334155",
        "secondary_color": "#64748B",
        "accent_color": "#C05621",
        "text_color": "#1E293B",
        "muted_text_color": "#64748B",
    },
}


class DesignTokens(BaseModel):
    @model_validator(mode="before")
    @classmethod
    def _apply_theme_preset(cls, data):
        if isinstance(data, dict):
            name = str(data.get("theme_name", "academic")).strip().lower()
            preset = THEME_PRESETS.get(name)
            if preset:
                merged = dict(preset)
                merged.update(data)
                merged["theme_name"] = data.get("theme_name", name)
                return merged
        return data

    @classmethod
    def for_theme(cls, name: str, **overrides) -> "DesignTokens":
        """按预设名生成主题；显式传入的字段优先于预设。"""
        return cls(theme_name=name, **overrides)
    theme_name: str = "academic"
    primary_color: str = Field(default="#1F4E79", pattern=r"^#[0-9A-Fa-f]{6}$")
    secondary_color: str = Field(default="#2E75B6", pattern=r"^#[0-9A-Fa-f]{6}$")
    accent_color: str = Field(default="#C55A11", pattern=r"^#[0-9A-Fa-f]{6}$")
    background_color: str = Field(default="#FFFFFF", pattern=r"^#[0-9A-Fa-f]{6}$")
    text_color: str = Field(default="#1F2937", pattern=r"^#[0-9A-Fa-f]{6}$")
    muted_text_color: str = Field(default="#6B7280", pattern=r"^#[0-9A-Fa-f]{6}$")
    title_font: str = "Microsoft YaHei"
    body_font: str = "Microsoft YaHei"
    title_size_pt: float = Field(default=30, gt=0)
    body_size_pt: float = Field(default=18, gt=0)
    caption_size_pt: float = Field(default=12, gt=0)
    margin_pt: float = Field(default=40, ge=0)
    gutter_pt: float = Field(default=16, ge=0)
    corner_radius_pt: float = Field(default=6, ge=0)
    line_spacing: float = Field(default=1.2, gt=0)
    slide_width_pt: float = Field(default=960, gt=0)
    slide_height_pt: float = Field(default=540, gt=0)


class SlotSpec(BaseModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    kind: SlotKind
    x_pt: float = Field(ge=0)
    y_pt: float = Field(ge=0)
    width_pt: float = Field(gt=0)
    height_pt: float = Field(gt=0)
    max_chars: int | None = Field(default=None, gt=0)


class LayoutSpec(BaseModel):
    layout_id: str = Field(pattern=r"^L\d{2}$")
    name: str = Field(min_length=1)
    kind: SlideLayout
    slots: list[SlotSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_slots(self) -> "LayoutSpec":
        names = [slot.name for slot in self.slots]
        if len(names) != len(set(names)):
            raise ValueError("布局槽位名称不能重复")
        return self


class TextFrameReceipt(BaseModel):
    slot_name: str = Field(min_length=1)
    text: str
    x_pt: float = Field(ge=0)
    y_pt: float = Field(ge=0)
    width_pt: float = Field(gt=0)
    height_pt: float = Field(gt=0)
    font_name: str = Field(min_length=1)
    font_size_pt: float = Field(gt=0)
    required_height_pt: float | None = Field(default=None, ge=0)
    overflow: bool = False
    fallback_font: bool = False


class TablePageSource(BaseModel):
    row_indices: list[int]
    column_indices: list[int]
    inherited_header_columns: dict[int, int] = Field(default_factory=dict)


class TableCellLocation(BaseModel):
    row: int = Field(ge=1)
    column: int = Field(ge=1)


class SlideReceipt(BaseModel):
    slide_id: str = Field(pattern=r"^S\d{2}$")
    part: int = Field(default=1, ge=1)
    parts: int = Field(default=1, ge=1)
    table_source: TablePageSource | None = None
    overflowing_table_cells: list[TableCellLocation] = Field(default_factory=list)
    image_path: str = ""
    layout_id: str | None = None
    text_frames: list[TextFrameReceipt] = Field(default_factory=list)
    visuals: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)

    @property
    def overflow(self) -> bool:
        return bool(self.overflowing_table_cells) or any(frame.overflow for frame in self.text_frames)


class RenderReceipt(BaseModel):
    renderer: str = Field(min_length=1)
    pptx_path: str = Field(min_length=1)
    slide_count: int = Field(ge=1)
    slides: list[SlideReceipt] = Field(min_length=1)
    duration_seconds: float | None = Field(default=None, ge=0)
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_slides(self) -> "RenderReceipt":
        if self.slide_count != len(self.slides):
            raise ValueError("slide_count 必须与渲染页面数一致")
        seen = set()
        for slide_id, group in groupby(self.slides, key=lambda page: page.slide_id):
            pages = list(group)
            if slide_id in seen or any(
                page.part != index or page.parts != len(pages) for index, page in enumerate(pages, start=1)
            ):
                raise ValueError("同一单页的渲染分片必须连续且顺序一致")
            seen.add(slide_id)
        return self

    @property
    def logical_slide_ids(self) -> list[str]:
        return [page.slide_id for page in self.slides if page.part == 1]

    @property
    def deck_slide_ids(self) -> list[str]:
        """回执中属于 Deck 单页的页面 ID，不含渲染器自动插入的封面。"""
        return [page.slide_id for page in self.slides if page.part == 1 and page.slide_id != COVER_SLIDE_ID]

    @property
    def overflow_slides(self) -> list[SlideReceipt]:
        return [slide for slide in self.slides if slide.overflow]

    @property
    def passed(self) -> bool:
        return not self.overflow_slides and not any(
            slide.errors for slide in self.slides
        )


class TimelinePoint(BaseModel, frozen=True):
    label: str = Field(min_length=1, max_length=40)
    text: str = Field(min_length=1, max_length=120)


class SlideSpec(BaseModel):
    slide_id: str = Field(pattern=r"^S\d{2}$")
    title: str = Field(min_length=1)
    key_message: str = Field(min_length=1)
    bullets: list[str] = Field(default_factory=list)
    visual: VisualSpec | None = None
    speaker_notes: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    citation_labels: list[str] = Field(default_factory=list)
    layout: SlideLayout = SlideLayout.BULLETS
    layout_id: str | None = None
    result_claims: tuple[ResultClaim, ...] = ()
    timeline: tuple[TimelinePoint, ...] = ()


class DeckSpec(BaseModel):
    paper: PaperMeta
    outline: Outline
    slides: list[SlideSpec]
    design: DesignTokens = Field(default_factory=DesignTokens)
    layouts: list[LayoutSpec] = Field(default_factory=list)
    theme: str = "academic"
    output_language: Literal["zh", "en"] = "zh"

    @model_validator(mode="after")
    def _unique_slides(self) -> "DeckSpec":
        ids = [slide.slide_id for slide in self.slides]
        if len(ids) != len(set(ids)):
            raise ValueError("单页 ID 不能重复")
        layout_ids = [layout.layout_id for layout in self.layouts]
        if len(layout_ids) != len(set(layout_ids)):
            raise ValueError("布局 ID 不能重复")
        return self

    def validate_outline(self) -> None:
        expected = [slide.slide_id for slide in self.outline.slides]
        actual = [slide.slide_id for slide in self.slides]
        if actual != expected:
            raise ValueError("单页必须与大纲的页面顺序一致")

    def validate_layouts(self) -> None:
        layout_ids = {layout.layout_id for layout in self.layouts}
        for slide in self.slides:
            if slide.layout_id and slide.layout_id not in layout_ids:
                raise ValueError(
                    f"幻灯片 {slide.slide_id} 引用了不存在的布局 {slide.layout_id}"
                )

    def validate_evidence(self, index: EvidenceIndex) -> None:
        self.outline.validate_evidence(index)
        for slide in self.slides:
            index.require(slide.evidence_ids)
            if slide.visual and slide.visual.evidence_id:
                index.require([slide.visual.evidence_id])


class QAIssue(BaseModel):
    issue_id: str = Field(pattern=r"^QA-\d{3}$")
    slide_id: str | None = None
    category: QACategory
    severity: IssueSeverity
    message: str = Field(min_length=1)
    suggestion: str = ""
    page_number: int | None = Field(default=None, ge=1)
    table_cells: list[TableCellLocation] = Field(default_factory=list)
    origin: str = Field(default="qa", max_length=32)


class ClaimAuditItem(BaseModel):
    claim_id: str = Field(min_length=1, max_length=40)
    slide_id: str = Field(min_length=1, max_length=20)
    text: str = Field(min_length=1, max_length=1000)
    verdict: Literal["supported", "partial", "unsupported", "contradicted", "unverified"]
    evidence_ids: list[str] = Field(default_factory=list)
    reason: str = Field(default="", max_length=500)
    numeric_unsupported: list[str] = Field(default_factory=list)
    numeric_uncited: list[str] = Field(default_factory=list)
    origin: Literal["deterministic", "model"] = "deterministic"


class ClaimAuditReport(BaseModel):
    deck_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: str
    mode: Literal["deterministic", "model", "hybrid"]
    complete: bool
    strict: bool = False
    claims: list[ClaimAuditItem] = Field(default_factory=list)

    @property
    def passed(self) -> bool:
        blocking = {"contradicted", "unsupported", "partial"}
        if self.strict:
            blocking.add("unverified")
        return all(item.verdict not in blocking for item in self.claims)

    def summary(self) -> dict:
        counts = {name: 0 for name in ("supported", "partial", "unsupported", "contradicted", "unverified")}
        for item in self.claims:
            counts[item.verdict] += 1
        return {
            "deck_sha256": self.deck_sha256,
            "created_at": self.created_at,
            "mode": self.mode,
            "complete": self.complete,
            "strict": self.strict,
            "total_claims": len(self.claims),
            "passed": self.passed,
            "counts": counts,
        }


class QAReport(BaseModel):
    issues: list[QAIssue] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_issues(self) -> "QAReport":
        ids = [issue.issue_id for issue in self.issues]
        if len(ids) != len(set(ids)):
            raise ValueError("质检问题 ID 不能重复")
        return self

    @property
    def blocking(self) -> list[QAIssue]:
        return [issue for issue in self.issues if issue.severity == IssueSeverity.ERROR]

    @property
    def passed(self) -> bool:
        return not self.blocking


class DefenseQuestion(BaseModel):
    question_id: str = Field(pattern=r"^Q-\d{2}$")
    question: str = Field(min_length=1)
    rationale: str = ""
    related_slide_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    difficulty: QuestionDifficulty = QuestionDifficulty.MEDIUM
    answer_points: list[str] = Field(default_factory=list)


class ExaminerReport(BaseModel):
    questions: list[DefenseQuestion] = Field(default_factory=list)
    weak_points: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_questions(self) -> "ExaminerReport":
        ids = [question.question_id for question in self.questions]
        if len(ids) != len(set(ids)):
            raise ValueError("预答辩问题 ID 不能重复")
        return self


class RevisionRecord(BaseModel):
    round: int = Field(ge=1)
    slide_ids: list[str] = Field(min_length=1)
    trigger: str = Field(min_length=1)
    before_blocking: int = Field(ge=0)
    after_blocking: int = Field(ge=0)
    before_overflow: int = Field(ge=0)
    after_overflow: int = Field(ge=0)
    passed: bool = False


class ApprovalGate(BaseModel):
    gate_id: str = Field(pattern=r"^GATE-[A-Z0-9_]+$")
    title: str = Field(min_length=1)
    required_stage: ProjectStage
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_by: str = ""
    note: str = ""
    decided_at: str | None = None


class SlideReviewHistory(BaseModel):
    previous: SlideSpec
    questions: list[DefenseQuestion] = Field(default_factory=list)
    previous_image_path: str | None = None
    edited_at: str | None = None


GenerationPhase = Literal["write", "examine", "render", "rerender", "qa", "revise", "preview"]


class DeckProject(BaseModel):
    paper: PaperMeta
    output_language: Literal["zh", "en"] = "zh"
    translate_for_output: bool = False
    stage: ProjectStage = ProjectStage.DRAFT
    created_at: str | None = None
    outline_generated_at: str | None = None
    generation_phase: GenerationPhase | None = None
    last_web_job_id: str | None = None
    evidence: EvidenceIndex | None = None
    outline: Outline | None = None
    deck: DeckSpec | None = None
    qa: QAReport | None = None
    claim_audit: ClaimAuditReport | None = None
    examiner: ExaminerReport | None = None
    render: RenderReceipt | None = None
    revisions: list[RevisionRecord] = Field(default_factory=list)
    slide_review_history: dict[str, SlideReviewHistory] = Field(default_factory=dict)
    approvals: list[ApprovalGate] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_approvals(self) -> "DeckProject":
        ids = [gate.gate_id for gate in self.approvals]
        if len(ids) != len(set(ids)):
            raise ValueError("审批门禁 ID 不能重复")
        return self

    def require_evidence(self) -> EvidenceIndex:
        if self.evidence is None:
            raise ValueError("证据索引尚未生成")
        return self.evidence

    def require_outline(self) -> Outline:
        if self.outline is None:
            raise ValueError("答辩大纲尚未生成")
        return self.outline

    def require_deck(self) -> DeckSpec:
        if self.deck is None:
            raise ValueError("PPT 单页尚未生成")
        return self.deck

    def require_render(self) -> RenderReceipt:
        if self.render is None:
            raise ValueError("PPT 尚未渲染")
        return self.render

    def require_approval(self, gate_id: str) -> ApprovalGate:
        for gate in self.approvals:
            if gate.gate_id == gate_id:
                if gate.status != ApprovalStatus.APPROVED:
                    raise ValueError(f"审批门禁未通过：{gate_id}")
                return gate
        raise ValueError(f"不存在的审批门禁：{gate_id}")

    def validate(self) -> None:
        order = list(ProjectStage)
        for gate in self.approvals:
            if (gate.status == ApprovalStatus.APPROVED
                    and order.index(gate.required_stage) > order.index(self.stage)):
                raise ValueError(
                    f"门禁 {gate.gate_id} 已批准，但项目阶段 {self.stage.value} "
                    f"尚未达到 {gate.required_stage.value}"
                )
        if self.evidence and self.outline:
            self.outline.validate_evidence(self.evidence)
        if self.outline and self.deck:
            self.deck.validate_outline()
            self.deck.validate_layouts()
        if self.evidence and self.deck:
            self.deck.validate_evidence(self.evidence)
        if self.deck and self.render:
            expected = [slide.slide_id for slide in self.deck.slides]
            actual = self.render.deck_slide_ids
            if actual != expected:
                raise ValueError("渲染回执必须与单页顺序一致")

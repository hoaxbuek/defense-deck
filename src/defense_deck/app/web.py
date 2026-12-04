import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageDraw, ImageFont

from ..agents.director import build_director
from ..agents.examiner import build_examiner
from ..agents.revision import RevisionLoop, build_slide_reviser
from ..agents.slide_writer import build_slide_writer
from ..agents.table_reader import TableReader, transcribe_tables
from ..domain.models import (
    ApprovalStatus,
    DeckProject,
    DeckSpec,
    DesignTokens,
    ProjectStage,
)
from ..extraction.paper import LocalPaperExtractor
from ..rendering.layouts import academic_layouts
from ..rendering.qa import RenderQA
from ..rendering.renderer import FixedTemplateRenderer
from ..rendering.screenshots import PowerPointScreenshotExporter
from ..workflow.approvals import (
    EXPORT_GATE,
    OUTLINE_GATE,
    approve_gate,
    default_gates,
    gate_status,
)
from ..workflow.store import ProjectStore

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
PROJECTS_ROOT = Path(
    os.getenv("DEFENSE_DECK_WEB_PROJECTS", "var/web-projects")
).resolve()
PROJECTS_ROOT.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="Defense Deck", version="0.1.0")
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")


@dataclass
class JobState:
    project_id: str
    kind: str
    status: str = "queued"
    message: str = "排队中"
    error: str = ""
    started_at: str = ""
    finished_at: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


class JobManager:
    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="defense-deck",
        )
        self._jobs: dict[str, JobState] = {}
        self._lock = Lock()

    def start(self, project_id: str, kind: str, func) -> JobState:
        with self._lock:
            existing = self._jobs.get(project_id)
            if existing and existing.status in {"queued", "running"}:
                raise RuntimeError("该项目已有任务在运行")
            job = JobState(
                project_id=project_id,
                kind=kind,
                started_at=datetime.now(timezone.utc).isoformat(),
            )
            self._jobs[project_id] = job
        self._executor.submit(self._run, project_id, job, func)
        return job

    def _run(self, project_id: str, job: JobState, func) -> None:
        with self._lock:
            job.status = "running"
            job.message = "开始执行"
        try:
            func()
        except Exception as exc:
            with self._lock:
                job.status = "failed"
                job.error = str(exc)
                job.message = "执行失败"
                job.finished_at = datetime.now(timezone.utc).isoformat()
            return
        with self._lock:
            job.status = "completed"
            job.message = "完成"
            job.finished_at = datetime.now(timezone.utc).isoformat()

    def update(self, project_id: str, message: str) -> None:
        with self._lock:
            job = self._jobs.get(project_id)
            if job:
                job.message = message

    def get(self, project_id: str) -> JobState | None:
        with self._lock:
            return self._jobs.get(project_id)


manager = JobManager()


def _project_dir(project_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{12}", project_id):
        raise HTTPException(404, "项目不存在")
    path = PROJECTS_ROOT / project_id
    if not path.is_dir():
        raise HTTPException(404, "项目不存在")
    return path


def _project(project_id: str) -> DeckProject:
    project = ProjectStore(_project_dir(project_id) / "project.json").load()
    if project is None:
        raise HTTPException(404, "项目状态尚未生成")
    return project


def _save(project_id: str, project: DeckProject) -> None:
    ProjectStore(_project_dir(project_id) / "project.json").save(project)


def _options(project_id: str) -> dict:
    path = _project_dir(project_id) / "options.json"
    if not path.is_file():
        raise HTTPException(404, "项目参数不存在")
    return json.loads(path.read_text(encoding="utf-8"))


def _outline_job(project_id: str, options: dict) -> None:
    project_dir = _project_dir(project_id)
    manager.update(project_id, "解析论文证据")
    source = next(
        (
            path
            for path in project_dir.iterdir()
            if path.is_file() and path.suffix.lower() in {".pdf", ".docx"}
        ),
        None,
    )
    if source is None:
        raise ValueError("找不到上传的论文文件")
    index = LocalPaperExtractor().extract(
        source,
        asset_dir=project_dir / "assets",
    )
    if options["table_ocr"]:
        manager.update(project_id, "转录论文表格")
        index = transcribe_tables(index, TableReader())

    manager.update(project_id, "生成答辩大纲")
    director = build_director(offline=options["offline"])
    outline = director.plan(
        index,
        options["audience"],
        options["duration_seconds"],
    )
    project = DeckProject(
        paper=index.paper,
        stage=ProjectStage.OUTLINE_READY,
        evidence=index,
        outline=outline,
        approvals=default_gates(),
    )
    project.validate()
    _save(project_id, project)


def _generate_job(project_id: str, options: dict) -> None:
    project = _project(project_id)
    project.require_approval(OUTLINE_GATE)
    evidence = project.require_evidence()
    outline = project.require_outline()

    manager.update(project_id, "并行生成单页")
    writer = build_slide_writer(
        offline=options["offline"],
        parallel_workers=options["writer_workers"],
        specialists=options["writer_mode"] == "specialist",
        generate_images=options.get("generate_images", False),
    )
    design = DesignTokens()
    layouts = academic_layouts()
    slides = writer.write(
        outline,
        evidence,
        design,
        layouts,
        asset_dir=_project_dir(project_id) / "assets",
    )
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
    project = DeckProject(
        paper=project.paper,
        stage=ProjectStage.DECK_READY,
        evidence=evidence,
        outline=outline,
        deck=deck,
        approvals=project.approvals,
    )
    project.validate()
    _save(project_id, project)

    manager.update(project_id, "生成预答辩问题")
    examiner = build_examiner(offline=options["offline"])
    report = examiner.examine(deck, evidence)
    project = project.model_copy(update={"examiner": report})
    project.validate()
    _save(project_id, project)

    manager.update(project_id, "渲染 PPTX 和截图")
    renderer = FixedTemplateRenderer(
        screenshot_exporter=PowerPointScreenshotExporter()
    )
    revisions = []
    revision_rounds = int(options.get("revision_rounds", 0))
    if revision_rounds:
        manager.update(project_id, "QA/预答辩触发自动修订")
        outcome = RevisionLoop(
            build_slide_reviser(offline=options["offline"]),
            renderer,
            RenderQA(),
            max_rounds=revision_rounds,
            max_slides=2,
            use_examiner=True,
        ).run(deck, _project_dir(project_id) / "out", project.examiner)
        deck = outcome.deck
        receipt = outcome.receipt
        qa = outcome.qa
        revisions = outcome.revisions
    else:
        receipt = renderer.render(deck, _project_dir(project_id) / "out")
        manager.update(project_id, "检查截图和版式")
        qa = RenderQA().review(deck, receipt)
    project = DeckProject(
        paper=project.paper,
        stage=ProjectStage.RENDERED,
        evidence=project.evidence,
        outline=project.outline,
        deck=deck,
        render=receipt,
        qa=qa,
        examiner=project.examiner,
        revisions=revisions,
        approvals=project.approvals,
    )
    project.validate()
    _save(project_id, project)
    manager.update(project_id, "生成页面预览")
    _make_contact_sheet(project_id, project)


def _make_contact_sheet(project_id: str, project: DeckProject) -> None:
    if not project.render or not project.deck:
        return
    images = [
        Path(slide.image_path)
        for slide in project.render.slides
        if slide.image_path and Path(slide.image_path).is_file()
    ]
    if not images:
        return

    thumb_w, thumb_h = 640, 360
    margin, gap, label_h = 28, 20, 34
    columns = 2
    rows = (len(images) + 1) // 2
    width = margin * 2 + columns * thumb_w + (columns - 1) * gap
    height = margin * 2 + rows * (thumb_h + label_h) + (rows - 1) * gap
    sheet = Image.new("RGB", (width, height), "#F3F6FA")
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 20)
    except OSError:
        font = ImageFont.load_default()
    for index, path in enumerate(images):
        row, col = divmod(index, columns)
        x = margin + col * (thumb_w + gap)
        y = margin + row * (thumb_h + label_h + gap)
        image = Image.open(path).convert("RGB").resize(
            (thumb_w, thumb_h),
            Image.LANCZOS,
        )
        sheet.paste(image, (x, y))
        title = (
            project.deck.slides[index].title
            if index < len(project.deck.slides)
            else path.stem
        )
        draw.text((x + 4, y + thumb_h + 6), title, fill="#1F2937", font=font)
    sheet.save(_project_dir(project_id) / "contact-sheet.png")


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/health")
async def health() -> dict:
    return {"ok": True}


@app.post("/api/projects")
async def create_project(
    paper: UploadFile = File(...),
    audience: str = Form("答辩委员会"),
    duration_seconds: int = Form(900),
    writer_mode: str = Form("specialist"),
    writer_workers: int = Form(3),
    table_ocr: str = Form("false"),
    generate_images: str = Form("false"),
    revision_rounds: int = Form(0),
    offline: str = Form("false"),
) -> dict:
    suffix = Path(paper.filename or "").suffix.lower()
    if suffix not in {".pdf", ".docx"}:
        raise HTTPException(400, "只支持 PDF 或 DOCX 论文")
    if not 60 <= duration_seconds <= 3600:
        raise HTTPException(400, "目标时长必须在 60-3600 秒之间")
    if not 1 <= writer_workers <= 8:
        raise HTTPException(400, "并行 Writer 数量必须在 1-8 之间")
    if not 0 <= revision_rounds <= 3:
        raise HTTPException(400, "修订轮数必须在 0-3 之间")
    if writer_mode not in {"specialist", "unified"}:
        raise HTTPException(400, "writer_mode 不合法")
    use_ocr = _parse_bool(table_ocr)
    use_images = _parse_bool(generate_images)
    use_offline = _parse_bool(offline)
    if use_ocr and use_offline:
        raise HTTPException(400, "表格 OCR 不能和离线模式同时使用")
    if use_images and use_offline:
        raise HTTPException(400, "生图不能和离线模式同时使用")
    if use_images and writer_mode == "unified":
        raise HTTPException(400, "生图仅支持 specialist Writer 模式")

    project_id = uuid.uuid4().hex[:12]
    project_dir = PROJECTS_ROOT / project_id
    project_dir.mkdir(parents=True)
    source = project_dir / f"paper{suffix}"
    data = await paper.read()
    if len(data) > 50 * 1024 * 1024:
        raise HTTPException(413, "论文文件不能超过 50MB")
    source.write_bytes(data)
    options = {
        "audience": audience.strip() or "答辩委员会",
        "duration_seconds": duration_seconds,
        "writer_mode": writer_mode,
        "writer_workers": writer_workers,
        "table_ocr": use_ocr,
        "generate_images": use_images,
        "revision_rounds": revision_rounds,
        "offline": use_offline,
    }
    (project_dir / "options.json").write_text(
        json.dumps(options, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    try:
        manager.start(
            project_id,
            "outline",
            lambda: _outline_job(project_id, options),
        )
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"project_id": project_id, "job": manager.get(project_id).as_dict()}


@app.get("/api/projects/{project_id}")
async def project_status(project_id: str) -> dict:
    _project_dir(project_id)
    job = manager.get(project_id)
    result: dict = {
        "project_id": project_id,
        "job": job.as_dict() if job else None,
    }
    try:
        project = _project(project_id)
    except HTTPException:
        return result

    outline = project.outline
    qa = project.qa
    screenshots = []
    if project.render:
        screenshots = [
            f"/api/projects/{project_id}/screenshots/{index}"
            for index, _ in enumerate(project.render.slides)
        ]
    result.update(
        {
            "paper_title": project.paper.title,
            "stage": project.stage.value,
            "gates": {
                "outline": gate_status(project, OUTLINE_GATE).value,
                "export": gate_status(project, EXPORT_GATE).value,
            },
            "outline": [
                {
                    "slide_id": slide.slide_id,
                    "title": slide.title,
                    "key_message": slide.key_message,
                    "duration_seconds": slide.duration_seconds,
                    "evidence_count": len(slide.evidence_ids),
                    "layout": slide.layout.value,
                }
                for slide in (outline.slides if outline else [])
            ],
            "has_deck": project.deck is not None,
            "has_pptx": bool(project.render and project.render.pptx_path),
            "examiner_count": len(project.examiner.questions) if project.examiner else 0,
            "revisions": [
                {
                    "round": record.round,
                    "slide_ids": record.slide_ids,
                    "trigger": record.trigger,
                    "before_blocking": record.before_blocking,
                    "after_blocking": record.after_blocking,
                    "passed": record.passed,
                }
                for record in project.revisions
            ],
            "qa": (
                {
                    "passed": qa.passed,
                    "blocking": len(qa.blocking),
                    "issues": [
                        {
                            "severity": issue.severity.value,
                            "slide_id": issue.slide_id,
                            "message": issue.message,
                        }
                        for issue in qa.issues[:12]
                    ],
                }
                if qa
                else None
            ),
            "screenshots": screenshots,
            "pptx_url": (
                f"/api/projects/{project_id}/download"
                if project.render and project.render.pptx_path
                else None
            ),
            "preview_url": (
                f"/api/projects/{project_id}/preview"
                if (_project_dir(project_id) / "contact-sheet.png").is_file()
                else None
            ),
        }
    )
    return result


@app.post("/api/projects/{project_id}/approve-outline")
async def approve_outline(project_id: str) -> dict:
    _project_dir(project_id)
    job = manager.get(project_id)
    if job and job.status in {"queued", "running"}:
        raise HTTPException(409, "任务运行中，暂时不能审批")
    project = _project(project_id)
    if project.outline is None:
        raise HTTPException(400, "还没有大纲")
    project = approve_gate(project, OUTLINE_GATE, "web-user")
    _save(project_id, project)
    return {"ok": True, "gates": {"outline": "approved"}}


@app.post("/api/projects/{project_id}/generate")
async def generate(project_id: str) -> dict:
    _project_dir(project_id)
    job = manager.get(project_id)
    if job and job.status in {"queued", "running"}:
        raise HTTPException(409, "任务运行中")
    project = _project(project_id)
    if gate_status(project, OUTLINE_GATE) != ApprovalStatus.APPROVED:
        raise HTTPException(400, "请先批准大纲")
    options = _options(project_id)
    try:
        manager.start(
            project_id,
            "generate",
            lambda: _generate_job(project_id, options),
        )
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"job": manager.get(project_id).as_dict()}


@app.post("/api/projects/{project_id}/approve-export")
async def approve_export(project_id: str) -> dict:
    _project_dir(project_id)
    project = _project(project_id)
    if project.qa is None or not project.qa.passed:
        raise HTTPException(400, "QA 尚未通过，不能批准导出")
    project = approve_gate(project, EXPORT_GATE, "web-user")
    project = project.model_copy(update={"stage": ProjectStage.REVIEWED})
    _save(project_id, project)
    return {"ok": True, "gates": {"export": "approved"}}


@app.get("/api/projects/{project_id}/download")
async def download(project_id: str) -> FileResponse:
    project = _project(project_id)
    if project.render is None or not project.render.pptx_path:
        raise HTTPException(404, "PPTX 尚未生成")
    path = Path(project.render.pptx_path).resolve()
    project_dir = _project_dir(project_id).resolve()
    if not path.is_file() or not path.is_relative_to(project_dir):
        raise HTTPException(404, "PPTX 不存在")
    return FileResponse(
        path,
        filename=path.name,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )


@app.get("/api/projects/{project_id}/screenshots/{index}")
async def screenshot(project_id: str, index: int) -> FileResponse:
    project = _project(project_id)
    if project.render is None or not 0 <= index < len(project.render.slides):
        raise HTTPException(404, "截图不存在")
    image_path = project.render.slides[index].image_path
    if not image_path:
        raise HTTPException(404, "截图不存在")
    path = Path(image_path).resolve()
    project_dir = _project_dir(project_id).resolve()
    if not path.is_file() or not path.is_relative_to(project_dir):
        raise HTTPException(404, "截图不存在")
    return FileResponse(path, media_type="image/png")


@app.get("/api/projects/{project_id}/preview")
async def preview(project_id: str) -> FileResponse:
    path = _project_dir(project_id) / "contact-sheet.png"
    if not path.is_file():
        raise HTTPException(404, "预览尚未生成")
    return FileResponse(path, media_type="image/png")


def main() -> None:
    import uvicorn

    uvicorn.run(
        "defense_deck.app.web:app",
        host=os.getenv("DEFENSE_DECK_WEB_HOST", "127.0.0.1"),
        port=int(os.getenv("DEFENSE_DECK_WEB_PORT", "8765")),
        reload=False,
    )

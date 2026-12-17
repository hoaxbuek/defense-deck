import asyncio
import json
import logging
import os
import re
import shutil
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from threading import Lock, RLock
from typing import Literal
from urllib.parse import quote

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from PIL import Image, ImageDraw, ImageFont

from ..features.outline.director import build_director
from ..features.outline.language_selection import OutlineLanguageChange, OutlineVersion, evidence_in_language
from ..features.collaboration.comments import (
    CommentError,
    CommentNotFound,
    add_comment,
    add_reply,
    delete_comment,
    list_comments,
    set_comment_resolved,
)
from ..features.slide_review.examiner import build_examiner
from ..features.slide_review.pacing import pacing_report
from ..features.slide_review.rehearsal import (
    Rehearsal,
    RehearsalAnswer,
    RehearsalConflict,
    SlideRehearsalState,
    StartRehearsal,
    summarize_states,
)
from ..features.slide_review.result_evidence import result_evidence_links
from ..features.slide_review.vision_qa import VisionQA, merge_findings
from ..features.slide_review.revision import (
    REGENERATE_FOCUSES,
    RevisionLoop,
    build_regenerate_request,
    build_slide_reviser,
)
from ..features.versioning.diff import diff_screenshots, diff_snapshots
from ..features.versioning.snapshots import (
    build_deck_snapshot,
    load_deck_snapshot,
    now_iso,
    record_deck_snapshot,
    record_spec_snapshot,
    snapshot_slide,
)
from ..features.versioning.timeline import build_timeline
from ..features.writing.slide_writer import build_slide_writer, writing_slides
from ..features.writing.table_reader import TableReader, transcribe_tables
from ..language import OutputLanguage, normalize
from ..llm.chat import ChatClient
from ..domain.models import (
    ApprovalStatus,
    DeckProject,
    DeckSpec,
    DesignTokens,
    EvidenceIndex,
    GenerationPhase,
    IssueSeverity,
    ProjectStage,
    QACategory,
    QAIssue,
    QAReport,
    SlideReceipt,
    SlideReviewHistory,
    SlideSpec,
)
from ..features.slide_review.checks import SlideEdit, rewrite_number_issues, unsupported_new_numbers
from ..features.outline.paper import LocalPaperExtractor
from ..rendering.handout import handout_filename, handout_html, handout_markdown
from ..rendering.layouts import academic_layouts
from ..rendering.qa import RenderQA
from ..rendering.pdf_export import PowerPointPDFExporter
from ..rendering.renderer import FixedTemplateRenderer
from ..rendering.screenshots import PowerPointScreenshotExporter
from ..rendering.template import TemplateFillerRenderer
from ..rendering.template_library import (
    TemplateError,
    TemplateLibrary,
    TemplateNotFound,
    TemplateTooLarge,
    library_root_for,
)
from ..workflow.approvals import (
    EXPORT_GATE,
    OUTLINE_GATE,
    approve_gate,
    default_gates,
    gate_status,
    reset_gate,
)
from ..workflow.jobs import JobManager, JobState
from ..workflow.metrics import measure_agent
from ..workflow.store import ProjectStore, write_json_atomic
from .auth import (
    COOKIE_NAME,
    SESSION_TTL_SECONDS,
    SessionSigner,
    UserDirectory,
    auth_enabled,
    read_owner,
    write_owner,
)

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
PROJECTS_ROOT = Path(
    os.getenv("PAPERSTAGE_WEB_PROJECTS", "var/web-projects")
).resolve()
PROJECTS_ROOT.mkdir(parents=True, exist_ok=True)
MAX_TEMPLATE_BYTES = 50 * 1024 * 1024
MAX_BATCH_FILES = 20

_PROJECT_LOCKS: dict[str, RLock] = {}
_PROJECT_LOCKS_GUARD = Lock()


def _project_lock(project_id: str) -> RLock:
    """Serialize project deletion with job start/approval transitions."""
    with _PROJECT_LOCKS_GUARD:
        lock = _PROJECT_LOCKS.get(project_id)
        if lock is None:
            lock = _PROJECT_LOCKS[project_id] = RLock()
        return lock


def _shared_queue_enabled() -> bool:
    return os.getenv("PAPERSTAGE_WEB_SHARED_QUEUE", "").strip().lower() in {"1", "true", "yes", "on"}


@asynccontextmanager
async def _lifespan(application: FastAPI):
    # Fail fast when PAPERSTAGE_TEMPLATE names a file that is not there.
    _template_path()
    queue_path = PROJECTS_ROOT / "jobs.sqlite3"
    worker_count = int(os.getenv("PAPERSTAGE_WEB_WORKERS", "2"))
    if _shared_queue_enabled():
        # 多个服务进程共享同一个数据目录与 SQLite 队列：不抢独占锁，
        # 启动时也不重置其他进程正在执行的任务，只靠租约接管崩溃任务。
        jobs = application.state.jobs = JobManager(queue_path)
        with jobs.workers(_execute_job, worker_count, recover_running=False):
            yield
        return
    # 默认单服务进程独占队列。重启时立刻把上次遗留的 running 任务重新排队。
    with ProjectStore(queue_path, lock_timeout=0).lock():
        jobs = application.state.jobs = JobManager(queue_path)
        with jobs.workers(_execute_job, worker_count, recover_running=True):
            yield


app = FastAPI(title="PaperStage · 论文答辩工作台", version="0.1.0", lifespan=_lifespan)
app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")
app.state.signer = None

_AUTH_OPEN_PATHS = {"/", "/api/health", "/api/login", "/api/logout", "/api/session"}
_PROJECT_PATH = re.compile(r"^/api/projects/([0-9a-f]{12})(?:/|$)")


def _get_signer() -> SessionSigner:
    if app.state.signer is None:
        app.state.signer = SessionSigner.from_project_root(PROJECTS_ROOT)
    return app.state.signer


def _user_directory() -> UserDirectory:
    return UserDirectory.from_env()


def _session_user(request: Request) -> str | None:
    if not auth_enabled():
        return None
    user = _get_signer().read(request.cookies.get(COOKIE_NAME))
    if user is None or user not in _user_directory().names():
        return None
    return user


def _stream_allowed(request: Request | None, project_id: str) -> bool:
    """SSE 长连接在每一轮推送前重新校验会话和项目归属。"""
    if not auth_enabled():
        return True
    if request is None:
        return False
    user = _session_user(request)
    if user is None:
        return False
    try:
        owner = read_owner(_project_dir(project_id))
    except HTTPException:
        return False
    return not owner or owner == user


@app.middleware("http")
async def _auth_middleware(request: Request, call_next):
    """开启多用户后：除登录相关路径外都要会话；项目路径还要校验归属。"""
    if not auth_enabled():
        return await call_next(request)
    path = request.url.path
    if path.startswith("/static/") or path in _AUTH_OPEN_PATHS:
        return await call_next(request)
    user = _session_user(request)
    if user is None:
        return JSONResponse({"detail": "请先登录"}, status_code=401)
    request.state.user = user
    match = _PROJECT_PATH.match(path)
    if match:
        try:
            directory = _project_dir(match.group(1))
        except HTTPException:
            return await call_next(request)
        owner = read_owner(directory)
        if owner and owner != user:
            return JSONResponse({"detail": "没有访问这个项目的权限"}, status_code=403)
    return await call_next(request)


def _require_user(request: Request) -> str | None:
    """认证开启时返回当前用户名，否则 None（单用户模式）。"""
    return getattr(request.state, "user", None)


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


def _pptx_path(project_dir: Path, project: DeckProject) -> Path | None:
    if project.render is None:
        return None
    path = Path(project.render.pptx_path).resolve()
    return path if path.is_relative_to(project_dir.resolve()) and path.is_file() else None


def _preview_path(project_dir: Path, pptx_path: Path) -> Path:
    # 旧项目的总览图保存在项目根目录，新版本随对应的 PPTX 保存。
    if pptx_path.is_relative_to(project_dir.resolve() / "out"):
        return project_dir / "contact-sheet.png"
    return pptx_path.with_name("contact-sheet.png")


def _screenshot_path(project_dir: Path, project: DeckProject, index: int) -> Path | None:
    if project.render is None or not 0 <= index < len(project.render.slides):
        return None
    image_path = project.render.slides[index].image_path
    if not image_path:
        return None
    path = Path(image_path).resolve()
    return path if path.is_relative_to(project_dir.resolve()) and path.is_file() else None


def _screenshot_url(project_id: str, project_dir: Path, project: DeckProject, index: int) -> str | None:
    path = _screenshot_path(project_dir, project, index)
    if path is None:
        return None
    return f"/api/projects/{project_id}/screenshots/{index}?v={_screenshot_version(path)}"


def _screenshot_version(path: Path) -> str:
    return sha256(str(path).encode("utf-8")).hexdigest()[:12]


def _page_title(title: str, receipt: SlideReceipt) -> str:
    return f"{title}（{receipt.part}/{receipt.parts}）" if receipt.parts > 1 else title


def _rendered_pages(project_id: str, project_dir: Path, project: DeckProject) -> list[dict]:
    if not project.deck or not project.render:
        return []
    titles = {slide.slide_id: slide.title for slide in project.deck.slides}
    return [
        {"slide_id": page.slide_id, "title": _page_title(titles[page.slide_id], page),
         "number": index + 1, "part": page.part, "parts": page.parts,
         "table_source": page.table_source.model_dump() if page.table_source else None,
         "screenshot_url": _screenshot_url(project_id, project_dir, project, index)}
        for index, page in enumerate(project.render.slides)
    ]


def _missing_render_files(project_dir: Path, project: DeckProject) -> bool:
    return project.render is not None and (
        _pptx_path(project_dir, project) is None or any(
            slide.image_path and _screenshot_path(project_dir, project, index) is None
            for index, slide in enumerate(project.render.slides)
        )
    )


def _render_failed(qa: QAReport | None) -> bool:
    return qa is not None and any(issue.category == QACategory.RENDER for issue in qa.blocking)


def _with_revision_warnings(qa: QAReport, warnings: list[str]) -> QAReport:
    """Surface silent revision fallbacks in the QA panel without blocking the export."""
    if not warnings:
        return qa
    issues = list(qa.issues)
    next_id = 901
    for message in warnings:
        while any(issue.issue_id == f"QA-{next_id:03d}" for issue in issues):
            next_id += 1
        issues.append(QAIssue(issue_id=f"QA-{next_id:03d}", category=QACategory.CONSISTENCY,
                              severity=IssueSeverity.WARNING, message=message))
        next_id += 1
    return qa.model_copy(update={"issues": issues})


def _export_approved(project: DeckProject, project_dir: Path) -> bool:
    return (
        project.stage == ProjectStage.REVIEWED
        and project.qa is not None
        and project.qa.passed
        and gate_status(project, EXPORT_GATE) == ApprovalStatus.APPROVED
        and not _missing_render_files(project_dir, project)
    )


def _job_active(job: JobState | None) -> bool:
    return job is not None and job.status in {"queued", "running"}


def _slide(project: DeckProject, slide_id: str) -> tuple[int, SlideSpec]:
    for index, slide in enumerate(project.deck.slides if project.deck else []):
        if slide.slide_id == slide_id:
            return index, slide
    raise HTTPException(404, "单页不存在")


def _slide_version(slide: SlideSpec) -> str:
    # Preserve versions held by open review forms and queued edits for older slides.
    exclude = {}
    if slide.visual and slide.visual.table_header_rows is None:
        exclude["visual"] = {"table_header_rows"}
    if not slide.result_claims:
        exclude["result_claims"] = True
    return sha256(slide.model_dump_json(exclude=exclude).encode("utf-8")).hexdigest()


def _slide_questions(project: DeckProject, slide_id: str):
    return [
        question for question in project.examiner.questions
        if slide_id in question.related_slide_ids
    ] if project.examiner else []


def _slide_evidence_ids(slide: SlideSpec) -> list[str]:
    ids = list(slide.evidence_ids)
    if slide.visual and slide.visual.evidence_id and slide.visual.evidence_id not in ids:
        ids.append(slide.visual.evidence_id)
    return ids


def _options(project_id: str) -> dict:
    path = _project_dir(project_id) / "options.json"
    if not path.is_file():
        raise HTTPException(404, "项目参数不存在")
    return json.loads(path.read_text(encoding="utf-8"))


def _read_options(project_id: str) -> dict:
    """读取项目参数；项目或文件缺失时返回空字典，供状态查询等只读路径使用。"""
    try:
        path = _project_dir(project_id) / "options.json"
    except HTTPException:
        return {}
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _template_path() -> Path | None:
    """全局模板：设置 PAPERSTAGE_TEMPLATE 指向一份 PPTX，所有渲染都改为填充该模板。"""
    raw = os.getenv("PAPERSTAGE_TEMPLATE", "").strip()
    if not raw:
        return None
    path = Path(raw)
    if not path.is_file():
        raise FileNotFoundError(f"PAPERSTAGE_TEMPLATE 指向的模板文件不存在：{path}")
    return path


def _template_library() -> TemplateLibrary:
    return TemplateLibrary(library_root_for(PROJECTS_ROOT))


def _template_owner_allowed(meta: dict, user: str | None) -> bool:
    """认证开启时，无归属的共享模板和本人上传的模板可见；单用户模式全部可见。"""
    if not auth_enabled():
        return True
    owner = str(meta.get("owner") or "")
    return not owner or owner == (user or "")


def _accessible_template(template_id: str, request: Request | None = None) -> dict:
    library = _template_library()
    try:
        meta = library.get(template_id)
        library.path(template_id)
    except TemplateNotFound as exc:
        raise HTTPException(404, "模板不存在") from exc
    user = _require_user(request) if request is not None else None
    if not _template_owner_allowed(meta, user):
        raise HTTPException(403, "没有访问这个模板的权限")
    return meta


def _selectable_template(request: Request, template_id: str | None) -> dict | None:
    tid = (template_id or "").strip()
    if not tid:
        return None
    return _accessible_template(tid, request)


def _project_template_path(project_id: str) -> Path | None:
    """项目选中的模板；选中但文件缺失时直接报错，绝不静默回退到固定渲染器。"""
    template_id = str(_read_options(project_id).get("template_id") or "").strip()
    if not template_id:
        return None
    try:
        return _template_library().path(template_id)
    except TemplateNotFound as exc:
        raise FileNotFoundError(f"所选模板不存在或已被删除：{template_id}") from exc


def _project_template_status(project_id: str) -> dict:
    options = _read_options(project_id)
    template_id = str(options.get("template_id") or "").strip()
    if not template_id:
        return {"template_id": None, "name": None, "missing": False}
    name = str(options.get("template_name") or template_id)
    missing = False
    try:
        meta = _template_library().get(template_id)
        name = str(meta.get("name") or name)
        _template_library().path(template_id)
    except TemplateNotFound:
        missing = True
    return {"template_id": template_id, "name": name, "missing": missing}


def _build_renderer(*, screenshots: bool = True, project_id: str | None = None):
    exporter = PowerPointScreenshotExporter() if screenshots else None
    template = _project_template_path(project_id) if project_id else None
    if template is None:
        template = _template_path()
    if template is not None:
        return TemplateFillerRenderer(template, screenshot_exporter=exporter)
    return FixedTemplateRenderer(screenshot_exporter=exporter)


def _record_snapshot(project: DeckProject) -> None:
    """Best-effort compact snapshot for the current render version."""
    try:
        record_deck_snapshot(project)
    except OSError as exc:  # pragma: no cover - defensive
        logging.getLogger(__name__).warning("写入版本快照失败：%s", exc)


def _build_pdf_exporter():
    return PowerPointPDFExporter()


def _pdf_export_record(project_dir: Path) -> dict | None:
    path = project_dir / "exports" / "pdf-export.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pdf_export_path(project_dir: Path) -> Path | None:
    record = _pdf_export_record(project_dir)
    if not record:
        return None
    raw = str(record.get("file") or "").strip()
    if not raw:
        return None
    exports_dir = (project_dir / "exports").resolve()
    path = (project_dir / raw).resolve()
    if not path.is_relative_to(exports_dir) or not path.is_file():
        return None
    return path


def _render_run_directory(project_dir: Path, run_id: str) -> Path | None:
    version = re.fullmatch(rf"({_RENDER_BATCH})(?:-({_RENDER_ROUND}))?", run_id or "")
    if version is None:
        return None
    batch, round_name = version.groups()
    directory = project_dir / "renders" / batch
    if round_name is not None:
        directory = directory / round_name
    return directory if directory.is_dir() else None


def _run_by_id(runs: list[dict], run_id: str | None) -> dict | None:
    return next((run for run in runs if run.get("run_id") == run_id), None)


def _model_configured() -> bool:
    return bool(os.getenv("LLM_API_KEY") and os.getenv("LLM_MODEL"))


def _can_change_outline_language(project: DeckProject) -> bool:
    return (
        project.stage == ProjectStage.OUTLINE_READY
        and project.outline is not None and project.evidence is not None
        and project.deck is None
        and gate_status(project, OUTLINE_GATE) == ApprovalStatus.PENDING
    )


def _outline_version(project: DeckProject) -> str | None:
    if project.outline is None:
        return None
    content = project.output_language + project.outline.model_dump_json()
    return sha256(content.encode("utf-8")).hexdigest()


def _check_outline_language_change(project: DeckProject, change: OutlineLanguageChange) -> None:
    if not _can_change_outline_language(project):
        raise HTTPException(409, "只有待审批的大纲可以切换 PPT 语言。")
    if _outline_version(project) != change.version:
        raise HTTPException(409, "大纲已更新，请刷新后再切换语言。")
    if project.output_language == change.language:
        raise HTTPException(409, "当前大纲已经使用所选语言。")


def _plan_outline(index: EvidenceIndex, options: dict, language: OutputLanguage, *, offline: bool):
    audience = options["audience"]
    if language == "en" and audience == "答辩委员会":
        audience = "Defense committee"
    director = build_director(offline=offline, language=language)
    return measure_agent("director", director.plan, index, audience, options["duration_seconds"])


def _language_switch_plan(project: DeckProject, options: dict, change: OutlineLanguageChange):
    evidence = project.require_evidence()
    local_items = evidence_in_language(evidence, change.language)
    online = change.use_online_model or (not options["offline"] and _model_configured())
    if online and not _model_configured():
        raise HTTPException(422, "切换语言需要已配置的在线模型。")
    if online:
        return evidence, False
    if not local_items:
        raise HTTPException(422, "论文缺少所选语言的正文证据。请配置模型并允许在线生成。")
    return evidence.model_copy(update={"items": local_items}), True


def _outline_language_status(project_id: str, project: DeckProject) -> dict:
    result = {"detected": normalize(project.paper.language), "editable": _can_change_outline_language(project)}
    if result["editable"]:
        try:
            offline = bool(_options(project_id)["offline"])
        except HTTPException:
            return {**result, "editable": False}
        evidence = project.require_evidence()
        result.update(
            offline=offline,
            model_configured=_model_configured(),
            local_evidence={language: len(evidence_in_language(evidence, language)) for language in ("zh", "en")},
        )
    return result


def _outline_language_job(project_id: str, options: dict, change: OutlineLanguageChange, job_id: str) -> None:
    project = _project(project_id)
    _check_outline_language_change(project, change)
    plan_evidence, offline = _language_switch_plan(project, options, change)
    app.state.jobs.update(project_id, "复用论文证据，重新生成大纲", "outline")
    outline = _plan_outline(plan_evidence, options, change.language, offline=offline)
    outline.validate_evidence(project.require_evidence())

    def apply(current: DeckProject) -> DeckProject:
        _check_outline_language_change(current, change)
        updated = current.model_copy(update={
            "output_language": change.language, "outline": outline, "last_web_job_id": job_id,
            "translate_for_output": not offline,
            "outline_generated_at": now_iso(),
        })
        updated.validate()
        return updated

    ProjectStore(_project_dir(project_id) / "project.json").update(apply)


def _execute_job(job: JobState, payload: dict) -> None:
    project_id = job.project_id
    project = ProjectStore(_project_dir(project_id) / "project.json").load()
    if project is not None and project.last_web_job_id == job.job_id:
        single_slide_jobs = {"edit_slide", "restore_slide", "regenerate_slide"}
        if job.kind in single_slide_jobs and project.generation_phase == "preview":
            _finish_edit_preview(project_id, project)
        elif job.kind in single_slide_jobs and project.generation_phase == "rerender":
            raise RuntimeError("截图渲染失败。已保存这一页，可以重试渲染。")
        return
    if job.kind == "outline":
        _outline_job(project_id, _options(project_id), job.job_id)
    elif job.kind == "outline_language":
        _outline_language_job(project_id, _options(project_id), OutlineLanguageChange.model_validate(payload), job.job_id)
    elif job.kind == "generate":
        _generate_job(project_id, _options(project_id), job.job_id)
    elif job.kind == "edit_slide":
        _edit_slide_job(project_id, payload["slide_id"], SlideEdit.model_validate(payload["edit"]), job.job_id)
    elif job.kind == "restore_slide":
        _restore_slide_job(project_id, payload["slide_id"], payload["version"], job.job_id)
    elif job.kind == "regenerate_slide":
        _regenerate_slide_job(
            project_id,
            payload["slide_id"],
            SlideRegenerate.model_validate(payload["request"]),
            job.job_id,
        )
    elif job.kind == "vision_qa":
        _vision_qa_job(
            project_id, VisionQARequest.model_validate(payload or {"max_slides": 8}), job.job_id
        )
    elif job.kind == "rerender":
        _rerender_job(project_id, job.job_id)
    else:
        raise ValueError(f"未知任务类型：{job.kind}")


def _outline_job(project_id: str, options: dict, job_id: str) -> None:
    project_dir = _project_dir(project_id)
    app.state.jobs.update(project_id, "解析论文证据", "extract")
    configured = options.get("paper_filename")
    if configured and (project_dir / configured).is_file():
        source = project_dir / configured
    else:
        source = next(
            (
                path
                for path in sorted(project_dir.iterdir())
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
        app.state.jobs.update(project_id, "转录论文表格", "transcribe")
        index = measure_agent("table", transcribe_tables, index, TableReader())

    app.state.jobs.update(project_id, "生成答辩大纲", "outline")
    language = normalize(index.paper.language)
    outline = _plan_outline(index, options, language, offline=options["offline"])
    project = DeckProject(
        paper=index.paper,
        output_language=language,
        stage=ProjectStage.OUTLINE_READY,
        created_at=now_iso(),
        outline_generated_at=now_iso(),
        last_web_job_id=job_id,
        evidence=index,
        outline=outline,
        approvals=default_gates(),
    )
    project.validate()
    _save(project_id, project)


def _generation_phase(project: DeckProject, project_dir: Path) -> GenerationPhase | None:
    if project.generation_phase is not None:
        return project.generation_phase
    if ProjectStore(project_dir / "project.json").writing_checkpoint_path.is_file():
        return "write"
    # Older web projects already saved the deck and examiner separately.
    if project.stage == ProjectStage.DECK_READY and project.deck is not None:
        return "render" if project.examiner is not None else "examine"
    if project.deck and (_missing_render_files(project_dir, project) or _render_failed(project.qa)):
        return "rerender"
    return None


def _write_deck(project_id: str, project: DeckProject, options: dict, project_dir: Path) -> DeckProject:
    app.state.jobs.update(project_id, "并行生成单页", "write")
    writer = build_slide_writer(
        offline=options["offline"],
        parallel_workers=options["writer_workers"],
        specialists=options["writer_mode"] == "specialist",
        generate_images=options.get("generate_images", False),
        checkpoint_path=ProjectStore(project_dir / "project.json").writing_checkpoint_path,
        language=project.output_language,
    )
    outline = project.require_outline()
    evidence = project.require_evidence()
    design = DesignTokens()
    layouts = academic_layouts()
    with writing_slides(writer, outline, evidence, design, layouts, asset_dir=project_dir / "assets") as slides:
        deck = DeckSpec(paper=project.paper, outline=outline, slides=slides, design=design, layouts=layouts,
                        output_language=project.output_language)
        updated = DeckProject(
            paper=project.paper,
            output_language=project.output_language,
            translate_for_output=project.translate_for_output,
            stage=ProjectStage.DECK_READY,
            generation_phase="examine",
            evidence=evidence,
            outline=outline,
            deck=deck,
            approvals=project.approvals,
        )
        updated = reset_gate(updated, EXPORT_GATE)
        updated.validate()
        _save(project_id, updated)
        return updated


def _generate_job(project_id: str, options: dict, job_id: str) -> None:
    project = _project(project_id)
    project.require_approval(OUTLINE_GATE)
    if project.translate_for_output:
        options = {**options, "offline": False}
    evidence = project.require_evidence()
    project_dir = _project_dir(project_id)
    revision_rounds = int(options.get("revision_rounds", 0))

    def advance(phase: GenerationPhase | None, **changes):
        nonlocal project
        updated = project.model_copy(update={"generation_phase": phase, **changes})
        updated.validate()
        _save(project_id, updated)
        project = updated

    phase = _generation_phase(project, project_dir) or "write"
    if project.generation_phase is None:
        advance(phase)
    if phase == "write":
        if project.translate_for_output and not _model_configured():
            raise ValueError("该语言的大纲使用了在线模型。请恢复模型配置后继续生成。")
        project = _write_deck(project_id, project, options, project_dir)
        phase = "examine"

    deck = project.require_deck()
    examiner = None

    def examine(current_deck: DeckSpec):
        nonlocal examiner
        if examiner is None:
            examiner = build_examiner(offline=options["offline"])
        return measure_agent("examiner", examiner.examine, current_deck, evidence)

    if phase == "examine":
        app.state.jobs.update(project_id, "生成预答辩问题", "examine")
        advance("render", examiner=examine(deck))
        phase = "render"

    def renderer():
        return _build_renderer(project_id=project_id)

    if phase == "rerender" or phase == "preview" and _missing_render_files(project_dir, project):
        app.state.jobs.update(project_id, "用已保存的单页重新渲染", "render")
        receipt = renderer().render(deck, project_dir / "renders" / uuid.uuid4().hex)
        app.state.jobs.update(project_id, "检查截图和版式", "qa")
        advance("preview", stage=ProjectStage.RENDERED, render=receipt,
                qa=RenderQA().review(deck, receipt), approvals=reset_gate(project, EXPORT_GATE).approvals)
        phase = "preview"
    elif phase in {"qa", "revise"} and (not project.render or _missing_render_files(project_dir, project)):
        # 已保存的文件缺失时，从现有单页重新渲染。
        advance("render", render=None, qa=None)
        phase = "render"

    if phase == "render":
        app.state.jobs.update(project_id, "渲染 PPTX 和截图", "render")
        receipt = renderer().render(deck, project_dir / "renders" / uuid.uuid4().hex)
        advance("qa", render=receipt)
        phase = "qa"
    if phase == "qa":
        app.state.jobs.update(project_id, "检查截图和版式", "qa")
        qa = RenderQA().review(deck, project.require_render())
        if _render_failed(qa):
            advance("rerender", stage=ProjectStage.RENDERED, qa=qa)
            raise RuntimeError("截图渲染失败。已保留稿件，可以重试渲染。")
        phase = "revise" if revision_rounds else "preview"
        advance(phase, qa=qa,
                stage=ProjectStage.RENDERED if phase == "preview" else ProjectStage.DECK_READY)
    if phase == "revise":
        if project.qa is None:
            raise ValueError("缺少修订前的质检结果")
        app.state.jobs.update(project_id, "QA/预答辩触发自动修订", "revise")
        outcome = RevisionLoop(
            build_slide_reviser(offline=options["offline"], language=project.output_language),
            renderer(),
            RenderQA(),
            max_rounds=revision_rounds,
            max_slides=2,
            use_examiner=True,
        ).run(
            deck, project_dir / "renders" / uuid.uuid4().hex, project.examiner,
            examine=examine,
            evidence=evidence,
            initial_render=(project.require_render(), project.qa),
            on_render=record_spec_snapshot,
        )
        if outcome.warnings:
            logging.getLogger(__name__).warning("自动修订提示：%s", "；".join(outcome.warnings))
        advance("preview", stage=ProjectStage.RENDERED, deck=outcome.deck, render=outcome.receipt,
                qa=_with_revision_warnings(outcome.qa, outcome.warnings),
                examiner=outcome.examiner, revisions=outcome.revisions)

    if _render_failed(project.qa) or _missing_render_files(project_dir, project):
        advance("rerender")
        raise RuntimeError("成稿文件或截图不可用。已保留稿件，可以重试渲染。")
    app.state.jobs.update(project_id, "生成页面预览", "preview")
    _make_contact_sheet(project)
    _record_snapshot(project)
    advance(None, last_web_job_id=job_id)

def _commit_slide_change(
    project_id: str,
    project: DeckProject,
    slide_id: str,
    previous,
    deck,
    job_id: str,
    *,
    fail_message: str,
) -> None:
    """保存单页改动后的统一收尾：重跑预答辩、重渲染截图、重质检、写历史版本。"""
    try:
        _project_template_path(project_id)
    except FileNotFoundError as exc:
        raise RuntimeError(str(exc)) from exc
    app.state.jobs.update(project_id, "重新核对预答辩问题", "examine")
    examiner = build_examiner(offline=_options(project_id)["offline"] and not project.translate_for_output)
    report = measure_agent("examiner", examiner.examine, deck, project.require_evidence())
    app.state.jobs.update(project_id, "生成新版本与截图", "render")
    previous_image = next(
        (page.image_path for page in (project.render.slides if project.render else [])
         if page.slide_id == slide_id and page.image_path),
        None,
    )
    output_dir = _project_dir(project_id) / "renders" / uuid.uuid4().hex
    receipt = _build_renderer(project_id=project_id).render(deck, output_dir)
    app.state.jobs.update(project_id, "检查新版截图和版式", "qa")
    qa = RenderQA().review(deck, receipt)
    updated = project.model_copy(update={
        "stage": ProjectStage.RENDERED,
        "generation_phase": "preview",
        "last_web_job_id": job_id,
        "deck": deck,
        "render": receipt,
        "qa": qa,
        "examiner": report,
        "slide_review_history": {
            **project.slide_review_history,
            slide_id: SlideReviewHistory(previous=previous, questions=_slide_questions(project, slide_id),
                                         previous_image_path=previous_image, edited_at=now_iso()),
        },
    })
    updated = reset_gate(updated, EXPORT_GATE)
    updated.validate()
    if _render_failed(qa) or _missing_render_files(_project_dir(project_id), updated):
        _save(project_id, updated.model_copy(update={"generation_phase": "rerender"}))
        raise RuntimeError(fail_message)
    _save(project_id, updated)
    _finish_edit_preview(project_id, updated)


def _edit_slide_job(project_id: str, slide_id: str, edit: SlideEdit, job_id: str) -> None:
    project = _project(project_id)
    index, before = _slide(project, slide_id)
    if _slide_version(before) != edit.version:
        raise ValueError("这一页已经改变，请重新打开后再修改")
    after = edit.apply_to(before)
    slides = list(project.require_deck().slides)
    slides[index] = after
    deck = project.require_deck().model_copy(update={"slides": slides})
    deck.validate_evidence(project.require_evidence())
    _commit_slide_change(
        project_id, project, slide_id, before, deck, job_id,
        fail_message="截图渲染失败。已保存本页修改，可以重试渲染。",
    )


def _regenerate_slide_job(
    project_id: str, slide_id: str, request: "SlideRegenerate", job_id: str
) -> None:
    project = _project(project_id)
    index, before = _slide(project, slide_id)
    if request.version and _slide_version(before) != request.version:
        raise ValueError("这一页已经改变，请重新打开后再生成")
    deck_spec = project.require_deck()
    language = deck_spec.output_language
    qa_messages = [
        issue.message for issue in (project.qa.issues if project.qa else [])
        if issue.slide_id == slide_id
    ]
    questions = [
        question.question for question in (project.examiner.questions if project.examiner else [])
        if slide_id in question.related_slide_ids
    ][:2]
    requirement = build_regenerate_request(
        slide=before,
        focus=request.focus,
        instruction=request.instruction,
        language=language,
        qa_messages=qa_messages,
        questions=questions,
    )
    offline = _options(project_id)["offline"] and not project.translate_for_output
    reviser = build_slide_reviser(offline=offline, language=language)
    app.state.jobs.update(project_id, "按你的要求重写这一页", "revise")
    after = reviser.revise(before, requirement)
    take_warnings = getattr(reviser, "take_warnings", None)
    if callable(take_warnings):
        warnings = take_warnings()
        if warnings:
            logging.getLogger(__name__).warning("单页重写降级：%s", "；".join(warnings))
    after = after.model_copy(update={"slide_id": before.slide_id})
    if after == before:
        if offline:
            raise ValueError(
                "离线规则只能压缩文字，这一页没有可压缩的内容。配置模型后再试，或直接编辑这一页。"
            )
        raise ValueError("这次重写没有产生变化，请补充要求后再试。")
    evidence = project.require_evidence()
    unsupported = rewrite_number_issues(before, after, evidence)
    if unsupported:
        details = "；".join(unsupported[:3])
        raise ValueError(f"数值陈述与原稿或证据不一致：{details}")
    slides = list(deck_spec.slides)
    slides[index] = after
    deck = deck_spec.model_copy(update={"slides": slides})
    deck.validate_evidence(evidence)
    _commit_slide_change(
        project_id, project, slide_id, before, deck, job_id,
        fail_message="截图渲染失败。已保存这一页，可以重试渲染。",
    )


def _restore_slide_job(project_id: str, slide_id: str, version: str, job_id: str) -> None:
    project = _project(project_id)
    index, current = _slide(project, slide_id)
    if _slide_version(current) != version:
        raise ValueError("这一页已经改变，请重新打开后再恢复")
    history = project.slide_review_history.get(slide_id)
    if history is None:
        raise ValueError("这一页没有可恢复的历史版本")
    deck = project.require_deck()
    slides = list(deck.slides)
    slides[index] = history.previous.model_copy(deep=True)
    restored = deck.model_copy(update={"slides": slides})
    restored.validate_evidence(project.require_evidence())
    _commit_slide_change(
        project_id, project, slide_id, current, restored, job_id,
        fail_message="截图渲染失败。已恢复本页内容，可以重试渲染。",
    )


def _finish_edit_preview(project_id: str, project: DeckProject) -> None:
    app.state.jobs.update(project_id, "生成新版页面预览", "preview")
    if _missing_render_files(_project_dir(project_id), project):
        _save(project_id, project.model_copy(update={"generation_phase": "rerender"}))
        raise RuntimeError("截图文件缺失。已保存本页修改，可以重试渲染。")
    _make_contact_sheet(project)
    _record_snapshot(project)
    _save(project_id, project.model_copy(update={"generation_phase": None}))


def _rerender_job(project_id: str, job_id: str) -> None:
    """按当前项目选中的模板重新渲染现有稿件，不改动单页内容和预答辩问题。"""
    project = _project(project_id)
    deck = project.require_deck()
    app.state.jobs.update(project_id, "按所选模板重新渲染", "render")
    receipt = _build_renderer(project_id=project_id).render(
        deck, _project_dir(project_id) / "renders" / uuid.uuid4().hex
    )
    app.state.jobs.update(project_id, "检查新版截图和版式", "qa")
    qa = RenderQA().review(deck, receipt)
    updated = project.model_copy(update={
        "stage": ProjectStage.RENDERED,
        "generation_phase": "preview",
        "last_web_job_id": job_id,
        "render": receipt,
        "qa": qa,
    })
    updated = reset_gate(updated, EXPORT_GATE)
    updated.validate()
    if _render_failed(qa) or _missing_render_files(_project_dir(project_id), updated):
        _save(project_id, updated.model_copy(update={"generation_phase": "rerender"}))
        raise RuntimeError("截图渲染失败。已按所选模板重新渲染，可以重试渲染。")
    _save(project_id, updated)
    _finish_edit_preview(project_id, updated)


def _make_contact_sheet(project: DeckProject) -> None:
    if not project.render or not project.deck:
        return
    titles = {slide.slide_id: slide.title for slide in project.deck.slides}
    images = [(Path(page.image_path), _page_title(titles[page.slide_id], page))
              for page in project.render.slides if page.image_path and Path(page.image_path).is_file()]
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
    for index, (path, title) in enumerate(images):
        row, col = divmod(index, columns)
        x = margin + col * (thumb_w + gap)
        y = margin + row * (thumb_h + label_h + gap)
        with Image.open(path) as source:
            image = source.convert("RGB").resize((thumb_w, thumb_h), Image.LANCZOS)
        sheet.paste(image, (x, y))
        draw.text((x + 4, y + thumb_h + 6), title, fill="#1F2937", font=font)
    preview = Path(project.render.pptx_path).with_name("contact-sheet.png")
    temporary = preview.with_suffix(".tmp")
    try:
        sheet.save(temporary, format="PNG")
        os.replace(temporary, preview)
    finally:
        temporary.unlink(missing_ok=True)


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _paper_suffix(filename: str | None) -> str:
    suffix = Path(filename or "").suffix.lower()
    if suffix not in {".pdf", ".docx"}:
        raise HTTPException(400, "只支持 PDF 或 DOCX 论文")
    return suffix


def _parse_project_options(
    *,
    audience: str,
    duration_seconds: int,
    writer_mode: str,
    writer_workers: int,
    table_ocr: str,
    generate_images: str,
    revision_rounds: int,
    offline: str,
) -> dict:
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
    return {
        "audience": audience.strip() or "答辩委员会",
        "duration_seconds": duration_seconds,
        "writer_mode": writer_mode,
        "writer_workers": writer_workers,
        "table_ocr": use_ocr,
        "generate_images": use_images,
        "revision_rounds": revision_rounds,
        "offline": use_offline,
    }


def _attach_template(options: dict, template: dict | None) -> dict:
    if template:
        options["template_id"] = template["template_id"]
        options["template_name"] = str(template.get("name") or "")
    return options


def _new_project_dir() -> tuple[str, Path]:
    project_id = uuid.uuid4().hex[:12]
    directory = PROJECTS_ROOT / project_id
    directory.mkdir(parents=True)
    return project_id, directory


async def _store_paper(source: UploadFile, project_dir: Path, suffix: str) -> Path:
    path = project_dir / f"paper{suffix}"
    limit = 50 * 1024 * 1024
    total = 0
    try:
        with path.open("wb") as handle:
            while chunk := await source.read(1024 * 1024):
                total += len(chunk)
                if total > limit:
                    raise HTTPException(413, "论文文件不能超过 50MB")
                handle.write(chunk)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/api/health")
async def health() -> dict:
    return {"ok": True}


@app.get("/api/templates")
async def list_templates(request: Request) -> dict:
    user = _require_user(request)
    templates = [
        meta for meta in _template_library().list()
        if _template_owner_allowed(meta, user)
    ]
    return {"templates": templates, "total": len(templates)}


@app.post("/api/templates", status_code=201)
async def upload_template(request: Request, template: UploadFile = File(...)) -> dict:
    data = bytearray()
    while chunk := await template.read(1024 * 1024):
        data.extend(chunk)
        if len(data) > MAX_TEMPLATE_BYTES:
            raise HTTPException(413, f"模板文件不能超过 {MAX_TEMPLATE_BYTES // (1024 * 1024)} MB")
    try:
        meta = _template_library().add(
            template.filename,
            bytes(data),
            owner=_require_user(request),
            max_bytes=MAX_TEMPLATE_BYTES,
        )
    except TemplateTooLarge as exc:
        raise HTTPException(413, str(exc)) from exc
    except TemplateError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"template": meta}


@app.get("/api/templates/{template_id}")
async def template_detail(template_id: str, request: Request) -> dict:
    meta = _accessible_template(template_id, request)
    meta = {**meta, "template_id": template_id}
    return {"template": meta}


@app.delete("/api/templates/{template_id}")
async def delete_template(template_id: str, request: Request) -> dict:
    library = _template_library()
    try:
        meta = library.get(template_id)
    except TemplateNotFound as exc:
        raise HTTPException(404, "模板不存在") from exc
    if not _template_owner_allowed(meta, _require_user(request)):
        raise HTTPException(403, "没有访问这个模板的权限")
    try:
        library.delete(template_id)
    except TemplateNotFound as exc:
        raise HTTPException(404, "模板不存在") from exc
    return {"template_id": template_id, "deleted": True, "name": meta.get("name", "")}


@app.post("/api/projects")
async def create_project(
    request: Request,
    paper: UploadFile = File(...),
    audience: str = Form("答辩委员会"),
    duration_seconds: int = Form(900),
    writer_mode: str = Form("specialist"),
    writer_workers: int = Form(3),
    table_ocr: str = Form("false"),
    generate_images: str = Form("false"),
    revision_rounds: int = Form(0),
    offline: str = Form("false"),
    template_id: str = Form(""),
) -> dict:
    suffix = _paper_suffix(paper.filename)
    options = _parse_project_options(
        audience=audience,
        duration_seconds=duration_seconds,
        writer_mode=writer_mode,
        writer_workers=writer_workers,
        table_ocr=table_ocr,
        generate_images=generate_images,
        revision_rounds=revision_rounds,
        offline=offline,
    )
    template = _selectable_template(request, template_id)
    user = _require_user(request)
    if auth_enabled() and user is None:
        raise HTTPException(401, "请先登录")
    project_id, project_dir = _new_project_dir()
    try:
        if auth_enabled():
            write_owner(project_dir, user)
        source = await _store_paper(paper, project_dir, suffix)
        options["paper_filename"] = source.name
        _attach_template(options, template)
        write_json_atomic(project_dir / "options.json", options)
        try:
            job = app.state.jobs.start(project_id, "outline")
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    except BaseException:
        shutil.rmtree(project_dir, ignore_errors=True)
        raise
    return {"project_id": project_id, "job": job.as_dict()}


@app.post("/api/projects/batch")
async def create_projects_batch(
    request: Request,
    papers: list[UploadFile] = File(...),
    audience: str = Form("答辩委员会"),
    duration_seconds: int = Form(900),
    writer_mode: str = Form("specialist"),
    writer_workers: int = Form(3),
    table_ocr: str = Form("false"),
    generate_images: str = Form("false"),
    revision_rounds: int = Form(0),
    offline: str = Form("false"),
    template_id: str = Form(""),
) -> dict:
    """一次上传多篇论文：每份文件独立建项目并排队，单个失败不影响整批。"""
    if not papers:
        raise HTTPException(400, "请至少上传一篇论文")
    if len(papers) > MAX_BATCH_FILES:
        raise HTTPException(400, f"一次最多上传 {MAX_BATCH_FILES} 篇论文")
    base_options = _parse_project_options(
        audience=audience,
        duration_seconds=duration_seconds,
        writer_mode=writer_mode,
        writer_workers=writer_workers,
        table_ocr=table_ocr,
        generate_images=generate_images,
        revision_rounds=revision_rounds,
        offline=offline,
    )
    template = _selectable_template(request, template_id)
    user = _require_user(request)
    if auth_enabled() and user is None:
        raise HTTPException(401, "请先登录")
    created: list[dict] = []
    errors: list[dict] = []
    for paper in papers:
        filename = paper.filename or ""
        suffix = Path(filename).suffix.lower()
        if suffix not in {".pdf", ".docx"}:
            errors.append({"filename": filename, "error": "只支持 PDF 或 DOCX 论文"})
            continue
        project_id, project_dir = _new_project_dir()
        try:
            if auth_enabled():
                write_owner(project_dir, user)
            source = await _store_paper(paper, project_dir, suffix)
            if source.stat().st_size == 0:
                raise HTTPException(400, "论文文件为空")
            options = dict(base_options)
            options["paper_filename"] = source.name
            _attach_template(options, template)
            write_json_atomic(project_dir / "options.json", options)
            job = app.state.jobs.start(project_id, "outline")
        except HTTPException as exc:
            shutil.rmtree(project_dir, ignore_errors=True)
            detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
            errors.append({"filename": filename, "error": detail})
            continue
        except RuntimeError as exc:
            shutil.rmtree(project_dir, ignore_errors=True)
            errors.append({"filename": filename, "error": str(exc)})
            continue
        except Exception as exc:  # noqa: BLE001 - 单个文件失败不影响整批
            shutil.rmtree(project_dir, ignore_errors=True)
            errors.append({"filename": filename, "error": f"创建项目失败：{exc}"})
            continue
        created.append({"project_id": project_id, "filename": filename, "job": job.as_dict()})
    return {
        "projects": created,
        "project_ids": [item["project_id"] for item in created],
        "errors": errors,
        "created": len(created),
        "failed": len(errors),
    }


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


@app.post("/api/login")
async def login(body: LoginRequest, response: Response) -> dict:
    if not auth_enabled():
        return {"auth": False, "user": None}
    user = _user_directory().authenticate(body.username, body.password)
    if user is None:
        raise HTTPException(401, "用户名或口令不正确")
    token = _get_signer().issue(user.name)
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=os.getenv("PAPERSTAGE_COOKIE_SECURE", "").strip() in {"1", "true", "yes"},
    )
    return {"auth": True, "user": user.name}


@app.post("/api/logout")
async def logout(response: Response) -> dict:
    response.delete_cookie(COOKIE_NAME)
    return {"auth": auth_enabled(), "user": None}


@app.get("/api/session")
async def session(request: Request) -> dict:
    enabled = auth_enabled()
    user = _session_user(request) if enabled else None
    return {
        "auth": enabled,
        "user": user,
        "users": _user_directory().names() if enabled and user else [],
    }


@app.get("/api/projects")
async def list_projects(request: Request, limit: int = 60) -> dict:
    """最近项目列表：按 project.json 的修改时间倒序。"""
    limit = max(1, min(int(limit), 200))
    items = []
    for directory in PROJECTS_ROOT.iterdir():
        if not directory.is_dir() or not re.fullmatch(r"[0-9a-f]{12}", directory.name):
            continue
        state_path = directory / "project.json"
        project = None
        try:
            project = ProjectStore(state_path).load()
        except (ValueError, OSError):
            project = None
        if auth_enabled():
            owner = read_owner(directory)
            if owner and owner != _require_user(request):
                continue
        try:
            updated = (state_path if state_path.is_file() else directory).stat().st_mtime
        except OSError:
            continue
        job = app.state.jobs.get(directory.name)
        deck = project.deck if project else None
        items.append(
            {
                "project_id": directory.name,
                "title": project.paper.title if project else "",
                "stage": project.stage.value if project else "draft",
                "output_language": project.output_language if project else "zh",
                "slide_count": len(deck.slides) if deck else 0,
                "question_count": len(project.examiner.questions) if project and project.examiner else 0,
                "has_pptx": bool(project and project.render and _pptx_path(directory, project)),
                "error": "" if project else "项目状态不可读",
                "job": (
                    {"status": job.status, "kind": job.kind, "phase": job.phase} if job else None
                ),
                "running": _job_active(job),
                "updated_at": datetime.fromtimestamp(updated, tz=timezone.utc).isoformat(),
                "updated_ts": updated,
            }
        )
    items.sort(key=lambda item: item["updated_ts"], reverse=True)
    return {"projects": items[:limit], "total": len(items)}


@app.delete("/api/projects/{project_id}")
async def delete_project(project_id: str) -> dict:
    """删除整个项目目录。有任务在排队或执行时拒绝，避免删到一半。"""
    if not re.fullmatch(r"[0-9a-f]{12}", project_id):
        raise HTTPException(404, "项目不存在")
    with _project_lock(project_id):
        directory = _project_dir(project_id)
        if _job_active(app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待结束后再删除")
        if not app.state.jobs.forget(project_id):
            raise HTTPException(409, "任务运行中，请等待结束后再删除")
        try:
            shutil.rmtree(directory)
        except OSError as exc:
            raise HTTPException(500, f"删除失败：{exc}") from exc
    return {"project_id": project_id, "deleted": True}


def _state_mtime(project_dir: Path) -> float | None:
    try:
        return (project_dir / "project.json").stat().st_mtime
    except OSError:
        return None


def _status_fingerprint(data: dict) -> str:
    """状态指纹：只有这些字段变化时才推送，避免每个心跳都发全量 JSON。"""
    job = data.get("job") or {}
    parts = [
        data.get("stage"),
        isinstance(data.get("gates"), dict) and sorted(data["gates"].items()),
        job.get("status"),
        job.get("phase"),
        job.get("message"),
        job.get("finished_at"),
        data.get("pptx_url"),
        data.get("pdf_url"),
        data.get("preview_url"),
        data.get("has_deck"),
        data.get("has_pptx"),
        data.get("template"),
        (data.get("qa") or {}).get("passed"),
        len(data.get("pages") or ()),
        len(data.get("slides") or ()),
        data.get("updated_ts"),
    ]
    return json.dumps(parts, ensure_ascii=False, default=str)


@app.get("/api/projects/{project_id}/events")
async def project_events(
    project_id: str, once: int = 0, interval: float = 1.0, request: Request = None
) -> StreamingResponse:
    """SSE 状态流：状态变化时推送一次全量状态，空闲时发心跳注释。

    `once` 限制最多推送几次后关闭（测试和一次性客户端用）；`interval` 是轮询间隔。
    """
    _project_dir(project_id)
    delay = max(0.2, min(float(interval), 10.0))

    async def stream():
        last = ""
        sent = 0
        idle = 0
        while True:
            if not _stream_allowed(request, project_id):
                yield "event: unauthorized\ndata: {}\n\n"
                return
            try:
                data = await project_status(project_id)
            except HTTPException:
                yield "event: gone\ndata: {}\n\n"
                return
            fingerprint = _status_fingerprint(data)
            if fingerprint != last:
                last = fingerprint
                idle = 0
                payload = json.dumps(data, ensure_ascii=False)
                yield f"event: status\ndata: {payload}\n\n"
                sent += 1
                if once and sent >= once:
                    return
            else:
                idle += 1
                if idle % 15 == 0:
                    yield ": ping\n\n"
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:  # 客户端断开
                return

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


_RENDER_BATCH = r"[0-9a-f]{16,32}"
_RENDER_ROUND = r"round-[0-9]{2,}"


def _render_run_directories(base: Path):
    for batch in base.iterdir():
        if not batch.is_dir() or not re.fullmatch(_RENDER_BATCH, batch.name):
            continue
        yield batch.name, batch
        for directory in batch.iterdir():
            if directory.is_dir() and re.fullmatch(_RENDER_ROUND, directory.name):
                yield f"{batch.name}-{directory.name}", directory


def _version_screenshots(directory: Path) -> list[Path]:
    files = (directory / "screenshots").glob("slide-*.png")
    return sorted(
        (path for path in files if re.fullmatch(r"slide-[0-9]+", path.stem) and path.is_file()),
        key=lambda path: (int(path.stem.removeprefix("slide-")), path.name),
    )


def _render_page_refs(directory: Path, shots: list[Path], current_render) -> list[dict] | None:
    if current_render is not None:
        saved = {
            Path(page.image_path).name: {"slide_id": page.slide_id, "part": page.part}
            for page in current_render.slides if page.image_path
        }
    else:
        try:
            saved = json.loads((directory / "render-pages.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
    if not isinstance(saved, dict):
        return None
    refs = []
    for path in shots:
        page = saved.get(path.name)
        if (
            not isinstance(page, dict)
            or not re.fullmatch(r"S[0-9]{2}", str(page.get("slide_id")))
            or type(page.get("part")) is not int
            or page["part"] < 1
        ):
            return None
        refs.append({"slide_id": page["slide_id"], "part": page["part"]})
    if len({(page["slide_id"], page["part"]) for page in refs}) != len(refs):
        return None
    return refs


def _render_runs(project_dir: Path, project: DeckProject | None) -> list[dict]:
    """列出项目里每次渲染留下的目录，最新的在前。"""
    base = project_dir / "renders"
    if not base.is_dir():
        return []
    current = None
    if project is not None and project.render is not None:
        current = Path(project.render.pptx_path).parent.resolve()
    runs = []
    for run_id, directory in _render_run_directories(base):
        shots = _version_screenshots(directory)
        pptx = next(directory.glob("*.pptx"), None)
        if pptx is None and not shots:
            continue
        try:
            created = directory.stat().st_mtime
        except OSError:
            continue
        is_current = directory.resolve() == current
        page_refs = _render_page_refs(directory, shots, project.render if is_current else None)
        runs.append(
            {
                "run_id": run_id,
                "is_current": is_current,
                "pages": len(shots),
                "page_refs": page_refs,
                "has_pptx": pptx is not None,
                "has_snapshot": (directory / "deck-snapshot.json").is_file(),
                "created_at": datetime.fromtimestamp(created, tz=timezone.utc).isoformat(),
                "created_ts": created,
                "screenshots": [
                    f"/api/projects/{project_dir.name}/renders/{run_id}/screenshots/{index}"
                    for index in range(len(shots))
                ],
            }
        )
    runs.sort(key=lambda run: run["created_ts"], reverse=True)
    return runs


@app.get("/api/projects/{project_id}/renders")
async def list_renders(project_id: str) -> dict:
    """版本列表：每次渲染一个目录，可用于并排对比历史版本。"""
    project_dir = _project_dir(project_id)
    project = None
    try:
        project = _project(project_id)
    except HTTPException:
        project = None
    runs = _render_runs(project_dir, project)
    return {
        "project_id": project_id,
        "runs": runs,
        "current_run_id": next((run["run_id"] for run in runs if run["is_current"]), None),
    }


@app.get("/api/projects/{project_id}/renders/{run_id}/screenshots/{index}")
async def render_screenshot(project_id: str, run_id: str, index: int) -> FileResponse:
    version = re.fullmatch(rf"({_RENDER_BATCH})(?:-({_RENDER_ROUND}))?", run_id)
    if version is None:
        raise HTTPException(404, "版本不存在")
    project_dir = _project_dir(project_id)
    batch, round_name = version.groups()
    directory = project_dir / "renders" / batch
    if round_name is not None:
        directory /= round_name
    shots = directory / "screenshots"
    if not shots.is_dir():
        raise HTTPException(404, "这个版本没有截图")
    paths = _version_screenshots(directory)
    if not 0 <= index < len(paths):
        raise HTTPException(404, "截图不存在")
    path = paths[index].resolve()
    if not path.is_relative_to(project_dir.resolve()):
        raise HTTPException(404, "截图不存在")
    return FileResponse(path, media_type="image/png")


def _history_snapshot(project: DeckProject | None, run_directory: Path | None, *, any_location: bool = False) -> dict | None:
    """Fallback document built from slide edit history for older projects."""
    if project is None or not project.slide_review_history:
        return None
    root = run_directory.resolve() if run_directory is not None else None
    slides = []
    for history in project.slide_review_history.values():
        if not any_location:
            if root is None or not history.previous_image_path:
                continue
            try:
                image = Path(history.previous_image_path).resolve()
            except OSError:
                continue
            if not image.is_relative_to(root):
                continue
        slides.append(snapshot_slide(history.previous))
    if not slides:
        return None
    return {"schema": 1, "partial": True, "slides": slides, "qa": None, "gates": {}, "stage": None}


def _run_document(
    project_dir: Path,
    run: dict | None,
    project: DeckProject | None,
    *,
    allow_history: bool = True,
) -> tuple[dict | None, str, bool]:
    """Return ``(snapshot_document, source, partial)`` for a render run."""
    if run is None:
        return None, "screenshots", False
    run_id = str(run.get("run_id") or "")
    directory = _render_run_directory(project_dir, run_id)
    if (
        run.get("is_current")
        and project is not None and project.deck is not None
        and project.render is not None and directory is not None
        and Path(project.render.pptx_path).parent.resolve() == directory.resolve()
    ):
        snapshot = build_deck_snapshot(project, run_id=run_id, created_at=run.get("created_at"))
        return snapshot, "live", False
    if directory is not None:
        snapshot = load_deck_snapshot(directory)
        if snapshot is not None:
            return snapshot, "snapshot", False
        if allow_history:
            history = _history_snapshot(project, directory)
            if history is not None:
                return history, "history", True
    return None, "screenshots", False


@app.get("/api/projects/{project_id}/timeline")
async def project_timeline(project_id: str) -> dict:
    """Audit timeline built from project state, render dirs, history and comments."""
    project_dir = _project_dir(project_id)
    project = None
    try:
        project = _project(project_id)
    except HTTPException:
        project = None
    runs = _render_runs(project_dir, project)
    try:
        comments = list_comments(project_dir)
    except CommentError:
        comments = []
    events = build_timeline(project_dir, project, runs=runs, comments=comments)
    return {"project_id": project_id, "events": events, "count": len(events)}


@app.get("/api/projects/{project_id}/diff")
async def version_diff(
    project_id: str,
    from_run: str | None = None,
    to_run: str | None = None,
    slide_id: str | None = None,
) -> dict:
    """Semantic diff between two render versions, with history/screenshot fallback."""
    project_dir = _project_dir(project_id)
    project = None
    try:
        project = _project(project_id)
    except HTTPException:
        project = None
    if slide_id is not None and not re.fullmatch(r"S\d{2}", slide_id):
        raise HTTPException(404, "单页不存在")
    runs = _render_runs(project_dir, project)
    current = next((run for run in runs if run.get("is_current")), None) or (runs[0] if runs else None)
    to_choice = to_run or (current["run_id"] if current else None)
    to_meta = _run_by_id(runs, to_choice) if to_choice else None
    if to_choice and to_meta is None and _render_run_directory(project_dir, to_choice) is None:
        raise HTTPException(404, "版本不存在")

    history_mode = from_run == "history"
    from_meta = None
    from_run_id = None
    if not history_mode and from_run:
        from_run_id = from_run
        from_meta = _run_by_id(runs, from_run)
        if from_meta is None and _render_run_directory(project_dir, from_run) is None:
            raise HTTPException(404, "版本不存在")
    elif not history_mode and from_run is None and to_meta is not None:
        index = runs.index(to_meta)
        if index + 1 < len(runs):
            from_meta = runs[index + 1]
            from_run_id = from_meta["run_id"]
        else:
            history_mode = True
    elif not history_mode and from_run is None and to_meta is None:
        history_mode = True

    if from_meta is not None or from_run_id is not None:
        from_info = from_meta or {"run_id": from_run_id, "is_current": False}
        before_doc, before_source, before_partial = _run_document(project_dir, from_info, project)
    elif history_mode:
        before_doc = _history_snapshot(project, None, any_location=True)
        if before_doc is not None:
            before_source, before_partial = "history", True
        else:
            before_doc, before_source, before_partial = None, "screenshots", False
    else:
        before_doc, before_source, before_partial = None, "screenshots", False

    if to_meta is not None or to_choice is not None:
        to_info = to_meta or {"run_id": to_choice, "is_current": False}
        after_doc, after_source, _ = _run_document(project_dir, to_info, project, allow_history=False)
    else:
        to_info = None
        after_doc, after_source = None, "screenshots"

    if after_doc is None and project is not None and project.deck is not None and to_choice is None:
        after_doc = build_deck_snapshot(project, run_id=None)
        after_source = "live"

    diff = diff_snapshots(
        before_doc,
        after_doc,
        slide_id=slide_id,
        before_partial=before_partial,
    )
    screenshots = diff_screenshots(from_meta, to_meta)

    notes: list[str] = []
    if before_source == "history":
        notes.append("旧版本没有语义快照，文本对比来自单页修改历史。")
        notes.append("只有能找到修改前文本的页面参与对比，其余页面标为无法比较。")
    elif before_source == "screenshots":
        notes.append("旧版本缺少语义快照与修改历史，只能比较截图与分页信息。")
    if after_source == "screenshots":
        notes.append("目标版本没有语义快照，只能比较截图与分页信息。")
    if not diff["available"]:
        notes.append("缺少可比较的文本快照。")

    return {
        "project_id": project_id,
        "from": {
            "run_id": from_meta["run_id"] if from_meta else from_run_id,
            "created_at": from_meta["created_at"] if from_meta else None,
            "pages": from_meta["pages"] if from_meta else None,
            "source": before_source,
            "partial": before_partial,
        },
        "to": {
            "run_id": to_meta["run_id"] if to_meta else (to_choice or None),
            "created_at": to_meta["created_at"] if to_meta else (after_doc or {}).get("created_at"),
            "pages": to_meta["pages"] if to_meta else None,
            "source": after_source,
        },
        "available": diff["available"],
        "partial": diff["partial"],
        "slides": diff["slides"],
        "summary": diff["summary"],
        "qa": diff["qa"],
        "approvals": diff["approvals"],
        "screenshots": screenshots,
        "notes": notes,
    }


@app.get("/api/projects/{project_id}")
async def project_status(project_id: str) -> dict:
    project_dir = _project_dir(project_id)
    job = app.state.jobs.get(project_id)
    result: dict = {
        "project_id": project_id,
        "job": job.as_dict() if job else None,
        "template": _project_template_status(project_id),
    }
    try:
        project = _project(project_id)
    except HTTPException:
        return result

    outline = project.outline
    phase = _generation_phase(project, project_dir)
    qa = project.qa
    pptx_path = _pptx_path(project_dir, project)
    pdf_path = _pdf_export_path(project_dir)
    export_approved = _export_approved(project, project_dir)
    export_status = gate_status(project, EXPORT_GATE)
    if export_status == ApprovalStatus.APPROVED and not export_approved:
        export_status = ApprovalStatus.PENDING
    can_download = pptx_path is not None and export_approved and not _job_active(job)
    pages = _rendered_pages(project_id, project_dir, project) if pptx_path else []
    titles = {slide.slide_id: slide.title for slide in project.deck.slides} if project.deck else {}
    slides = [{**page, "title": titles[page["slide_id"]]} for page in pages if page["part"] == 1]
    result.update(
        {
            "paper_title": project.paper.title,
            "output_language": project.output_language,
            "outline_version": _outline_version(project),
            "outline_language": _outline_language_status(project_id, project),
            "stage": project.stage.value,
            "gates": {
                "outline": gate_status(project, OUTLINE_GATE).value,
                "export": export_status.value,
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
            "updated_ts": _state_mtime(project_dir),
            "model_configured": _model_configured(),
            "pacing": (
                pacing_report(project.deck, project.outline) if project.deck is not None else None
            ),
            "resume_phase": phase if not _job_active(job) else None,
            "can_resume_writing": (
                outline is not None
                and not _job_active(job)
                and ProjectStore(project_dir / "project.json").writing_checkpoint_path.is_file()
            ),
            "has_pptx": pptx_path is not None,
            "slides": slides,
            "pages": pages,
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
            "screenshots": [page["screenshot_url"] for page in pages if page["screenshot_url"]],
            "pptx_url": f"/api/projects/{project_id}/download" if can_download else None,
            "pdf_url": f"/api/projects/{project_id}/export/pdf" if pdf_path else None,
            "preview_url": (
                f"/api/projects/{project_id}/preview"
                if pptx_path and _preview_path(project_dir, pptx_path).is_file()
                else None
            ),
        }
    )
    return result


@app.get("/api/projects/{project_id}/handout")
async def handout(project_id: str, format: str = "md") -> Response:
    """讲稿手册：md 直接下载，html 用浏览器打印成 PDF。"""
    project = _project(project_id)
    if project.deck is None:
        raise HTTPException(409, "还没有生成成稿")
    if format not in {"md", "html"}:
        raise HTTPException(422, "format 只支持 md 或 html")
    name = handout_filename(project)
    if format == "html":
        return Response(
            handout_html(
                project,
                markdown_url=f"/api/projects/{project_id}/handout?format=md",
            ),
            media_type="text/html; charset=utf-8",
            headers={"Content-Disposition": f"inline; filename*=UTF-8''{quote(name + '.html')}"},
        )
    return Response(
        handout_markdown(project),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name + '.md')}"},
    )


@app.get("/api/projects/{project_id}/presenter")
async def presenter_pages(project_id: str) -> dict:
    """演讲模式的逐页数据：截图、演讲备注、建议时长和本页问题数。"""
    project = _project(project_id)
    project_dir = _project_dir(project_id)
    if project.deck is None:
        raise HTTPException(409, "还没有生成成稿")
    if project.render is None:
        raise HTTPException(409, "成稿还没有渲染")
    specs = {slide.slide_id: slide for slide in project.deck.slides}
    durations = (
        {slide.slide_id: slide.duration_seconds for slide in project.outline.slides}
        if project.outline
        else {}
    )
    questions: dict[str, int] = {}
    if project.examiner:
        for question in project.examiner.questions:
            for slide_id in question.related_slide_ids:
                questions[slide_id] = questions.get(slide_id, 0) + 1
    pages = []
    for page in _rendered_pages(project_id, project_dir, project):
        spec = specs.get(page["slide_id"])
        if spec is None:
            continue
        pages.append(
            {
                "number": page["number"],
                "slide_id": page["slide_id"],
                "part": page["part"],
                "parts": page["parts"],
                "title": page["title"],
                "notes": spec.speaker_notes,
                "key_message": spec.key_message,
                "bullets": list(spec.bullets),
                "duration_seconds": durations.get(page["slide_id"]),
                "question_count": questions.get(page["slide_id"], 0),
                "screenshot_url": page["screenshot_url"],
            }
        )
    return {
        "project_id": project_id,
        "paper_title": project.paper.title,
        "language": project.deck.output_language,
        "target_duration_seconds": (
            project.outline.target_duration_seconds if project.outline else None
        ),
        "total_duration_seconds": sum(durations.values()),
        "pages": pages,
    }


@app.get("/api/projects/{project_id}/slides/{slide_id}")
async def slide_review(project_id: str, slide_id: str) -> dict:
    project = _project(project_id)
    _, slide = _slide(project, slide_id)
    evidence = project.require_evidence()
    visual = slide.visual
    sources = []
    result_links = []
    for item in evidence.require(_slide_evidence_ids(slide)):
        table_rows = visual.table_rows if visual and visual.evidence_id == item.evidence_id else None
        result = visual.result_table if visual and visual.evidence_id == item.evidence_id else None
        sources.append({
            **item.model_dump(exclude={"asset_path", "table_rows"}),
            "table_rows": item.table_rows or table_rows,
            "table_ocr": bool(not item.table_rows and table_rows and item.asset_path),
            "result_facts": [
                {
                    **fact.model_dump(),
                    "display_value": fact.display_value,
                }
                for series in result.series for fact in series.cells if fact
            ] if result else [],
            "image_url": (
                f"/api/projects/{project_id}/evidence/{item.evidence_id}/image"
                if item.asset_path else None
            ),
        })
        if result:
            result_links.extend(result_evidence_links(slide, item, language=project.require_deck().output_language))
    history = project.slide_review_history.get(slide_id)
    questions = _slide_questions(project, slide_id)
    current_questions = {question.question for question in questions}
    pages = [page for page in _rendered_pages(project_id, _project_dir(project_id), project)
             if page["slide_id"] == slide_id]
    return {
        "slide": slide.model_dump(exclude={"visual"}),
        "version": _slide_version(slide),
        "image_url": pages[0]["screenshot_url"] if pages else None,
        "render_pages": pages,
        "table_edit_cells": _table_edit_cells(project, slide),
        "evidence": sources,
        "result_links": result_links,
        "previous": history.previous.model_dump(exclude={"visual"}) if history else None,
        "previous_image_url": (
            f"/api/projects/{project_id}/slides/{slide_id}/history-image"
            if history and history.previous_image_path
            and Path(history.previous_image_path).is_file()
            else None
        ),
        "questions": [question.model_dump() for question in questions],
        "previous_questions": [
            {"question": item.question, "repeated": item.question in current_questions}
            for item in history.questions
        ] if history else [],
        "qa_issues": [
            issue.model_dump() for issue in project.qa.issues if issue.slide_id == slide_id
        ] if project.qa else [],
    }


class CommentCreate(BaseModel):
    slide_id: str = Field(pattern=r"^S\d{2}$")
    text: str = Field(min_length=1, max_length=2000)
    author: str = Field(default="", max_length=64)


class CommentReply(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    author: str = Field(default="", max_length=64)


class CommentResolve(BaseModel):
    resolved: bool = True


def _comment_author(request: Request, fallback: str = "") -> str:
    """Authenticated user wins; single-user mode accepts the optional author."""
    user = _require_user(request)
    if user:
        return user
    if auth_enabled():
        raise HTTPException(401, "请先登录")
    return (fallback or "local").strip()[:64] or "local"


@app.get("/api/projects/{project_id}/comments")
async def project_comments(project_id: str, slide_id: str | None = None) -> dict:
    project_dir = _project_dir(project_id)
    if slide_id is not None and not re.fullmatch(r"S\d{2}", slide_id):
        raise HTTPException(404, "单页不存在")
    try:
        comments = list_comments(project_dir, slide_id)
    except CommentError as exc:
        raise HTTPException(409, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(409, "项目评论正在更新，请稍后重试。") from exc
    return {"project_id": project_id, "comments": comments, "count": len(comments)}


@app.post("/api/projects/{project_id}/comments", status_code=201)
async def create_comment(project_id: str, body: CommentCreate, request: Request) -> dict:
    project = _project(project_id)
    _slide(project, body.slide_id)
    author = _comment_author(request, body.author)
    try:
        comment = add_comment(_project_dir(project_id), body.slide_id, body.text, author)
    except CommentError as exc:
        raise HTTPException(422, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(409, "项目评论正在更新，请稍后重试。") from exc
    return {"project_id": project_id, "comment": comment}


@app.post("/api/projects/{project_id}/comments/{comment_id}/replies", status_code=201)
async def reply_comment(
    project_id: str, comment_id: str, body: CommentReply, request: Request
) -> dict:
    _project_dir(project_id)
    author = _comment_author(request, body.author)
    try:
        comment = add_reply(_project_dir(project_id), comment_id, body.text, author)
    except CommentNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except CommentError as exc:
        raise HTTPException(422, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(409, "项目评论正在更新，请稍后重试。") from exc
    return {"project_id": project_id, "comment": comment}


@app.post("/api/projects/{project_id}/comments/{comment_id}/resolve")
async def resolve_comment(
    project_id: str,
    comment_id: str,
    request: Request,
    body: CommentResolve | None = None,
) -> dict:
    _project_dir(project_id)
    actor = _comment_author(request)
    resolved = True if body is None else body.resolved
    try:
        comment = set_comment_resolved(_project_dir(project_id), comment_id, resolved, actor)
    except CommentNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except CommentError as exc:
        raise HTTPException(422, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(409, "项目评论正在更新，请稍后重试。") from exc
    return {"project_id": project_id, "comment": comment}


@app.delete("/api/projects/{project_id}/comments/{comment_id}")
async def remove_comment(project_id: str, comment_id: str) -> dict:
    _project_dir(project_id)
    try:
        comment = delete_comment(_project_dir(project_id), comment_id)
    except CommentNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
    except CommentError as exc:
        raise HTTPException(422, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(409, "项目评论正在更新，请稍后重试。") from exc
    return {"project_id": project_id, "deleted": True, "comment": comment}


@contextmanager
def _rehearsal_context(project_id: str, slide_id: str):
    if not re.fullmatch(r"S\d{2}", slide_id):
        raise HTTPException(404, "单页不存在")
    original_path = _project_dir(project_id) / "rehearsal" / f"{slide_id}.json"
    try:
        with ProjectStore(original_path, lock_timeout=0).lock():
            project = _project(project_id)
            _, slide = _slide(project, slide_id)
            language = project.require_deck().output_language
            path = original_path.with_suffix(".en.json") if language == "en" else original_path
            rehearsal = Rehearsal(
                slide, _slide_version(slide), _slide_questions(project, slide_id),
                project.require_evidence().require(_slide_evidence_ids(slide)),
                language=language,
            )
            yield rehearsal, path, project
    except RehearsalConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(409, "项目状态或练习正在更新，请稍后重试。") from exc


@app.get("/api/projects/{project_id}/slides/{slide_id}/rehearsal")
def get_rehearsal(project_id: str, slide_id: str) -> dict:
    with _rehearsal_context(project_id, slide_id) as (rehearsal, path, _):
        return {"attempt": rehearsal.public(rehearsal.current(path), project_id=project_id),
                "version": rehearsal.version, "language": rehearsal.language}


@app.post("/api/projects/{project_id}/slides/{slide_id}/rehearsal")
def start_rehearsal(project_id: str, slide_id: str, request: StartRehearsal) -> dict:
    with _rehearsal_context(project_id, slide_id) as (rehearsal, path, _):
        return {"attempt": rehearsal.public(rehearsal.start(path, request), project_id=project_id)}


@app.post("/api/projects/{project_id}/slides/{slide_id}/rehearsal/answer")
def answer_rehearsal(project_id: str, slide_id: str, request: RehearsalAnswer) -> dict:
    with _rehearsal_context(project_id, slide_id) as (rehearsal, path, project):
        offline = _options(project_id)["offline"] and not project.translate_for_output
        attempt = rehearsal.answer(path, request, offline=offline)
        return {"attempt": rehearsal.public(attempt, project_id=project_id)}


@app.get("/api/projects/{project_id}/rehearsal-summary")
def rehearsal_summary(project_id: str) -> dict:
    """跨页模拟答辩成绩单：练了多少页、哪些没练完、还有哪些可复练的建议。"""
    project = _project(project_id)
    deck = project.deck
    if deck is None:
        raise HTTPException(409, "还没有生成成稿")
    states = []
    for number, slide in enumerate(deck.slides, start=1):
        question_count = len(_slide_questions(project, slide.slide_id))
        attempt = None
        try:
            with _rehearsal_context(project_id, slide.slide_id) as (rehearsal, path, _):
                attempt = rehearsal.current(path)
        except HTTPException:
            attempt = None
        states.append(
            SlideRehearsalState(
                slide_id=slide.slide_id,
                number=number,
                title=slide.title,
                question_count=question_count,
                attempt=attempt,
            )
        )
    return summarize_states(states, language=deck.output_language)


def _vision_qa_job(project_id: str, request: "VisionQARequest", job_id: str) -> None:
    project = _project(project_id)
    deck = project.require_deck()
    receipt = project.require_render()
    if not _model_configured():
        raise ValueError("视觉检查需要配置模型：请设置 LLM_API_KEY 和 LLM_MODEL")
    app.state.jobs.update(project_id, "把截图交给视觉模型检查", "vision_qa")
    chat = ChatClient()
    findings, warnings = measure_agent(
        "vision_qa",
        VisionQA(chat, language=deck.output_language, max_slides=request.max_slides).review,
        deck,
        receipt,
    )
    app.state.jobs.update(project_id, "合并视觉检查结果", "qa")
    merged = merge_findings(project.qa, findings)
    if warnings:
        merged = _with_revision_warnings(merged, warnings)
    updated = project.model_copy(update={"qa": merged, "last_web_job_id": job_id})
    _save(project_id, updated)
    _record_snapshot(updated)


def _table_edit_cells(project: DeckProject, slide: SlideSpec) -> list[dict]:
    if not project.render or not slide.visual or not slide.visual.table_rows:
        return []
    rendered = [page for page in project.render.slides if page.slide_id == slide.slide_id]
    locations = [cell for page in rendered for cell in page.overflowing_table_cells]
    if not locations and any("单行表格内容超出表格区域" in page.errors for page in rendered):
        # Receipts created before table diagnostics stored only the error message.
        deck = project.require_deck()
        layout = FixedTemplateRenderer.layout_for(slide, deck.layouts or academic_layouts())
        pages = FixedTemplateRenderer.table_pages(slide, layout, deck.design)
        locations = [cell for page in pages for cell in page.overflowing_cells]
    rows = slide.visual.table_rows
    return [
        {"row": row, "column": column, "text": rows[row - 1][column - 1]}
        for row, column in sorted({(cell.row, cell.column) for cell in locations})
        if row <= len(rows) and column <= len(rows[row - 1])
    ]


@app.get("/api/projects/{project_id}/evidence/{evidence_id}/image")
async def evidence_image(project_id: str, evidence_id: str) -> FileResponse:
    project = _project(project_id)
    try:
        path = Path(project.require_evidence().get(evidence_id).asset_path or "").resolve()
    except KeyError:
        raise HTTPException(404, "证据图片不存在") from None
    if not path.is_relative_to(_project_dir(project_id).resolve()) or not path.is_file():
        raise HTTPException(404, "证据图片不存在")
    return FileResponse(path)


@app.put("/api/projects/{project_id}/slides/{slide_id}", status_code=202)
async def edit_slide(project_id: str, slide_id: str, edit: SlideEdit) -> dict:
    with _project_lock(project_id):
        if _job_active(app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待结束后再修改")
        project = _project(project_id)
        if _generation_phase(project, _project_dir(project_id)) not in (None, "preview"):
            raise HTTPException(409, "请先继续生成成稿，再修改单页")
        _, before = _slide(project, slide_id)
        if project.render is None:
            raise HTTPException(409, "请先生成答辩成稿")
        if _slide_version(before) != edit.version:
            raise HTTPException(409, "这一页已经改变，请重新打开后再修改")
        try:
            after = edit.apply_to(before)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if before == after:
            raise HTTPException(400, "这一页尚无修改")
        unsupported = unsupported_new_numbers(before, after, project.require_evidence())
        if unsupported:
            raise HTTPException(422, f"本页证据中找不到这些新增数值：{'、'.join(unsupported)}")
        try:
            job = app.state.jobs.start(project_id, "edit_slide", {"slide_id": slide_id, "edit": edit.model_dump(mode="json")})
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


@app.post("/api/projects/{project_id}/outline/language", status_code=202)
async def change_outline_language(project_id: str, request: OutlineLanguageChange) -> dict:
    with _project_lock(project_id):
        if _job_active(app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待后再切换语言。")
        project = _project(project_id)
        _check_outline_language_change(project, request)
        _language_switch_plan(project, _options(project_id), request)
        try:
            job = app.state.jobs.start(project_id, "outline_language", request.model_dump(mode="json"))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


class SlideRegenerate(BaseModel):
    version: str = Field(default="", pattern=r"^([0-9a-f]{64})?$")
    focus: Literal["rewrite", "concise", "evidence", "conclusion"] = "rewrite"
    instruction: str = Field(default="", max_length=200)


class VisionQARequest(BaseModel):
    max_slides: int = Field(default=8, ge=1, le=30)


@app.post("/api/projects/{project_id}/vision-qa", status_code=202)
async def start_vision_qa(project_id: str, request: VisionQARequest | None = None) -> dict:
    with _project_lock(project_id):
        if _job_active(app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待结束后再检查")
        project = _project(project_id)
        if project.deck is None or project.render is None:
            raise HTTPException(409, "请先渲染答辩成稿")
        if not _model_configured():
            raise HTTPException(409, "视觉检查需要配置模型：请设置 LLM_API_KEY 和 LLM_MODEL")
        body = request or VisionQARequest()
        try:
            job = app.state.jobs.start(project_id, "vision_qa", body.model_dump(mode="json"))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


@app.post("/api/projects/{project_id}/slides/{slide_id}/regenerate", status_code=202)
async def regenerate_slide(project_id: str, slide_id: str, body: SlideRegenerate) -> dict:
    with _project_lock(project_id):
        if _job_active(app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待结束后再重写")
        project = _project(project_id)
        if _generation_phase(project, _project_dir(project_id)) not in (None, "preview"):
            raise HTTPException(409, "请先继续生成成稿，再重写单页")
        if project.render is None:
            raise HTTPException(409, "请先生成答辩成稿")
        _, before = _slide(project, slide_id)
        if body.version and _slide_version(before) != body.version:
            raise HTTPException(409, "这一页已经改变，请重新打开后再生成")
        if body.focus not in REGENERATE_FOCUSES:
            raise HTTPException(422, "不支持的改写重点")
        try:
            job = app.state.jobs.start(
                project_id,
                "regenerate_slide",
                {"slide_id": slide_id, "request": body.model_dump(mode="json")},
            )
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


class SlideRestore(BaseModel):
    version: str = Field(pattern=r"^[0-9a-f]{64}$")


@app.post("/api/projects/{project_id}/slides/{slide_id}/restore", status_code=202)
async def restore_slide(project_id: str, slide_id: str, body: SlideRestore) -> dict:
    with _project_lock(project_id):
        if _job_active(app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待结束后再恢复")
        project = _project(project_id)
        if _generation_phase(project, _project_dir(project_id)) not in (None, "preview"):
            raise HTTPException(409, "请先继续生成成稿，再恢复单页")
        _, current = _slide(project, slide_id)
        if _slide_version(current) != body.version:
            raise HTTPException(409, "这一页已经改变，请重新打开后再恢复")
        if project.slide_review_history.get(slide_id) is None:
            raise HTTPException(404, "这一页没有可恢复的历史版本")
        try:
            job = app.state.jobs.start(project_id, "restore_slide",
                                       {"slide_id": slide_id, "version": body.version})
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


@app.post("/api/projects/{project_id}/approve-outline")
async def approve_outline(project_id: str, request: OutlineVersion | None = None) -> dict:
    _project_dir(project_id)
    job = app.state.jobs.get(project_id)
    if _job_active(job):
        raise HTTPException(409, "任务运行中，暂时不能审批")
    project = _project(project_id)
    if project.outline is None:
        raise HTTPException(400, "还没有大纲")
    def apply(current: DeckProject) -> DeckProject:
        if request is not None and _outline_version(current) != request.version:
            raise HTTPException(409, "大纲已更新，请刷新并核对后再批准。")
        return approve_gate(current, OUTLINE_GATE, "web-user")

    updated = ProjectStore(_project_dir(project_id) / "project.json").update(apply)
    _record_snapshot(updated)
    return {"ok": True, "gates": {"outline": "approved"}}


@app.post("/api/projects/{project_id}/generate")
async def generate(project_id: str) -> dict:
    with _project_lock(project_id):
        _project_dir(project_id)
        job = app.state.jobs.get(project_id)
        if _job_active(job):
            raise HTTPException(409, "任务运行中")
        project = _project(project_id)
        if gate_status(project, OUTLINE_GATE) != ApprovalStatus.APPROVED:
            raise HTTPException(400, "请先批准大纲")
        _options(project_id)
        try:
            _project_template_path(project_id)
        except FileNotFoundError as exc:
            raise HTTPException(409, str(exc)) from exc
        try:
            job = app.state.jobs.start(project_id, "generate")
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


class ProjectTemplate(BaseModel):
    template_id: str | None = Field(default=None, max_length=64)


@app.put("/api/projects/{project_id}/template", status_code=202)
async def select_project_template(
    project_id: str, body: ProjectTemplate, request: Request
) -> dict:
    """为项目选择或清除 PPTX 模板；已有渲染时按新模板重新渲染。"""
    with _project_lock(project_id):
        project_dir = _project_dir(project_id)
        if _job_active(app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待结束后再切换模板")
        options_path = project_dir / "options.json"
        if not options_path.is_file():
            raise HTTPException(404, "项目参数不存在")
        options = _read_options(project_id)
        template_id = (body.template_id or "").strip()
        template = _selectable_template(request, template_id) if template_id else None
        if template:
            options["template_id"] = template_id
            options["template_name"] = str(template.get("name") or "")
        else:
            options.pop("template_id", None)
            options.pop("template_name", None)
        write_json_atomic(options_path, options)
        try:
            project = _project(project_id)
        except HTTPException:
            project = None
        job = None
        if project is not None and project.deck is not None and project.render is not None:
            if _generation_phase(project, project_dir) in (None, "preview", "rerender"):
                try:
                    job = app.state.jobs.start(project_id, "rerender")
                except RuntimeError as exc:
                    raise HTTPException(409, str(exc)) from exc
    return {
        "project_id": project_id,
        "template": _project_template_status(project_id),
        "job": job.as_dict() if job else None,
    }


@app.post("/api/projects/{project_id}/approve-export")
async def approve_export(project_id: str) -> dict:
    project_dir = _project_dir(project_id)
    if _job_active(app.state.jobs.get(project_id)):
        raise HTTPException(409, "任务运行中，暂时不能批准导出")
    project = _project(project_id)
    phase = _generation_phase(project, project_dir)
    if phase not in (None, "preview", "rerender"):
        raise HTTPException(409, "请先完成成稿生成，再批准导出")
    if _pptx_path(project_dir, project) is None:
        raise HTTPException(404, "PPTX 不存在")
    if project.qa is None or not project.qa.passed:
        raise HTTPException(400, "QA 尚未通过，不能批准导出")
    if phase == "rerender" or _missing_render_files(project_dir, project):
        raise HTTPException(409, "成稿截图缺失，请重试渲染后再批准导出")
    def apply(current: DeckProject) -> DeckProject:
        approved = approve_gate(current, EXPORT_GATE, "web-user")
        return approved.model_copy(update={"stage": ProjectStage.REVIEWED})

    updated = ProjectStore(project_dir / "project.json").update(apply)
    _record_snapshot(updated)
    return {"ok": True, "gates": {"export": "approved"}}


@app.post("/api/projects/{project_id}/export/pdf")
def export_pdf(project_id: str, request: Request) -> dict:
    """Export the current PPTX to PDF through the injectable PowerPoint service."""
    with _project_lock(project_id):
        project_dir = _project_dir(project_id)
        if _job_active(app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待结束后再导出 PDF")
        project = _project(project_id)
        pptx = _pptx_path(project_dir, project)
        if pptx is None:
            raise HTTPException(404, "PPTX 不存在")
        output = project_dir / "exports" / f"{pptx.stem}.pdf"
        output.parent.mkdir(parents=True, exist_ok=True)
        try:
            exported = Path(_build_pdf_exporter().export(pptx, output)).resolve()
        except (RuntimeError, ValueError, OSError) as exc:
            raise HTTPException(503, f"PDF 导出不可用或失败：{exc}") from exc
        exports_dir = (project_dir / "exports").resolve()
        if not exported.is_file() or not exported.is_relative_to(exports_dir):
            raise HTTPException(503, "PDF 导出失败：没有在项目导出目录生成 PDF")
        exported_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        record = {
            "exported_at": exported_at,
            "file": exported.relative_to(project_dir.resolve()).as_posix(),
            "filename": exported.name,
            "source_pptx": pptx.name,
            "bytes": exported.stat().st_size,
            "exported_by": _require_user(request) or "local",
        }
        write_json_atomic(project_dir / "exports" / "pdf-export.json", record)
    return {
        "project_id": project_id,
        "filename": record["filename"],
        "exported_at": exported_at,
        "bytes": record["bytes"],
        "download_url": f"/api/projects/{project_id}/export/pdf",
    }


@app.get("/api/projects/{project_id}/export/pdf")
def download_pdf(project_id: str) -> FileResponse:
    project_dir = _project_dir(project_id)
    path = _pdf_export_path(project_dir)
    if path is None:
        raise HTTPException(404, "还没有导出 PDF")
    record = _pdf_export_record(project_dir) or {}
    return FileResponse(
        path,
        filename=str(record.get("filename") or path.name),
        media_type="application/pdf",
    )


@app.get("/api/projects/{project_id}/download")
async def download(project_id: str) -> FileResponse:
    project_dir = _project_dir(project_id)
    if _job_active(app.state.jobs.get(project_id)):
        raise HTTPException(409, "任务运行中，暂时不能下载")
    project = _project(project_id)
    path = _pptx_path(project_dir, project)
    if path is None:
        raise HTTPException(404, "PPTX 不存在")
    if not _export_approved(project, project_dir):
        raise HTTPException(403, "PPTX 须通过 QA 并批准导出后才能下载")
    return FileResponse(
        path,
        filename=path.name,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )


@app.get("/api/projects/{project_id}/screenshots/{index}")
async def screenshot(project_id: str, index: int, v: str | None = None) -> FileResponse:
    project = _project(project_id)
    path = _screenshot_path(_project_dir(project_id), project, index)
    if path is None:
        raise HTTPException(404, "截图不存在")
    if v is not None and v != _screenshot_version(path):
        raise HTTPException(410, "截图版本已更新，请刷新成稿")
    return FileResponse(path, media_type="image/png")


@app.get("/api/projects/{project_id}/slides/{slide_id}/history-image")
async def slide_history_image(project_id: str, slide_id: str) -> FileResponse:
    project = _project(project_id)
    history = project.slide_review_history.get(slide_id)
    if history is None or not history.previous_image_path:
        raise HTTPException(404, "没有历史截图")
    path = Path(history.previous_image_path).resolve()
    if not path.is_relative_to(_project_dir(project_id).resolve()) or not path.is_file():
        raise HTTPException(404, "历史截图不存在")
    return FileResponse(path, media_type="image/png")


@app.get("/api/projects/{project_id}/preview")
async def preview(project_id: str) -> FileResponse:
    project_dir = _project_dir(project_id)
    pptx_path = _pptx_path(project_dir, _project(project_id))
    path = _preview_path(project_dir, pptx_path) if pptx_path else None
    if path is None or not path.is_file():
        raise HTTPException(404, "预览尚未生成")
    return FileResponse(path, media_type="image/png")


def main() -> None:
    import uvicorn

    uvicorn.run(
        "paperstage.app.web:app",
        host=os.getenv("PAPERSTAGE_WEB_HOST", "127.0.0.1"),
        port=int(os.getenv("PAPERSTAGE_WEB_PORT", "8765")),
        reload=False,
    )

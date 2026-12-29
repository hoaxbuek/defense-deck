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

from ..llm.env import safe_load_dotenv as load_dotenv
from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..features.outline.director import build_director
from ..features.presets import STYLE_PRESETS, normalize_focus_prompt
from ..features.slide_review.vision_qa import DEFAULT_MAX_SLIDES
from ..features.outline.language_selection import OutlineLanguageChange, evidence_in_language
from ..features.slide_review.examiner import build_examiner
from ..features.slide_review.rehearsal import Rehearsal, RehearsalConflict
from ..features.slide_review.revision import RevisionLoop, build_slide_reviser
from ..features.versioning.snapshots import (
    build_deck_snapshot,
    load_deck_snapshot,
    record_deck_snapshot,
    snapshot_slide,
)
from ..features.writing.image_generator import build_image_generator
from ..features.writing.slide_writer import build_slide_writer
from ..language import OutputLanguage, normalize
from ..llm.chat import ChatClient
from ..domain.models import (
    ApprovalStatus,
    COVER_SLIDE_ID,
    DeckProject,
    EvidenceIndex,
    GenerationPhase,
    IssueSeverity,
    ProjectStage,
    QACategory,
    QAIssue,
    QAReport,
    SlideReceipt,
    SlideSpec,
    THEME_PRESETS,
)
from ..features.slide_review.claims import audit_deck, deck_sha256, merge_claim_audit
from ..features.outline.paper import LocalPaperExtractor
from ..rendering.layouts import academic_layouts
from ..rendering.qa import RenderQA
from ..rendering.pdf_export import PowerPointPDFExporter
from ..rendering.renderer import FixedTemplateRenderer
from ..rendering.screenshots import PowerPointScreenshotExporter
from ..rendering.template import TemplateFillerRenderer
from ..rendering.template_library import TemplateLibrary, TemplateNotFound, library_root_for
from ..workflow.approvals import EXPORT_GATE, OUTLINE_GATE, gate_status, reset_gate
from ..workflow.jobs import JobManager, JobState
from ..workflow.metrics import measure_agent
from ..workflow.store import ProjectStore
from .auth import (
    COOKIE_NAME,
    LoginThrottle,
    OwnerFileError,
    SessionSigner,
    UserDirectory,
    auth_enabled,
    read_owner,
)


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
    load_dotenv()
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
_login_throttle = LoginThrottle()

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
    except (HTTPException, OwnerFileError):
        return False
    return not owner or owner == user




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


def _claim_completer(options: dict):
    if options.get("offline") or not _model_configured():
        return None
    return ChatClient().complete


def _claim_strict() -> bool:
    return os.getenv("PAPERSTAGE_CLAIM_STRICT", "").strip().lower() in {"1", "true", "yes", "on"}


def _run_and_store_claim_audit(project_id: str) -> DeckProject:
    project = _project(project_id)
    deck = project.require_deck()
    evidence = project.require_evidence()
    options = _read_options(project_id)
    complete = _claim_completer(options)
    report = audit_deck(
        deck,
        evidence,
        complete=complete,
        offline=(complete is None),
        strict=_claim_strict(),
    )
    def apply(current: DeckProject) -> DeckProject:
        if current.deck is None or deck_sha256(current.deck) != report.deck_sha256:
            raise HTTPException(409, "审计期间稿件已变化，请重新运行证据审计")
        updated = merge_claim_audit(current, report)
        if not report.passed:
            updated = reset_gate(updated, EXPORT_GATE)
        return updated

    # 在文件锁内基于最新状态合并 QA/claim_audit，避免全量覆盖并发写入的审批或历史字段。
    return ProjectStore(_project_dir(project_id) / "project.json").update(apply)


def _ensure_claim_audit_current(project_id: str, project: DeckProject) -> DeckProject:
    if project.deck is None:
        return project
    digest = deck_sha256(project.deck)
    if project.claim_audit is None or project.claim_audit.deck_sha256 != digest:
        return _run_and_store_claim_audit(project_id)
    return project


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


def _page_titles(project: DeckProject) -> dict[str, str]:
    titles = {slide.slide_id: slide.title for slide in project.deck.slides} if project.deck else {}
    titles.setdefault(COVER_SLIDE_ID, project.paper.title)
    return titles


def _rendered_pages(project_id: str, project_dir: Path, project: DeckProject) -> list[dict]:
    if not project.deck or not project.render:
        return []
    titles = _page_titles(project)
    return [
        {"slide_id": page.slide_id, "title": _page_title(titles[page.slide_id], page),
         "number": index + 1, "part": page.part, "parts": page.parts,
         "cover": page.slide_id == COVER_SLIDE_ID,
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
        options = _read_options(project_id) if project_id else {}
        generate = bool(options.get("generate_images"))
        return TemplateFillerRenderer(
            template,
            screenshot_exporter=exporter,
            image_generator=build_image_generator() if generate else None,
            asset_dir=_project_dir(project_id) / "assets" if project_id else None,
        )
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


def _file_sha256(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _pptx_source_fields(project_dir: Path, pptx: Path) -> dict:
    # source_pptx 仅文件名不足以区分不同 renders/<run_id>/ 下同名 deck.pptx，需同时记录相对路径与内容哈希。
    resolved = pptx.resolve()
    return {
        "source_pptx": resolved.name,
        "source_pptx_relpath": resolved.relative_to(project_dir.resolve()).as_posix(),
        "source_pptx_sha256": _file_sha256(resolved),
    }


def _pdf_export_matches_project(project_dir: Path, project: DeckProject, record: dict | None) -> bool:
    if not record or project.render is None:
        return False
    pptx = _pptx_path(project_dir, project)
    if pptx is None:
        return False
    if record.get("source_pptx") != pptx.name:
        return False
    relative = pptx.relative_to(project_dir.resolve()).as_posix()
    if record.get("source_pptx_relpath") != relative:
        return False
    expected_hash = str(record.get("source_pptx_sha256") or "")
    return bool(expected_hash) and _file_sha256(pptx) == expected_hash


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
    director = build_director(
        offline=offline,
        language=language,
        style=options.get("style", "academic"),
        focus_prompt=options.get("focus_prompt") or None,
    )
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
    style: str = "academic",
    theme: str = "academic",
    focus_prompt: str = "",
) -> dict:
    if not 60 <= duration_seconds <= 3600:
        raise HTTPException(400, "目标时长必须在 60-3600 秒之间")
    if not 1 <= writer_workers <= 8:
        raise HTTPException(400, "并行 Writer 数量必须在 1-8 之间")
    if not 0 <= revision_rounds <= 3:
        raise HTTPException(400, "修订轮数必须在 0-3 之间")
    if writer_mode not in {"specialist", "unified"}:
        raise HTTPException(400, "writer_mode 不合法")
    chosen_style = str(style or "academic").strip().lower()
    if chosen_style not in STYLE_PRESETS:
        raise HTTPException(400, f"style 不合法（可选：{', '.join(sorted(STYLE_PRESETS))}）")
    chosen_theme = str(theme or "academic").strip().lower()
    if chosen_theme not in THEME_PRESETS:
        raise HTTPException(400, f"theme 不合法（可选：{', '.join(sorted(THEME_PRESETS))}）")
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
        "style": chosen_style,
        "theme": chosen_theme,
        "focus_prompt": normalize_focus_prompt(focus_prompt),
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


















class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)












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


MAX_SSE_STREAMS = 20
_sse_streams = 0
_sse_lock = Lock()


def _acquire_stream() -> bool:
    global _sse_streams
    with _sse_lock:
        if _sse_streams >= MAX_SSE_STREAMS:
            return False
        _sse_streams += 1
    return True


def _release_stream() -> None:
    global _sse_streams
    with _sse_lock:
        _sse_streams = max(0, _sse_streams - 1)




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


def _render_batch_of(path: Path, base: Path) -> Path | None:
    """返回某个渲染文件所属的顶层 renders/<batch> 目录。"""
    resolved = path.resolve()
    base = base.resolve()
    for parent in resolved.parents:
        if parent.parent == base:
            return parent
    return None


def _protected_render_batches(project: DeckProject | None, base: Path) -> set[Path]:
    """当前版本和单页修改历史引用的截图所在批次不能删。"""
    protected: set[Path] = set()
    if project is None:
        return protected
    paths = []
    if project.render is not None:
        paths.append(Path(project.render.pptx_path))
    paths.extend(
        Path(history.previous_image_path)
        for history in project.slide_review_history.values()
        if history.previous_image_path
    )
    for path in paths:
        batch = _render_batch_of(path, base)
        if batch is not None:
            protected.add(batch)
    return protected


def _keep_renders() -> int | None:
    """保留最近多少个渲染批次；PAPERSTAGE_KEEP_RENDERS 设为 0 或负数表示不清理。"""
    raw = os.getenv("PAPERSTAGE_KEEP_RENDERS", "").strip()
    if not raw:
        return 5
    try:
        value = int(raw)
    except ValueError:
        return 5
    return value if value > 0 else None


def prune_render_runs(project_dir: Path, project: DeckProject | None) -> list[str]:
    """删除超出保留数的旧渲染批次，返回被删掉的批次名。"""
    keep = _keep_renders()
    base = project_dir / "renders"
    if keep is None or not base.is_dir():
        return []
    batches = []
    for batch in base.iterdir():
        if not batch.is_dir() or not re.fullmatch(_RENDER_BATCH, batch.name):
            continue
        try:
            batches.append((batch.stat().st_mtime, batch))
        except OSError:
            continue
    batches.sort(key=lambda item: item[0], reverse=True)
    protected = _protected_render_batches(project, base)
    removed = []
    for index, (_mtime, batch) in enumerate(batches):
        if index < keep or batch.resolve() in protected:
            continue
        shutil.rmtree(batch, ignore_errors=True)
        removed.append(batch.name)
    return removed


def _prune_renders(project_id: str, project: DeckProject) -> None:
    try:
        removed = prune_render_runs(_project_dir(project_id), project)
    except OSError as exc:  # pragma: no cover - 清理失败不影响成稿
        logging.getLogger(__name__).warning("清理旧渲染版本失败：%s", exc)
        return
    if removed:
        logging.getLogger(__name__).info("已清理 %d 个旧渲染版本：%s", len(removed), "、".join(removed))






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








class SlideRegenerate(BaseModel):
    version: str = Field(default="", pattern=r"^([0-9a-f]{64})?$")
    focus: Literal["rewrite", "concise", "evidence", "conclusion"] = "rewrite"
    instruction: str = Field(default="", max_length=200)


class VisionQARequest(BaseModel):
    max_slides: int = Field(default=DEFAULT_MAX_SLIDES, ge=1, le=30)








class SlideRestore(BaseModel):
    version: str = Field(pattern=r"^[0-9a-f]{64}$")








class ProjectTemplate(BaseModel):
    template_id: str | None = Field(default=None, max_length=64)








class ApproveExportRequest(BaseModel):
    acknowledge_unverified: bool = False


def _unverified_claims(project: DeckProject) -> int:
    report = project.claim_audit
    if report is None:
        return 0
    return sum(1 for item in report.claims if item.verdict == "unverified")
















def main() -> None:
    import uvicorn

    load_dotenv()
    host = os.getenv("PAPERSTAGE_WEB_HOST", "127.0.0.1")
    if not auth_enabled() and host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit(
            f"拒绝在 {host} 上以无认证模式启动：设置 PAPERSTAGE_AUTH=1 并配置 "
            "PAPERSTAGE_USERS，或把 PAPERSTAGE_WEB_HOST 改回 127.0.0.1。"
        )
    uvicorn.run(
        "paperstage.app.web:app",
        host=host,
        port=int(os.getenv("PAPERSTAGE_WEB_PORT", "8765")),
        reload=False,
    )


# 任务处理器在 web_jobs.py；这里重新导出，保持 paperstage.app.web 的命名空间不变。
from .web_jobs import (  # noqa: E402
    _outline_language_job,
    _execute_job,
    _outline_job,
    _write_deck,
    _generate_job,
    _commit_slide_change,
    _edit_slide_job,
    _regenerate_slide_job,
    _restore_slide_job,
    _finish_edit_preview,
    _rerender_job,
    _make_contact_sheet,
    _vision_qa_job,
)


# 路由在 web_routes.py；这里重新导出，保持 paperstage.app.web 的命名空间不变。
from .web_routes import (  # noqa: E402
    _auth_middleware,
    index,
    health,
    list_templates,
    upload_template,
    template_detail,
    delete_template,
    create_project,
    create_projects_batch,
    login,
    logout,
    session,
    list_projects,
    delete_project,
    project_events,
    list_renders,
    render_screenshot,
    project_timeline,
    version_diff,
    project_status,
    handout,
    presenter_pages,
    slide_review,
    project_comments,
    create_comment,
    reply_comment,
    resolve_comment,
    remove_comment,
    get_rehearsal,
    start_rehearsal,
    answer_rehearsal,
    rehearsal_summary,
    evidence_image,
    edit_slide,
    change_outline_language,
    cancel_job,
    start_vision_qa,
    regenerate_slide,
    restore_slide,
    approve_outline,
    generate,
    select_project_template,
    get_claim_audit,
    run_claim_audit,
    approve_export,
    export_pdf,
    download_pdf,
    download,
    screenshot,
    slide_history_image,
    preview,
)

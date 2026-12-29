"""网页工作台的 HTTP 路由：模板、项目、任务、单页复核、评论、模拟答辩和导出。

被测试 patch 的名字（app、PROJECTS_ROOT、project_status 等）通过 web 模块对象访问，
保证 monkeypatch 仍然生效。
"""

import asyncio, json, os, re, shutil
from ..domain.models import ApprovalStatus, DeckProject, ProjectStage
from ..features.collaboration.comments import CommentError, CommentNotFound, add_comment, add_reply, delete_comment, list_comments, set_comment_resolved
from ..features.outline.language_selection import OutlineLanguageChange, OutlineVersion
from ..features.slide_review.checks import SlideEdit, unsupported_new_numbers
from ..features.slide_review.claims import deck_sha256
from ..features.slide_review.pacing import pacing_report
from ..features.slide_review.rehearsal import RehearsalAnswer, SlideRehearsalState, StartRehearsal, summarize_states
from ..features.slide_review.result_evidence import result_evidence_links
from ..features.slide_review.revision import REGENERATE_FOCUSES
from ..features.versioning.diff import diff_screenshots, diff_snapshots
from ..features.versioning.snapshots import build_deck_snapshot
from ..features.versioning.timeline import build_timeline
from ..rendering.handout import handout_filename, handout_html, handout_markdown
from ..rendering.template_library import TemplateError, TemplateNotFound, TemplateTooLarge
from ..workflow.approvals import EXPORT_GATE, OUTLINE_GATE, approve_gate, gate_status
from ..workflow.store import ProjectStore, write_json_atomic
from .auth import COOKIE_NAME, OwnerFileError, SESSION_TTL_SECONDS, auth_enabled, read_owner, write_owner
from datetime import datetime, timezone
from fastapi import File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pathlib import Path
from urllib.parse import quote

from . import web
from .web import (
    ApproveExportRequest,
    CommentCreate,
    CommentReply,
    CommentResolve,
    LoginRequest,
    MAX_BATCH_FILES,
    ProjectTemplate,
    SlideRegenerate,
    SlideRestore,
    VisionQARequest,
    WEB_DIR,
    _AUTH_OPEN_PATHS,
    _PROJECT_PATH,
    _RENDER_BATCH,
    _RENDER_ROUND,
    _accessible_template,
    _acquire_stream,
    _attach_template,
    _build_pdf_exporter,
    _check_outline_language_change,
    _comment_author,
    _ensure_claim_audit_current,
    _export_approved,
    _generation_phase,
    _get_signer,
    _history_snapshot,
    _language_switch_plan,
    _missing_render_files,
    _new_project_dir,
    _options,
    _outline_language_status,
    _outline_version,
    _page_titles,
    _paper_suffix,
    _parse_project_options,
    _pdf_export_matches_project,
    _pdf_export_path,
    _pdf_export_record,
    _pptx_path,
    _pptx_source_fields,
    _preview_path,
    _project,
    _project_dir,
    _project_lock,
    _project_template_path,
    _project_template_status,
    _read_options,
    _record_snapshot,
    _rehearsal_context,
    _release_stream,
    _render_run_directory,
    _render_runs,
    _rendered_pages,
    _require_user,
    _run_and_store_claim_audit,
    _run_by_id,
    _run_document,
    _screenshot_path,
    _screenshot_version,
    _selectable_template,
    _session_user,
    _slide,
    _slide_evidence_ids,
    _slide_questions,
    _slide_version,
    _state_mtime,
    _status_fingerprint,
    _store_paper,
    _stream_allowed,
    _table_edit_cells,
    _template_library,
    _template_owner_allowed,
    _unverified_claims,
    _user_directory,
    _version_screenshots,
)


@web.app.middleware("http")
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
        try:
            owner = read_owner(directory)
        except OwnerFileError:
            return JSONResponse({"detail": "项目归属信息异常，已拒绝访问"}, status_code=403)
        if owner and owner != user:
            return JSONResponse({"detail": "没有访问这个项目的权限"}, status_code=403)
    return await call_next(request)


@web.app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@web.app.get("/api/health")
async def health() -> dict:
    return {"ok": True}


@web.app.get("/api/templates")
def list_templates(request: Request) -> dict:
    user = _require_user(request)
    templates = [
        meta for meta in _template_library().list()
        if _template_owner_allowed(meta, user)
    ]
    return {"templates": templates, "total": len(templates)}


@web.app.post("/api/templates", status_code=201)
async def upload_template(request: Request, template: UploadFile = File(...)) -> dict:
    data = bytearray()
    while chunk := await template.read(1024 * 1024):
        data.extend(chunk)
        if len(data) > web.MAX_TEMPLATE_BYTES:
            raise HTTPException(413, f"模板文件不能超过 {web.MAX_TEMPLATE_BYTES // (1024 * 1024)} MB")
    try:
        meta = await run_in_threadpool(
            _template_library().add,
            template.filename,
            bytes(data),
            owner=_require_user(request),
            max_bytes=web.MAX_TEMPLATE_BYTES,
        )
    except TemplateTooLarge as exc:
        raise HTTPException(413, str(exc)) from exc
    except TemplateError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"template": meta}


@web.app.get("/api/templates/{template_id}")
def template_detail(template_id: str, request: Request) -> dict:
    meta = _accessible_template(template_id, request)
    meta = {**meta, "template_id": template_id}
    return {"template": meta}


@web.app.delete("/api/templates/{template_id}")
def delete_template(template_id: str, request: Request) -> dict:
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


@web.app.post("/api/projects")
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
    style: str = Form("academic"),
    theme: str = Form("academic"),
    focus_prompt: str = Form(""),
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
        style=style,
        theme=theme,
        focus_prompt=focus_prompt,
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
            job = web.app.state.jobs.start(project_id, "outline")
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    except BaseException:
        shutil.rmtree(project_dir, ignore_errors=True)
        raise
    return {"project_id": project_id, "job": job.as_dict()}


@web.app.post("/api/projects/batch")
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
    style: str = Form("academic"),
    theme: str = Form("academic"),
    focus_prompt: str = Form(""),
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
        style=style,
        theme=theme,
        focus_prompt=focus_prompt,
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
            job = web.app.state.jobs.start(project_id, "outline")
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


@web.app.post("/api/login")
def login(body: LoginRequest, response: Response) -> dict:
    if not auth_enabled():
        return {"auth": False, "user": None}
    retry_after = web._login_throttle.retry_after(body.username)
    if retry_after > 0:
        raise HTTPException(
            429, f"登录失败次数过多，请 {int(retry_after) + 1} 秒后再试"
        )
    user = _user_directory().authenticate(body.username, body.password)
    if user is None:
        web._login_throttle.record_failure(body.username)
        raise HTTPException(401, "用户名或口令不正确")
    web._login_throttle.reset(body.username)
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


@web.app.post("/api/logout")
def logout(request: Request, response: Response) -> dict:
    if auth_enabled():
        _get_signer().revoke(request.cookies.get(COOKIE_NAME))
    response.delete_cookie(COOKIE_NAME)
    return {"auth": auth_enabled(), "user": None}


@web.app.get("/api/session")
def session(request: Request) -> dict:
    enabled = auth_enabled()
    user = _session_user(request) if enabled else None
    return {
        "auth": enabled,
        "user": user,
        "users": _user_directory().names() if enabled and user else [],
    }


@web.app.get("/api/projects")
def list_projects(request: Request, limit: int = 60) -> dict:
    """最近项目列表：按 project.json 的修改时间倒序。

    先按修改时间排序、只加载前 limit 个项目的状态文件，避免项目多了之后
    每次列表都要把全部 project.json 读一遍。
    """
    limit = max(1, min(int(limit), 200))
    user = _require_user(request)
    candidates: list[tuple[float, Path]] = []
    for directory in web.PROJECTS_ROOT.iterdir():
        if not directory.is_dir() or not re.fullmatch(r"[0-9a-f]{12}", directory.name):
            continue
        if auth_enabled():
            try:
                owner = read_owner(directory)
            except OwnerFileError:
                continue
            if owner and owner != user:
                continue
        state_path = directory / "project.json"
        try:
            updated = (state_path if state_path.is_file() else directory).stat().st_mtime
        except OSError:
            continue
        candidates.append((updated, directory))
    candidates.sort(key=lambda item: item[0], reverse=True)

    items = []
    for updated, directory in candidates[:limit]:
        state_path = directory / "project.json"
        project = None
        try:
            project = ProjectStore(state_path).load()
        except (ValueError, OSError):
            project = None
        job = web.app.state.jobs.get(directory.name)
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
                "running": web._job_active(job),
                "updated_at": datetime.fromtimestamp(updated, tz=timezone.utc).isoformat(),
                "updated_ts": updated,
            }
        )
    return {"projects": items, "total": len(candidates)}


@web.app.delete("/api/projects/{project_id}")
def delete_project(project_id: str) -> dict:
    """删除整个项目目录。有任务在排队或执行时拒绝，避免删到一半。"""
    if not re.fullmatch(r"[0-9a-f]{12}", project_id):
        raise HTTPException(404, "项目不存在")
    with _project_lock(project_id):
        directory = _project_dir(project_id)
        if web._job_active(web.app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待结束后再删除")
        if not web.app.state.jobs.forget(project_id):
            raise HTTPException(409, "任务运行中，请等待结束后再删除")
        try:
            shutil.rmtree(directory)
        except OSError as exc:
            raise HTTPException(500, f"删除失败：{exc}") from exc
    return {"project_id": project_id, "deleted": True}


@web.app.get("/api/projects/{project_id}/events")
async def project_events(
    project_id: str, once: int = 0, interval: float = 1.0, request: Request = None
) -> StreamingResponse:
    """SSE 状态流：状态变化时推送一次全量状态，空闲时发心跳注释。

    `once` 限制最多推送几次后关闭（测试和一次性客户端用）；`interval` 是轮询间隔。
    """
    _project_dir(project_id)
    delay = max(0.2, min(float(interval), 10.0))
    if not _acquire_stream():
        raise HTTPException(429, "同时打开的状态流过多，请稍后重试")

    async def stream():
        last = ""
        sent = 0
        idle = 0
        try:
            while True:
                if not _stream_allowed(request, project_id):
                    yield "event: unauthorized\ndata: {}\n\n"
                    return
                try:
                    data = await asyncio.to_thread(web.project_status, project_id)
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
        finally:
            _release_stream()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@web.app.get("/api/projects/{project_id}/renders")
def list_renders(project_id: str) -> dict:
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


@web.app.get("/api/projects/{project_id}/renders/{run_id}/screenshots/{index}")
def render_screenshot(project_id: str, run_id: str, index: int) -> FileResponse:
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


@web.app.get("/api/projects/{project_id}/timeline")
def project_timeline(project_id: str) -> dict:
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


@web.app.get("/api/projects/{project_id}/diff")
def version_diff(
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


@web.app.get("/api/projects/{project_id}")
def project_status(project_id: str) -> dict:
    project_dir = _project_dir(project_id)
    job = web.app.state.jobs.get(project_id)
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
    pdf_current = (
        pdf_path is not None
        and _pdf_export_matches_project(project_dir, project, _pdf_export_record(project_dir))
    )
    export_approved = _export_approved(project, project_dir)
    export_status = gate_status(project, EXPORT_GATE)
    if export_status == ApprovalStatus.APPROVED and not export_approved:
        export_status = ApprovalStatus.PENDING
    can_download = pptx_path is not None and export_approved and not web._job_active(job)
    pages = _rendered_pages(project_id, project_dir, project) if pptx_path else []
    titles = _page_titles(project)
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
            "model_configured": web._model_configured(),
            "pacing": (
                pacing_report(project.deck, project.outline) if project.deck is not None else None
            ),
            "resume_phase": phase if not web._job_active(job) else None,
            "can_resume_writing": (
                outline is not None
                and not web._job_active(job)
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
            "claim_audit": project.claim_audit.summary() if project.claim_audit else None,
            "screenshots": [page["screenshot_url"] for page in pages if page["screenshot_url"]],
            "pptx_url": f"/api/projects/{project_id}/download" if can_download else None,
            "pdf_url": f"/api/projects/{project_id}/export/pdf" if pdf_current and export_approved else None,
            "preview_url": (
                f"/api/projects/{project_id}/preview"
                if pptx_path and _preview_path(project_dir, pptx_path).is_file()
                else None
            ),
        }
    )
    return result


@web.app.get("/api/projects/{project_id}/handout")
def handout(project_id: str, format: str = "md") -> Response:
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


@web.app.get("/api/projects/{project_id}/presenter")
def presenter_pages(project_id: str) -> dict:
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
        if spec is None and not page["cover"]:
            continue
        pages.append(
            {
                "number": page["number"],
                "slide_id": page["slide_id"],
                "part": page["part"],
                "parts": page["parts"],
                "title": page["title"],
                "notes": spec.speaker_notes if spec else "",
                "key_message": spec.key_message if spec else "",
                "bullets": list(spec.bullets) if spec else [],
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


@web.app.get("/api/projects/{project_id}/slides/{slide_id}")
def slide_review(project_id: str, slide_id: str) -> dict:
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


@web.app.get("/api/projects/{project_id}/comments")
def project_comments(project_id: str, slide_id: str | None = None) -> dict:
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


@web.app.post("/api/projects/{project_id}/comments", status_code=201)
def create_comment(project_id: str, body: CommentCreate, request: Request) -> dict:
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


@web.app.post("/api/projects/{project_id}/comments/{comment_id}/replies", status_code=201)
def reply_comment(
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


@web.app.post("/api/projects/{project_id}/comments/{comment_id}/resolve")
def resolve_comment(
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


@web.app.delete("/api/projects/{project_id}/comments/{comment_id}")
def remove_comment(project_id: str, comment_id: str) -> dict:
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


@web.app.get("/api/projects/{project_id}/slides/{slide_id}/rehearsal")
def get_rehearsal(project_id: str, slide_id: str) -> dict:
    with _rehearsal_context(project_id, slide_id) as (rehearsal, path, _):
        return {"attempt": rehearsal.public(rehearsal.current(path), project_id=project_id),
                "version": rehearsal.version, "language": rehearsal.language}


@web.app.post("/api/projects/{project_id}/slides/{slide_id}/rehearsal")
def start_rehearsal(project_id: str, slide_id: str, request: StartRehearsal) -> dict:
    with _rehearsal_context(project_id, slide_id) as (rehearsal, path, _):
        return {"attempt": rehearsal.public(rehearsal.start(path, request), project_id=project_id)}


@web.app.post("/api/projects/{project_id}/slides/{slide_id}/rehearsal/answer")
def answer_rehearsal(project_id: str, slide_id: str, request: RehearsalAnswer) -> dict:
    with _rehearsal_context(project_id, slide_id) as (rehearsal, path, project):
        offline = _options(project_id)["offline"] and not project.translate_for_output
        attempt = rehearsal.answer(path, request, offline=offline)
        return {"attempt": rehearsal.public(attempt, project_id=project_id)}


@web.app.get("/api/projects/{project_id}/rehearsal-summary")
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


@web.app.get("/api/projects/{project_id}/evidence/{evidence_id}/image")
def evidence_image(project_id: str, evidence_id: str) -> FileResponse:
    project = _project(project_id)
    try:
        path = Path(project.require_evidence().get(evidence_id).asset_path or "").resolve()
    except KeyError:
        raise HTTPException(404, "证据图片不存在") from None
    if not path.is_relative_to(_project_dir(project_id).resolve()) or not path.is_file():
        raise HTTPException(404, "证据图片不存在")
    return FileResponse(path)


@web.app.put("/api/projects/{project_id}/slides/{slide_id}", status_code=202)
def edit_slide(project_id: str, slide_id: str, edit: SlideEdit) -> dict:
    with _project_lock(project_id):
        if web._job_active(web.app.state.jobs.get(project_id)):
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
            job = web.app.state.jobs.start(project_id, "edit_slide", {"slide_id": slide_id, "edit": edit.model_dump(mode="json")})
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


@web.app.post("/api/projects/{project_id}/outline/language", status_code=202)
def change_outline_language(project_id: str, request: OutlineLanguageChange) -> dict:
    with _project_lock(project_id):
        if web._job_active(web.app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待后再切换语言。")
        project = _project(project_id)
        _check_outline_language_change(project, request)
        _language_switch_plan(project, _options(project_id), request)
        try:
            job = web.app.state.jobs.start(project_id, "outline_language", request.model_dump(mode="json"))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


@web.app.post("/api/projects/{project_id}/cancel")
def cancel_job(project_id: str) -> dict:
    """取消排队或执行中的任务；已完成的阶段保留，之后可以继续生成。"""
    with _project_lock(project_id):
        _project_dir(project_id)
        job = web.app.state.jobs.get(project_id)
        if job is None:
            raise HTTPException(404, "没有可取消的任务")
        if not web._job_active(job):
            raise HTTPException(409, "任务已经结束，无法取消")
        cancelled = web.app.state.jobs.cancel(project_id)
    return {
        "project_id": project_id,
        "cancelled": cancelled,
        "job": web.app.state.jobs.get(project_id).as_dict(),
    }


@web.app.post("/api/projects/{project_id}/vision-qa", status_code=202)
def start_vision_qa(project_id: str, request: VisionQARequest | None = None) -> dict:
    with _project_lock(project_id):
        if web._job_active(web.app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待结束后再检查")
        project = _project(project_id)
        if project.deck is None or project.render is None:
            raise HTTPException(409, "请先渲染答辩成稿")
        if not web._model_configured():
            raise HTTPException(409, "视觉检查需要配置模型：请设置 LLM_API_KEY 和 LLM_MODEL")
        body = request or VisionQARequest()
        try:
            job = web.app.state.jobs.start(project_id, "vision_qa", body.model_dump(mode="json"))
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


@web.app.post("/api/projects/{project_id}/slides/{slide_id}/regenerate", status_code=202)
def regenerate_slide(project_id: str, slide_id: str, body: SlideRegenerate) -> dict:
    with _project_lock(project_id):
        if web._job_active(web.app.state.jobs.get(project_id)):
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
            job = web.app.state.jobs.start(
                project_id,
                "regenerate_slide",
                {"slide_id": slide_id, "request": body.model_dump(mode="json")},
            )
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


@web.app.post("/api/projects/{project_id}/slides/{slide_id}/restore", status_code=202)
def restore_slide(project_id: str, slide_id: str, body: SlideRestore) -> dict:
    with _project_lock(project_id):
        if web._job_active(web.app.state.jobs.get(project_id)):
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
            job = web.app.state.jobs.start(project_id, "restore_slide",
                                       {"slide_id": slide_id, "version": body.version})
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


@web.app.post("/api/projects/{project_id}/approve-outline")
def approve_outline(project_id: str, request: OutlineVersion | None = None) -> dict:
    with _project_lock(project_id):
        project_dir = _project_dir(project_id)
        job = web.app.state.jobs.get(project_id)
        if web._job_active(job):
            raise HTTPException(409, "任务运行中，暂时不能审批")
        project = _project(project_id)
        if project.outline is None:
            raise HTTPException(400, "还没有大纲")

        def apply(current: DeckProject) -> DeckProject:
            if current.outline is None:
                raise HTTPException(400, "还没有大纲")
            if request is not None and _outline_version(current) != request.version:
                raise HTTPException(409, "大纲已更新，请刷新并核对后再批准。")
            return approve_gate(current, OUTLINE_GATE, "web-user")

        updated = ProjectStore(project_dir / "project.json").update(apply)
        _record_snapshot(updated)
    return {"ok": True, "gates": {"outline": "approved"}}


@web.app.post("/api/projects/{project_id}/generate")
def generate(project_id: str) -> dict:
    with _project_lock(project_id):
        _project_dir(project_id)
        job = web.app.state.jobs.get(project_id)
        if web._job_active(job):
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
            job = web.app.state.jobs.start(project_id, "generate")
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
    return {"job": job.as_dict()}


@web.app.put("/api/projects/{project_id}/template", status_code=202)
def select_project_template(
    project_id: str, body: ProjectTemplate, request: Request
) -> dict:
    """为项目选择或清除 PPTX 模板；已有渲染时按新模板重新渲染。"""
    with _project_lock(project_id):
        project_dir = _project_dir(project_id)
        if web._job_active(web.app.state.jobs.get(project_id)):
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
                    job = web.app.state.jobs.start(project_id, "rerender")
                except RuntimeError as exc:
                    raise HTTPException(409, str(exc)) from exc
    return {
        "project_id": project_id,
        "template": _project_template_status(project_id),
        "job": job.as_dict() if job else None,
    }


@web.app.get("/api/projects/{project_id}/claim-audit")
def get_claim_audit(project_id: str) -> dict:
    project = _project(project_id)
    report = project.claim_audit
    current = bool(
        report and project.deck and report.deck_sha256 == deck_sha256(project.deck)
    )
    return {
        "summary": report.summary() if report else None,
        "stale": bool(report and not current),
        "claims": [item.model_dump(mode="json") for item in report.claims] if report else [],
    }


def _run_claim_audit_guarded(project_id: str) -> DeckProject:
    # 在 run_in_threadpool 工作线程内持有并释放 _project_lock，避免跨 await 持有线程锁。
    with _project_lock(project_id):
        if web._job_active(web.app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，暂时不能执行证据审计")
        project = _project(project_id)
        if project.deck is None:
            raise HTTPException(404, "PPT 单页尚未生成")
        return _run_and_store_claim_audit(project_id)


@web.app.post("/api/projects/{project_id}/claim-audit")
async def run_claim_audit(project_id: str) -> dict:
    # run_in_threadpool 经 anyio 复制 ContextVar（含写栅栏），锁与文件自旋均不在事件循环内执行。
    updated = await run_in_threadpool(_run_claim_audit_guarded, project_id)
    report = updated.claim_audit
    return {
        "summary": report.summary(),
        "stale": False,
        "claims": [item.model_dump(mode="json") for item in report.claims],
        "qa_blocking": len(updated.qa.blocking) if updated.qa else 0,
    }


@web.app.post("/api/projects/{project_id}/approve-export")
def approve_export(project_id: str, body: ApproveExportRequest | None = None) -> dict:
    with _project_lock(project_id):
        project_dir = _project_dir(project_id)
        if web._job_active(web.app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，暂时不能批准导出")
        project = _project(project_id)
        phase = _generation_phase(project, project_dir)
        if phase not in (None, "preview", "rerender"):
            raise HTTPException(409, "请先完成成稿生成，再批准导出")
        if _pptx_path(project_dir, project) is None:
            raise HTTPException(404, "PPTX 不存在")
        if project.deck is not None:
            project = _ensure_claim_audit_current(project_id, project)
        if project.qa is None or not project.qa.passed:
            raise HTTPException(400, "QA 或证据审计尚未通过，不能批准导出")
        if phase == "rerender" or _missing_render_files(project_dir, project):
            raise HTTPException(409, "成稿截图缺失，请重试渲染后再批准导出")

        def apply(current: DeckProject) -> DeckProject:
            # 在文件锁内基于最新状态复核，避免批准一个刚被并发改坏或改稿的 QA。
            if current.qa is None or not current.qa.passed:
                raise HTTPException(400, "QA 或证据审计尚未通过，不能批准导出")
            if current.deck is not None and (
                current.claim_audit is None
                or current.claim_audit.deck_sha256 != deck_sha256(current.deck)
            ):
                raise HTTPException(409, "稿件已变化，请重新运行证据审计后再批准导出")
            unverified = _unverified_claims(current)
            if unverified and not (body and body.acknowledge_unverified):
                raise HTTPException(
                    428,
                    f"有 {unverified} 条论断只做了数值核查、未做语义核验。"
                    "请配置模型重跑证据审计，或确认已人工核对后重新提交。",
                )
            note = f"已人工确认 {unverified} 条论断未做语义核验" if unverified else ""
            approved = approve_gate(current, EXPORT_GATE, "web-user", note=note)
            return approved.model_copy(update={"stage": ProjectStage.REVIEWED})

        updated = ProjectStore(project_dir / "project.json").update(apply)
        _record_snapshot(updated)
    return {"ok": True, "gates": {"export": "approved"}}


@web.app.post("/api/projects/{project_id}/export/pdf")
def export_pdf(project_id: str, request: Request) -> dict:
    """Export the current PPTX to PDF through the injectable PowerPoint service."""
    with _project_lock(project_id):
        project_dir = _project_dir(project_id)
        if web._job_active(web.app.state.jobs.get(project_id)):
            raise HTTPException(409, "任务运行中，请等待结束后再导出 PDF")
        project = _project(project_id)
        pptx = _pptx_path(project_dir, project)
        if pptx is None:
            raise HTTPException(404, "PPTX 不存在")
        if not _export_approved(project, project_dir):
            raise HTTPException(403, "PDF 须通过 QA 并批准导出后才能导出")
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
            **_pptx_source_fields(project_dir, pptx),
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


@web.app.get("/api/projects/{project_id}/export/pdf")
def download_pdf(project_id: str) -> FileResponse:
    project_dir = _project_dir(project_id)
    path = _pdf_export_path(project_dir)
    if path is None:
        raise HTTPException(404, "还没有导出 PDF")
    project = _project(project_id)
    if not _export_approved(project, project_dir):
        raise HTTPException(403, "PDF 须通过 QA 并批准导出后才能下载")
    record = _pdf_export_record(project_dir)
    if not _pdf_export_matches_project(project_dir, project, record):
        raise HTTPException(409, "PPTX 已更新，请重新导出 PDF")
    return FileResponse(
        path,
        filename=str((record or {}).get("filename") or path.name),
        media_type="application/pdf",
    )


@web.app.get("/api/projects/{project_id}/download")
def download(project_id: str) -> FileResponse:
    project_dir = _project_dir(project_id)
    if web._job_active(web.app.state.jobs.get(project_id)):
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


@web.app.get("/api/projects/{project_id}/screenshots/{index}")
def screenshot(project_id: str, index: int, v: str | None = None) -> FileResponse:
    project = _project(project_id)
    path = _screenshot_path(_project_dir(project_id), project, index)
    if path is None:
        raise HTTPException(404, "截图不存在")
    if v is not None and v != _screenshot_version(path):
        raise HTTPException(410, "截图版本已更新，请刷新成稿")
    return FileResponse(path, media_type="image/png")


@web.app.get("/api/projects/{project_id}/slides/{slide_id}/history-image")
def slide_history_image(project_id: str, slide_id: str) -> FileResponse:
    project = _project(project_id)
    history = project.slide_review_history.get(slide_id)
    if history is None or not history.previous_image_path:
        raise HTTPException(404, "没有历史截图")
    path = Path(history.previous_image_path).resolve()
    if not path.is_relative_to(_project_dir(project_id).resolve()) or not path.is_file():
        raise HTTPException(404, "历史截图不存在")
    return FileResponse(path, media_type="image/png")


@web.app.get("/api/projects/{project_id}/preview")
def preview(project_id: str) -> FileResponse:
    project_dir = _project_dir(project_id)
    pptx_path = _pptx_path(project_dir, _project(project_id))
    path = _preview_path(project_dir, pptx_path) if pptx_path else None
    if path is None or not path.is_file():
        raise HTTPException(404, "预览尚未生成")
    return FileResponse(path, media_type="image/png")


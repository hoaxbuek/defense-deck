"""网页工作台的任务处理器：按任务类型驱动抽取、大纲、写作、渲染、质检和修订。

任务由 workflow/jobs.py 的工作线程调用。被测试 patch 的名字（app、RenderQA、build_* 等）
通过 web 模块对象访问，保证 monkeypatch 仍然生效。
"""

import logging
import os
import uuid
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ..domain.models import (
    DeckProject,
    DeckSpec,
    DesignTokens,
    GenerationPhase,
    ProjectStage,
    SlideReviewHistory,
)
from ..features.outline.language_selection import OutlineLanguageChange
from ..features.outline.paper import LocalPaperExtractor
from ..features.slide_review.checks import SlideEdit, rewrite_number_issues
from ..features.slide_review.quality import build_slide_judge
from ..features.slide_review.revision import RevisionLoop, build_regenerate_request
from ..features.slide_review.vision_qa import VisionQA, merge_findings
from ..features.versioning.snapshots import now_iso, record_spec_snapshot
from ..features.writing.slide_writer import writing_slides
from ..features.writing.table_reader import TableReader, transcribe_tables
from ..language import normalize
from ..rendering.layouts import academic_layouts
from ..workflow.approvals import EXPORT_GATE, OUTLINE_GATE, default_gates, reset_gate
from ..workflow.jobs import JobState
from ..workflow.metrics import measure_agent
from ..workflow.store import ProjectStore
from . import web
from .web import (
    SlideRegenerate,
    VisionQARequest,
    _build_renderer,
    _check_outline_language_change,
    _generation_phase,
    _language_switch_plan,
    _missing_render_files,
    _options,
    _page_title,
    _page_titles,
    _plan_outline,
    _project,
    _project_dir,
    _project_template_path,
    _prune_renders,
    _record_snapshot,
    _render_failed,
    _slide,
    _slide_questions,
    _slide_version,
    _with_revision_warnings,
)


def _outline_language_job(project_id: str, options: dict, change: OutlineLanguageChange, job_id: str) -> None:
    project = _project(project_id)
    _check_outline_language_change(project, change)
    plan_evidence, offline = _language_switch_plan(project, options, change)
    web.app.state.jobs.update(project_id, "复用论文证据，重新生成大纲", "outline")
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
            web._finish_edit_preview(project_id, project)
        elif job.kind in single_slide_jobs and project.generation_phase == "rerender":
            raise RuntimeError("截图渲染失败。已保存这一页，可以重试渲染。")
        return
    if job.kind == "outline":
        web._outline_job(project_id, _options(project_id), job.job_id)
    elif job.kind == "outline_language":
        web._outline_language_job(project_id, _options(project_id), OutlineLanguageChange.model_validate(payload), job.job_id)
    elif job.kind == "generate":
        web._generate_job(project_id, _options(project_id), job.job_id)
    elif job.kind == "edit_slide":
        web._edit_slide_job(project_id, payload["slide_id"], SlideEdit.model_validate(payload["edit"]), job.job_id)
    elif job.kind == "restore_slide":
        web._restore_slide_job(project_id, payload["slide_id"], payload["version"], job.job_id)
    elif job.kind == "regenerate_slide":
        web._regenerate_slide_job(
            project_id,
            payload["slide_id"],
            SlideRegenerate.model_validate(payload["request"]),
            job.job_id,
        )
    elif job.kind == "vision_qa":
        web._vision_qa_job(
            project_id, VisionQARequest.model_validate(payload or {}), job.job_id
        )
    elif job.kind == "rerender":
        web._rerender_job(project_id, job.job_id)
    else:
        raise ValueError(f"未知任务类型：{job.kind}")


def _outline_job(project_id: str, options: dict, job_id: str) -> None:
    project_dir = _project_dir(project_id)
    web.app.state.jobs.update(project_id, "解析论文证据", "extract")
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
        web.app.state.jobs.update(project_id, "转录论文表格", "transcribe")
        index = measure_agent("table", transcribe_tables, index, TableReader())

    web.app.state.jobs.update(project_id, "生成答辩大纲", "outline")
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
    web._save(project_id, project)


def _write_deck(project_id: str, project: DeckProject, options: dict, project_dir: Path) -> DeckProject:
    web.app.state.jobs.update(project_id, "并行生成单页", "write")
    writer = web.build_slide_writer(
        offline=options["offline"],
        parallel_workers=options["writer_workers"],
        specialists=options["writer_mode"] == "specialist",
        generate_images=options.get("generate_images", False),
        checkpoint_path=ProjectStore(project_dir / "project.json").writing_checkpoint_path,
        language=project.output_language,
        style=options.get("style", "academic"),
        focus_prompt=options.get("focus_prompt") or None,
        table_ocr=bool(options.get("table_ocr", False)),
    )
    outline = project.require_outline()
    evidence = project.require_evidence()
    design = DesignTokens.for_theme(str(options.get("theme") or "academic"))
    layouts = academic_layouts()
    with writing_slides(writer, outline, evidence, design, layouts, asset_dir=project_dir / "assets") as slides:
        deck = DeckSpec(paper=project.paper, outline=outline, slides=slides, design=design, layouts=layouts,
                        theme=design.theme_name, output_language=project.output_language)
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
        web._save(project_id, updated)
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
        web._save(project_id, updated)
        project = updated

    phase = _generation_phase(project, project_dir) or "write"
    if project.generation_phase is None:
        advance(phase)
    if phase == "write":
        if project.translate_for_output and not web._model_configured():
            raise ValueError("该语言的大纲使用了在线模型。请恢复模型配置后继续生成。")
        project = web._write_deck(project_id, project, options, project_dir)
        phase = "examine"

    deck = project.require_deck()
    examiner = None

    def examine(current_deck: DeckSpec):
        nonlocal examiner
        if examiner is None:
            examiner = web.build_examiner(offline=options["offline"])
        return measure_agent("examiner", examiner.examine, current_deck, evidence)

    if phase == "examine":
        web.app.state.jobs.update(project_id, "生成预答辩问题", "examine")
        advance("render", examiner=examine(deck))
        phase = "render"

    def renderer():
        return _build_renderer(project_id=project_id)

    if phase == "rerender" or phase == "preview" and _missing_render_files(project_dir, project):
        web.app.state.jobs.update(project_id, "用已保存的单页重新渲染", "render")
        receipt = renderer().render(deck, project_dir / "renders" / uuid.uuid4().hex)
        web.app.state.jobs.update(project_id, "检查截图和版式", "qa")
        advance("preview", stage=ProjectStage.RENDERED, render=receipt,
                qa=web.RenderQA().review(deck, receipt), approvals=reset_gate(project, EXPORT_GATE).approvals)
        phase = "preview"
    elif phase in {"qa", "revise"} and (not project.render or _missing_render_files(project_dir, project)):
        # 已保存的文件缺失时，从现有单页重新渲染。
        advance("render", render=None, qa=None)
        phase = "render"

    if phase == "render":
        web.app.state.jobs.update(project_id, "渲染 PPTX 和截图", "render")
        receipt = renderer().render(deck, project_dir / "renders" / uuid.uuid4().hex)
        advance("qa", render=receipt)
        phase = "qa"
    if phase == "qa":
        web.app.state.jobs.update(project_id, "检查截图和版式", "qa")
        qa = web.RenderQA().review(deck, project.require_render())
        if _render_failed(qa):
            advance("rerender", stage=ProjectStage.RENDERED, qa=qa)
            raise RuntimeError("截图渲染失败。已保留稿件，可以重试渲染。")
        phase = "revise" if revision_rounds else "preview"
        advance(phase, qa=qa,
                stage=ProjectStage.RENDERED if phase == "preview" else ProjectStage.DECK_READY)
    if phase == "revise":
        if project.qa is None:
            raise ValueError("缺少修订前的质检结果")
        web.app.state.jobs.update(project_id, "QA/预答辩触发自动修订", "revise")
        outcome = RevisionLoop(
            web.build_slide_reviser(offline=options["offline"], language=project.output_language),
            renderer(),
            web.RenderQA(),
            max_rounds=revision_rounds,
            max_slides=2,
            use_examiner=True,
            judge=build_slide_judge(offline=options["offline"], language=project.output_language),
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
    web.app.state.jobs.update(project_id, "生成页面预览", "preview")
    web._make_contact_sheet(project)
    _record_snapshot(project)
    advance(None, last_web_job_id=job_id)
    _prune_renders(project_id, project)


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
    web.app.state.jobs.update(project_id, "重新核对预答辩问题", "examine")
    examiner = web.build_examiner(offline=_options(project_id)["offline"] and not project.translate_for_output)
    report = measure_agent("examiner", examiner.examine, deck, project.require_evidence())
    web.app.state.jobs.update(project_id, "生成新版本与截图", "render")
    previous_image = next(
        (page.image_path for page in (project.render.slides if project.render else [])
         if page.slide_id == slide_id and page.image_path),
        None,
    )
    output_dir = _project_dir(project_id) / "renders" / uuid.uuid4().hex
    receipt = _build_renderer(project_id=project_id).render(deck, output_dir)
    web.app.state.jobs.update(project_id, "检查新版截图和版式", "qa")
    qa = web.RenderQA().review(deck, receipt)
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
        web._save(project_id, updated.model_copy(update={"generation_phase": "rerender"}))
        raise RuntimeError(fail_message)
    web._save(project_id, updated)
    web._finish_edit_preview(project_id, updated)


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
    web._commit_slide_change(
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
    reviser = web.build_slide_reviser(offline=offline, language=language)
    web.app.state.jobs.update(project_id, "按你的要求重写这一页", "revise")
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
    web._commit_slide_change(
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
    web._commit_slide_change(
        project_id, project, slide_id, current, restored, job_id,
        fail_message="截图渲染失败。已恢复本页内容，可以重试渲染。",
    )


def _finish_edit_preview(project_id: str, project: DeckProject) -> None:
    web.app.state.jobs.update(project_id, "生成新版页面预览", "preview")
    if _missing_render_files(_project_dir(project_id), project):
        web._save(project_id, project.model_copy(update={"generation_phase": "rerender"}))
        raise RuntimeError("截图文件缺失。已保存本页修改，可以重试渲染。")
    web._make_contact_sheet(project)
    _record_snapshot(project)
    web._save(project_id, project.model_copy(update={"generation_phase": None}))
    _prune_renders(project_id, project)


def _rerender_job(project_id: str, job_id: str) -> None:
    """按当前项目选中的模板重新渲染现有稿件，不改动单页内容和预答辩问题。"""
    project = _project(project_id)
    deck = project.require_deck()
    web.app.state.jobs.update(project_id, "按所选模板重新渲染", "render")
    receipt = _build_renderer(project_id=project_id).render(
        deck, _project_dir(project_id) / "renders" / uuid.uuid4().hex
    )
    web.app.state.jobs.update(project_id, "检查新版截图和版式", "qa")
    qa = web.RenderQA().review(deck, receipt)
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
        web._save(project_id, updated.model_copy(update={"generation_phase": "rerender"}))
        raise RuntimeError("截图渲染失败。已按所选模板重新渲染，可以重试渲染。")
    web._save(project_id, updated)
    web._finish_edit_preview(project_id, updated)


def _make_contact_sheet(project: DeckProject) -> None:
    if not project.render or not project.deck:
        return
    titles = _page_titles(project)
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


def _vision_qa_job(project_id: str, request: "VisionQARequest", job_id: str) -> None:
    project = _project(project_id)
    deck = project.require_deck()
    receipt = project.require_render()
    if not web._model_configured():
        raise ValueError("视觉检查需要配置模型：请设置 LLM_API_KEY 和 LLM_MODEL")
    web.app.state.jobs.update(project_id, "把截图交给视觉模型检查", "vision_qa")
    chat = web.ChatClient()
    findings, warnings = measure_agent(
        "vision_qa",
        VisionQA(chat, language=deck.output_language, max_slides=request.max_slides).review,
        deck,
        receipt,
    )
    web.app.state.jobs.update(project_id, "合并视觉检查结果", "qa")
    merged = merge_findings(project.qa, findings)
    if warnings:
        merged = _with_revision_warnings(merged, warnings)
    updated = project.model_copy(update={"qa": merged, "last_web_job_id": job_id})
    web._save(project_id, updated)
    _record_snapshot(updated)


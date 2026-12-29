import argparse
import os
import sys
from pathlib import Path

from ..llm.env import safe_load_dotenv as load_dotenv

from ..workflow.approvals import (
    EXPORT_GATE,
    OUTLINE_GATE,
    approve_gate,
    default_gates,
    gate_status,
    reset_gate,
)
from ..fixtures.demo import build_demo_project
from ..features.outline.director import build_director
from ..language import normalize
from ..features.slide_review.examiner import build_examiner
from ..features.slide_review.vision_qa import VisionQA, merge_findings
from ..features.slide_review.claims import audit_deck, merge_claim_audit
from ..llm.chat import ChatClient
from ..features.slide_review.quality import build_slide_judge
from ..features.slide_review.revision import RevisionLoop, build_slide_reviser
from ..features.outline.paper import LocalPaperExtractor
from ..features.versioning.snapshots import now_iso, record_deck_snapshot, record_spec_snapshot
from ..rendering.layouts import academic_layouts
from ..domain.models import (
    ApprovalStatus,
    DeckProject,
    DeckSpec,
    DesignTokens,
    ProjectStage,
    THEME_PRESETS,
)
from ..features.presets import STYLE_PRESETS
from ..rendering.qa import RenderQA
from ..rendering.pdf_export import PowerPointPDFExporter
from ..rendering.renderer import FixedTemplateRenderer
from ..rendering.template import TemplateFillerRenderer
from ..rendering.template_library import (
    TemplateLibrary,
    TemplateNotFound,
    default_library_root,
)
from ..rendering.screenshots import PowerPointScreenshotExporter
from ..workflow.store import ProjectStore
from ..features.writing.table_reader import TableReader, transcribe_tables
from ..features.writing.image_generator import build_image_generator
from ..features.writing.slide_writer import build_slide_writer, writing_slides


def _print_summary(project: DeckProject) -> None:
    outline = project.outline
    print(f"论文：{project.paper.title}")
    print(f"阶段：{project.stage.value}")
    print(f"证据：{len(project.evidence.items) if project.evidence else 0} 条")
    if outline:
        print(f"大纲：{len(outline.slides)} 页，{outline.total_duration_seconds} 秒")
    if project.deck:
        print(f"单页：{len(project.deck.slides)} 页")
    if project.render:
        print(f"PPTX：{project.render.pptx_path}")
    if project.qa:
        print(f"QA：{len(project.qa.blocking)} 个阻塞问题，{len(project.qa.issues)} 个问题")
    if project.examiner:
        print(f"预答辩：{len(project.examiner.questions)} 个问题")
    if project.revisions:
        print(
            "自动修订："
            + "；".join(
                f"第 {record.round} 轮 {','.join(record.slide_ids)} "
                f"({record.before_blocking}->{record.after_blocking})"
                for record in project.revisions
            )
        )
    print(
        f"门禁：大纲={gate_status(project, OUTLINE_GATE).value} "
        f"导出={gate_status(project, EXPORT_GATE).value}"
    )


def _print_outline(project: DeckProject) -> None:
    outline = project.require_outline()
    print(f"论文：{project.paper.title}")
    print(f"提纲：{len(outline.slides)} 页，{outline.total_duration_seconds} 秒")
    print(
        f"门禁：大纲={gate_status(project, OUTLINE_GATE).value} "
        f"导出={gate_status(project, EXPORT_GATE).value}"
    )
    for slide in outline.slides:
        print(
            f"{slide.slide_id} [{slide.duration_seconds}s] "
            f"{slide.title}｜{slide.key_message}"
        )


def _print_deck(project: DeckProject, receipt=None, qa=None) -> None:
    deck = project.require_deck()
    print(f"论文：{project.paper.title}")
    print(f"阶段：{project.stage.value}")
    print(f"大纲：{len(project.require_outline().slides)} 页")
    print(f"单页：{len(deck.slides)} 页")
    if receipt:
        print(f"PPTX：{receipt.pptx_path}")
        print(f"渲染：{len(receipt.overflow_slides)} 页文字溢出")
    if qa:
        print(f"QA：{len(qa.blocking)} 个阻塞问题，{len(qa.issues)} 个问题")
        for issue in qa.issues[:8]:
            print(f"- [{issue.severity.value}] {issue.message}")
    if project.examiner:
        print(f"预答辩：{len(project.examiner.questions)} 个问题")
    if project.revisions:
        print(
            "自动修订："
            + "；".join(
                f"第 {record.round} 轮 {','.join(record.slide_ids)} "
                f"({record.before_blocking}->{record.after_blocking})"
                for record in project.revisions
            )
        )
    print(
        f"门禁：大纲={gate_status(project, OUTLINE_GATE).value} "
        f"导出={gate_status(project, EXPORT_GATE).value}"
    )
    for slide in deck.slides:
        citations = ", ".join(slide.citation_labels) or "无"
        print(
            f"{slide.slide_id} {slide.title}｜"
            f"{len(slide.bullets)} 条要点｜引用：{citations}"
        )


def _asset_dir_for(paper: Path) -> Path:
    return Path("var") / "assets" / paper.stem


def _audit_claims(project: DeckProject, *, offline: bool) -> DeckProject:
    """与网页一致的证据审计：配置了模型就做语义核验，否则只做数值核查。"""
    if project.deck is None:
        return project
    configured = bool(os.getenv("LLM_API_KEY") and os.getenv("LLM_MODEL"))
    complete = None if offline or not configured else ChatClient().complete
    report = audit_deck(
        project.require_deck(),
        project.require_evidence(),
        complete=complete,
        strict=os.getenv("PAPERSTAGE_CLAIM_STRICT", "").strip().lower()
        in {"1", "true", "yes", "on"},
    )
    return merge_claim_audit(project, report)


def _unverified_claims(project: DeckProject) -> int:
    report = project.claim_audit
    if report is None:
        return 0
    return sum(1 for item in report.claims if item.verdict == "unverified")


def _export_approval_blocker(project: DeckProject, acknowledge: bool) -> str | None:
    count = _unverified_claims(project)
    if not count or acknowledge:
        return None
    return (
        f"有 {count} 条论断只做了数值核查、未做语义核验。"
        "请配置模型重跑证据审计，或确认已人工核对后加 --acknowledge-unverified。"
    )


def _export_approval_note(project: DeckProject) -> str:
    count = _unverified_claims(project)
    return f"已人工确认 {count} 条论断未做语义核验" if count else ""


def _has_actions(args) -> bool:
    return any(
        (
            args.outline,
            args.slides,
            args.examiner,
            args.render,
            args.table_ocr,
            args.qa,
            args.approve_outline,
            args.approve_export,
            args.export_pdf,
        )
    )


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    load_dotenv()

    parser = argparse.ArgumentParser(description="论文答辩 PPT 多 Agent 骨架")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    parser.add_argument("--paper", type=Path, help="解析论文 PDF/DOCX")
    parser.add_argument("--project", type=Path, help="项目状态 JSON 路径")
    parser.add_argument("--outline", action="store_true", help="生成答辩大纲")
    parser.add_argument("--slides", action="store_true", help="生成大纲和逐页内容")
    parser.add_argument("--examiner", action="store_true", help="生成预答辩问题")
    parser.add_argument("--render", type=Path, help="渲染固定模板 PPTX 到指定目录")
    parser.add_argument(
        "--template",
        type=Path,
        help="用现成 PPTX 模板填充出稿（需配合 --render；模板页数不少于答辩稿页数）",
    )
    parser.add_argument(
        "--template-id",
        help="从模板库按 ID 选择 PPTX 模板（需配合 --render；模板库默认在 var/web-projects/templates）",
    )
    parser.add_argument("--qa", action="store_true", help="渲染后执行截图回流 QA")
    parser.add_argument(
        "--vision-qa",
        action="store_true",
        help="把截图交给视觉模型检查投影可读性（需要模型配置，结果不阻塞导出）",
    )
    parser.add_argument(
        "--table-ocr",
        action="store_true",
        help="用视觉模型把表格图片转成原生可编辑表格",
    )
    parser.add_argument("--approve-outline", action="store_true", help="批准答辩大纲")
    parser.add_argument("--approve-export", action="store_true", help="QA 通过后批准导出")
    parser.add_argument(
        "--acknowledge-unverified",
        action="store_true",
        help="确认已人工核对未做语义核验的论断（配合 --approve-export）",
    )
    parser.add_argument(
        "--export-pdf",
        action="store_true",
        help="用 PowerPoint 把当前 PPTX 导出为 PDF（需要 Windows 和 PowerPoint）",
    )
    parser.add_argument("--pdf-out", type=Path, help="PDF 输出路径（配合 --export-pdf）")
    parser.add_argument("--approver", default="local-user", help="审批人")
    parser.add_argument("--audience", default="答辩委员会", help="答辩受众")
    parser.add_argument("--duration", type=int, default=900, help="目标时长（秒）")
    parser.add_argument(
        "--writer-workers",
        type=int,
        default=3,
        help="并行 SlideWriter 数量；1 表示串行",
    )
    parser.add_argument(
        "--writer-mode",
        choices=("specialist", "unified"),
        default="specialist",
        help="specialist 使用 Text/Visual/Table 三个专业 Agent",
    )
    parser.add_argument(
        "--generate-images",
        action="store_true",
        help="缺少插图时调用图片模型生成概念插图",
    )
    parser.add_argument(
        "--revision-rounds",
        type=int,
        default=0,
        help="QA/Examiner 触发的最多修订轮数；0 表示关闭",
    )
    parser.add_argument(
        "--focus-prompt",
        default=None,
        help="附加的答辩侧重点提示词（透传给大纲与逐页撰写阶段）",
    )
    parser.add_argument(
        "--theme",
        choices=sorted(THEME_PRESETS),
        default="academic",
        help="PPT 配色主题（academic/navy/crimson/forest/slate）",
    )
    parser.add_argument(
        "--style",
        choices=sorted(STYLE_PRESETS),
        default="academic",
        help="内容表达风格（academic 学术答辩 / pitch 路演精简 / review 组会评审）",
    )
    parser.add_argument("--offline", action="store_true", help="强制使用离线 Director/SlideWriter")
    args = parser.parse_args()

    if (args.outline or args.slides) and not (args.paper or args.project):
        parser.error("--outline/--slides 需要 --paper 或 --project")
    if args.examiner and not (args.slides or args.project):
        parser.error("--examiner 需要 --slides 或 --project")
    if args.render and not args.slides and not args.project:
        parser.error("--render 需要 --slides 或 --project")
    if args.template and not args.render:
        parser.error("--template 需要同时使用 --render")
    if args.template_id and not args.render:
        parser.error("--template-id 需要同时使用 --render")
    if args.template and args.template_id:
        parser.error("--template 与 --template-id 只能选一个")
    if args.template and not args.template.is_file():
        parser.error(f"模板文件不存在：{args.template}")
    template_path = args.template
    if args.template_id:
        try:
            template_path = TemplateLibrary(default_library_root()).path(args.template_id)
        except TemplateNotFound as exc:
            parser.error(str(exc))
    if args.qa and not args.render:
        parser.error("--qa 需要同时使用 --render")
    if args.vision_qa and not args.render:
        parser.error("--vision-qa 需要同时使用 --render")
    if args.approve_export and not args.qa and not args.project:
        parser.error("--approve-export 需要 --qa 或已存在的 --project")
    if args.approve_export and args.render and not args.qa:
        parser.error("--approve-export 与 --render 一起使用时需要 --qa")
    if args.acknowledge_unverified and not args.approve_export:
        parser.error("--acknowledge-unverified 需要同时使用 --approve-export")
    if args.pdf_out and not args.export_pdf:
        parser.error("--pdf-out 需要同时使用 --export-pdf")
    if args.export_pdf and not args.render and not args.project:
        parser.error("--export-pdf 需要 --render 或已存在的 --project")
    if args.writer_workers < 1:
        parser.error("--writer-workers 至少为 1")
    if args.revision_rounds < 0 or args.revision_rounds > 3:
        parser.error("--revision-rounds 必须在 0-3 之间")
    if args.revision_rounds and not args.qa:
        parser.error("--revision-rounds 需要同时使用 --qa")
    if args.table_ocr and args.offline:
        parser.error("--table-ocr 需要真实视觉模型，不能与 --offline 一起使用")
    if args.generate_images and args.offline:
        parser.error("--generate-images 需要真实模型，不能与 --offline 一起使用")
    if args.generate_images and args.writer_mode == "unified":
        parser.error("--generate-images 仅支持 specialist Writer 模式")

    store = None
    project = None
    if args.project:
        store = ProjectStore(args.project)
        try:
            project = store.load()
        except Exception as exc:
            print(f"[项目加载失败] {exc}", file=sys.stderr)
            return 2

    if args.table_ocr and project is not None:
        print(
            "[表格转录] --table-ocr 请在新建项目时和 --paper 一起使用。",
            file=sys.stderr,
        )
        return 2

    if project is None and not args.paper:
        if _has_actions(args):
            parser.error("需要 --paper 或已存在的 --project")
        project = build_demo_project()
        if args.json:
            print(project.model_dump_json(indent=2))
        else:
            _print_summary(project)
        return 0

    if project is None:
        try:
            index = LocalPaperExtractor().extract(
                args.paper,
                asset_dir=_asset_dir_for(args.paper),
            )
        except Exception as exc:
            print(f"[解析失败] {exc}", file=sys.stderr)
            return 2
        if args.table_ocr:
            try:
                index = transcribe_tables(index, TableReader())
            except Exception as exc:
                print(f"[表格转录失败] {exc}", file=sys.stderr)
                return 1

        if (
            not args.outline
            and not args.slides
            and not args.render
            and not args.approve_outline
        ):
            if args.json:
                print(index.model_dump_json(indent=2))
            else:
                print(f"论文：{index.paper.title}")
                print(f"文件：{index.paper.source_name}")
                print(f"页数：{index.paper.page_count or '未知'}")
                print(f"证据：{len(index.items)} 条")
                print(f"警告：{'；'.join(index.warnings) or '无'}")
            return 0
        try:
            language = normalize(index.paper.language)
            director = build_director(
                offline=args.offline,
                language=language,
                style=args.style,
                focus_prompt=args.focus_prompt,
            )
            audience = "Defense committee" if language == "en" and args.audience == "答辩委员会" else args.audience
            outline = director.plan(index, audience, args.duration)
        except Exception as exc:
            print(f"[大纲生成失败] {exc}", file=sys.stderr)
            return 1
        project = DeckProject(
            paper=index.paper,
            output_language=language,
            stage=ProjectStage.OUTLINE_READY,
            created_at=now_iso(),
            outline_generated_at=now_iso(),
            evidence=index,
            outline=outline,
            approvals=default_gates(),
        )
        if store:
            try:
                store.save(project)
            except Exception as exc:
                print(f"[保存失败] {exc}", file=sys.stderr)
                return 2

    elif project.outline is None and (
        args.outline or args.slides or args.render or args.approve_outline
    ):
        if not args.paper:
            print("[缺少大纲] 项目没有大纲，请提供 --paper 重新生成。", file=sys.stderr)
            return 2
        try:
            index = LocalPaperExtractor().extract(
                args.paper,
                asset_dir=_asset_dir_for(args.paper),
            )
            if args.table_ocr:
                index = transcribe_tables(index, TableReader())
            language = normalize(index.paper.language)
            director = build_director(
                offline=args.offline,
                language=language,
                style=args.style,
                focus_prompt=args.focus_prompt,
            )
            audience = "Defense committee" if language == "en" and args.audience == "答辩委员会" else args.audience
            outline = director.plan(index, audience, args.duration)
        except Exception as exc:
            print(f"[大纲生成失败] {exc}", file=sys.stderr)
            return 1
        project = DeckProject(
            paper=index.paper,
            output_language=language,
            stage=ProjectStage.OUTLINE_READY,
            created_at=now_iso(),
            outline_generated_at=now_iso(),
            evidence=index,
            outline=outline,
            approvals=default_gates(),
        )
        if store:
            store.save(project)

    if args.approve_outline and not args.slides and not args.render:
        if project.outline is None:
            print("[审批失败] 项目没有大纲。", file=sys.stderr)
            return 2
        project = approve_gate(project, OUTLINE_GATE, args.approver)
        if store:
            store.save(project)
        if args.json:
            print(project.model_dump_json(indent=2))
        else:
            _print_outline(project)
        return 0

    if args.outline and not args.slides and not args.render:
        if args.json:
            print(project.model_dump_json(indent=2))
        else:
            _print_outline(project)
        return 0

    if args.slides:
        if project.deck is None:
            if project.translate_for_output and (args.offline or not (os.getenv("LLM_API_KEY") and os.getenv("LLM_MODEL"))):
                print("[逐页生成失败] 当前语言需要在线模型，请检查模型配置和 --offline。", file=sys.stderr)
                return 2
            if project.outline is None:
                print("[缺少大纲] 请先使用 --outline。", file=sys.stderr)
                return 2
            if gate_status(project, OUTLINE_GATE) != ApprovalStatus.APPROVED:
                if not args.approve_outline:
                    print(
                        "[审批拦截] 大纲尚未批准，请添加 --approve-outline。",
                        file=sys.stderr,
                    )
                    return 2
                project = approve_gate(project, OUTLINE_GATE, args.approver)
                if store:
                    store.save(project)
            try:
                design = DesignTokens.for_theme(args.theme)
                layouts = academic_layouts()
                writer = build_slide_writer(
                    offline=args.offline,
                    parallel_workers=args.writer_workers,
                    specialists=args.writer_mode == "specialist",
                    generate_images=args.generate_images,
                    checkpoint_path=store.writing_checkpoint_path if store else None,
                    language=project.output_language,
                    style=args.style,
                    focus_prompt=args.focus_prompt,
                    table_ocr=args.table_ocr,
                )
                asset_dir = (
                    _asset_dir_for(args.paper)
                    if args.paper
                    else Path("var") / "assets" / Path(project.paper.source_name).stem
                )
                with writing_slides(
                    writer,
                    project.outline,
                    project.require_evidence(),
                    design,
                    layouts,
                    asset_dir=asset_dir,
                ) as slides:
                    deck = DeckSpec(
                        paper=project.paper,
                        outline=project.outline,
                        slides=slides,
                        design=design,
                        layouts=layouts,
                        theme=design.theme_name,
                        output_language=project.output_language,
                    )
                    project = DeckProject(
                        paper=project.paper,
                        output_language=project.output_language,
                        translate_for_output=project.translate_for_output,
                        stage=ProjectStage.DECK_READY,
                        evidence=project.evidence,
                        outline=project.outline,
                        deck=deck,
                        approvals=project.approvals,
                    )
                    project.validate()
                    if store:
                        store.save(project)
            except Exception as exc:
                print(f"[逐页生成失败] {exc}", file=sys.stderr)
                return 1

    if args.examiner:
        if project.deck is None:
            print("[预答辩失败] 还没有单页内容，请先使用 --slides。", file=sys.stderr)
            return 2
        try:
            examiner = build_examiner(offline=args.offline)
            report = examiner.examine(project.require_deck(), project.require_evidence())
            project = project.model_copy(update={"examiner": report})
            project.validate()
            if store:
                store.save(project)
        except Exception as exc:
            print(f"[预答辩失败] {exc}", file=sys.stderr)
            return 1

    if (args.slides or args.examiner) and not args.render:
        if args.json:
            print(project.model_dump_json(indent=2))
        else:
            _print_deck(project)
        return 0

    if args.render:
        if project.deck is None:
            print("[渲染失败] 还没有单页内容，请先使用 --slides。", file=sys.stderr)
            return 2
        try:
            renderer = (
                TemplateFillerRenderer(
                    template_path,
                    screenshot_exporter=PowerPointScreenshotExporter(),
                    image_generator=build_image_generator() if args.generate_images else None,
                    asset_dir=(
                        _asset_dir_for(args.paper)
                        if args.paper
                        else Path("var") / "assets" / Path(project.paper.source_name).stem
                    ),
                )
                if template_path
                else FixedTemplateRenderer(
                    screenshot_exporter=PowerPointScreenshotExporter()
                )
            )
            revisions = []
            examiner_report = project.examiner
            if args.revision_rounds:
                examiner = build_examiner(offline=args.offline) if examiner_report else None
                evidence = project.evidence
                outcome = RevisionLoop(
                    build_slide_reviser(offline=args.offline, language=project.output_language),
                    renderer,
                    RenderQA(),
                    max_rounds=args.revision_rounds,
                    max_slides=2,
                    use_examiner=True,
                    judge=build_slide_judge(offline=args.offline, language=project.output_language),
                ).run(
                    project.deck,
                    args.render,
                    examiner_report,
                    examine=(
                        lambda revised: examiner.examine(revised, evidence)
                    ) if examiner and evidence else None,
                    evidence=evidence,
                    on_render=record_spec_snapshot,
                )
                final_deck = outcome.deck
                receipt = outcome.receipt
                qa = outcome.qa
                revisions = outcome.revisions
                examiner_report = outcome.examiner
                for warning in outcome.warnings:
                    print(f"[修订提示] {warning}", file=sys.stderr)
            else:
                final_deck = project.deck
                receipt = renderer.render(final_deck, args.render)
                qa = RenderQA().review(final_deck, receipt) if args.qa else None
            if args.vision_qa:
                try:
                    findings, vision_warnings = VisionQA(
                        ChatClient(), language=final_deck.output_language
                    ).review(final_deck, receipt)
                    qa = merge_findings(qa, findings)
                    for warning in vision_warnings:
                        print(f"[视觉检查提示] {warning}", file=sys.stderr)
                    print(f"视觉检查：{len(findings)} 条提示（不阻塞导出）")
                except Exception as exc:  # noqa: BLE001 - 视觉检查是可选项
                    print(f"[视觉检查跳过] {exc}", file=sys.stderr)
            project = project.model_copy(
                update={
                    "stage": ProjectStage.RENDERED,
                    "deck": final_deck,
                    "render": receipt,
                    "qa": qa,
                    "examiner": examiner_report,
                    "revisions": revisions,
                }
            )
            project = reset_gate(project, EXPORT_GATE)
            if qa is not None and qa.passed and args.approve_export:
                project = _audit_claims(project, offline=args.offline)
                blocker = _export_approval_blocker(project, args.acknowledge_unverified)
                if project.qa is None or not project.qa.passed or blocker:
                    reason = blocker or "证据审计未通过，不能批准导出"
                    if store:
                        store.save(project)
                    print(f"[审批拦截] {reason}", file=sys.stderr)
                    return 2
                project = approve_gate(
                    project, EXPORT_GATE, args.approver, note=_export_approval_note(project)
                )
                project = project.model_copy(
                    update={"stage": ProjectStage.REVIEWED}
                )
            project.validate()
            record_deck_snapshot(project)
            if store:
                store.save(project)
            if args.export_pdf:
                pptx = Path(project.render.pptx_path)
                try:
                    pdf_path = PowerPointPDFExporter().export(
                        pptx, args.pdf_out or pptx.with_suffix(".pdf")
                    )
                except Exception as exc:
                    print(f"[PDF 导出失败] {exc}", file=sys.stderr)
                    return 1
                if args.json:
                    print(f"PDF：{pdf_path}", file=sys.stderr)
                else:
                    print(f"PDF：{pdf_path}")
        except Exception as exc:
            print(f"[渲染失败] {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(project.model_dump_json(indent=2))
        else:
            _print_deck(project, receipt, qa)
        return 0

    if args.export_pdf:
        if project.render is None or not Path(project.render.pptx_path).is_file():
            print("[PDF 导出失败] 需要先渲染成稿。", file=sys.stderr)
            return 2
        pptx = Path(project.render.pptx_path)
        try:
            pdf_path = PowerPointPDFExporter().export(pptx, args.pdf_out or pptx.with_suffix(".pdf"))
        except Exception as exc:
            print(f"[PDF 导出失败] {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(f"PDF：{pdf_path}", file=sys.stderr)
        else:
            print(f"PDF：{pdf_path}")

    if args.approve_export:
        project = _audit_claims(project, offline=args.offline)
        if store:
            store.save(project)
        blocker = _export_approval_blocker(project, args.acknowledge_unverified)
        if project.qa is None or not project.qa.passed or blocker:
            reason = blocker or "QA 或证据审计尚未通过"
            print(f"[审批失败] {reason}", file=sys.stderr)
            return 2
        project = approve_gate(
            project, EXPORT_GATE, args.approver, note=_export_approval_note(project)
        )
        project = project.model_copy(update={"stage": ProjectStage.REVIEWED})
        if store:
            store.save(project)
        if args.json:
            print(project.model_dump_json(indent=2))
        else:
            _print_summary(project)
        return 0

    if args.json:
        print(project.model_dump_json(indent=2))
    else:
        _print_summary(project)
    return 0

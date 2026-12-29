import argparse
import json
import os
import sys
import time
from pathlib import Path

from paperstage.llm.env import safe_load_dotenv as load_dotenv

from paperstage.domain.models import DeckSpec, DesignTokens, EvidenceIndex, EvidenceKind
from paperstage.features.outline.director import HeuristicDirector, build_director
from paperstage.features.slide_review.claims import audit_deck
from paperstage.features.slide_review.examiner import HeuristicExaminer, build_examiner
from paperstage.features.slide_review.quality import _OVERLAP_LIMIT, verbatim_overlap
from paperstage.features.writing.slide_writer import HeuristicSlideWriter, build_slide_writer
from paperstage.language import normalize
from paperstage.rendering.layouts import academic_layouts
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.renderer import FixedTemplateRenderer
from paperstage.workflow.metrics import JobMetrics, current_metrics

from .cases import build_cases

OFFLINE = "offline"
MODEL = "model"
MODE_LABELS = {OFFLINE: "heuristic-offline", MODEL: "model"}


def require_mode(mode: str) -> None:
    if mode not in MODE_LABELS:
        raise ValueError(f"未知评测模式：{mode}")
    if mode == MODEL and not (os.getenv("LLM_API_KEY") and os.getenv("LLM_MODEL")):
        raise ValueError(
            "model 模式需要 LLM_API_KEY 和 LLM_MODEL；只验证离线回退链路请用 --mode offline"
        )


def _cited_kinds(evidence: EvidenceIndex, evidence_ids) -> set[EvidenceKind]:
    ids = sorted({item for item in evidence_ids if item})
    return {item.kind for item in evidence.require(ids)}


def _deck_kinds(deck: DeckSpec, evidence: EvidenceIndex) -> set[EvidenceKind]:
    kinds: set[EvidenceKind] = set()
    for slide in deck.slides:
        ids = set(slide.evidence_ids)
        if slide.visual and slide.visual.evidence_id:
            ids.add(slide.visual.evidence_id)
        kinds |= _cited_kinds(evidence, ids)
    return kinds


def _coverage(expected, cited: set[EvidenceKind]) -> dict[str, bool]:
    return {kind.value: kind in cited for kind in expected}


def _coverage_ratio(coverage: dict[str, bool]) -> float:
    return round(sum(coverage.values()) / len(coverage), 3) if coverage else 1.0


def failed_result(case_id: str, title: str, mode: str, error: str, duration_seconds: float = 0.0) -> dict:
    return {
        "id": case_id,
        "title": title,
        "mode": MODE_LABELS.get(mode, mode),
        "passed": False,
        "failures": [error],
        "slides": 0,
        "questions": 0,
        "citation_coverage": 0.0,
        "keyword_coverage": 0.0,
        "kind_coverage": {},
        "question_kind_coverage": {},
        "numeric_grounding": 0.0,
        "ungrounded_numbers": 0,
        "uncited_numbers": 0,
        "claims_without_evidence": 0,
        "ungrounded_claims": [],
        "uncited_claims": [],
        "unbound_claims": [],
        "verbatim_pages": [],
        "verbatim_overlap_max": 0.0,
        "verbatim_over_limit_slides": [],
        "qa_errors": 0,
        "overflow_slides": 0,
        "duration_seconds": round(duration_seconds, 3),
        "pptx_path": "",
        "stage_seconds": {},
        "agent_metrics": {},
        "model_metrics": [],
        "token_usage": _empty_token_usage(),
    }



def _empty_token_usage() -> dict:
    return {
        "model_calls": 0,
        "calls_with_usage": 0,
        "input_tokens": None,
        "output_tokens": None,
        "estimated_cost_usd": None,
    }


def _timed_stage(stage_seconds: dict[str, float], name: str, fn, *args, **kwargs):
    started = time.perf_counter()
    try:
        return fn(*args, **kwargs)
    finally:
        stage_seconds[name] = round(stage_seconds.get(name, 0.0) + (time.perf_counter() - started), 3)


def _metrics_fields(metrics: JobMetrics) -> tuple[dict, list[dict], dict]:
    snap = metrics.snapshot()
    agent_metrics = {
        role: {
            "calls": stats["calls"],
            "failed_calls": stats["failed_calls"],
            "elapsed_ms": stats["elapsed_ms"],
        }
        for role, stats in snap.get("agents", {}).items()
    }
    model_metrics = [
        {
            "role": item["role"],
            "model": item["model"],
            "calls": item["calls"],
            "failed_calls": item["failed_calls"],
            "elapsed_ms": item["elapsed_ms"],
            "input_tokens": item.get("input_tokens"),
            "output_tokens": item.get("output_tokens"),
        }
        for item in snap.get("models", [])
    ]
    input_tokens = [m["input_tokens"] for m in model_metrics if m["input_tokens"] is not None]
    output_tokens = [m["output_tokens"] for m in model_metrics if m["output_tokens"] is not None]
    costs = [
        item["estimated_cost_usd"]
        for item in snap.get("models", [])
        if item.get("estimated_cost_usd") is not None
    ]
    token_usage = {
        "model_calls": sum(m["calls"] for m in model_metrics),
        "calls_with_usage": sum(int(item.get("calls_with_usage") or 0) for item in snap.get("models", [])),
        # 网关不回传 usage 时保持 None，不用 0 冒充零消耗。
        "input_tokens": sum(input_tokens) if input_tokens else None,
        "output_tokens": sum(output_tokens) if output_tokens else None,
        "estimated_cost_usd": round(sum(costs), 6) if costs else None,
    }
    return agent_metrics, model_metrics, token_usage


def evaluate_case(case: dict, output_root: Path, *, mode: str = OFFLINE) -> dict:
    # 模型档必须自己校验：否则没配模型时会静默降级成离线档，冒充模型结果。
    require_mode(mode)
    started = time.perf_counter()
    failures: list[str] = []
    evidence: EvidenceIndex = case["evidence"]
    language = normalize(case["paper"].language)
    audience = "Defense committee" if language == "en" else "答辩委员会"

    metrics = JobMetrics()
    metrics_token = current_metrics.set(metrics)
    stage_seconds: dict[str, float] = {}
    try:
        if mode == MODEL:
            director = build_director(offline=False, language=language)
            writer = build_slide_writer(
                offline=False, parallel_workers=6, specialists=True, language=language
            )
            examiner = build_examiner(offline=False)
        else:
            director = HeuristicDirector(language=language)
            writer = HeuristicSlideWriter(language=language)
            examiner = HeuristicExaminer()

        outline = _timed_stage(stage_seconds, "outline", director.plan, evidence, audience, 900)
        outline.validate_evidence(evidence)

        slides = _timed_stage(
            stage_seconds, "write", writer.write, outline, evidence, DesignTokens(), academic_layouts()
        )
        deck = DeckSpec(
            paper=case["paper"],
            outline=outline,
            slides=slides,
            design=DesignTokens(),
            layouts=academic_layouts(),
            output_language=language,
        )
        deck.validate_outline()
        deck.validate_layouts()
        deck.validate_evidence(evidence)

        report = _timed_stage(stage_seconds, "examiner", examiner.examine, deck, evidence)
        receipt = _timed_stage(
            stage_seconds, "render", FixedTemplateRenderer().render, deck, output_root / case["id"]
        )
        qa = _timed_stage(
            stage_seconds, "render_qa", RenderQA(require_screenshots=False).review, deck, receipt
        )

        # 主题覆盖按“成稿实际引用了哪些证据类型”判定，而不是标题里有没有固定模板词。
        kind_coverage = _coverage(
            tuple(case.get("expected_kinds", ())),
            _deck_kinds(deck, evidence),
        )
        question_kinds: set[EvidenceKind] = set()
        for question in report.questions:
            question_kinds |= _cited_kinds(evidence, question.evidence_ids)
        question_kind_coverage = _coverage(
            tuple(case.get("expected_question_kinds", ())),
            question_kinds,
        )

        expected_keywords = case.get("expected_keywords", ())
        evidence_text = " ".join(
            f"{item.summary} {item.quote}" for item in evidence.items
        ).lower()
        keyword_coverage = 1.0
        if expected_keywords:
            matched = [
                keyword
                for keyword in expected_keywords
                if keyword.lower() in evidence_text
            ]
            keyword_coverage = round(len(matched) / len(expected_keywords), 3)

        audit = _timed_stage(stage_seconds, "claim_audit", audit_deck, deck, evidence, offline=True)
        ungrounded = [item for item in audit.claims if item.numeric_unsupported]
        uncited = [item for item in audit.claims if item.numeric_uncited]
        unbound = [item for item in audit.claims if not item.evidence_ids]
        numeric_grounding = round(1 - len(ungrounded) / max(1, len(audit.claims)), 3)

        overlaps = [verbatim_overlap(slide, evidence)[0] for slide in deck.slides]
        verbatim_max = round(max(overlaps, default=0.0), 3)
        over_limit = [
            slide.slide_id
            for slide, ratio in zip(deck.slides, overlaps, strict=True)
            if ratio >= _OVERLAP_LIMIT
        ]

        if not 6 <= len(outline.slides) <= 12:
            failures.append("大纲页数不在 6-12 页")
        missing_kinds = [name for name, covered in kind_coverage.items() if not covered]
        if missing_kinds:
            failures.append(f"成稿未引用预期证据类型：{'、'.join(missing_kinds)}")
        missing_question_kinds = [
            name for name, covered in question_kind_coverage.items() if not covered
        ]
        if missing_question_kinds:
            failures.append(
                f"预答辩问题未引用预期证据类型：{'、'.join(missing_question_kinds)}"
            )
        if keyword_coverage < 0.5:
            failures.append("抽取证据未覆盖至少一半预期关键词")
        if ungrounded:
            failures.append(f"有 {len(ungrounded)} 条论断的数值在全部证据中都找不到（疑似编造）")
        if uncited:
            failures.append(f"有 {len(uncited)} 条论断的数字出自其它证据，但本页没有引用它")
        if unbound:
            failures.append(f"有 {len(unbound)} 条论断没有绑定证据")
        if over_limit:
            failures.append(
                f"有 {len(over_limit)} 页与论文原文重合度不低于 {_OVERLAP_LIMIT:.0%}："
                f"{'、'.join(over_limit)}"
            )
        if qa.blocking:
            failures.append(f"QA 有 {len(qa.blocking)} 个阻塞问题")
        if receipt.overflow_slides:
            failures.append(f"有 {len(receipt.overflow_slides)} 页文字溢出")
        if receipt.deck_slide_ids != [slide.slide_id for slide in deck.slides]:
            failures.append("渲染回执页数不一致")

    finally:
        current_metrics.reset(metrics_token)
    agent_metrics, model_metrics, token_usage = _metrics_fields(metrics)
    citation_slides = sum(1 for slide in deck.slides if slide.evidence_ids)
    return {
        "id": case["id"],
        "title": case["paper"].title,
        "mode": MODE_LABELS.get(mode, mode),
        "passed": not failures,
        "failures": failures,
        "slides": len(outline.slides),
        "questions": len(report.questions),
        "citation_coverage": round(citation_slides / max(1, len(deck.slides)), 3),
        "keyword_coverage": keyword_coverage,
        "kind_coverage": kind_coverage,
        "question_kind_coverage": question_kind_coverage,
        "numeric_grounding": numeric_grounding,
        "ungrounded_numbers": len(ungrounded),
        "uncited_numbers": len(uncited),
        "claims_without_evidence": len(unbound),
        "ungrounded_claims": [
            {
                "claim_id": item.claim_id,
                "slide_id": item.slide_id,
                "text": item.text[:160],
                "numbers": item.numeric_unsupported,
            }
            for item in ungrounded
        ],
        "uncited_claims": [
            {
                "claim_id": item.claim_id,
                "slide_id": item.slide_id,
                "text": item.text[:160],
                "numbers": item.numeric_uncited,
                "reason": item.reason,
            }
            for item in uncited
        ],
        "unbound_claims": [
            {"claim_id": item.claim_id, "slide_id": item.slide_id, "text": item.text[:160]}
            for item in unbound
        ],
        "verbatim_pages": [
            {"slide_id": slide.slide_id, "ratio": round(ratio, 3)}
            for slide, ratio in zip(deck.slides, overlaps, strict=True)
            if ratio >= _OVERLAP_LIMIT
        ],
        "verbatim_overlap_max": verbatim_max,
        "verbatim_over_limit_slides": over_limit,
        "qa_errors": len(qa.blocking),
        "overflow_slides": len(receipt.overflow_slides),
        "duration_seconds": round(time.perf_counter() - started, 3),
        "pptx_path": receipt.pptx_path,
        "stage_seconds": stage_seconds,
        "agent_metrics": agent_metrics,
        "model_metrics": model_metrics,
        "token_usage": token_usage,
    }


def _sum_optional(values: list[int | None]) -> int | None:
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def summarize(results: list[dict], mode: str) -> dict:
    count = max(1, len(results))
    passed = sum(1 for result in results if result["passed"])
    return {
        "mode": MODE_LABELS.get(mode, mode),
        "total": len(results),
        "passed": passed,
        "pass_rate": round(passed / count, 4),
        "avg_slides": round(sum(result["slides"] for result in results) / count, 2),
        "avg_questions": round(sum(result["questions"] for result in results) / count, 2),
        "avg_citation_coverage": round(
            sum(result["citation_coverage"] for result in results) / count, 3
        ),
        "avg_keyword_coverage": round(
            sum(result["keyword_coverage"] for result in results) / count, 3
        ),
        "avg_kind_coverage": round(
            sum(_coverage_ratio(result["kind_coverage"]) for result in results) / count, 3
        ),
        "avg_question_kind_coverage": round(
            sum(_coverage_ratio(result["question_kind_coverage"]) for result in results) / count,
            3,
        ),
        "avg_numeric_grounding": round(
            sum(result["numeric_grounding"] for result in results) / count, 3
        ),
        "max_verbatim_overlap": round(
            max((result["verbatim_overlap_max"] for result in results), default=0.0), 3
        ),
        "verbatim_over_limit_slides": sum(
            len(result["verbatim_over_limit_slides"]) for result in results
        ),
        "total_qa_errors": sum(result["qa_errors"] for result in results),
        "total_overflow_slides": sum(result["overflow_slides"] for result in results),
        "total_duration_seconds": round(
            sum(result.get("duration_seconds", 0.0) for result in results), 3
        ),
        "avg_duration_seconds": round(
            sum(result.get("duration_seconds", 0.0) for result in results) / count, 3
        ),
        "total_model_calls": sum(
            (result.get("token_usage") or {}).get("model_calls", 0) for result in results
        ),
        "total_input_tokens": _sum_optional([((r.get("token_usage") or {}).get("input_tokens")) for r in results]),
        "total_output_tokens": _sum_optional([((r.get("token_usage") or {}).get("output_tokens")) for r in results]),
        "results": results,
    }


def run_suite(output_root: Path, *, mode: str = OFFLINE) -> dict:
    require_mode(mode)
    output_root = Path(output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    cases = build_cases()
    results = []
    for index, case in enumerate(cases, start=1):
        started = time.perf_counter()
        try:
            result = evaluate_case(case, output_root, mode=mode)
        except Exception as exc:  # noqa: BLE001 - 单个用例失败不影响整批
            result = failed_result(
                case["id"], case["paper"].title, mode, str(exc),
                duration_seconds=time.perf_counter() - started,
            )
        results.append(result)
        progress_tmp = output_root / "progress.json.tmp"
        progress_tmp.write_text(
            json.dumps(
                {
                    "mode": MODE_LABELS.get(mode, mode),
                    "total": len(cases),
                    "completed": len(results),
                    "results": results,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        progress_tmp.replace(output_root / "progress.json")
        status = "PASS" if result["passed"] else "FAIL"
        print(
            f"[{index}/{len(cases)}] {status} {result['id']} "
            f"{time.perf_counter() - started:.1f}s",
            flush=True,
        )
    return summarize(results, mode)


def write_reports(report: dict, json_path: Path, markdown_path: Path) -> None:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    human = report.get("human")
    lines = [
        "# 答辩 PPT 多 Agent 评测报告",
        "",
        f"- 用例：{report['total']}",
        f"- 模式：`{report.get('mode', 'heuristic-offline')}` · trials：`{report.get('trials', 1)}`"
        + (f" · max_items：`{report['max_items']}`" if "max_items" in report else ""),
        f"- 通过：{report['passed']}（{report['pass_rate'] * 100:.1f}%）",
        f"- 平均大纲页数：{report['avg_slides']}",
        f"- 平均预答辩问题：{report['avg_questions']}",
        f"- 平均引用覆盖：{report['avg_citation_coverage'] * 100:.1f}%",
        f"- 抽取关键词覆盖：{report.get('avg_keyword_coverage', 1.0) * 100:.1f}%",
        f"- 证据类型覆盖：成稿 {report.get('avg_kind_coverage', 1.0) * 100:.1f}% · "
        f"预答辩问题 {report.get('avg_question_kind_coverage', 1.0) * 100:.1f}%",
        f"- 数字接地：{report.get('avg_numeric_grounding', 1.0) * 100:.1f}%"
        f"（疑似编造 {sum(len(r.get('ungrounded_claims') or []) for r in report['results'])} 条 · "
        f"漏引证据 {sum(len(r.get('uncited_claims') or []) for r in report['results'])} 条 · "
        f"未绑定证据 {sum(r.get('claims_without_evidence', 0) for r in report['results'])} 条）",
        f"- 原文重合：最高 {report.get('max_verbatim_overlap', 0.0) * 100:.0f}% · "
        f"超阈值页 {report.get('verbatim_over_limit_slides', 0)} 页",
        f"- QA 阻塞问题：{report['total_qa_errors']}",
        f"- 溢出页数：{report['total_overflow_slides']}",
        f"- 耗时：总 {report.get('total_duration_seconds', 0):.1f}s · "
        f"平均单例 {report.get('avg_duration_seconds', 0):.1f}s",
    ]
    if report.get("total_model_calls"):
        in_tok = report.get("total_input_tokens")
        out_tok = report.get("total_output_tokens")
        tok_label = (
            f"输入 {in_tok} / 输出 {out_tok} tokens"
            if in_tok is not None and out_tok is not None
            else "网关未回传 usage"
        )
        lines.append(f"- 模型调用：{report['total_model_calls']} 次 · {tok_label}")
    provenance = report.get("provenance")
    if provenance:
        lines.extend(
            [
                f"- 生成时间：{provenance['generated_at']}",
                f"- 代码版本：`{provenance['code_revision'] or 'unknown'}`"
                f"（dirty: `{provenance['code_dirty']}`）",
                f"- Python：`{provenance['python']}`",
                f"- 来源代码哈希：{len(provenance['source_sha256'])} 个文件",
            ]
        )
    if human:
        lines.extend(
            [
                f"- 人工已评分：{human['scored']}",
                f"- 人工通过：{human['pass']}（{human['pass_rate'] * 100:.1f}%）",
                f"- 人工平均总分：{human['avg_total']:.2f}",
            ]
        )
    lines.extend(
        [
            "",
            "| 用例 | 通过 | 页数 | 问题 | 引用覆盖 | 证据类型 | 数字接地 | 最高重合 | QA 错误 | 溢出 |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for result in report["results"]:
        kind_ratio = _coverage_ratio(result.get("kind_coverage") or {})
        lines.append(
            f"| {result['id']} | {'是' if result['passed'] else '否'} "
            f"| {result['slides']} | {result['questions']} "
            f"| {result['citation_coverage'] * 100:.1f}% "
            f"| {kind_ratio * 100:.0f}% "
            f"| {result.get('numeric_grounding', 1.0) * 100:.0f}% "
            f"| {result.get('verbatim_overlap_max', 0.0) * 100:.0f}% "
            f"| {result['qa_errors']} | {result['overflow_slides']} |"
        )
    lines.extend(
        [
            "",
            "> 证据类型覆盖按成稿/预答辩问题实际引用的证据类型统计；"
            "数字接地与原文重合复用线上同一套判定逻辑。",
        ]
    )
    if report.get("mode") == MODE_LABELS[OFFLINE]:
        lines.append(
            "> 注：offline 模式使用 HeuristicSlideWriter 直接摘录原文，"
            "预期会在原文重合度检查上报错（仅用于验证结构不变量与防照抄告警链路）。"
        )
    flagged = [result for result in report["results"] if result.get("ungrounded_claims")]
    if flagged:
        lines.extend(["", "## 疑似编造：在全部证据中都找不到的数字", ""])
        for result in flagged:
            lines.append(f"### {result['id']}")
            for claim in result["ungrounded_claims"]:
                numbers = "、".join(claim["numbers"])
                lines.append(
                    f"- {claim['claim_id']} 缺 `{numbers}`：{claim['text']}"
                )
            lines.append("")
    uncited_flagged = [result for result in report["results"] if result.get("uncited_claims")]
    if uncited_flagged:
        lines.extend(["", "## 漏引证据：数字在其它证据中存在，但本页未引用它", ""])
        for result in uncited_flagged:
            lines.append(f"### {result['id']}")
            for claim in result["uncited_claims"]:
                numbers = "、".join(claim["numbers"])
                lines.append(
                    f"- {claim['claim_id']} 漏引 `{numbers}`：{claim['text']}（{claim.get('reason', '')}）"
                )
            lines.append("")
    if human:
        lines.extend(
            [
                "",
                "## 人工评分",
                "",
                "| 用例 | 加权总分 | 结论 | 评分人 |",
                "| --- | ---: | --- | --- |",
            ]
        )
        for result in report["results"]:
            scored = result.get("human")
            if not scored:
                continue
            lines.append(
                f"| {result['id']} | {scored['weighted_total']:.2f} "
                f"| {scored['recommendation']} | {scored['reviewer'] or '未填写'} |"
            )
        lines.extend(
            [
                "",
                "> 本表人工评分为内部初评（AI 辅助），用于验证评分和合并链路，"
                "不等同外部答辩评委的独立评分。",
            ]
        )
    markdown_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv()
    parser = argparse.ArgumentParser(description="答辩 PPT 多 Agent 离线评测")
    parser.add_argument("--output", type=Path, default=Path("var/eval-output"))
    parser.add_argument("--report", type=Path, default=Path("var/eval-report.json"))
    parser.add_argument("--markdown", type=Path, default=Path("var/eval-report.md"))
    parser.add_argument(
        "--mode",
        choices=(OFFLINE, MODEL),
        default=OFFLINE,
        help="offline 验证离线回退链路；model 调用真实模型 Director/Writer/Examiner",
    )
    args = parser.parse_args()

    report = run_suite(args.output, mode=args.mode)
    write_reports(report, args.report, args.markdown)
    print(
        f"模式 {report['mode']}，用例 {report['total']}，通过 {report['passed']}，"
        f"通过率 {report['pass_rate'] * 100:.1f}%"
    )
    if args.mode == OFFLINE:
        print(
            "说明：offline 模式使用 HeuristicSlideWriter 直接摘录原文，"
            "预期会在原文重合度检查上失败并返回非零退出码（用于验证结构不变量与防照抄告警链路）。"
        )
    for result in report["results"]:
        status = "PASS" if result["passed"] else "FAIL"
        print(
            f"{status} {result['id']}: {result['slides']} 页，"
            f"{result['questions']} 问，引用覆盖 "
            f"{result['citation_coverage'] * 100:.1f}%"
        )
        for failure in result["failures"]:
            print(f"  - {failure}")
    return 0 if report["pass_rate"] == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

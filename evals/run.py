import argparse
import json
import sys
import time
from pathlib import Path

from paperstage.features.outline.director import HeuristicDirector
from paperstage.features.slide_review.examiner import HeuristicExaminer
from paperstage.rendering.layouts import academic_layouts
from paperstage.domain.models import DeckSpec, DesignTokens
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.renderer import FixedTemplateRenderer
from paperstage.features.writing.slide_writer import HeuristicSlideWriter

from .cases import build_cases


def evaluate_case(case: dict, output_root: Path) -> dict:
    started = time.perf_counter()
    failures: list[str] = []

    outline = HeuristicDirector().plan(
        case["evidence"],
        "答辩委员会",
        900,
    )
    outline.validate_evidence(case["evidence"])

    slides = HeuristicSlideWriter().write(
        outline,
        case["evidence"],
        DesignTokens(),
        academic_layouts(),
    )
    deck = DeckSpec(
        paper=case["paper"],
        outline=outline,
        slides=slides,
        design=DesignTokens(),
        layouts=academic_layouts(),
    )
    deck.validate_outline()
    deck.validate_layouts()
    deck.validate_evidence(case["evidence"])

    examiner = HeuristicExaminer().examine(deck, case["evidence"])
    receipt = FixedTemplateRenderer().render(
        deck,
        output_root / case["id"],
    )
    qa = RenderQA(require_screenshots=False).review(deck, receipt)

    outline_text = " ".join(
        f"{slide.title} {slide.key_message}" for slide in outline.slides
    )
    question_text = " ".join(
        question.question for question in examiner.questions
    )
    topic_coverage = {
        topic: topic in outline_text for topic in case["expected_topics"]
    }
    question_coverage = {
        topic: topic in question_text
        for topic in case["expected_question_topics"]
    }
    expected_keywords = case.get("expected_keywords", ())
    evidence_text = " ".join(
        f"{item.summary} {item.quote}" for item in case["evidence"].items
    ).lower()
    keyword_coverage = 1.0
    if expected_keywords:
        matched = [
            keyword
            for keyword in expected_keywords
            if keyword.lower() in evidence_text
        ]
        keyword_coverage = round(len(matched) / len(expected_keywords), 3)

    if not 6 <= len(outline.slides) <= 12:
        failures.append("大纲页数不在 6-12 页")
    if not all(topic_coverage.values()):
        failures.append("大纲缺少预期主题")
    if not all(question_coverage.values()):
        failures.append("预答辩问题缺少预期主题")
    if keyword_coverage < 0.5:
        failures.append("抽取证据未覆盖至少一半预期关键词")
    if qa.blocking:
        failures.append(f"QA 有 {len(qa.blocking)} 个阻塞问题")
    if receipt.overflow_slides:
        failures.append(f"有 {len(receipt.overflow_slides)} 页文字溢出")
    if receipt.logical_slide_ids != [slide.slide_id for slide in deck.slides]:
        failures.append("渲染回执页数不一致")

    citation_slides = sum(1 for slide in deck.slides if slide.evidence_ids)
    return {
        "id": case["id"],
        "title": case["paper"].title,
        "passed": not failures,
        "failures": failures,
        "slides": len(outline.slides),
        "questions": len(examiner.questions),
        "citation_coverage": round(citation_slides / max(1, len(deck.slides)), 3),
        "topic_coverage": topic_coverage,
        "question_coverage": question_coverage,
        "keyword_coverage": keyword_coverage,
        "qa_errors": len(qa.blocking),
        "overflow_slides": len(receipt.overflow_slides),
        "duration_seconds": round(time.perf_counter() - started, 3),
        "pptx_path": receipt.pptx_path,
    }


def run_suite(output_root: Path) -> dict:
    output_root = Path(output_root)
    output_root.mkdir(parents=True, exist_ok=True)
    results = [evaluate_case(case, output_root) for case in build_cases()]
    passed = sum(1 for result in results if result["passed"])
    total_duration = sum(result["duration_seconds"] for result in results)
    return {
        "total": len(results),
        "passed": passed,
        "pass_rate": round(passed / max(1, len(results)), 4),
        "avg_slides": round(
            sum(result["slides"] for result in results) / max(1, len(results)),
            2,
        ),
        "avg_questions": round(
            sum(result["questions"] for result in results) / max(1, len(results)),
            2,
        ),
        "avg_citation_coverage": round(
            sum(result["citation_coverage"] for result in results)
            / max(1, len(results)),
            3,
        ),
        "total_qa_errors": sum(result["qa_errors"] for result in results),
        "total_overflow_slides": sum(
            result["overflow_slides"] for result in results
        ),
        "total_duration_seconds": round(total_duration, 3),
        "results": results,
    }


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
        f"- 通过：{report['passed']}（{report['pass_rate'] * 100:.1f}%）",
        f"- 平均大纲页数：{report['avg_slides']}",
        f"- 平均预答辩问题：{report['avg_questions']}",
        f"- 平均引用覆盖：{report['avg_citation_coverage'] * 100:.1f}%",
        f"- QA 阻塞问题：{report['total_qa_errors']}",
        f"- 溢出轨数：{report['total_overflow_slides']}",
    ]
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
            "| 用例 | 通过 | 页数 | 问题 | 引用覆盖 | QA 错误 | 溢出 |",
            "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for result in report["results"]:
        lines.append(
            f"| {result['id']} | {'是' if result['passed'] else '否'} "
            f"| {result['slides']} | {result['questions']} "
            f"| {result['citation_coverage'] * 100:.1f}% "
            f"| {result['qa_errors']} | {result['overflow_slides']} |"
        )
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
    parser = argparse.ArgumentParser(description="答辩 PPT 多 Agent 离线评测")
    parser.add_argument("--output", type=Path, default=Path("var/eval-output"))
    parser.add_argument("--report", type=Path, default=Path("var/eval-report.json"))
    parser.add_argument("--markdown", type=Path, default=Path("var/eval-report.md"))
    args = parser.parse_args()

    report = run_suite(args.output)
    write_reports(report, args.report, args.markdown)
    print(
        f"用例 {report['total']}，通过 {report['passed']}，"
        f"通过率 {report['pass_rate'] * 100:.1f}%"
    )
    for result in report["results"]:
        status = "PASS" if result["passed"] else "FAIL"
        print(
            f"{status} {result['id']}: {result['slides']} 页，"
            f"{result['questions']} 问，引用覆盖 "
            f"{result['citation_coverage'] * 100:.1f}%"
        )
    return 0 if report["pass_rate"] == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

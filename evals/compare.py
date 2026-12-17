import argparse
import json
import re
import sys
import time
from pathlib import Path

from paperstage.features.outline.director import HeuristicDirector
from paperstage.features.slide_review.revision import LLMSlideReviser, RevisionLoop
from paperstage.features.writing.slide_agents import (
    SpecialistSlideWriter,
    TableSlideAgent,
    TextSlideAgent,
    VisualSlideAgent,
)
from paperstage.features.writing.slide_writer import OpenAICompatibleSlideWriter
from paperstage.domain.models import DeckSpec, DesignTokens
from paperstage.llm.chat import ChatClient
from paperstage.rendering.layouts import academic_layouts
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.renderer import FixedTemplateRenderer

from .real import prepare_case
from .real_cases import REAL_CASES

_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?%?")
_KEYWORD_GROUPS = {
    "attention": (
        ("attention", "注意力"),
        ("transformer",),
        ("bleu",),
        ("encoder", "编码器"),
        ("decoder", "解码器"),
    ),
    "rag": (
        ("retrieval", "检索"),
        ("generation", "生成"),
        ("knowledge", "知识"),
        ("question", "问题"),
        ("rag",),
    ),
    "lora": (
        ("low-rank", "低秩"),
        ("adaptation", "适配"),
        ("parameters", "参数"),
        ("fine-tuning", "微调"),
        ("gpt",),
    ),
}


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    for candidate in (Path(".env"), Path("../reflow/.env"), Path("../../reflow/.env")):
        if candidate.is_file():
            load_dotenv(candidate, override=False)
            return


def _quality(
    deck: DeckSpec,
    evidence,
    expected_topics: tuple[str, ...],
    expected_keywords: tuple[tuple[str, ...], ...],
    output_dir: Path,
) -> dict:
    receipt = FixedTemplateRenderer().render(deck, output_dir)
    qa = RenderQA(require_screenshots=False).review(deck, receipt)
    output_text = " ".join(
        f"{slide.title} {slide.key_message} {' '.join(slide.bullets)}"
        for slide in deck.slides
    )
    outline_text = " ".join(
        f"{slide.title} {slide.key_message}" for slide in deck.slides
    )
    topic_coverage = {
        topic: topic in outline_text for topic in expected_topics
    }
    keyword_coverage = 1.0
    if expected_keywords:
        lowered = output_text.lower()
        keyword_coverage = round(
            sum(
                any(alternative.lower() in lowered for alternative in group)
                for group in expected_keywords
            )
            / len(expected_keywords),
            3,
        )
    citation_coverage = round(
        sum(1 for slide in deck.slides if slide.evidence_ids)
        / max(1, len(deck.slides)),
        3,
    )
    evidence_text = " ".join(
        f"{item.summary} {item.quote}" for item in evidence.items
    )
    evidence_numbers = set(_NUMBER_RE.findall(evidence_text))
    output_numbers = set(_NUMBER_RE.findall(output_text))
    number_grounding = (
        1.0
        if not output_numbers
        else round(len(output_numbers & evidence_numbers) / len(output_numbers), 3)
    )
    visual_coverage = round(
        sum(1 for slide in deck.slides if slide.visual)
        / max(1, len(deck.slides)),
        3,
    )
    render_passed = receipt.passed and not receipt.overflow_slides and qa.passed
    quality_score = round(
        0.25 * sum(topic_coverage.values()) / max(1, len(topic_coverage))
        + 0.25 * keyword_coverage
        + 0.20 * citation_coverage
        + 0.15 * number_grounding
        + 0.15 * (1.0 if render_passed else 0.0),
        3,
    )
    return {
        "quality_score": quality_score,
        "topic_coverage": topic_coverage,
        "keyword_coverage": keyword_coverage,
        "citation_coverage": citation_coverage,
        "number_grounding": number_grounding,
        "visual_coverage": visual_coverage,
        "render_passed": render_passed,
        "qa_errors": len(qa.blocking),
        "overflow_slides": len(receipt.overflow_slides),
        "slides": len(deck.slides),
        "pptx_path": receipt.pptx_path,
    }


def _signature(deck: DeckSpec) -> dict:
    return {
        "slides": [
            {
                "slide_id": slide.slide_id,
                "title": slide.title,
                "key_message": slide.key_message,
                "bullets": slide.bullets,
                "evidence_ids": slide.evidence_ids,
                "visual_kind": slide.visual.kind.value if slide.visual else None,
            }
            for slide in deck.slides
        ]
    }


def _build_deck(paper, outline, slides) -> DeckSpec:
    deck = DeckSpec(
        paper=paper,
        outline=outline,
        slides=slides,
        design=DesignTokens(),
        layouts=academic_layouts(),
    )
    deck.validate_outline()
    deck.validate_layouts()
    return deck


def run_one(case: dict, mode: str, output_root: Path, trial: int) -> dict:
    chat = ChatClient()
    chat.usage.reset()
    keyword_groups = _KEYWORD_GROUPS.get(
        case["id"],
        tuple((keyword,) for keyword in case["expected_keywords"]),
    )
    outline = HeuristicDirector().plan(case["evidence"], "答辩委员会", 900)
    outline.validate_evidence(case["evidence"])
    start = time.perf_counter()
    try:
        if mode == "single":
            writer = OpenAICompatibleSlideWriter(complete=chat.complete)
        elif mode in {"multi-serial", "multi-parallel", "multi-revision"}:
            writer = SpecialistSlideWriter(
                TextSlideAgent(chat),
                VisualSlideAgent(chat),
                TableSlideAgent(),
                parallel_workers=1 if mode == "multi-serial" else 3,
            )
        else:
            raise ValueError(f"未知模式：{mode}")
        slides = writer.write(
            outline,
            case["evidence"],
            DesignTokens(),
            academic_layouts(),
        )
        deck = _build_deck(case["paper"], outline, slides)
        revisions = []
        if mode == "multi-revision":
            outcome = RevisionLoop(
                LLMSlideReviser(chat),
                FixedTemplateRenderer(),
                RenderQA(require_screenshots=False),
                max_rounds=1,
                max_slides=2,
                use_examiner=False,
            ).run(
                deck,
                output_root / case["id"] / mode / f"trial-{trial}",
            )
            deck = outcome.deck
            revisions = [record.model_dump(mode="json") for record in outcome.revisions]
        elapsed = round(time.perf_counter() - start, 3)
        quality = _quality(
            deck,
            case["evidence"],
            case["expected_topics"],
            keyword_groups,
            output_root / case["id"] / mode / f"trial-{trial}",
        )
        return {
            "case_id": case["id"],
            "mode": mode,
            "trial": trial,
            "ok": True,
            "wall_seconds": elapsed,
            "usage": chat.usage.snapshot().__dict__,
            "quality": quality,
            "revisions": revisions,
            "signature": _signature(deck),
        }
    except Exception as exc:
        return {
            "case_id": case["id"],
            "mode": mode,
            "trial": trial,
            "ok": False,
            "wall_seconds": round(time.perf_counter() - start, 3),
            "usage": chat.usage.snapshot().__dict__,
            "error": str(exc),
        }


def _aggregate(results: list[dict]) -> dict:
    by_mode: dict[str, list[dict]] = {}
    for result in results:
        by_mode.setdefault(result["mode"], []).append(result)
    summary = {}
    for mode, items in by_mode.items():
        ok = [item for item in items if item["ok"]]
        summary[mode] = {
            "runs": len(items),
            "failures": len(items) - len(ok),
            "failure_rate": round((len(items) - len(ok)) / max(1, len(items)), 3),
            "avg_wall_seconds": round(
                sum(item["wall_seconds"] for item in ok) / max(1, len(ok)), 3
            ),
            "avg_quality_score": round(
                sum(item["quality"]["quality_score"] for item in ok) / max(1, len(ok)),
                3,
            ),
            "avg_total_tokens": round(
                sum(item["usage"]["total_tokens"] for item in ok) / max(1, len(ok)),
                1,
            ),
            "avg_calls": round(
                sum(item["usage"]["calls"] for item in ok) / max(1, len(ok)), 1
            ),
        }
    return summary


def _write_markdown(report: dict, path: Path) -> None:
    lines = [
        "# 单 Agent 基线对比",
        "",
        "同一批论文、同一大纲、同一模型；只替换 Writer 组织方式。",
        "",
        "| 模式 | 运行 | 失败率 | 平均时延(s) | 平均质量分 | 平均 token | 平均调用 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for mode, item in report["summary"].items():
        lines.append(
            f"| {mode} | {item['runs']} | {item['failure_rate'] * 100:.0f}% "
            f"| {item['avg_wall_seconds']:.2f} | {item['avg_quality_score']:.3f} "
            f"| {item['avg_total_tokens']:.0f} | {item['avg_calls']:.1f} |"
        )
    lines.extend(
        [
            "",
            "质量分 = 主题覆盖 25% + 关键词覆盖 25% + 引用覆盖 20% "
            "+ 数字可追溯 15% + 渲染通过 15%。",
            "",
            "| 用例 | 模式 | 成功 | 时延(s) | 质量分 | 引用 | 数字追溯 | token |",
            "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for item in report["results"]:
        quality = item.get("quality", {})
        lines.append(
            f"| {item['case_id']} | {item['mode']} | {'是' if item['ok'] else '否'} "
            f"| {item['wall_seconds']:.2f} | {quality.get('quality_score', 0):.3f} "
            f"| {quality.get('citation_coverage', 0):.3f} "
            f"| {quality.get('number_grounding', 0):.3f} "
            f"| {item['usage']['total_tokens']} |"
        )
    lines.extend(
        [
            "",
            "> 这是规则质量分，不替代真实答辩评委打分；失败运行按 0 质量处理。",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    _load_env()
    parser = argparse.ArgumentParser(description="单 Agent vs 多角色 Writer 对比")
    parser.add_argument(
        "--case-ids",
        default="attention,rag,lora",
        help="逗号分隔的论文 ID，默认取 3 篇做对照",
    )
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument(
        "--modes",
        default="single,multi-parallel",
        help="逗号分隔：single、multi-serial、multi-parallel、multi-revision",
    )
    parser.add_argument("--output", type=Path, default=Path("var/benchmarks/writer-baseline"))
    parser.add_argument(
        "--report",
        type=Path,
        default=Path("var/benchmarks/writer-baseline.json"),
    )
    parser.add_argument(
        "--markdown",
        type=Path,
        default=Path("var/benchmarks/writer-baseline.md"),
    )
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials 至少为 1")
    ids = [item.strip() for item in args.case_ids.split(",") if item.strip()]
    modes = [item.strip() for item in args.modes.split(",") if item.strip()]
    allowed_modes = {"single", "multi-serial", "multi-parallel", "multi-revision"}
    if not modes or any(mode not in allowed_modes for mode in modes):
        parser.error("--modes 包含未知模式")
    metadata = {item["id"]: item for item in REAL_CASES}
    missing = [case_id for case_id in ids if case_id not in metadata]
    if missing:
        parser.error("未知用例：" + "、".join(missing))

    cases = [
        prepare_case(
            metadata[case_id],
            Path("var/real-eval/cache"),
            Path("var/real-eval/papers"),
        )
        for case_id in ids
    ]
    results = []
    for case in cases:
        for mode in modes:
            for trial in range(1, args.trials + 1):
                print(f"{case['id']} {mode} trial {trial} ...", flush=True)
                results.append(run_one(case, mode, args.output, trial))
    report = {
        "cases": ids,
        "trials": args.trials,
        "modes": modes,
        "model": __import__("os").getenv("LLM_MODEL", ""),
        "summary": _aggregate(results),
        "results": results,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _write_markdown(report, args.markdown)
    for mode, item in report["summary"].items():
        print(
            f"{mode}: 失败 {item['failures']}/{item['runs']}，"
            f"时延 {item['avg_wall_seconds']:.2f}s，"
            f"质量 {item['avg_quality_score']:.3f}，"
            f"token {item['avg_total_tokens']:.0f}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

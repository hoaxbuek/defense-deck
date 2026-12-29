import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from math import sqrt
from pathlib import Path
from statistics import mean, stdev

from paperstage.features.outline.director import HeuristicDirector
from paperstage.features.slide_review.revision import LLMSlideReviser, RevisionLoop
from paperstage.features.writing.slide_agents import (
    SpecialistSlideWriter,
    TableSlideAgent,
    TextSlideAgent,
    VisualSlideAgent,
)
from paperstage.features.writing.slide_writer import OpenAICompatibleSlideWriter
from paperstage.domain.models import DeckSpec, DesignTokens, EvidenceKind
from paperstage.language import normalize
from paperstage.llm.chat import ChatClient
from paperstage.rendering.layouts import academic_layouts
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.renderer import FixedTemplateRenderer

from .real import prepare_case
from .real_cases import REAL_CASES
from .run import _coverage_ratio, _deck_kinds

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


def _load_env(env_file: Path | None = None) -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    candidate = env_file or Path(".env")
    if candidate.is_file():
        load_dotenv(candidate, override=False)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _provenance() -> dict:
    root = Path(__file__).resolve().parents[1]
    try:
        revision = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip()
        dirty = subprocess.run(
            ["git", "-C", str(root), "diff", "--quiet"], check=False
        ).returncode != 0
    except (OSError, subprocess.SubprocessError):
        revision, dirty = "", True
    sources = [
        "evals/compare.py",
        "evals/parallel.py",
        "evals/real.py",
        "evals/real_cases.py",
        "src/paperstage/features/outline/director.py",
        "src/paperstage/features/writing/slide_agents.py",
        "src/paperstage/features/writing/slide_writer.py",
        "src/paperstage/features/slide_review/revision.py",
        "src/paperstage/rendering/renderer.py",
        "src/paperstage/rendering/qa.py",
    ]
    return {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "code_revision": revision,
        "code_dirty": dirty,
        "python": sys.version.split()[0],
        "source_sha256": {
            name: _sha256(root / name) for name in sources if (root / name).is_file()
        },
    }


def _quality(
    deck: DeckSpec,
    evidence,
    expected_kinds: tuple[EvidenceKind, ...],
    expected_keywords: tuple[tuple[str, ...], ...],
    output_dir: Path,
) -> dict:
    receipt = FixedTemplateRenderer().render(deck, output_dir)
    qa = RenderQA(require_screenshots=False).review(deck, receipt)
    output_text = " ".join(
        f"{slide.title} {slide.key_message} {' '.join(slide.bullets)}"
        for slide in deck.slides
    )
    kind_coverage = {
        kind.value: kind in _deck_kinds(deck, evidence) for kind in expected_kinds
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
        0.25 * _coverage_ratio(kind_coverage)
        + 0.25 * keyword_coverage
        + 0.20 * citation_coverage
        + 0.15 * number_grounding
        + 0.15 * (1.0 if render_passed else 0.0),
        3,
    )
    return {
        "quality_score": quality_score,
        "kind_coverage": kind_coverage,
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


def _build_deck(paper, outline, slides, language: str) -> DeckSpec:
    deck = DeckSpec(
        paper=paper,
        outline=outline,
        slides=slides,
        design=DesignTokens(),
        layouts=academic_layouts(),
        output_language=language,
    )
    deck.validate_outline()
    deck.validate_layouts()
    return deck


def run_one(case: dict, mode: str, output_root: Path, trial: int, model: str | None = None) -> dict:
    chat = ChatClient(model=model or None)
    chat.usage.reset()
    run_dir = output_root / case["id"] / re.sub(r"[^\w.-]+", "-", chat.model) / mode / f"trial-{trial}"
    keyword_groups = _KEYWORD_GROUPS.get(
        case["id"],
        tuple((keyword,) for keyword in case["expected_keywords"]),
    )
    language = normalize(case["paper"].language)
    audience = "Defense committee" if language == "en" else "答辩委员会"
    outline = HeuristicDirector(language=language).plan(case["evidence"], audience, 900)
    outline.validate_evidence(case["evidence"])
    start = time.perf_counter()
    try:
        if mode == "single":
            writer = OpenAICompatibleSlideWriter(complete=chat.complete, language=language)
        elif mode in {"multi-serial", "multi-parallel", "multi-revision"}:
            writer = SpecialistSlideWriter(
                TextSlideAgent(chat, language=language),
                VisualSlideAgent(chat, language=language),
                TableSlideAgent(language=language),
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
        deck = _build_deck(case["paper"], outline, slides, language)
        revisions = []
        if mode == "multi-revision":
            outcome = RevisionLoop(
                LLMSlideReviser(chat, language=language),
                FixedTemplateRenderer(),
                RenderQA(require_screenshots=False),
                max_rounds=1,
                max_slides=2,
                use_examiner=False,
            ).run(
                deck,
                run_dir,
            )
            deck = outcome.deck
            revisions = [record.model_dump(mode="json") for record in outcome.revisions]
        elapsed = round(time.perf_counter() - start, 3)
        quality = _quality(
            deck,
            case["evidence"],
            case["expected_kinds"],
            keyword_groups,
            run_dir,
        )
        deck_path = run_dir / "deck.json"
        deck_path.write_text(deck.model_dump_json(indent=2), encoding="utf-8")
        return {
            "case_id": case["id"],
            "model": chat.model,
            "mode": mode,
            "trial": trial,
            "ok": True,
            "wall_seconds": elapsed,
            "usage": chat.usage.snapshot().__dict__,
            "quality": quality,
            "revisions": revisions,
            "signature": _signature(deck),
            "input": case.get("input", {}),
            "deck_path": str(deck_path),
        }
    except Exception as exc:
        return {
            "case_id": case["id"],
            "model": chat.model,
            "mode": mode,
            "trial": trial,
            "ok": False,
            "wall_seconds": round(time.perf_counter() - start, 3),
            "usage": chat.usage.snapshot().__dict__,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "input": case.get("input", {}),
        }


def _percentile(values: list[float], ratio: float = 0.95) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int((len(ordered) - 1) * ratio + 0.5))
    return round(ordered[index], 3)


def _aggregate(results: list[dict]) -> list[dict]:
    groups: dict[tuple[str, str], list[dict]] = {}
    for result in results:
        groups.setdefault((result.get("model", ""), result["mode"]), []).append(result)
    summary = []
    for (model, mode), items in sorted(groups.items()):
        ok = [item for item in items if item["ok"]]
        quality_with_failures = [
            item.get("quality", {}).get("quality_score", 0.0) for item in items
        ]
        avg_quality = mean(quality_with_failures)
        margin = 1.96 * stdev(quality_with_failures) / sqrt(len(items)) if len(items) > 1 else None
        summary.append({
            "model": model,
            "mode": mode,
            "runs": len(items),
            "failures": len(items) - len(ok),
            "failure_rate": round((len(items) - len(ok)) / max(1, len(items)), 3),
            "avg_wall_seconds": round(mean(item["wall_seconds"] for item in items), 3),
            "avg_success_wall_seconds": round(
                mean(item["wall_seconds"] for item in ok), 3
            ) if ok else None,
            "p95_wall_seconds": _percentile([item["wall_seconds"] for item in items]),
            "avg_quality_score": round(
                mean(item["quality"]["quality_score"] for item in ok), 3
            ) if ok else None,
            "avg_quality_with_failures": round(avg_quality, 3),
            "quality_with_failures_ci95": (
                [round(max(0, avg_quality - margin), 3), round(min(1, avg_quality + margin), 3)]
                if margin is not None else None
            ),
            "avg_total_tokens": round(mean(item["usage"]["total_tokens"] for item in items), 1),
            "avg_calls": round(mean(item["usage"]["calls"] for item in items), 1),
        })
    return summary


def _write_markdown(report: dict, path: Path) -> None:
    provenance = report["provenance"]
    lines = [
        "# 单 Agent 基线对比",
        "",
        "同一批论文、同一大纲；只替换 Writer 组织方式。失败运行计入时延、Token 和失败计零质量分。",
        "",
        f"- Generated: `{provenance['generated_at']}`",
        f"- Code: `{provenance['code_revision']}` · dirty: `{provenance['code_dirty']}`",
        f"- Cases: `{', '.join(report['cases'])}` · trials: `{report['trials']}`",
        "",
        "| 模型 | 模式 | 运行 | 失败率 | 全量平均时延(s) | P95(s) | 成功质量分 | 失败计零质量分 | 95% CI | 平均 token | 平均调用 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |",
    ]
    for item in report["summary"]:
        quality = f"{item['avg_quality_score']:.3f}" if item["avg_quality_score"] is not None else "-"
        interval = item["quality_with_failures_ci95"]
        ci = f"{interval[0]:.3f}–{interval[1]:.3f}" if interval else "-"
        lines.append(
            f"| `{item['model']}` | {item['mode']} | {item['runs']} | {item['failure_rate'] * 100:.0f}% "
            f"| {item['avg_wall_seconds']:.2f} | {item['p95_wall_seconds']:.2f} | {quality} "
            f"| {item['avg_quality_with_failures']:.3f} | {ci} "
            f"| {item['avg_total_tokens']:.0f} | {item['avg_calls']:.1f} |"
        )
    lines.extend(
        [
            "",
            "规则质量分 = 证据类型覆盖 25% + 关键词覆盖 25% + 引用覆盖 20% + 数字可追溯 15% + 渲染通过 15%。",
            "CI 是失败计零质量分均值的正态近似区间，只反映本次重复运行，不替代外部评审。",
            "",
            "| 用例 | 模型 | 模式 | Trial | 成功 | 时延(s) | 质量分 | 引用 | 数字追溯 | token | 错误 |",
            "| --- | --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | --- |",
        ]
    )
    for item in report["results"]:
        quality = item.get("quality", {})
        lines.append(
            f"| {item['case_id']} | `{item['model']}` | {item['mode']} | {item['trial']} "
            f"| {'是' if item['ok'] else '否'} | {item['wall_seconds']:.2f} "
            f"| {quality.get('quality_score', 0):.3f} | {quality.get('citation_coverage', 0):.3f} "
            f"| {quality.get('number_grounding', 0):.3f} | {item['usage']['total_tokens']} "
            f"| {item.get('error', '').replace('|', '/')[:120]} |"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="单 Agent vs 多角色 Writer 对比")
    parser.add_argument(
        "--case-ids",
        default="attention,rag,lora",
        help="逗号分隔的论文 ID，默认取 3 篇做对照",
    )
    parser.add_argument("--trials", type=int, default=1)
    parser.add_argument("--models", default="", help="逗号分隔模型名；默认使用 LLM_MODEL")
    parser.add_argument("--env-file", type=Path, help="显式模型环境文件，不读取其他项目配置")
    parser.add_argument("--cache-dir", type=Path, default=Path("var/real-eval/cache"))
    parser.add_argument("--paper-dir", type=Path, default=Path("var/real-eval/papers"))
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
    _load_env(args.env_file)
    models = [item.strip() for item in args.models.split(",") if item.strip()]
    if not models:
        models = [os.getenv("LLM_MODEL", "")]
    if any(not model for model in models):
        parser.error("缺少 LLM_MODEL，或通过 --models 显式指定模型")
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
            args.cache_dir,
            args.paper_dir,
        )
        for case_id in ids
    ]
    results = []
    for model in models:
        for case in cases:
            for mode in modes:
                for trial in range(1, args.trials + 1):
                    print(f"{model} {case['id']} {mode} trial {trial} ...", flush=True)
                    results.append(run_one(case, mode, args.output, trial, model))
    report = {
        "provenance": _provenance(),
        "cases": ids,
        "trials": args.trials,
        "modes": modes,
        "models": models,
        "summary": _aggregate(results),
        "results": results,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _write_markdown(report, args.markdown)
    for item in report["summary"]:
        print(
            f"{item['model']} {item['mode']}: 失败 {item['failures']}/{item['runs']}，"
            f"全量时延 {item['avg_wall_seconds']:.2f}s，"
            f"失败计零质量 {item['avg_quality_with_failures']:.3f}，"
            f"token {item['avg_total_tokens']:.0f}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())

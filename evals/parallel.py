import argparse
import json
import os
import re
import sys
from pathlib import Path

from .compare import _aggregate, _load_env, _provenance, run_one
from .real import prepare_case
from .real_cases import REAL_CASES

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[\u4e00-\u9fff]")


def _tokens(text: str) -> set[str]:
    return {token.lower() for token in _TOKEN_RE.findall(text)}


def _signature_similarity(left: dict | None, right: dict | None) -> dict:
    if not left or not right:
        return {"content": 0.0, "evidence": 0.0, "structure": 0.0}
    left_slides = {slide["slide_id"]: slide for slide in left["slides"]}
    right_slides = {slide["slide_id"]: slide for slide in right["slides"]}
    ids = sorted(set(left_slides) & set(right_slides))
    text_scores = []
    evidence_scores = []
    structure = 0
    for slide_id in ids:
        first, second = left_slides[slide_id], right_slides[slide_id]
        first_text = " ".join([first["title"], first["key_message"], *first["bullets"]])
        second_text = " ".join([second["title"], second["key_message"], *second["bullets"]])
        a, b = _tokens(first_text), _tokens(second_text)
        text_scores.append(len(a & b) / max(1, len(a | b)))
        a_ids, b_ids = set(first["evidence_ids"]), set(second["evidence_ids"])
        evidence_scores.append(len(a_ids & b_ids) / max(1, len(a_ids | b_ids)))
        if first["visual_kind"] == second["visual_kind"]:
            structure += 1
    return {
        "content": round(sum(text_scores) / max(1, len(text_scores)), 3),
        "evidence": round(sum(evidence_scores) / max(1, len(evidence_scores)), 3),
        "structure": round(structure / max(1, len(ids)), 3),
    }


def _summary_item(report, model, mode):
    return next((item for item in report["summary"] if item["model"] == model and item["mode"] == mode), {})


def _write_markdown(report: dict, path: Path) -> None:
    provenance = report["provenance"]
    lines = [
        "# 串行 vs 并行 Writer",
        "",
        f"- Generated: `{provenance['generated_at']}`",
        f"- Code: `{provenance['code_revision']}` · dirty: `{provenance['code_dirty']}`",
        f"- 用例：{', '.join(report['cases'])} · 每个模式重复：{report['trials']} 次",
        "",
        "失败运行计入平均时延、Token 和失败计零质量分。一致性按同一模型、用例和 trial 配对计算。",
    ]
    for model in report["models"]:
        serial = _summary_item(report, model, "multi-serial")
        parallel = _summary_item(report, model, "multi-parallel")
        speedup = report["speedups"].get(model, 0)
        consistency = report["consistency"][model]
        lines.extend([
            "",
            f"## `{model}`",
            "",
            f"- 串行全量平均时延：{serial.get('avg_wall_seconds', 0):.2f}s",
            f"- 并行(3) 全量平均时延：{parallel.get('avg_wall_seconds', 0):.2f}s",
            f"- 平均时延加速比：{speedup:.2f}x",
            f"- 串行/并行失败率：{serial.get('failure_rate', 0) * 100:.0f}% / {parallel.get('failure_rate', 0) * 100:.0f}%",
            f"- 内容一致性：{consistency['content']:.3f} · 证据一致性：{consistency['evidence']:.3f} · 结构一致率：{consistency['structure']:.3f}",
        ])
    lines.extend([
        "",
        "| 模型 | 模式 | 运行 | 失败率 | 全量平均时延(s) | 成功质量分 | 失败计零质量分 | token/次 | 调用/次 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ])
    for item in report["summary"]:
        quality = f"{item['avg_quality_score']:.3f}" if item["avg_quality_score"] is not None else "-"
        lines.append(
            f"| `{item['model']}` | {item['mode']} | {item['runs']} | {item['failure_rate'] * 100:.0f}% "
            f"| {item['avg_wall_seconds']:.2f} | {quality} | {item['avg_quality_with_failures']:.3f} "
            f"| {item['avg_total_tokens']:.0f} | {item['avg_calls']:.1f} |"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="串行 vs 并行 Writer 对照")
    parser.add_argument("--case-ids", default="attention,rag")
    parser.add_argument("--trials", type=int, default=2)
    parser.add_argument("--models", default="", help="逗号分隔模型名；默认使用 LLM_MODEL")
    parser.add_argument("--env-file", type=Path, help="显式模型环境文件，不读取其他项目配置")
    parser.add_argument("--cache-dir", type=Path, default=Path("var/real-eval/cache"))
    parser.add_argument("--paper-dir", type=Path, default=Path("var/real-eval/papers"))
    parser.add_argument("--output", type=Path, default=Path("var/benchmarks/parallel"))
    parser.add_argument("--report", type=Path, default=Path("var/benchmarks/parallel.json"))
    parser.add_argument("--markdown", type=Path, default=Path("var/benchmarks/parallel.md"))
    args = parser.parse_args()
    _load_env(args.env_file)
    models = [item.strip() for item in args.models.split(",") if item.strip()]
    if not models:
        models = [os.getenv("LLM_MODEL", "")]
    if any(not model for model in models):
        parser.error("缺少 LLM_MODEL，或通过 --models 显式指定模型")
    ids = [item.strip() for item in args.case_ids.split(",") if item.strip()]
    metadata = {item["id"]: item for item in REAL_CASES}
    missing = [case_id for case_id in ids if case_id not in metadata]
    if missing:
        parser.error("未知用例：" + "、".join(missing))
    if args.trials < 1:
        parser.error("--trials 至少为 1")

    cases = [prepare_case(metadata[case_id], args.cache_dir, args.paper_dir) for case_id in ids]
    results = []
    for model in models:
        for case in cases:
            for mode in ("multi-serial", "multi-parallel"):
                for trial in range(1, args.trials + 1):
                    print(f"{model} {case['id']} {mode} trial {trial} ...", flush=True)
                    results.append(run_one(case, mode, args.output, trial, model))
    index = {
        (item["model"], item["case_id"], item["mode"], item["trial"]): item for item in results
    }
    consistency = {}
    speedups = {}
    for model in models:
        paired = []
        for case_id in ids:
            for trial in range(1, args.trials + 1):
                serial = index.get((model, case_id, "multi-serial", trial))
                parallel = index.get((model, case_id, "multi-parallel", trial))
                paired.append(_signature_similarity(
                    serial.get("signature") if serial and serial["ok"] else None,
                    parallel.get("signature") if parallel and parallel["ok"] else None,
                ))
        consistency[model] = {
            key: round(sum(item[key] for item in paired) / max(1, len(paired)), 3)
            for key in ("content", "evidence", "structure")
        }
        serial_items = [item for item in results if item["model"] == model and item["mode"] == "multi-serial"]
        parallel_items = [item for item in results if item["model"] == model and item["mode"] == "multi-parallel"]
        serial_avg = sum(item["wall_seconds"] for item in serial_items) / max(1, len(serial_items))
        parallel_avg = sum(item["wall_seconds"] for item in parallel_items) / max(1, len(parallel_items))
        speedups[model] = round(serial_avg / parallel_avg, 3) if parallel_avg else 0
    report = {
        "provenance": _provenance(),
        "cases": ids,
        "trials": args.trials,
        "models": models,
        "summary": _aggregate(results),
        "consistency": consistency,
        "speedups": speedups,
        "results": results,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    _write_markdown(report, args.markdown)
    for item in report["summary"]:
        print(
            f"{item['model']} {item['mode']}: 失败 {item['failures']}/{item['runs']}，"
            f"全量时延 {item['avg_wall_seconds']:.2f}s，"
            f"失败计零质量 {item['avg_quality_with_failures']:.3f}"
        )
    print("加速比", speedups)
    return 0


if __name__ == "__main__":
    sys.exit(main())

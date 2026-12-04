import argparse
import json
import re
import sys
from pathlib import Path

from .compare import _aggregate, _load_env, run_one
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
        first_text = " ".join(
            [first["title"], first["key_message"], *first["bullets"]]
        )
        second_text = " ".join(
            [second["title"], second["key_message"], *second["bullets"]]
        )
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


def _write_markdown(report: dict, path: Path) -> None:
    summary = report["summary"]
    serial = summary.get("multi-serial", {})
    parallel = summary.get("multi-parallel", {})
    speedup = (
        serial.get("avg_wall_seconds", 0) / parallel.get("avg_wall_seconds", 1)
        if parallel.get("avg_wall_seconds")
        else 0
    )
    lines = [
        "# 串行 vs 并行 Writer",
        "",
        f"- 用例：{', '.join(report['cases'])}",
        f"- 每个模式重复：{report['trials']} 次",
        f"- 串行平均时延：{serial.get('avg_wall_seconds', 0):.2f}s",
        f"- 并行(3) 平均时延：{parallel.get('avg_wall_seconds', 0):.2f}s",
        f"- 时延加速比：{speedup:.2f}x",
        f"- 并行失败率：{parallel.get('failure_rate', 0) * 100:.0f}%",
        f"- 串行失败率：{serial.get('failure_rate', 0) * 100:.0f}%",
        f"- 内容一致性：{report['consistency']['content']:.3f}",
        f"- 证据一致性：{report['consistency']['evidence']:.3f}",
        f"- 结构一致率：{report['consistency']['structure']:.3f}",
        "",
        "| 模式 | 运行 | 失败率 | 平均时延(s) | 平均质量分 | token/次 | 调用/次 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for mode, item in summary.items():
        lines.append(
            f"| {mode} | {item['runs']} | {item['failure_rate'] * 100:.0f}% "
            f"| {item['avg_wall_seconds']:.2f} | {item['avg_quality_score']:.3f} "
            f"| {item['avg_total_tokens']:.0f} | {item['avg_calls']:.1f} |"
        )
    lines.extend(
        [
            "",
            "一致性按同一用例、同一 trial 的串行/并行输出计算；"
            "内容为词集合 Jaccard，证据为 evidence_id Jaccard，结构为视觉类型一致率。",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    _load_env()
    parser = argparse.ArgumentParser(description="串行 vs 并行 Writer 对照")
    parser.add_argument("--case-ids", default="attention,rag")
    parser.add_argument("--trials", type=int, default=2)
    parser.add_argument("--output", type=Path, default=Path("var/benchmarks/parallel"))
    parser.add_argument(
        "--report", type=Path, default=Path("var/benchmarks/parallel.json")
    )
    parser.add_argument(
        "--markdown", type=Path, default=Path("var/benchmarks/parallel.md")
    )
    args = parser.parse_args()
    ids = [item.strip() for item in args.case_ids.split(",") if item.strip()]
    metadata = {item["id"]: item for item in REAL_CASES}
    missing = [case_id for case_id in ids if case_id not in metadata]
    if missing:
        parser.error("未知用例：" + "、".join(missing))
    if args.trials < 1:
        parser.error("--trials 至少为 1")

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
        for mode in ("multi-serial", "multi-parallel"):
            for trial in range(1, args.trials + 1):
                print(f"{case['id']} {mode} trial {trial} ...", flush=True)
                results.append(run_one(case, mode, args.output, trial))
    paired = []
    index = {
        (item["case_id"], item["mode"], item["trial"]): item for item in results
    }
    for case_id in ids:
        for trial in range(1, args.trials + 1):
            serial = index.get((case_id, "multi-serial", trial))
            parallel = index.get((case_id, "multi-parallel", trial))
            paired.append(
                _signature_similarity(
                    serial.get("signature") if serial and serial["ok"] else None,
                    parallel.get("signature") if parallel and parallel["ok"] else None,
                )
            )
    consistency = {
        key: round(sum(item[key] for item in paired) / max(1, len(paired)), 3)
        for key in ("content", "evidence", "structure")
    }
    report = {
        "cases": ids,
        "trials": args.trials,
        "model": __import__("os").getenv("LLM_MODEL", ""),
        "summary": _aggregate(results),
        "consistency": consistency,
        "results": results,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _write_markdown(report, args.markdown)
    for mode, item in report["summary"].items():
        print(
            f"{mode}: 失败 {item['failures']}/{item['runs']}，"
            f"时延 {item['avg_wall_seconds']:.2f}s，"
            f"质量 {item['avg_quality_score']:.3f}"
        )
    print("一致性", consistency)
    return 0


if __name__ == "__main__":
    sys.exit(main())

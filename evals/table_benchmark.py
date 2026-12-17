"""Curated table/chart extraction planning benchmark.

These cases are **synthetic/curated planning benchmarks**: they check whether
``NativeChartPlanner`` makes the expected chart decision, picks the right
chart type, selects the right series/categories and parses values from
structured rows. They do NOT measure OCR glyph accuracy on PDF tables.

Use ``--cache-dir var/real-eval/cache`` to additionally run the planner over
real cached tables extracted by ``evals.real`` (EvidenceIndex JSON). Those
real tables have no ground-truth labels here, so they are reported as
observational extraction coverage, not accuracy.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from paperstage.rendering.charts import NativeChartPlanner
from paperstage.rendering.tables import infer_header_depth

FIELD_ORDER = ("decision", "header_depth", "chart_type", "series", "categories", "values")

CASES: list[dict] = [
    {
        "id": "merged-header-bleu-cost",
        "category": "merged-header",
        "title": "主实验结果：机器翻译",
        "rows": [
            ["Model", "BLEU", "", "Training Cost (FLOPs)", ""],
            ["", "EN-DE", "EN-FR", "EN-DE", "EN-FR"],
            ["ByteNet [18]", "23.75", "", "", ""],
            ["Deep-Att + PosUnk [39]", "", "39.2", "", "1.0 · 10^20"],
            ["GNMT + RL [38]", "24.6", "39.92", "2.3 · 10^19", "1.4 · 10^20"],
            ["ConvS2S [9]", "25.16", "40.46", "9.6 · 10^18", "1.5 · 10^20"],
            ["MoE [32]", "26.03", "40.56", "2.0 · 10^19", "1.2 · 10^20"],
            ["Transformer (big)", "28.4", "41.8", "2.3 · 10^19", ""],
        ],
        "chart": True,
        "header_depth": 2,
        "type": "column",
        "series": ["BLEU EN-DE", "BLEU EN-FR"],
        "categories": 6,
        "values": [
            [23.75, None, 24.6, 25.16, 26.03, 28.4],
            [None, 39.2, 39.92, 40.46, 40.56, 41.8],
        ],
    },
    {
        "id": "merged-header-docx-repeated-labels",
        "category": "merged-header",
        "title": "对比实验结果",
        "rows": [
            ["方法", "准确率", "准确率", "F1", "F1"],
            ["", "Dev", "Test", "Dev", "Test"],
            ["Baseline", "80.1", "79.4", "76.2", "75.8"],
            ["Ours", "86.8", "86.1", "81.4", "81.0"],
        ],
        "chart": True,
        "header_depth": 2,
        "type": "column",
        "series": ["准确率 Dev", "准确率 Test"],
        "categories": 2,
        "values": [[80.1, 86.8], [79.4, 86.1]],
    },
    {
        "id": "merged-header-single-row-depth",
        "category": "merged-header",
        "title": "性能评估结果",
        "rows": [
            ["Method", "Accuracy", "F1"],
            ["Baseline", "81.2", "79.4"],
            ["Ours", "86.8", "84.1"],
        ],
        "chart": True,
        "header_depth": 1,
        "type": "column",
        "series": ["Accuracy"],
        "categories": 2,
        "values": [[81.2, 86.8]],
    },
    {
        "id": "sparse-values-kept",
        "category": "sparse",
        "title": "结果对比",
        "rows": [
            ["Method", "Score"],
            ["A", "71.2"],
            ["B", ""],
            ["C", "74.8"],
            ["D", "0"],
            ["E", "76.1"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Score"],
        "categories": 5,
        "values": [[71.2, None, 74.8, 0.0, 76.1]],
    },
    {
        "id": "sparse-column-dropped",
        "category": "sparse",
        "title": "实验结果",
        "rows": [
            ["Method", "SparseMetric", "Accuracy"],
            ["A", "1.0", "71.2"],
            ["B", "", "73.4"],
            ["C", "", "75.1"],
            ["D", "", "77.8"],
            ["E", "2.0", "79.0"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Accuracy"],
        "categories": 5,
        "values": [[71.2, 73.4, 75.1, 77.8, 79.0]],
    },
    {
        "id": "sparse-too-few-values",
        "category": "sparse",
        "title": "实验结果",
        "rows": [
            ["Method", "Score"],
            ["A", "71.2"],
            ["B", ""],
            ["C", ""],
            ["D", ""],
            ["E", "76.1"],
        ],
        "chart": False,
    },
    {
        "id": "percentage-signs",
        "category": "percentage",
        "title": "评估结果",
        "rows": [
            ["Method", "Success", "Cost"],
            ["A", "72.5%", "10"],
            ["B", "81.0%", "12"],
            ["C", "84.2%", "15"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Success"],
        "categories": 3,
        "values": [[72.5, 81.0, 84.2]],
    },
    {
        "id": "percentage-header-unit",
        "category": "percentage",
        "title": "实验结果",
        "rows": [
            ["Method", "Accuracy (%)"],
            ["A", "72.5"],
            ["B", "81.0"],
            ["C", "84.2"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Accuracy (%)"],
        "categories": 3,
        "values": [[72.5, 81.0, 84.2]],
    },
    {
        "id": "percentage-mixed-units-skipped",
        "category": "percentage",
        "title": "实验结果",
        "rows": [
            ["Method", "Success"],
            ["A", "72.5%"],
            ["B", "81.0"],
            ["C", "84.2%"],
        ],
        "chart": False,
    },
    {
        "id": "scientific-dot-notation",
        "category": "scientific",
        "title": "训练成本对比结果",
        "rows": [
            ["Model", "Training Cost (FLOPs)"],
            ["Base", "1.2 · 10^18"],
            ["Mid", "3.4 · 10^19"],
            ["Ours", "2.0 · 10^19"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Training Cost (FLOPs)"],
        "categories": 3,
        "values": [[1.2e18, 3.4e19, 2.0e19]],
    },
    {
        "id": "scientific-times-notation",
        "category": "scientific",
        "title": "性能对比结果",
        "rows": [
            ["Method", "Cost"],
            ["A", "2.3×10^18"],
            ["B", "4.5x10^18"],
            ["C", "1.0*10^19"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Cost"],
        "categories": 3,
        "values": [[2.3e18, 4.5e18, 1.0e19]],
    },
    {
        "id": "dense-table-dropped",
        "category": "dense",
        "title": "消融实验结果",
        "rows": [["Variant", "Score"]] + [[f"V{i}", str(50 + i)] for i in range(1, 15)],
        "chart": False,
    },
    {
        "id": "dense-table-bar-12-rows",
        "category": "dense",
        "title": "主实验性能对比",
        "rows": [["Model", "Score"]] + [[f"M{i}", str(60 + i)] for i in range(1, 13)],
        "chart": True,
        "type": "bar",
        "series": ["Score"],
        "categories": 12,
        "values": [[float(60 + i) for i in range(1, 13)]],
    },
    {
        "id": "chart-type-bar-9-categories",
        "category": "chart-type",
        "title": "主实验性能对比",
        "rows": [["Model", "Score"]] + [[f"M{i}", str(60 + i)] for i in range(1, 10)],
        "chart": True,
        "type": "bar",
        "series": ["Score"],
        "categories": 9,
    },
    {
        "id": "chart-type-column-8-categories",
        "category": "chart-type",
        "title": "实验结果对比",
        "rows": [["Model", "Score"]] + [[f"M{i}", str(60 + i)] for i in range(1, 9)],
        "chart": True,
        "type": "column",
        "series": ["Score"],
        "categories": 8,
    },
    {
        "id": "non-result-background",
        "category": "non-result",
        "title": "研究背景与问题",
        "rows": [
            ["Item", "Value"],
            ["A", "1"],
            ["B", "2"],
            ["C", "3"],
        ],
        "chart": False,
    },
    {
        "id": "non-result-method",
        "category": "non-result",
        "title": "方法框架与流程",
        "rows": [
            ["Stage", "Latency"],
            ["Parse", "12"],
            ["Plan", "18"],
            ["Render", "25"],
        ],
        "chart": False,
    },
    {
        "id": "non-result-english",
        "category": "non-result",
        "title": "Background and Motivation",
        "language": "en",
        "rows": [
            ["Item", "Value"],
            ["A", "1"],
            ["B", "2"],
            ["C", "3"],
        ],
        "chart": False,
    },
    {
        "id": "english-result-column",
        "category": "chart-type",
        "title": "Experimental Results",
        "language": "en",
        "rows": [
            ["Method", "Accuracy"],
            ["Baseline", "81.2"],
            ["Ours", "86.8"],
            ["Ours + aug", "87.4"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Accuracy"],
        "categories": 3,
        "values": [[81.2, 86.8, 87.4]],
    },
    {
        "id": "all-text-table",
        "category": "series-selection",
        "title": "实验结果",
        "rows": [
            ["Method", "Note"],
            ["A", "fast"],
            ["B", "accurate"],
            ["C", "balanced"],
        ],
        "chart": False,
    },
    {
        "id": "series-first-metric-group",
        "category": "series-selection",
        "title": "实验结果与性能对比",
        "rows": [
            ["Model", "Accuracy", "F1"],
            ["Baseline", "81.2", "79.4"],
            ["Ours", "86.8", "84.1"],
            ["Ours + aug", "87.4", "85.0"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Accuracy"],
        "categories": 3,
        "values": [[81.2, 86.8, 87.4]],
    },
    {
        "id": "series-language-pair-group",
        "category": "series-selection",
        "title": "实验结果对比",
        "rows": [
            ["Method", "BLEU EN-DE", "BLEU EN-FR"],
            ["Base", "24.6", "39.2"],
            ["Ours", "28.4", "41.8"],
        ],
        "chart": True,
        "type": "column",
        "series": ["BLEU EN-DE", "BLEU EN-FR"],
        "categories": 2,
        "values": [[24.6, 28.4], [39.2, 41.8]],
    },
    {
        "id": "series-two-groups-picks-first-two",
        "category": "series-selection",
        "title": "实验结果",
        "rows": [
            ["Model", "Accuracy", "", "F1", ""],
            ["", "Dev", "Test", "Dev", "Test"],
            ["Base", "80.1", "79.4", "76.2", "75.8"],
            ["Ours", "86.8", "86.1", "81.4", "81.0"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Accuracy Dev", "Accuracy Test"],
        "categories": 2,
        "values": [[80.1, 86.8], [79.4, 86.1]],
    },
    {
        "id": "dataset-column-categories",
        "category": "series-selection",
        "title": "实验结果对比",
        "rows": [
            ["Method", "Dataset", "Score"],
            ["Base", "SQuAD", "78.1"],
            ["Ours", "SQuAD", "85.2"],
            ["Base", "MNLI", "80.4"],
            ["Ours", "MNLI", "86.9"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Score"],
        "categories": 4,
        "values": [[78.1, 85.2, 80.4, 86.9]],
    },
    {
        "id": "dataset-missing-value",
        "category": "series-selection",
        "title": "实验结果",
        "rows": [
            ["Method", "Dataset", "Score"],
            ["Base", "SQuAD", "78.1"],
            ["Ours", "", "85.2"],
            ["Base", "MNLI", "80.4"],
        ],
        "chart": False,
    },
    {
        "id": "index-column-ignored",
        "category": "series-selection",
        "title": "实验结果",
        "rows": [
            ["ID", "Method", "Accuracy"],
            ["1", "Baseline", "81.2"],
            ["2", "Ours", "86.8"],
            ["3", "Ours + aug", "87.4"],
        ],
        "chart": True,
        "type": "column",
        "series": ["Accuracy"],
        "categories": 3,
        "values": [[81.2, 86.8, 87.4]],
    },
    {
        "id": "too-few-body-rows",
        "category": "edge",
        "title": "实验结果",
        "rows": [
            ["Method", "Score"],
            ["A", "71.2"],
        ],
        "chart": False,
    },
    {
        "id": "no-header-row",
        "category": "edge",
        "title": "实验结果",
        "rows": [
            ["A", "71.2"],
            ["B", "73.4"],
            ["C", "75.1"],
        ],
        "chart": False,
    },
]


def evaluate_case(case: dict) -> dict:
    chart = NativeChartPlanner.plan(
        case["title"], case["rows"], language=case.get("language", "zh")
    )
    expected_chart = bool(case["chart"])
    checks: dict[str, bool] = {"decision": (chart is not None) == expected_chart}
    if "header_depth" in case:
        checks["header_depth"] = infer_header_depth(case["rows"]) == case["header_depth"]
    if chart is not None and expected_chart:
        checks["chart_type"] = chart.chart_type == case.get("type")
        checks["series"] = [series.name for series in chart.series] == case.get("series")
        checks["categories"] = len(chart.categories) == case.get("categories")
        if "values" in case:
            checks["values"] = [series.values for series in chart.series] == case["values"]
    return {
        "id": case["id"],
        "category": case["category"],
        "expected_chart": expected_chart,
        "chart": chart.model_dump() if chart else None,
        "checks": checks,
        "passed": all(checks.values()),
    }


def run(cases: list[dict] | None = None) -> dict:
    cases = CASES if cases is None else cases
    results = [evaluate_case(case) for case in cases]
    fields: dict[str, dict] = {}
    for field in FIELD_ORDER:
        applicable = [result for result in results if field in result["checks"]]
        passed = sum(1 for result in applicable if result["checks"][field])
        fields[field] = {
            "total": len(applicable),
            "passed": passed,
            "pass_rate": round(passed / max(1, len(applicable)), 3),
        }
    passed = sum(1 for result in results if result["passed"])
    return {
        "benchmark": "table-chart-planning",
        "source": "curated-synthetic",
        "total": len(results),
        "passed": passed,
        "pass_rate": round(passed / max(1, len(results)), 3),
        "fields": fields,
        "results": results,
        "notes": [
            "用例是合成的表格→图表规划基准，检验图表决策、类型、系列、类别和数值解析。",
            "它不代表 PDF 表格 OCR 的字形准确率；真实 OCR 评测请用 --cache-dir 查看缓存表格的规划覆盖。",
        ],
    }


def run_cached_tables(cache_dir: Path) -> dict:
    """Run the planner on real cached EvidenceIndex tables (observational)."""
    cache_dir = Path(cache_dir)
    tables: list[dict] = []
    if cache_dir.is_dir():
        for path in sorted(cache_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for item in data.get("items", []) if isinstance(data, dict) else []:
                if not isinstance(item, dict) or item.get("kind") != "table":
                    continue
                rows = item.get("table_rows")
                if not isinstance(rows, list) or not rows:
                    continue
                title = (
                    item.get("figure_label")
                    or item.get("summary")
                    or item.get("quote")
                    or ""
                )
                chart = NativeChartPlanner.plan(str(title), rows)
                tables.append({
                    "paper": path.stem,
                    "evidence_id": item.get("evidence_id"),
                    "title": str(title)[:80],
                    "rows": len(rows),
                    "chartable": chart is not None,
                    "chart_type": chart.chart_type if chart else None,
                })
    chartable = sum(1 for table in tables if table["chartable"])
    return {
        "dir": str(cache_dir),
        "tables": len(tables),
        "chartable": chartable,
        "chartable_rate": round(chartable / max(1, len(tables)), 3),
        "results": tables,
        "note": "真实缓存表格没有人工标注真值，仅统计可规划为图表的比例，不代表 OCR 正确率。",
    }


def write_markdown(report: dict, path: Path) -> None:
    fields = report.get("fields", {})
    lines = [
        "# 表格 → 图表抽取基准",
        "",
        "> 合成/人工整理的**规划基准**，检验图表决策、图表类型、系列选择、类别数与数值解析；",
        "> 不测量 PDF 表格 OCR 的字形准确率。",
        "",
        f"- 用例：{report['total']}",
        f"- 全字段通过：{report['passed']}（{report['pass_rate'] * 100:.0f}%）",
        "",
        "## 字段通过率",
        "",
        "| 字段 | 通过 / 适用 | 通过率 |",
        "| --- | ---: | ---: |",
    ]
    for field in FIELD_ORDER:
        item = fields.get(field)
        if not item:
            continue
        lines.append(
            f"| {field} | {item['passed']} / {item['total']} | {item['pass_rate'] * 100:.0f}% |"
        )
    lines.extend([
        "",
        "## 用例明细",
        "",
        "| 用例 | 类别 | 期望图表 | 决策 | 表头深度 | 类型 | 系列 | 类别数 | 数值 | 通过 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])
    for item in report["results"]:
        checks = item["checks"]
        lines.append(
            f"| {item['id']} | {item['category']} "
            f"| {'是' if item['expected_chart'] else '否'} "
            f"| {'✓' if checks.get('decision') else '×'} "
            f"| {'✓' if checks.get('header_depth', True) else '×'} "
            f"| {'✓' if checks.get('chart_type', True) else '×'} "
            f"| {'✓' if checks.get('series', True) else '×'} "
            f"| {'✓' if checks.get('categories', True) else '×'} "
            f"| {('✓' if checks['values'] else '×') if 'values' in checks else '—'} "
            f"| {'✓' if item['passed'] else '×'} |"
        )
    cached = report.get("real_cached")
    if cached:
        lines.extend([
            "",
            "## 真实缓存表格（观察项）",
            "",
            f"- 缓存目录：`{cached['dir']}`",
            f"- 表格数：{cached['tables']}，可规划为图表：{cached['chartable']}",
            f"- {cached['note']}",
        ])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="表格到图表抽取规划基准")
    parser.add_argument("--report", type=Path, default=Path("var/benchmarks/table-benchmark.json"))
    parser.add_argument("--markdown", type=Path, default=Path("var/benchmarks/table-benchmark.md"))
    parser.add_argument(
        "--cache-dir",
        type=Path,
        help="可选：读取 evals.real 缓存的 EvidenceIndex JSON，额外统计真实表格的规划覆盖",
    )
    args = parser.parse_args()
    report = run()
    if args.cache_dir is not None:
        report["real_cached"] = run_cached_tables(args.cache_dir)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    write_markdown(report, args.markdown)
    print(
        f"表格/图表抽取基准：{report['passed']}/{report['total']} 通过（"
        + "，".join(
            f"{field} {item['passed']}/{item['total']}"
            for field, item in report["fields"].items()
        )
        + "）"
    )
    if "real_cached" in report:
        cached = report["real_cached"]
        print(
            f"真实缓存表格：{cached['tables']} 张，可规划为图表 {cached['chartable']} 张"
            f"（{cached['chartable_rate'] * 100:.0f}%，仅供参考）"
        )
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

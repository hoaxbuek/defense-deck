import argparse
import json
import sys
from pathlib import Path

from paperstage.rendering.charts import NativeChartPlanner

CASES = [
    {
        "id": "attention-table2",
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
        "type": "column",
        "series": ["BLEU EN-DE", "BLEU EN-FR"],
        "categories": 6,
    },
    {
        "id": "accuracy-single-header",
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
    },
    {
        "id": "percentage-table",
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
        "values": [[72.5, 81.0, 84.2]],
        "categories": 3,
    },
    {
        "id": "many-categories",
        "title": "主实验性能对比",
        "rows": [["Model", "Score"]] + [[f"M{i}", str(60 + i)] for i in range(1, 10)],
        "chart": True,
        "type": "bar",
        "series": ["Score"],
        "categories": 9,
    },
    {
        "id": "dense-ablation",
        "title": "消融实验结果",
        "rows": [["Variant", "Score"]] + [[f"V{i}", str(50 + i)] for i in range(1, 15)],
        "chart": False,
    },
    {
        "id": "non-result-title",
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
        "id": "all-text-table",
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
        "id": "sparse-values",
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
        "values": [[71.2, None, 74.8, 0.0, 76.1]],
        "categories": 5,
    },
]


def run() -> dict:
    results = []
    for case in CASES:
        chart = NativeChartPlanner.plan(case["title"], case["rows"])
        expected_chart = case["chart"]
        got_chart = chart is not None
        checks = {"decision": got_chart == expected_chart}
        if chart and expected_chart:
            checks["type"] = chart.chart_type == case["type"]
            checks["series"] = [series.name for series in chart.series] == case["series"]
            checks["categories"] = len(chart.categories) == case["categories"]
            if "values" in case:
                checks["values"] = [series.values for series in chart.series] == case["values"]
        results.append(
            {
                "id": case["id"],
                "expected_chart": expected_chart,
                "chart": chart.model_dump() if chart else None,
                "checks": checks,
                "passed": all(checks.values()),
            }
        )
    passed = sum(1 for item in results if item["passed"])
    return {
        "total": len(results),
        "passed": passed,
        "pass_rate": round(passed / max(1, len(results)), 3),
        "results": results,
    }


def write_markdown(report: dict, path: Path) -> None:
    lines = [
        "# 表格 → 图表抽取基准",
        "",
        f"- 用例：{report['total']}",
        f"- 全字段通过：{report['passed']}（{report['pass_rate'] * 100:.0f}%）",
        "",
        "| 用例 | 期望图表 | 决策 | 类型 | 系列 | 类别数 | 数值 | 通过 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in report["results"]:
        checks = item["checks"]
        lines.append(
            f"| {item['id']} | {'是' if item['expected_chart'] else '否'} "
            f"| {'✓' if checks['decision'] else '×'} "
            f"| {'✓' if checks.get('type', True) else '×'} "
            f"| {'✓' if checks.get('series', True) else '×'} "
            f"| {'✓' if checks.get('categories', True) else '×'} "
            f"| {('✓' if checks['values'] else '×') if 'values' in checks else '—'} "
            f"| {'✓' if item['passed'] else '×'} |"
        )
    lines.extend(
        [
            "",
            "> 仅检验表格数字 → 图表规格的规划正确性，不包含 PDF 表格 OCR 的字形准确率。",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="表格到图表抽取基准")
    parser.add_argument(
        "--report", type=Path, default=Path("var/benchmarks/chart-benchmark.json")
    )
    parser.add_argument(
        "--markdown", type=Path, default=Path("var/benchmarks/chart-benchmark.md")
    )
    args = parser.parse_args()
    report = run()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_markdown(report, args.markdown)
    print(f"图表抽取基准：{report['passed']}/{report['total']} 通过")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    sys.exit(main())

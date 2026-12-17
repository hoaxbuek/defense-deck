"""表格/图表抽取规划基准：覆盖范围、字段通过率、报告输出与缓存表格入口。"""

import json
import sys

from evals import table_benchmark
from evals.table_benchmark import (
    CASES,
    FIELD_ORDER,
    evaluate_case,
    run,
    run_cached_tables,
    write_markdown,
)

REQUIRED_CATEGORIES = {
    "merged-header",
    "sparse",
    "percentage",
    "scientific",
    "dense",
    "non-result",
    "chart-type",
    "series-selection",
}


def test_curated_benchmark_covers_required_categories_and_passes():
    report = run()

    assert report["benchmark"] == "table-chart-planning"
    assert report["source"] == "curated-synthetic"
    assert report["total"] == len(CASES) >= 20
    assert report["passed"] == report["total"]
    assert report["pass_rate"] == 1.0
    categories = {case["category"] for case in CASES}
    assert REQUIRED_CATEGORIES <= categories
    assert len({case["id"] for case in CASES}) == len(CASES)

    assert report["fields"]["decision"] == {
        "total": len(CASES), "passed": len(CASES), "pass_rate": 1.0,
    }
    for field in FIELD_ORDER:
        item = report["fields"][field]
        assert item["total"] > 0, field
        assert item["passed"] == item["total"], field
        assert item["pass_rate"] == 1.0, field
    assert report["fields"]["header_depth"]["total"] >= 3
    assert report["fields"]["values"]["total"] >= 10
    assert any("OCR" in note for note in report["notes"])
    assert all(result["passed"] for result in report["results"])


def test_evaluate_case_reports_per_field_failures():
    case = next(case for case in CASES if case["id"] == "chart-type-bar-9-categories")
    wrong_type = {**case, "type": "column"}

    result = evaluate_case(wrong_type)

    assert result["passed"] is False
    assert result["checks"]["decision"] is True
    assert result["checks"]["chart_type"] is False
    assert result["checks"]["series"] is True

    wrong_decision = {**case, "chart": False}
    decision = evaluate_case(wrong_decision)
    assert decision["checks"]["decision"] is False
    assert decision["passed"] is False


def test_markdown_report_lists_field_rates_and_cases(tmp_path):
    report = run()
    markdown = tmp_path / "table-benchmark.md"

    write_markdown(report, markdown)

    text = markdown.read_text(encoding="utf-8")
    assert "# 表格 → 图表抽取基准" in text
    assert "OCR" in text
    assert "## 字段通过率" in text
    for field in FIELD_ORDER:
        assert f"| {field} |" in text
    assert "## 用例明细" in text
    for case in CASES:
        assert f"| {case['id']} |" in text


def test_smoke_command_writes_json_and_markdown(tmp_path, monkeypatch, capsys):
    report_path = tmp_path / "report.json"
    markdown_path = tmp_path / "report.md"
    monkeypatch.setattr(sys, "argv", [
        "table_benchmark", "--report", str(report_path), "--markdown", str(markdown_path),
    ])

    assert table_benchmark.main() == 0

    data = json.loads(report_path.read_text(encoding="utf-8"))
    assert data["passed"] == data["total"] >= 20
    assert data["fields"]["decision"]["pass_rate"] == 1.0
    assert markdown_path.is_file()
    output = capsys.readouterr().out
    assert "表格/图表抽取基准" in output


def test_optional_cached_real_tables_are_observational(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "paper.json").write_text(json.dumps({
        "paper": {"title": "示例论文", "language": "zh"},
        "items": [
            {
                "evidence_id": "EV-001",
                "kind": "table",
                "quote": "表 1 实验结果对比",
                "summary": "",
                "table_rows": [
                    ["Method", "Accuracy"],
                    ["A", "80.1"],
                    ["B", "90.2"],
                ],
            },
            {
                "evidence_id": "EV-002",
                "kind": "table",
                "quote": "表 2 没有转录",
                "table_rows": None,
            },
            {"evidence_id": "EV-003", "kind": "method", "quote": "方法"},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    cached = run_cached_tables(cache_dir)

    assert cached["tables"] == 1
    assert cached["chartable"] == 1
    assert cached["chartable_rate"] == 1.0
    assert cached["results"][0]["paper"] == "paper"
    assert cached["results"][0]["evidence_id"] == "EV-001"
    assert cached["results"][0]["chart_type"] == "column"
    assert "不代表 OCR" in cached["note"]

    missing = run_cached_tables(tmp_path / "missing")
    assert missing["tables"] == 0 and missing["chartable"] == 0
    assert missing["results"] == []

    # Cached tables only appear in reports when the optional flag is used.
    report = run()
    assert "real_cached" not in report
    report["real_cached"] = cached
    markdown = tmp_path / "cached.md"
    write_markdown(report, markdown)
    assert "真实缓存表格" in markdown.read_text(encoding="utf-8")

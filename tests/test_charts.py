import pytest

from paperstage.domain.models import ResultClaim
from paperstage.rendering.charts import NativeChartPlanner, header_percentages, parse_number


def test_raw_table_percentages_use_only_matching_columns():
    rows = [["模型", "性能"], ["", "准确率（％）", "耗时 (ms)"], ["A", "90", "42"], ["B", "-", "81"]]
    assert header_percentages(rows) == ["90%"]


def test_nested_metadata_preserves_source_cells_and_rejects_cross_dataset_claims():
    rows = [
        ["实验信息", "", "", "性能"],
        ["编号", "模型", "数据集", "准确率 (%)"],
        ["1", "A", "甲", "90"],
        ["2", "B", "乙", "93"],
    ]
    result = NativeChartPlanner.extract("实验结果", rows)
    first, second = result.series[0].cells
    assert (first.method, first.dataset, first.display_value) == ("A", "甲", "90%")
    assert (second.method, second.dataset, second.row, second.column) == ("B", "乙", 4, 4)
    with pytest.raises(ValueError, match="数据集"):
        result.resolve(ResultClaim(fact_id=first.fact_id, compare_to=second.fact_id))


@pytest.mark.parametrize("label", ["序号", "编号", "ID", "No.", "Index"])
def test_index_is_never_selected_as_metric(label):
    rows = [[label, "方法", "数据集", "准确率 (%)"], ["1", "A", "甲", "90"], ["2", "B", "甲", "93"]]
    chart = NativeChartPlanner.plan("实验结果", rows)
    assert chart.series[0].name == "准确率 (%)"
    assert chart.series[0].values == [90, 93]


@pytest.mark.parametrize("missing", ["", "-", "—", "N/A"])
def test_unknown_dataset_keeps_original_table(missing):
    rows = [["模型", "数据集", "准确率"], ["A", missing, "90"], ["B", missing, "93"]]
    assert NativeChartPlanner.extract("实验结果", rows) is None


def test_parse_number_handles_percent_and_scientific() -> None:
    assert parse_number("18.6%") == 18.6
    assert parse_number("2.3 · 10^19") == 2.3e19
    assert parse_number("not a number") is None


def test_native_chart_planner_selects_numeric_result_columns() -> None:
    rows = [
        ["Model", "BLEU EN-DE", "BLEU EN-FR", "Note"],
        ["ByteNet", "23.75", "30.0", "baseline"],
        ["GNMT", "24.6", "39.92", "baseline"],
        ["Transformer", "28.4", "41.8", "本文"],
    ]

    chart = NativeChartPlanner.plan("主实验结果：机器翻译", rows, "EV-001")

    assert chart is not None
    assert chart.chart_type == "column"
    assert chart.categories[0] == "ByteNet"
    assert [series.name for series in chart.series] == [
        "BLEU EN-DE",
        "BLEU EN-FR",
    ]
    assert chart.series[0].values[0] == 23.75


def test_native_chart_planner_handles_two_level_headers_and_one_metric_group() -> None:
    rows = [
        ["Model", "BLEU", "", "Training Cost (FLOPs)", ""],
        ["", "EN-DE", "EN-FR", "EN-DE", "EN-FR"],
        ["ByteNet [18]", "23.75", "", "", ""],
        ["Deep-Att + PosUnk [39]", "", "39.2", "", "1.0 · 10^20"],
        ["GNMT + RL [38]", "24.6", "39.92", "2.3 · 10^19", "1.4 · 10^20"],
        ["ConvS2S [9]", "25.16", "40.46", "9.6 · 10^18", "1.5 · 10^20"],
        ["Transformer (big)", "28.4", "41.8", "2.3 · 10^19", ""],
    ]

    chart = NativeChartPlanner.plan("主实验结果：机器翻译", rows, "EV-001")

    assert chart is not None
    assert chart.title == "BLEU 对比"
    assert chart.categories[0] == "ByteNet [18]"
    assert [series.name for series in chart.series] == [
        "BLEU EN-DE",
        "BLEU EN-FR",
    ]
    assert chart.series[0].values[0] == 23.75
    assert chart.series[1].values[0] is None
    assert chart.series[1].values[1] == 39.2


def test_native_chart_planner_keeps_missing_and_zero_distinct() -> None:
    rows = [
        ["Model", "Accuracy (%)", "Latency (ms)"],
        ["A", "90", "120"],
        ["B", "-", "150"],
        ["C", "0", "300"],
    ]

    chart = NativeChartPlanner.plan("实验结果", rows)

    assert chart is not None
    assert chart.categories == ["A", "B", "C"]
    assert chart.title == "Accuracy (%) 对比"
    assert [series.name for series in chart.series] == ["Accuracy (%)"]
    assert chart.series[0].values == [90.0, None, 0.0]


def test_native_chart_planner_separates_units_under_same_parent_header() -> None:
    rows = [
        ["Model", "Latency", "", "Latency Budget"],
        ["", "CPU (ms)", "GPU (s)", "Budget (ms)"],
        ["A", "100", "0.1", "120"],
        ["B", "200", "0.2", "240"],
    ]

    chart = NativeChartPlanner.plan("实验结果", rows)

    assert chart is not None
    assert [series.name for series in chart.series] == ["Latency CPU (ms)"]


def test_native_chart_planner_skips_non_result_or_dense_tables() -> None:
    rows = [
        ["Item", "Value"],
        ["A", "1"],
        ["B", "2"],
        ["C", "3"],
    ]

    assert NativeChartPlanner.plan("研究背景", rows) is None
    assert NativeChartPlanner.plan("实验结果", rows * 4) is None

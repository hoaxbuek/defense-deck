from defense_deck.rendering.charts import NativeChartPlanner, parse_number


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
    assert chart.series[1].values[0] == 0.0


def test_native_chart_planner_skips_non_result_or_dense_tables() -> None:
    rows = [
        ["Item", "Value"],
        ["A", "1"],
        ["B", "2"],
        ["C", "3"],
    ]

    assert NativeChartPlanner.plan("研究背景", rows) is None
    assert NativeChartPlanner.plan("实验结果", rows * 4) is None

import math
import re
from itertools import zip_longest

from ..domain.models import ChartSeries, ChartSpec, ResultFact, ResultSeries, ResultTable
from ..language import is_english

_RESULT_KEYWORDS = ("结果", "实验", "性能", "对比", "评估", "主实验")
_POWER_RE = re.compile(
    r"^\s*([-+]?\d+(?:\.\d+)?)\s*(?:[·×x*]\s*10\s*\^?\s*([-+]?\d+))?\s*$",
    re.I,
)
_LANGUAGE_PAIR_RE = re.compile(r"\s+[a-z]{2,3}[-–][a-z]{2,3}$", re.I)
_DATASET_RE = re.compile(r"\s*(?:dataset|数据集)\s*[:：]\s*(.+)$", re.I)
_DATASET_HEADERS = {"dataset", "data set", "test set", "数据集", "测试集", "评测集", "测试数据集"}
_METHOD_HEADERS = {"method", "model", "algorithm", "方法", "模型", "算法"}
_INDEX_HEADERS = {
    "序号", "编号", "序列号", "行号", "索引", "序", "实验编号", "模型编号", "实验id", "模型id",
    "id", "index", "no", "no.", "#", "row id", "model id", "experiment id",
}
_MISSING_DATASETS = {"", "-", "—", "–", "/", "n/a", "na", "未知", "未提供"}
_PERCENT_SIGNS = ("%", "％")
_UNITS = r"%|％|ns|[µμu]s|ms|s|min|h|kb|mb|gb|tb|[tg]flops|flops|hz|khz|mhz|ghz|tokens/s|倍|毫秒|秒|分钟|小时|条|次"
_HEADER_UNIT_RE = re.compile(
    rf"\(\s*({_UNITS})\s*\)|（\s*({_UNITS})\s*）|(%|％)|"
    rf"(?:^|\s)({_UNITS})(?=\s*$)",
    re.I,
)


def parse_number(value: str) -> float | None:
    text = str(value).strip().replace(",", "")
    if text.endswith(_PERCENT_SIGNS):
        text = text[:-1].rstrip()
    if not text:
        return None
    match = _POWER_RE.match(text)
    if not match:
        return None
    number = float(f"{match[1]}e{match[2] or '0'}")
    return number if math.isfinite(number) else None


def _is_header_row(row: list[str]) -> bool:
    cells = [str(cell).strip() for cell in row if str(cell).strip()]
    return bool(cells) and all(parse_number(cell) is None for cell in cells)


def _header_depth(rows: list[list[str]]) -> int:
    depth = 0
    for row in rows[:2]:
        if not _is_header_row(row):
            break
        depth += 1
    return depth if depth < len(rows) else 0


def _column_label(header_rows: list[list[str]], column: int) -> str:
    parts = []
    for row in header_rows:
        value = str(row[column]).strip()
        if value and value not in parts:
            parts.append(value)
    return " ".join(parts)


def _column_units(label: str, cells: list[str]) -> frozenset[str]:
    units = {
        unit.strip().casefold().replace("％", "%")
        for matches in _HEADER_UNIT_RE.findall(label)
        for unit in matches
        if unit.strip()
    }
    if any(cell.strip().endswith(_PERCENT_SIGNS) for cell in cells):
        units.add("%")
    return frozenset(units)


def header_percentages(rows: list[list[str]], header_depth: int | None = None) -> list[str]:
    """Recover percentages from raw tables, including columns outside the chart."""
    depth = header_depth if header_depth is not None else _header_depth(rows)
    if not depth:
        return []
    columns = [
        index for index, headers in enumerate(zip_longest(*rows[:depth], fillvalue=""))
        if _column_units(" ".join(headers), []) == {"%"}
    ]
    values = []
    for row in rows[depth:]:
        for index in columns:
            if index >= len(row):
                continue
            cell = row[index].strip()
            if not cell.endswith(_PERCENT_SIGNS) and parse_number(cell) is not None:
                values.append(f"{cell}%")
    return values


class NativeChartPlanner:
    @staticmethod
    def is_result_page(title: str, *, language: str = "zh") -> bool:
        if is_english(language):
            return bool(re.search(r"\b(?:results?|performance|benchmarks?|evaluation|comparison|findings)\b", title, re.I))
        return any(keyword in title for keyword in _RESULT_KEYWORDS)

    @staticmethod
    def plan(
        title: str,
        rows: list[list[str]],
        evidence_id: str | None = None,
        *,
        header_depth: int | None = None,
        language: str = "zh",
        require_result_page: bool = True,
    ) -> ChartSpec | None:
        result = NativeChartPlanner.extract(
            title, rows, evidence_id, header_depth=header_depth, language=language,
            require_result_page=require_result_page,
        )
        return NativeChartPlanner.from_result(result) if result else None

    @staticmethod
    def extract(
        title: str,
        rows: list[list[str]],
        evidence_id: str | None = None,
        *,
        page: int | None = None,
        table_label: str | None = None,
        locator: str = "",
        header_depth: int | None = None,
        language: str = "zh",
        require_result_page: bool = True,
    ) -> ResultTable | None:
        if require_result_page and not NativeChartPlanner.is_result_page(title, language=language):
            return None
        english = is_english(language)
        if not 3 <= len(rows) <= 13:
            return None
        width = max(len(row) for row in rows)
        normalized = [row + [""] * (width - len(row)) for row in rows]
        depth = header_depth if header_depth is not None else _header_depth(normalized)
        if not 0 < depth < len(normalized):
            return None
        header_rows = normalized[:depth]
        # 在补齐横向合并的表头前识别每一层，避免把相邻列也当作数据集或编号。
        fields = [{row[col].strip().casefold() for row in header_rows} for col in range(width)]
        dataset_cols = [i for i, labels in enumerate(fields) if labels & _DATASET_HEADERS]
        method_cols = [i for i, labels in enumerate(fields) if labels & _METHOD_HEADERS]
        index_cols = {i for i, labels in enumerate(fields) if labels & _INDEX_HEADERS}
        if len(dataset_cols) > 1 or len(method_cols) > 1:
            return None
        dataset_col = next(iter(dataset_cols), None)
        metadata = index_cols.union(dataset_cols)
        method_col = method_cols[0] if method_cols else next((i for i in range(width) if i not in index_cols), None)
        if method_col is None or method_col in metadata:
            return None
        if depth >= 2:
            # 合并单元格在提取结果里常表现为空格，顶层指标名需要向右补齐。
            for column in range(2, width):
                if column - 1 in metadata or column - 1 == method_col:
                    continue
                if not header_rows[0][column].strip():
                    header_rows[0][column] = header_rows[0][column - 1]
        body = [
            (number, row)
            for number, row in enumerate(normalized[depth:], start=depth + 1)
            if any(str(cell).strip() for cell in row)
        ]
        if len(body) < 2:
            return None

        methods = tuple(row[method_col].strip() or (f"Row {number}" if english else f"第 {number} 行")
                        for number, row in body)
        datasets = tuple(row[dataset_col].strip() if dataset_col is not None else "" for _, row in body)
        if dataset_col is not None and any(name.casefold() in _MISSING_DATASETS for name in datasets):
            return None
        categories = tuple(
            (f"{method} ({dataset})" if english else f"{method}（{dataset}）") if dataset else method
            for method, dataset in zip(methods, datasets, strict=True)
        )

        # 单层表头只合并能明确识别为同一指标的系列，例如 BLEU EN-DE 和 BLEU EN-FR。
        groups: dict[tuple[str, str], list[ResultSeries]] = {}
        for column in range(width):
            if column in metadata or column == method_col:
                continue
            cells = [row[column].strip() for _, row in body]
            parsed = [parse_number(cell) for cell in cells]
            present = [value for value in parsed if value is not None]
            if len(present) < max(2, math.ceil(len(body) * 0.6)):
                continue
            label = _column_label(header_rows, column) or (f"Metric {column}" if english else f"指标 {column}")
            header_units = _column_units(label, [])
            units = _column_units(label, cells)
            if len(units) > 1 or (
                units == {"%"} and not header_units
                and any(value is not None and not cell.endswith(_PERCENT_SIGNS) for cell, value in zip(cells, parsed))
            ):
                continue
            unit = next(iter(units), "")
            metric = _HEADER_UNIT_RE.sub("", label).strip() or label
            dataset_match = _DATASET_RE.search(metric) or _LANGUAGE_PAIR_RE.search(metric)
            dataset = None
            if dataset_match:
                dataset = (dataset_match[1] if dataset_match.lastindex else dataset_match[0]).strip()
                metric = metric[:dataset_match.start()].strip() or label
            group = header_rows[0][column].strip() if depth >= 2 else metric
            facts = tuple(
                None if value is None else ResultFact(
                    fact_id=f"{evidence_id or 'F'}-R{row_number}-C{column + 1}",
                    method=method,
                    dataset=" / ".join(dict.fromkeys(filter(None, (row_dataset, dataset)))) or None,
                    metric=metric,
                    value=value,
                    unit=unit,
                    cell_text=cell,
                    row=row_number,
                    column=column + 1,
                )
                for (row_number, _), method, row_dataset, cell, value in zip(
                    body, methods, datasets, cells, parsed, strict=True
                )
            )
            groups.setdefault((group or label, unit), []).append(ResultSeries(name=label, cells=facts))

        if not groups:
            return None

        (group, unit), series = next(iter(groups.items()))
        if len(set(datasets)) > 1:
            chart_title = f"{group} by dataset" if english else f"{group} 分数据集结果"
        elif len(series) == 1:
            chart_title = f"{series[0].name} comparison" if english else f"{series[0].name} 对比"
        else:
            chart_title = (f"{group} comparison" if english else f"{group} 对比") if depth >= 2 else title
        if unit == "%" and not any(sign in chart_title for sign in _PERCENT_SIGNS):
            chart_title += " (%)"
        return ResultTable(
            evidence_id=evidence_id,
            page=page,
            table_label=table_label,
            locator=locator,
            title=chart_title,
            categories=categories,
            series=tuple(series[:2]),
        )

    @staticmethod
    def from_result(result: ResultTable) -> ChartSpec:
        return ChartSpec(
            chart_type="bar" if len(result.categories) > 8 else "column",
            title=result.title,
            categories=list(result.categories),
            series=[
                ChartSeries(
                    name=series.name,
                    values=[fact.value if fact else None for fact in series.cells],
                )
                for series in result.series
            ],
        )

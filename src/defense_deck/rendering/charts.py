import math
import re

from ..domain.models import ChartSeries, ChartSpec

_RESULT_KEYWORDS = ("结果", "实验", "性能", "对比", "评估", "主实验")
_POWER_RE = re.compile(
    r"^\s*([-+]?\d+(?:\.\d+)?)\s*(?:[·×x*]\s*10\s*\^?\s*(\d+))?\s*$",
    re.I,
)


def parse_number(value: str) -> float | None:
    text = str(value or "").strip().replace(",", "").replace("%", "")
    if not text:
        return None
    match = _POWER_RE.match(text)
    if not match:
        return None
    number = float(match.group(1))
    if match.group(2):
        number *= 10 ** int(match.group(2))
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


def _group_label(label: str) -> str:
    return label.split()[0] if label else ""


class NativeChartPlanner:
    @staticmethod
    def plan(
        title: str,
        rows: list[list[str]],
        evidence_id: str | None = None,
    ) -> ChartSpec | None:
        if not any(keyword in title for keyword in _RESULT_KEYWORDS):
            return None
        if not 3 <= len(rows) <= 13:
            return None
        width = max(len(row) for row in rows)
        normalized = [row + [""] * (width - len(row)) for row in rows]
        depth = _header_depth(normalized)
        header_rows = [list(row) for row in (normalized[:depth] if depth else [normalized[0]])]
        if depth >= 2:
            # 合并单元格在提取结果里常表现为空格，顶层指标名需要向右补齐。
            for column in range(1, width):
                if not header_rows[0][column].strip():
                    header_rows[0][column] = header_rows[0][column - 1]
        body = [row for row in normalized[depth:] if any(str(cell).strip() for cell in row)]
        if len(body) < 2:
            return None

        categories = []
        for index, row in enumerate(body, start=1):
            category = str(row[0]).strip() or f"第 {index} 项"
            categories.append(category)

        candidates = []
        for column in range(1, width):
            parsed = [parse_number(row[column]) for row in body]
            present = [value for value in parsed if value is not None]
            if len(present) < max(2, math.ceil(len(body) * 0.6)):
                continue
            label = _column_label(header_rows, column) or f"指标 {column}"
            candidates.append((column, label, parsed))

        if not candidates:
            return None

        # 双层表头时按顶层指标分组，避免把 BLEU 和参数量这种不同量纲的列画进同一张图。
        groups: dict[str, list[tuple[int, str, list[float | None]]]] = {}
        for column, label, parsed in candidates:
            group = _group_label(label) if depth >= 2 else ""
            groups.setdefault(group, []).append((column, label, parsed))
        chosen = next(iter(groups.values()))
        series = []
        for column, label, parsed in chosen[:2]:
            values = [value if value is not None else 0.0 for value in parsed]
            series.append(ChartSeries(name=label, values=values))

        group_name = _group_label(chosen[0][1]) if depth >= 2 else ""
        chart_title = f"{group_name} 对比" if group_name else title
        return ChartSpec(
            chart_type="bar" if len(categories) > 8 else "column",
            title=chart_title,
            categories=categories,
            series=series,
        )

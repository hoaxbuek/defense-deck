from dataclasses import dataclass

from ..domain.models import SlotSpec, TableCellLocation, TablePageSource
from .charts import parse_number
from .text import estimate_text_height


@dataclass
class TablePage:
    rows: list[list[str]]
    row_heights: list[float]
    column_widths: list[float]
    font_size: float
    header_rows: int
    source: TablePageSource
    overflow: bool
    overflowing_cells: list[TableCellLocation]


def infer_header_depth(rows: list[list[str]]) -> int:
    if len(rows) < 3 or len(rows[0]) < 2:
        return 1
    top, lower = rows[:2]
    # DOCX repeats a merged label. OCR commonly marks its continuation with empty cells.
    grouped = any(
        top[index].strip()
        and top[index + 1].strip() in {"", top[index].strip()}
        and lower[index].strip() and lower[index + 1].strip()
        for index in range(1, len(top) - 1)
    )
    if not grouped:
        return 1
    numeric = [number for label in lower[1:] if (number := parse_number(label)) is not None]
    if not numeric or lower[0].strip() in {"", top[0].strip()}:
        return 2
    # Year labels are common under a grouped heading, even when the key column is labeled again.
    return 2 if all(number.is_integer() and 1900 <= number <= 2199 for number in numeric) else 1


# 与 renderer._add_native_table 的单元格内边距保持一致：左右各 6pt、上下各 3pt。
CELL_MARGIN_X = 6
CELL_MARGIN_Y = 3


def _cell_height(text: str, width: float, font_size: float) -> float:
    # estimate_text_height 内部已扣除 8pt 宽度，这里补差值使总留白等于左右 12pt
    return max(
        font_size * 1.5,
        estimate_text_height(text, width - (2 * CELL_MARGIN_X - 8), font_size, 1.1) + (2 * CELL_MARGIN_Y + 2),
    )


def _column_widths(rows, header_rows, width, height, font_size):
    minimum = min(width / 2, font_size * 7.5)
    header_heights = [max(_cell_height(cell, minimum, font_size) for cell in row)
                      for row in rows[:header_rows]]
    header_total = sum(header_heights)
    header_budget = min(header_total, height / 2)
    budgets = [value * header_budget / header_total for value in header_heights]
    budgets.extend([height - header_budget] * (len(rows) - header_rows))

    widths = []
    for column in zip(*rows, strict=True):
        def fits(candidate):
            return all(_cell_height(cell, candidate, font_size) <= budget
                       for cell, budget in zip(column, budgets, strict=True))
        if fits(minimum):
            widths.append(minimum)
            continue
        low, high = minimum, width
        while high - low > 1:
            middle = (low + high) / 2
            if fits(middle):
                high = middle
            else:
                low = middle
        widths.append(high)
    return widths


def _column_bands(widths: list[float], available: float) -> list[list[int]]:
    bands = []
    band = [0]
    total = widths[0]
    for index, width in enumerate(widths[1:], start=1):
        if len(band) > 1 and total + width > available:
            bands.append(band)
            band = [0]
            total = widths[0]
        band.append(index)
        total += width
    bands.append(band)
    return bands


def paginate_table(
    rows: list[list[str]], slot: SlotSpec, font_size: float, *, header_depth: int | None = None,
) -> list[TablePage]:
    column_count = max(map(len, rows), default=0)
    if not column_count:
        return []
    normalized = [row + [""] * (column_count - len(row)) for row in rows]
    header_rows = min(header_depth, len(rows)) if header_depth is not None else infer_header_depth(normalized)
    top = normalized[0]
    # Keep the original cell coordinates when repeating a group heading on a new band.
    group_columns = {}
    if header_rows > 1:
        for col in range(1, column_count):
            if top[col].strip():
                group_columns[col] = col
            elif col - 1 in group_columns:
                group_columns[col] = group_columns[col - 1]
    measured = [row[:] for row in normalized]
    for col, origin in group_columns.items():
        measured[0][col] = top[origin]
    widths = _column_widths(measured, header_rows, slot.width_pt, slot.height_pt, font_size)

    tables = []
    heights = [0.0] * len(normalized)
    for band in _column_bands(widths, slot.width_pt):
        total = sum(widths[col] for col in band)
        if total > slot.width_pt:
            actual_widths = [widths[col] * slot.width_pt / total for col in band]
        else:
            extra = (slot.width_pt - total) / len(band)
            actual_widths = [widths[col] + extra for col in band]
        cells = [[row[col] for col in band] for row in normalized]
        inherited = {}
        if len(band) > 1:
            first_metric = band[1]
            origin = group_columns.get(first_metric, first_metric)
            if origin != first_metric:
                cells[0][1] = top[origin]
                inherited[first_metric + 1] = origin + 1
        cell_heights = [
            [_cell_height(cell, width, font_size)
             for cell, width in zip(row, actual_widths, strict=True)]
            for row in cells
        ]
        for index, row in enumerate(cell_heights):
            heights[index] = max(heights[index], max(row))
        tables.append((band, actual_widths, cells, inherited, cell_heights))

    headers = list(range(header_rows))
    header_height = sum(heights[:header_rows])
    row_groups = []
    pending = headers.copy()
    height = header_height
    for index, row_height in enumerate(heights[header_rows:], start=header_rows):
        if len(pending) > header_rows and height + row_height > slot.height_pt:
            row_groups.append(pending)
            pending = headers.copy()
            height = header_height
        pending.append(index)
        height += row_height
    row_groups.append(pending)
    pages = []
    for group in row_groups:
        shared_heights = [heights[index] for index in group]
        for band, actual_widths, cells, inherited, cell_heights in tables:
            row_heights = shared_heights
            if sum(row_heights) > slot.height_pt:
                row_heights = [max(cell_heights[index]) for index in group]
            scale = min(1.0, slot.height_pt / sum(row_heights))
            fitted_heights = [height * scale for height in row_heights]
            if scale == 1.0 and len(fitted_heights) > header_rows and sum(fitted_heights) < slot.height_pt * 0.72:
                data_indices = [i for i in range(header_rows, len(fitted_heights))]
                extra = (slot.height_pt * 0.72 - sum(fitted_heights)) / len(data_indices)
                for i in data_indices:
                    fitted_heights[i] = min(font_size * 4.2, fitted_heights[i] + extra)
            overflowing_cells = {}
            if scale < 1:
                for row, fitted_height in zip(group, fitted_heights, strict=True):
                    for col, required in zip(band, cell_heights[row], strict=True):
                        single_line_min = _cell_height("x", 1000, font_size)
                        if required <= max(fitted_height, font_size * 1.5, single_line_min) + 0.01:
                            continue
                        column = inherited.get(col + 1, col + 1) if row == 0 else col + 1
                        overflowing_cells[row + 1, column] = TableCellLocation(row=row + 1, column=column)
            pages.append(TablePage(
                rows=[cells[index] for index in group],
                row_heights=fitted_heights,
                column_widths=actual_widths,
                font_size=font_size,
                header_rows=header_rows,
                source=TablePageSource(
                    row_indices=[index + 1 for index in group],
                    column_indices=[col + 1 for col in band],
                    inherited_header_columns=inherited,
                ),
                overflow=scale < 1,
                overflowing_cells=list(overflowing_cells.values()),
            ))
    return pages

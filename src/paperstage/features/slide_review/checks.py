import re
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ...domain.models import EvidenceIndex, SlideSpec, TableCellLocation, VisualKind
from ...rendering.charts import header_percentages

_NUMBER = re.compile(
    r"(?<![A-Za-z0-9.])([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(\s*[%％])?(?!\d|\.\d)"
)
_LETTER_DECIMAL = re.compile(r"(?<=[A-Za-z])(\d+\.\d+)(\s*[%％])?")
_CHINESE_NUMBER = re.compile(
    r"(?:[零〇一二两三四五六七八九][零〇一二两三四五六七八九十百千]*"
    r"|十[零〇一二三四五六七八九]?)(?:点[零〇一二三四五六七八九]+)?"
    r"(?=\s*(?:个|条|次|倍|分钟|秒钟?|级|刀|金币|金|页|篇|百分点|%|％))"
)
_CHINESE_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
                   "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CHINESE_UNITS = {"十": 10, "百": 100, "千": 1000}
_CELL_MARKERS = re.compile(r"本文|ours|基线|baseline|对照|提升|下降|增加|减少", re.IGNORECASE)
_MINUS_SIGNS = str.maketrans({"−": "-", "－": "-", "＋": "+"})
_SENTENCE_BREAK = re.compile(r"[\n。！？!?；;]+|\.(?=\s|$)")
_GRAMMATICAL_ONE = re.compile(r"[这那哪]一页|[这那]是一个")


class TableCellEdit(TableCellLocation):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=4000)


class SlideEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    title: str = Field(min_length=1, max_length=160)
    key_message: str = Field(min_length=1, max_length=360)
    bullets: list[Annotated[str, StringConstraints(min_length=1, max_length=300)]] = Field(max_length=8)
    speaker_notes: str = Field(max_length=3000)
    table_cell_edits: list[TableCellEdit] = Field(default_factory=list, max_length=200)

    def apply_to(self, slide: SlideSpec) -> SlideSpec:
        changes = self.model_dump(exclude={"version", "table_cell_edits"})
        if self.table_cell_edits:
            visual = slide.visual
            if not visual or visual.kind != VisualKind.TABLE or visual.chart or not visual.table_rows:
                raise ValueError("这一页没有可编辑的表格")
            rows = [row.copy() for row in visual.table_rows]
            seen = set()
            for cell in self.table_cell_edits:
                row, column = cell.row - 1, cell.column - 1
                position = f"原表第 {cell.row} 行第 {cell.column} 列"
                if row >= len(rows) or column >= len(rows[row]):
                    raise ValueError(f"{position}不存在")
                if (row, column) in seen:
                    raise ValueError(f"{position}重复修改")
                if _cell_numbers(rows[row][column]) != _cell_numbers(cell.text):
                    raise ValueError(f"{position}的原始数值须保留")
                if _cell_markers(rows[row][column]) != _cell_markers(cell.text):
                    raise ValueError(f"{position}的原始数值须保留")
                seen.add((row, column))
                rows[row][column] = cell.text
            changes["visual"] = visual.model_copy(update={"table_rows": rows})
        return slide.model_copy(update=changes)


def _numbers(texts):
    found: dict[tuple[Decimal, bool], str] = {}
    for text in texts:
        normalized = text.translate(_MINUS_SIGNS)
        for number, percent in _NUMBER.findall(normalized):
            found[(Decimal(number.replace(",", "")), bool(percent))] = number + ("%" if percent else "")
        for number, percent in _LETTER_DECIMAL.findall(normalized):
            found[(Decimal(number), bool(percent))] = number + ("%" if percent else "")
        for chinese in _CHINESE_NUMBER.findall(normalized):
            value = _chinese_decimal(chinese)
            if value is not None:
                found[(value, False)] = chinese
    return found


def _chinese_decimal(text: str) -> Decimal | None:
    whole, _, fraction = text.partition("点")
    section = 0
    number = 0
    for char in whole:
        if char in _CHINESE_DIGITS:
            number = _CHINESE_DIGITS[char]
        elif char in _CHINESE_UNITS:
            section += (number or 1) * _CHINESE_UNITS[char]
            number = 0
        else:
            return None
    value = Decimal(section + number)
    if fraction:
        digits = [_CHINESE_DIGITS.get(char) for char in fraction]
        if any(digit is None for digit in digits):
            return None
        value += Decimal("0." + "".join(str(digit) for digit in digits))
    return value


def _cell_markers(text: str) -> tuple[str, ...]:
    return tuple(match.group(0).casefold() for match in _CELL_MARKERS.finditer(text))


def _cell_numbers(text: str) -> tuple[str, ...]:
    # Keep the order, multiplicity and notation of each number in the source cell.
    return tuple(
        match.group(0).replace(" ", "")
        for match in re.finditer(r"[+＋−－-]?\d+(?:[,.]\d+)*(?:[eE][+＋−－-]?\d+)?(?:\s*[%％])?", text)
    )


def _slide_text(slide: SlideSpec) -> list[str]:
    return [slide.title, slide.key_message, *slide.bullets, slide.speaker_notes]


def _slide_sources(slide: SlideSpec, evidence: EvidenceIndex):
    evidence_ids = set(slide.evidence_ids)
    visual = slide.visual
    if visual and visual.evidence_id:
        evidence_ids.add(visual.evidence_id)
    return evidence.require(sorted(evidence_ids))


def unsupported_new_numbers(before: SlideSpec, after: SlideSpec, evidence: EvidenceIndex) -> list[str]:
    visual = before.visual
    sources = []

    def add_table(rows, header_depth):
        if rows:
            sources.extend(cell for row in rows for cell in row)
            sources.extend(header_percentages(rows, header_depth))

    for item in _slide_sources(before, evidence):
        sources.append(item.quote)
        add_table(item.table_rows, item.table_header_rows)
    if visual and visual.evidence_id:
        if visual.table_rows != evidence.get(visual.evidence_id).table_rows:
            add_table(visual.table_rows, visual.table_header_rows)
        result = visual.result_table
        if result and result.evidence_id == visual.evidence_id:
            sources.extend(fact.display_value for series in result.series for fact in series.cells if fact)
    known = _numbers(_slide_text(before) + sources)
    return [label for value, label in _numbers(_slide_text(after)).items() if value not in known]


def numeric_statements(texts: list[str]) -> set[str]:
    """Keep the sentence around each number so a value cannot migrate between claims."""
    statements = (" ".join(part.split()) for text in texts for part in _SENTENCE_BREAK.split(text))
    return {part for part in statements if _numbers([_GRAMMATICAL_ONE.sub("", part)])}


def rewrite_number_issues(before: SlideSpec, after: SlideSpec, evidence: EvidenceIndex) -> list[str]:
    unsupported = unsupported_new_numbers(before, after, evidence)
    if unsupported:
        return unsupported
    source_text = [item.quote for item in _slide_sources(before, evidence)]
    known_statements = numeric_statements(_slide_text(before) + source_text)
    return sorted(numeric_statements(_slide_text(after)) - known_statements)

import math
import re


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def estimate_text_height(
    text: str,
    width_pt: float,
    font_size_pt: float,
    line_spacing: float,
) -> float:
    usable_width = max(1.0, width_pt - 8)
    units_per_line = max(1, int(usable_width / max(1.0, font_size_pt * 0.95)))
    paragraphs = text.split("\n") or [""]
    lines = 0
    for paragraph in paragraphs:
        cjk = len(_CJK_RE.findall(paragraph))
        latin = len(paragraph) - cjk
        units = cjk + latin * 0.55
        lines += max(1, math.ceil(units / units_per_line))
    return lines * font_size_pt * line_spacing + max(0, len(paragraphs) - 1) * 4

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook

DIMENSIONS = (
    ("evidence", "证据忠实度", 0.30),
    ("narrative", "叙事结构", 0.20),
    ("readability", "页面可读性", 0.20),
    ("examiner", "预答辩质量", 0.15),
    ("usability", "可直接使用度", 0.15),
)
_SCORE_COLUMNS = {
    "evidence": 10,
    "narrative": 11,
    "readability": 12,
    "examiner": 13,
    "usability": 14,
}


@dataclass(frozen=True)
class HumanScore:
    case_id: str
    scores: dict[str, int]
    weighted_total: float
    recommendation: str
    main_issue: str
    suggestion: str
    reviewer: str
    review_date: str

    @property
    def complete(self) -> bool:
        return len(self.scores) == len(DIMENSIONS)


def _score(value, row: int, dimension: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"第 {row} 行 {dimension} 分数必须是数字")
    number = int(value)
    if number != value:
        raise ValueError(f"第 {row} 行 {dimension} 分数必须是整数")
    if not 1 <= number <= 5:
        raise ValueError(f"第 {row} 行 {dimension} 分数必须在 1-5")
    return number


def _date_text(value) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()[:10]
    return str(value or "").strip()


def load_human_scores(
    path: Path | str,
    require_complete: bool = True,
) -> list[HumanScore]:
    workbook = load_workbook(path, data_only=True)
    if "评分表" not in workbook.sheetnames:
        raise ValueError("评分表缺少“评分表”工作表")
    sheet = workbook["评分表"]
    scores: list[HumanScore] = []
    incomplete: list[str] = []

    for row in range(4, sheet.max_row + 1):
        case_id = sheet.cell(row=row, column=1).value
        if not case_id:
            continue
        case_id = str(case_id).strip()
        if case_id.startswith("评分"):
            continue

        values: dict[str, int] = {}
        for key, _, _ in DIMENSIONS:
            value = _score(
                sheet.cell(row=row, column=_SCORE_COLUMNS[key]).value,
                row,
                key,
            )
            if value is not None:
                values[key] = value
        if len(values) < len(DIMENSIONS):
            incomplete.append(case_id)

        total = (
            round(
                sum(values.get(key, 0) * weight for key, _, weight in DIMENSIONS),
                2,
            )
            if len(values) == len(DIMENSIONS)
            else 0.0
        )
        recommendation = "待评分"
        if len(values) == len(DIMENSIONS):
            recommendation = (
                "通过"
                if total >= 3.5 and min(values.values()) > 2
                else "需修改"
            )
        scores.append(
            HumanScore(
                case_id=case_id,
                scores=values,
                weighted_total=total,
                recommendation=recommendation if values else "待评分",
                main_issue=str(sheet.cell(row=row, column=17).value or "").strip(),
                suggestion=str(sheet.cell(row=row, column=18).value or "").strip(),
                reviewer=str(sheet.cell(row=row, column=19).value or "").strip(),
                review_date=_date_text(sheet.cell(row=row, column=20).value),
            )
        )

    if require_complete and incomplete:
        raise ValueError("人工评分不完整：" + "、".join(incomplete))
    return scores


def merge_human_scores(auto_report: dict, scores: list[HumanScore]) -> dict:
    by_id = {score.case_id: score for score in scores}
    auto_ids = {result["id"] for result in auto_report["results"]}
    missing_human = sorted(auto_ids - set(by_id))
    extra_human = sorted(set(by_id) - auto_ids)
    scored = [score for score in scores if score.complete]

    merged = dict(auto_report)
    merged["results"] = []
    for result in auto_report["results"]:
        item = dict(result)
        human = by_id.get(result["id"])
        item["human"] = (
            {
                "scores": human.scores,
                "weighted_total": human.weighted_total,
                "recommendation": human.recommendation,
                "main_issue": human.main_issue,
                "suggestion": human.suggestion,
                "reviewer": human.reviewer,
                "review_date": human.review_date,
            }
            if human
            else None
        )
        merged["results"].append(item)

    dimension_averages = {
        key: round(
            sum(score.scores.get(key, 0) for score in scored) / max(1, len(scored)),
            3,
        )
        for key, _, _ in DIMENSIONS
    }
    merged["human"] = {
        "scored": len(scored),
        "missing": missing_human,
        "extra": extra_human,
        "pass": sum(1 for score in scored if score.recommendation == "通过"),
        "pass_rate": round(
            sum(1 for score in scored if score.recommendation == "通过")
            / max(1, len(scored)),
            4,
        ),
        "avg_total": round(
            sum(score.weighted_total for score in scored) / max(1, len(scored)),
            3,
        ),
        "dimension_averages": dimension_averages,
    }
    return merged

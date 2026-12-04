from datetime import date

import pytest
from openpyxl import Workbook

from evals.human import load_human_scores, merge_human_scores


def _workbook(path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "评分表"
    sheet["A3"] = "编号"
    sheet["A4"] = "attention"
    sheet["B4"] = "Attention Is All You Need"
    for column in range(10, 15):
        sheet.cell(row=4, column=column, value=4)
    sheet["Q4"] = "证据映射可读"
    sheet["R4"] = "补充实验细节"
    sheet["S4"] = "tester"
    sheet["T4"] = date(2026, 12, 3)

    sheet["A5"] = "rag"
    sheet["B5"] = "RAG"
    sheet["J5"] = 4
    workbook.save(path)


def test_load_complete_human_scores(tmp_path) -> None:
    path = tmp_path / "scores.xlsx"
    _workbook(path)

    with pytest.raises(ValueError, match="不完整"):
        load_human_scores(path)

    scores = load_human_scores(path, require_complete=False)
    attention = scores[0]

    assert attention.complete
    assert attention.weighted_total == 4.0
    assert attention.recommendation == "通过"
    assert attention.reviewer == "tester"
    assert attention.review_date == "2026-12-03"
    assert not scores[1].complete


def test_merge_human_scores_into_auto_report(tmp_path) -> None:
    path = tmp_path / "scores.xlsx"
    _workbook(path)
    scores = [score for score in load_human_scores(path, require_complete=False) if score.complete]
    auto = {
        "total": 1,
        "results": [
            {
                "id": "attention",
                "passed": True,
                "slides": 8,
                "questions": 5,
                "citation_coverage": 1.0,
                "qa_errors": 0,
                "overflow_slides": 0,
            }
        ],
    }

    merged = merge_human_scores(auto, scores)

    assert merged["human"]["scored"] == 1
    assert merged["human"]["pass"] == 1
    assert merged["human"]["avg_total"] == 4.0
    assert merged["human"]["dimension_averages"]["evidence"] == 4.0
    assert merged["results"][0]["human"]["reviewer"] == "tester"

from evals.run import run_suite


def test_eval_suite_passes_all_cases(tmp_path) -> None:
    report = run_suite(tmp_path / "eval-output")

    assert report["total"] == 10
    assert report["passed"] == 10
    assert report["pass_rate"] == 1.0
    assert report["total_qa_errors"] == 0
    assert report["total_overflow_slides"] == 0
    assert report["avg_citation_coverage"] == 1.0
    assert all(result["questions"] >= 4 for result in report["results"])
    assert all(result["slides"] == 8 for result in report["results"])

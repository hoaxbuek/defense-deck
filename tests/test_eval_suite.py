from evals.cases import build_cases
from evals.run import OFFLINE, evaluate_case, run_suite
from paperstage.domain.models import EvidenceKind


def test_offline_suite_keeps_structural_invariants(tmp_path) -> None:
    report = run_suite(tmp_path / "eval-output", mode=OFFLINE)

    assert report["total"] == 10
    assert report["mode"] == "heuristic-offline"
    assert report["total_qa_errors"] == 0
    assert report["total_overflow_slides"] == 0
    assert report["avg_citation_coverage"] == 1.0
    for result in report["results"]:
        assert result["slides"] == 8
        assert result["questions"] >= 4
        assert result["citation_coverage"] == 1.0
        assert all(result["kind_coverage"].values())
        assert all(result["question_kind_coverage"].values())
        assert result["numeric_grounding"] == 1.0
        assert result["claims_without_evidence"] == 0


def test_offline_suite_reports_verbatim_copy_as_the_only_failure(tmp_path) -> None:
    report = run_suite(tmp_path / "eval-output", mode=OFFLINE)

    for result in report["results"]:
        assert result["verbatim_overlap_max"] >= 0.6
        assert result["verbatim_over_limit_slides"]
        assert all("重合度" in failure for failure in result["failures"])


def test_kind_coverage_drops_when_evidence_lacks_a_kind(tmp_path) -> None:
    case = build_cases()[0]
    evidence = case["evidence"]
    trimmed = {
        **case,
        "evidence": evidence.model_copy(
            update={
                "items": [
                    item for item in evidence.items if item.kind != EvidenceKind.LIMITATION
                ]
            }
        ),
    }

    result = evaluate_case(trimmed, tmp_path / "trimmed", mode=OFFLINE)

    assert result["kind_coverage"]["limitation"] is False
    assert result["question_kind_coverage"]["limitation"] is False
    assert any("limitation" in failure for failure in result["failures"])
    assert result["passed"] is False

import argparse
import sys
import urllib.request
from pathlib import Path

from defense_deck.extraction.paper import LocalPaperExtractor
from defense_deck.domain.models import EvidenceIndex

from .human import load_human_scores, merge_human_scores
from .real_cases import REAL_CASES
from .run import evaluate_case, write_reports


def _download(url: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "defense-deck-eval/0.1"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        path.write_bytes(response.read())


def prepare_case(
    metadata: dict,
    cache_dir: Path,
    paper_dir: Path,
    max_items: int = 200,
) -> dict:
    cache_path = cache_dir / f"{metadata['id']}.json"
    if cache_path.exists():
        evidence = EvidenceIndex.model_validate_json(
            cache_path.read_text(encoding="utf-8")
        )
    else:
        paper_path = paper_dir / f"{metadata['id']}.pdf"
        if not paper_path.exists():
            _download(metadata["url"], paper_path)
        evidence = LocalPaperExtractor(max_items=max_items).extract(
            paper_path,
            asset_dir=cache_dir / "assets" / metadata["id"],
        )
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            evidence.model_dump_json(indent=2),
            encoding="utf-8",
        )

    return {
        "id": metadata["id"],
        "paper": evidence.paper,
        "evidence": evidence,
        "expected_topics": ("背景", "方法", "结果", "局限"),
        "expected_question_topics": ("方法", "结果", "局限", "贡献"),
        "expected_keywords": metadata.get("expected_keywords", ()),
        "source_url": metadata["url"],
    }


def run_real_suite(
    output_root: Path,
    cache_dir: Path,
    paper_dir: Path,
    max_items: int = 200,
    human_scores_path: Path | None = None,
) -> dict:
    results = []
    for metadata in REAL_CASES:
        try:
            case = prepare_case(metadata, cache_dir, paper_dir, max_items)
            result = evaluate_case(case, output_root)
        except Exception as exc:
            result = {
                "id": metadata["id"],
                "title": metadata["id"],
                "passed": False,
                "failures": [str(exc)],
                "slides": 0,
                "questions": 0,
                "citation_coverage": 0.0,
                "keyword_coverage": 0.0,
                "topic_coverage": {},
                "question_coverage": {},
                "qa_errors": 0,
                "overflow_slides": 0,
                "duration_seconds": 0.0,
                "pptx_path": "",
            }
        result["source_url"] = metadata["url"]
        results.append(result)

    passed = sum(1 for result in results if result["passed"])
    report = {
        "total": len(results),
        "passed": passed,
        "pass_rate": round(passed / max(1, len(results)), 4),
        "avg_slides": round(
            sum(result["slides"] for result in results) / max(1, len(results)),
            2,
        ),
        "avg_questions": round(
            sum(result["questions"] for result in results) / max(1, len(results)),
            2,
        ),
        "avg_citation_coverage": round(
            sum(result["citation_coverage"] for result in results)
            / max(1, len(results)),
            3,
        ),
        "avg_keyword_coverage": round(
            sum(result.get("keyword_coverage", 0.0) for result in results)
            / max(1, len(results)),
            3,
        ),
        "total_qa_errors": sum(result["qa_errors"] for result in results),
        "total_overflow_slides": sum(
            result["overflow_slides"] for result in results
        ),
        "total_duration_seconds": round(
            sum(result["duration_seconds"] for result in results),
            3,
        ),
        "results": results,
    }
    if human_scores_path:
        report = merge_human_scores(
            report,
            load_human_scores(human_scores_path),
        )
    return report


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="真实论文答辩 PPT 评测")
    parser.add_argument("--output", type=Path, default=Path("var/real-eval/output"))
    parser.add_argument("--cache", type=Path, default=Path("var/real-eval/cache"))
    parser.add_argument("--papers", type=Path, default=Path("var/real-eval/papers"))
    parser.add_argument("--report", type=Path, default=Path("var/real-eval/report.json"))
    parser.add_argument("--markdown", type=Path, default=Path("var/real-eval/report.md"))
    parser.add_argument("--max-items", type=int, default=200)
    parser.add_argument("--human-scores", type=Path)
    args = parser.parse_args()

    report = run_real_suite(
        args.output,
        args.cache,
        args.papers,
        args.max_items,
        args.human_scores,
    )
    write_reports(report, args.report, args.markdown)
    print(
        f"真实论文 {report['total']} 篇，通过 {report['passed']}，"
        f"通过率 {report['pass_rate'] * 100:.1f}%"
    )
    if report.get("human"):
        human = report["human"]
        print(
            f"人工评分：{human['scored']} 篇，"
            f"通过 {human['pass']}，"
            f"平均总分 {human['avg_total']:.2f}"
        )
        for key, value in human["dimension_averages"].items():
            print(f"  {key}: {value:.2f}")
    for result in report["results"]:
        status = "PASS" if result["passed"] else "FAIL"
        print(
            f"{status} {result['id']}: {result['slides']} 页，"
            f"{result['questions']} 问，引用覆盖 "
            f"{result['citation_coverage'] * 100:.1f}%，"
            f"关键词覆盖 {result.get('keyword_coverage', 0) * 100:.1f}%"
        )
        for failure in result["failures"]:
            print(f"  - {failure}")
    return 0 if report["pass_rate"] == 1.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

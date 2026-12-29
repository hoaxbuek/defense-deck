import argparse
import hashlib
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
import subprocess

from paperstage.llm.env import safe_load_dotenv as load_dotenv

from paperstage.features.outline.paper import LocalPaperExtractor
from paperstage.domain.models import EvidenceIndex, EvidenceKind

from .human import load_human_scores, merge_human_scores
from .real_cases import REAL_CASES
from .run import MODEL, OFFLINE, evaluate_case, failed_result, require_mode, summarize, write_reports


def _download(url: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "paperstage-eval/0.1"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        path.write_bytes(response.read())


def _provenance() -> dict:
    root = Path(__file__).resolve().parents[1]
    try:
        revision = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip()
        dirty = subprocess.run(
            ["git", "-C", str(root), "diff", "--quiet"], check=False
        ).returncode != 0
    except (OSError, subprocess.SubprocessError):
        revision, dirty = "", True
    sources = [
        "evals/real.py",
        "evals/run.py",
        "evals/real_cases.py",
        "src/paperstage/features/outline/paper.py",
        "src/paperstage/features/outline/director.py",
        "src/paperstage/features/writing/slide_writer.py",
        "src/paperstage/features/slide_review/examiner.py",
        "src/paperstage/rendering/renderer.py",
        "src/paperstage/rendering/qa.py",
    ]
    return {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "code_revision": revision,
        "code_dirty": dirty,
        "python": sys.version.split()[0],
        "source_sha256": {
            name: hashlib.sha256((root / name).read_bytes()).hexdigest()
            for name in sources
            if (root / name).is_file()
        },
    }


def prepare_case(
    metadata: dict,
    cache_dir: Path,
    paper_dir: Path,
    max_items: int = 200,
) -> dict:
    cache_path = cache_dir / f"{metadata['id']}.json"
    paper_path = paper_dir / f"{metadata['id']}.pdf"
    if cache_path.exists():
        evidence = EvidenceIndex.model_validate_json(
            cache_path.read_text(encoding="utf-8")
        )
    else:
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
        "expected_kinds": (
            EvidenceKind.BACKGROUND,
            EvidenceKind.METHOD,
            EvidenceKind.RESULT,
            EvidenceKind.LIMITATION,
        ),
        "expected_question_kinds": (
            EvidenceKind.METHOD,
            EvidenceKind.RESULT,
            EvidenceKind.LIMITATION,
        ),
        "expected_keywords": metadata.get("expected_keywords", ()),
        "source_url": metadata["url"],
        "input": {
            "source_url": metadata["url"],
            "paper_sha256": hashlib.sha256(paper_path.read_bytes()).hexdigest() if paper_path.is_file() else None,
            "evidence_sha256": hashlib.sha256(cache_path.read_bytes()).hexdigest(),
        },
    }


def run_real_suite(
    output_root: Path,
    cache_dir: Path,
    paper_dir: Path,
    max_items: int = 200,
    human_scores_path: Path | None = None,
    *,
    mode: str = OFFLINE,
) -> dict:
    require_mode(mode)
    results = []
    for metadata in REAL_CASES:
        case = None
        try:
            case = prepare_case(metadata, cache_dir, paper_dir, max_items)
            result = evaluate_case(case, output_root, mode=mode)
        except Exception as exc:
            result = failed_result(metadata["id"], metadata["id"], mode, str(exc))
        result["source_url"] = metadata["url"]
        result["input"] = case.get("input", {}) if case else {}
        results.append(result)

    report = {
        "version": 2,
        "trials": 1,
        "max_items": max_items,
        **summarize(results, mode),
        "provenance": _provenance(),
    }
    if human_scores_path:
        report = merge_human_scores(
            report,
            load_human_scores(human_scores_path),
        )
    return report


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv()
    parser = argparse.ArgumentParser(description="真实论文答辩 PPT 评测")
    parser.add_argument("--output", type=Path, default=Path("var/real-eval/output"))
    parser.add_argument("--cache", type=Path, default=Path("var/real-eval/cache"))
    parser.add_argument("--papers", type=Path, default=Path("var/real-eval/papers"))
    parser.add_argument("--report", type=Path, default=Path("var/real-eval/report.json"))
    parser.add_argument("--markdown", type=Path, default=Path("var/real-eval/report.md"))
    parser.add_argument("--max-items", type=int, default=200)
    parser.add_argument("--human-scores", type=Path)
    parser.add_argument(
        "--mode",
        choices=(OFFLINE, MODEL),
        default=OFFLINE,
        help="offline 验证离线回退链路；model 调用真实模型 Director/Writer/Examiner",
    )
    args = parser.parse_args()

    report = run_real_suite(
        args.output,
        args.cache,
        args.papers,
        args.max_items,
        args.human_scores,
        mode=args.mode,
    )
    write_reports(report, args.report, args.markdown)
    print(
        f"模式 {report['mode']}，真实论文 {report['total']} 篇，通过 {report['passed']}，"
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

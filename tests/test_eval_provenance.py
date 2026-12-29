import hashlib
import shutil

import pytest

import evals.compare as compare_eval
import evals.real as real_eval
from evals.cases import build_cases
from evals.compare import _aggregate, _quality, _write_markdown, run_one
from evals.real import _provenance, prepare_case
from paperstage.domain.models import EvidenceIndex, EvidenceKind, PaperMeta, SlideSpec
from paperstage.fixtures.demo import build_demo_project

_requires_git = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="provenance 需要可用的 git 检出记录代码版本",
)


def _result(model, mode, ok, wall, tokens, quality=0.0):
    return {
        "case_id": "attention",
        "model": model,
        "mode": mode,
        "trial": 1,
        "ok": ok,
        "wall_seconds": wall,
        "usage": {"total_tokens": tokens, "calls": 2},
        "quality": {"quality_score": quality, "citation_coverage": 1.0, "number_grounding": 1.0} if ok else {},
        "error": "" if ok else "bad JSON",
    }


def test_aggregate_includes_failures_and_separates_models():
    results = [
        _result("a", "single", True, 10, 100, 0.8),
        _result("a", "single", False, 30, 300),
        _result("b", "single", True, 20, 200, 0.6),
    ]

    summary = _aggregate(results)

    assert len(summary) == 2
    first = next(item for item in summary if item["model"] == "a")
    assert first["failure_rate"] == 0.5
    assert first["avg_wall_seconds"] == 20
    assert first["avg_success_wall_seconds"] == 10
    assert first["avg_quality_score"] == 0.8
    assert first["avg_quality_with_failures"] == 0.4
    assert first["avg_total_tokens"] == 200
    assert first["quality_with_failures_ci95"] == [0, 1]
    assert next(item for item in summary if item["model"] == "b")["quality_with_failures_ci95"] is None
    assert first["p95_wall_seconds"] == 30


def test_markdown_reports_provenance_models_and_failure_quality(tmp_path):
    results = [_result("a", "single", True, 10, 100, 0.8), _result("a", "single", False, 30, 300)]
    report = {
        "provenance": {"generated_at": "now", "code_revision": "abc", "code_dirty": False},
        "cases": ["attention"],
        "trials": 2,
        "summary": _aggregate(results),
        "results": results,
    }
    output = tmp_path / "report.md"

    _write_markdown(report, output)

    text = output.read_text("utf-8")
    assert "`a`" in text
    assert "失败计零质量分" in text
    assert "bad JSON" in text
    assert "abc" in text


@_requires_git
def test_real_suite_provenance_records_source_digests():
    provenance = _provenance()

    assert provenance["schema_version"] == 2
    assert provenance["generated_at"]
    assert provenance["code_revision"]
    assert provenance["python"]
    assert len(provenance["source_sha256"]["evals/real.py"]) == 64
    assert len(provenance["source_sha256"]["evals/run.py"]) == 64


def test_quality_scores_evidence_kind_coverage(tmp_path):
    project = build_demo_project()
    deck = project.require_deck()
    evidence = project.require_evidence()

    covered = _quality(deck, evidence, (EvidenceKind.METHOD,), (), tmp_path / "covered")
    missing = _quality(deck, evidence, (EvidenceKind.CONTRIBUTION,), (), tmp_path / "missing")

    assert covered["kind_coverage"] == {"method": True}
    assert missing["kind_coverage"] == {"contribution": False}
    assert covered["quality_score"] > missing["quality_score"]


def test_run_one_wires_paper_language_into_every_agent(tmp_path, monkeypatch):
    case = build_cases()[0]
    case = {
        **case,
        "paper": case["paper"].model_copy(update={"language": "en"}),
        "expected_keywords": ("agent",),
    }
    recorded: dict[str, str] = {}
    monkeypatch.setenv("LLM_MODEL", "stub-model")
    monkeypatch.setenv("LLM_API_KEY", "stub-key")

    def slides_for(outline):
        return [
            SlideSpec(
                slide_id=slide.slide_id,
                title=slide.title,
                key_message=slide.key_message,
                bullets=[slide.key_message],
                speaker_notes="notes",
                evidence_ids=slide.evidence_ids,
            )
            for slide in outline.slides
        ]

    class RecordingDirector(compare_eval.HeuristicDirector):
        def __init__(self, language: str = "zh") -> None:
            recorded["director"] = language
            super().__init__(language=language)

    class RecordingUnifiedWriter:
        def __init__(self, *args, language: str = "zh", **kwargs) -> None:
            recorded["unified"] = language

        def write(self, outline, evidence, design, layouts):
            return slides_for(outline)

    class RecordingSpecialistWriter:
        def __init__(self, text, visual, table, parallel_workers: int = 3) -> None:
            recorded["specialist"] = f"{text}/{visual}/{table}"

        def write(self, outline, evidence, design, layouts):
            return slides_for(outline)

    class RecordingReviser:
        def __init__(self, chat, fallback=None, *, language: str = "zh") -> None:
            recorded["reviser"] = language

        def revise(self, slide, requirement):
            return slide

    def agent(key: str):
        def factory(*args, language: str = "zh", **kwargs):
            recorded[key] = language
            return key

        return factory

    monkeypatch.setattr(compare_eval, "HeuristicDirector", RecordingDirector)
    monkeypatch.setattr(compare_eval, "OpenAICompatibleSlideWriter", RecordingUnifiedWriter)
    monkeypatch.setattr(compare_eval, "SpecialistSlideWriter", RecordingSpecialistWriter)
    monkeypatch.setattr(compare_eval, "LLMSlideReviser", RecordingReviser)
    monkeypatch.setattr(compare_eval, "TextSlideAgent", agent("text"))
    monkeypatch.setattr(compare_eval, "VisualSlideAgent", agent("visual"))
    monkeypatch.setattr(compare_eval, "TableSlideAgent", agent("table"))

    run_one(case, "single", tmp_path / "single", 1, "stub-model")
    run_one(case, "multi-revision", tmp_path / "multi", 1, "stub-model")

    assert recorded["director"] == "en"
    assert recorded["unified"] == "en"
    assert recorded["text"] == recorded["visual"] == recorded["table"] == "en"
    assert recorded["specialist"] == "text/visual/table"
    assert recorded["reviser"] == "en"


def test_prepare_case_records_input_and_evidence_hashes(tmp_path):
    cache = tmp_path / "cache"
    papers = tmp_path / "papers"
    cache.mkdir()
    papers.mkdir()
    evidence = EvidenceIndex(paper=PaperMeta(title="Paper"))
    cached = cache / "demo.json"
    cached.write_text(evidence.model_dump_json(), encoding="utf-8")
    paper = papers / "demo.pdf"
    paper.write_bytes(b"pdf")

    case = prepare_case({"id": "demo", "url": "https://example.test/paper.pdf"}, cache, papers)

    assert case["input"]["paper_sha256"] == hashlib.sha256(b"pdf").hexdigest()
    assert case["input"]["evidence_sha256"] == hashlib.sha256(cached.read_bytes()).hexdigest()


def test_real_suite_retains_input_hashes_when_evaluation_fails(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    papers = tmp_path / "papers"
    cache.mkdir()
    papers.mkdir()
    evidence = EvidenceIndex(paper=PaperMeta(title="Paper"))
    cached = cache / "demo.json"
    cached.write_text(evidence.model_dump_json(), encoding="utf-8")
    paper = papers / "demo.pdf"
    paper.write_bytes(b"pdf")
    metadata = {"id": "demo", "url": "https://example.test/paper.pdf"}
    monkeypatch.setattr(real_eval, "REAL_CASES", (metadata,))

    def fail_evaluation(case, output_root, *, mode="offline"):
        raise RuntimeError("injected evaluation failure")

    monkeypatch.setattr(real_eval, "evaluate_case", fail_evaluation)
    report = real_eval.run_real_suite(tmp_path / "output", cache, papers)

    result = report["results"][0]
    assert result["passed"] is False
    assert result["failures"] == ["injected evaluation failure"]
    assert result["input"]["paper_sha256"] == hashlib.sha256(b"pdf").hexdigest()
    assert result["input"]["evidence_sha256"] == hashlib.sha256(cached.read_bytes()).hexdigest()
    assert report["provenance"]["source_sha256"]["evals/real.py"]

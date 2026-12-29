import base64
import io
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from evals.cases import build_cases
from evals.run import OFFLINE, evaluate_case, failed_result, summarize
from paperstage.app import web, web_jobs
from paperstage.domain.models import DesignTokens, SlideLayout
from paperstage.features.presets import MAX_FOCUS_PROMPT_CHARS
from paperstage.features.slide_review.revision import RevisionLoop
from paperstage.features.slide_review.vision_qa import DEFAULT_MAX_SLIDES, VisionQA
from paperstage.features.writing.image_generator import (
    OpenAICompatibleImageGenerator,
    compress_diagram_png,
)
from paperstage.fixtures.demo import build_demo_project
from paperstage.llm.chat import ChatClient
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.layouts import academic_layouts
from paperstage.workflow.metrics import measure_agent, measure_model
from tests.test_revision import FakeRenderer


# ---------- A: focus_prompt 透传 Web ----------


def test_focus_prompt_option_normalizes_whitespace_and_length():
    base = dict(
        audience="答辩委员会", duration_seconds=900, writer_mode="specialist",
        writer_workers=3, table_ocr="false", generate_images="false",
        revision_rounds=0, offline="true",
    )
    opts = web._parse_project_options(**base, focus_prompt="  重点  \n 讲消融\t实验  ")
    assert opts["focus_prompt"] == "重点 讲消融 实验"

    long_opts = web._parse_project_options(**base, focus_prompt="长" * (MAX_FOCUS_PROMPT_CHARS + 50))
    assert len(long_opts["focus_prompt"]) == MAX_FOCUS_PROMPT_CHARS

    default_opts = web._parse_project_options(**base)
    assert default_opts["focus_prompt"] == ""


def test_web_create_project_persists_focus_prompt_and_write_deck_threads_it(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)

    class _Job:
        def as_dict(self):
            return {"job_id": "j-f", "kind": "outline", "status": "queued"}

    with TestClient(web.app) as client:
        monkeypatch.setattr(web.app.state.jobs, "start", lambda *args, **kwargs: _Job())
        resp = client.post(
            "/api/projects",
            files={"paper": ("paper.pdf", b"%PDF-1.4 fake", "application/pdf")},
            data={"offline": "true", "focus_prompt": "  重点   讲消融实验  "},
        )
        assert resp.status_code == 200, resp.text
        options = json.loads(
            (tmp_path / resp.json()["project_id"] / "options.json").read_text(encoding="utf-8")
        )
        assert options["focus_prompt"] == "重点 讲消融实验"

    demo = build_demo_project()
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    monkeypatch.setattr(web.app.state.jobs, "update", lambda *args, **kwargs: None, raising=False)
    captured = {}

    class _FakeWriter:
        def write(self, outline, evidence, design, layouts, asset_dir=None):
            return demo.require_deck().slides

    def fake_writer(**kwargs):
        captured.update(kwargs)
        return _FakeWriter()

    monkeypatch.setattr(web, "build_slide_writer", fake_writer)
    monkeypatch.setattr(web, "_save", lambda pid, proj: None)

    web_jobs._write_deck("p-1", demo, {**options, "writer_mode": "specialist", "offline": True}, project_dir)
    assert captured["focus_prompt"] == "重点 讲消融实验"

    # 旧项目 options.json 无 focus_prompt 字段时回退为 None，不报错
    legacy = {k: v for k, v in options.items() if k != "focus_prompt"}
    web_jobs._write_deck("p-1", demo, legacy, project_dir)
    assert captured["focus_prompt"] is None


def test_plan_outline_threads_focus_prompt(monkeypatch):
    demo = build_demo_project()
    seen = {}

    class _Director:
        def plan(self, index, audience, duration):
            return demo.require_outline()

    def fake_director(**kwargs):
        seen.update(kwargs)
        return _Director()

    monkeypatch.setattr(web, "build_director", fake_director)
    web._plan_outline(
        demo.require_evidence(),
        {"audience": "答辩委员会", "duration_seconds": 900, "style": "academic", "focus_prompt": "重点讲误差来源"},
        "zh",
        offline=False,
    )
    assert seen["focus_prompt"] == "重点讲误差来源"


# ---------- B: evaluate_case 指标与用量记录 ----------


def test_evaluate_case_offline_records_stage_and_agent_metrics(tmp_path):
    case = build_cases()[0]
    result = evaluate_case(case, tmp_path, mode=OFFLINE)

    expected_stages = {"outline", "write", "examiner", "render", "render_qa", "claim_audit"}
    assert set(result["stage_seconds"]) == expected_stages
    assert sum(result["stage_seconds"].values()) <= result["duration_seconds"] + 0.01
    assert result["duration_seconds"] > 0
    assert result["token_usage"]["model_calls"] == 0
    assert result["token_usage"]["input_tokens"] is None


def test_evaluate_case_model_mode_captures_tokens_and_usage_missing_is_none(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("PAPERSTAGE_MODEL_PRICES", '{"test-model": [1.0, 2.0]}')

    case = build_cases()[0]
    real_director = evals_director(case)
    real_writer = evals_writer()
    real_examiner = evals_examiner(case)

    import evals.run as run_mod

    def wrap(operation, report_usage: bool):
        def inner(*args, **kwargs):
            with measure_model("test-model") as usage:
                out = operation(*args, **kwargs)
                if report_usage:
                    usage.update({"prompt_tokens": 100, "completion_tokens": 40})
                return out
        return inner

    class _Dir:
        def plan(self, *args, **kwargs):
            return wrap(real_director.plan, True)(*args, **kwargs)

    class _W:
        def write(self, *args, **kwargs):
            import time as _time
            _time.sleep(0.01)
            measure_agent("writer", lambda: None)
            return wrap(real_writer.write, False)(*args, **kwargs)

    class _Ex:
        def examine(self, *args, **kwargs):
            return wrap(real_examiner.examine, True)(*args, **kwargs)

    monkeypatch.setattr(run_mod, "build_director", lambda **kwargs: _Dir())
    monkeypatch.setattr(run_mod, "build_slide_writer", lambda **kwargs: _W())
    monkeypatch.setattr(run_mod, "build_examiner", lambda **kwargs: _Ex())

    result = evaluate_case(case, tmp_path / "model", mode="model")
    tok = result["token_usage"]
    assert tok["model_calls"] == 3
    assert tok["calls_with_usage"] == 2
    assert tok["input_tokens"] == 200 and tok["output_tokens"] == 80
    assert tok["estimated_cost_usd"] == pytest.approx((200 * 1.0 + 80 * 2.0) / 1_000_000)
    assert result["agent_metrics"]["writer"]["calls"] == 1
    assert result["stage_seconds"]["write"] > 0

    summary = summarize([result], "model")
    assert summary["total_model_calls"] == 3 and summary["total_input_tokens"] == 200


def evals_director(case):
    from paperstage.features.outline.director import HeuristicDirector
    return HeuristicDirector(language="zh")


def evals_writer():
    from paperstage.features.writing.slide_writer import HeuristicSlideWriter
    return HeuristicSlideWriter(language="zh")


def evals_examiner(case):
    from paperstage.features.slide_review.examiner import HeuristicExaminer
    return HeuristicExaminer()


def test_failed_result_keeps_duration_and_summarize_handles_missing_usage():
    failed = failed_result("c1", "标题", "model", "超时了", duration_seconds=12.3456)
    assert failed["duration_seconds"] == 12.346
    assert failed["token_usage"]["input_tokens"] is None
    report = summarize([failed], "model")
    assert report["total_duration_seconds"] == 12.346
    assert report["total_input_tokens"] is None and report["total_model_calls"] == 0


# ---------- C: 生图 PNG 压缩 ----------


def _big_png_bytes(size=(1536, 1024)) -> bytes:
    w, h = size
    img = Image.new("RGBA", (w, h))
    px = img.load()
    for y in range(h):
        for x in range(w):
            px[x, y] = (x % 256, y % 256, (x + y) % 256, 255 if (x + y) % 7 else 250)
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=0)
    return buf.getvalue()


def test_compress_diagram_png_shrinks_and_preserves_dimensions():
    raw = _big_png_bytes((480, 320))
    compressed = compress_diagram_png(raw)
    assert len(compressed) < len(raw) // 2
    with Image.open(io.BytesIO(compressed)) as img:
        assert img.size == (480, 320)
        rgb = img.convert("RGB")
        r, g, b = rgb.getpixel((100, 50))
    assert abs(r - 100) < 25 and abs(g - 50) < 25

    assert compress_diagram_png(b"not-a-png") == b"not-a-png"


def test_image_generator_writes_compressed_png_to_disk(tmp_path, monkeypatch):
    raw = _big_png_bytes((480, 320))
    png_b64 = base64.b64encode(raw).decode("ascii")
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"b64_json": png_b64}]})

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    gen = OpenAICompatibleImageGenerator(model="img-1", api_key="k", base_url="https://example.test/v1")
    out = gen.generate("diagram", tmp_path / "generated.png")
    assert out.stat().st_size < len(raw) // 2
    with Image.open(out) as img:
        assert img.size == (480, 320)


# ---------- D: Vision QA 默认页数 / RevisionLoop <= / 空项目 id 404 ----------


def test_vision_qa_default_covers_twenty_slides():
    assert DEFAULT_MAX_SLIDES == 20
    assert VisionQA(ChatClient(complete=lambda s, u: '{"issues": []}')).max_slides == 20
    assert web.VisionQARequest().max_slides == 20
    assert web.VisionQARequest.model_validate({}).max_slides == 20


def test_frontend_guards_empty_project_id_and_no_hardcoded_vision_max():
    script = (Path(web.__file__).resolve().parent / "web" / "app.js").read_text(encoding="utf-8")
    assert 'body.append("focus_prompt", $("focusPrompt").value.trim())' in script
    start = script.index("function loadRehearsalSummary(")
    end = script.index("\n  function ", start + 10)
    body = script[start:end]
    assert body.index("if (!state.projectId) return;") < body.index("fetch(`")
    assert "max_slides: 8" not in script


def test_revision_loop_qa_tie_is_not_accepted_but_examiner_tie_is(tmp_path):
    deck = build_demo_project().require_deck().model_copy(deep=True)
    deck.slides[0].bullets = ["这是一个明显超过单行投影长度的超长要点" * 3]

    class _SpeakerNotesOnlyReviser:
        def revise(self, slide, requirement):
            return slide.model_copy(update={"speaker_notes": slide.speaker_notes + "。" + requirement.trigger})

    # QA 触发：blocking 数不变（平局），不应被当成有效修订接受，也不反复重写。
    qa_outcome = RevisionLoop(
        _SpeakerNotesOnlyReviser(), FakeRenderer(), RenderQA(require_screenshots=False),
        max_rounds=3, use_examiner=False,
    ).run(deck, tmp_path / "qa")
    assert qa_outcome.revisions == []
    assert qa_outcome.deck.slides[0].speaker_notes == deck.slides[0].speaker_notes
    assert qa_outcome.renders == 2

    # Examiner 触发：补充备注不改变 QA 分数，平局仍允许接受一次。
    clean_deck = build_demo_project().require_deck().model_copy(deep=True)
    from paperstage.domain.models import DefenseQuestion, ExaminerReport, QuestionDifficulty
    examiner = ExaminerReport(questions=[
        DefenseQuestion(
            question_id="Q-01", question="为什么这样设计？", related_slide_ids=["S01"],
            difficulty=QuestionDifficulty.HARD,
        )
    ])
    ex_outcome = RevisionLoop(
        _SpeakerNotesOnlyReviser(), FakeRenderer(), RenderQA(require_screenshots=False),
        max_rounds=3, use_examiner=True,
    ).run(clean_deck, tmp_path / "exam", examiner=examiner)
    assert len(ex_outcome.revisions) == 1

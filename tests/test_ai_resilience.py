"""AI 调用韧性、上下文裁剪、重试反馈与安全限流回归测试。"""

import base64
import json
from pathlib import Path

import httpx
import pytest

from paperstage.app.auth import LoginThrottle
from paperstage.domain.models import EvidenceIndex, EvidenceItem, EvidenceKind
from paperstage.features.outline.director import OpenAICompatibleDirector
from paperstage.features.slide_review.examiner import OpenAICompatibleExaminer
from paperstage.features.slide_review.quality import LLMSlideJudge
from paperstage.features.slide_review.revision import LLMSlideReviser, RevisionRequest
from paperstage.features.writing.image_generator import OpenAICompatibleImageGenerator
from paperstage.features.writing.slide_agents import TextSlideAgent
from paperstage.features.writing.table_reader import TableReader
from paperstage.fixtures.demo import build_demo_project
from paperstage.llm import chat as chat_module
from paperstage.llm import env as env_module
from paperstage.llm.chat import ChatClient, request_chat


def test_safe_load_dotenv_ignores_permission_error(monkeypatch) -> None:
    def fail(*args, **kwargs):
        raise PermissionError("Access denied")

    monkeypatch.setattr(env_module, "_dotenv_load", fail)
    assert env_module.safe_load_dotenv() is False


def test_request_chat_retries_on_429_and_timeout_but_not_400(monkeypatch) -> None:
    monkeypatch.setattr(chat_module.time, "sleep", lambda _: None)
    real_client = httpx.Client
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0.1"}, json={"error": {"message": "rate limit"}})
        if attempts["count"] == 2:
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": 12, "completion_tokens": 8},
                "choices": [{"message": {"content": [{"type": "text", "text": "hello"}, {"type": "text", "text": "world"}]}}],
            },
        )

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    content = request_chat("https://example.test/v1", "k", 5.0, "m", [{"role": "user", "content": "hi"}], max_retries=2)
    assert content == "hello\nworld"
    assert attempts["count"] == 3

    bad_attempts = {"count": 0}

    def bad_handler(request: httpx.Request) -> httpx.Response:
        bad_attempts["count"] += 1
        return httpx.Response(400, json={"error": {"message": "bad request"}})

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(bad_handler), **kwargs))
    with pytest.raises(httpx.HTTPStatusError):
        request_chat("https://example.test/v1", "k", 5.0, "m", [{"role": "user", "content": "hi"}], max_retries=2)
    assert bad_attempts["count"] == 1


def test_request_chat_reports_missing_choices_cleanly(monkeypatch) -> None:
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"error": {"message": "quota exceeded"}})),
            **kwargs,
        ),
    )
    with pytest.raises(ValueError, match="quota exceeded"):
        request_chat("https://example.test/v1", "k", 5.0, "m", [{"role": "user", "content": "hi"}], max_retries=0)


def test_chat_client_complete_vision_tracks_usage() -> None:
    chat = ChatClient(complete=lambda system, prompt: '{"issues": []}')
    chat.complete_vision("sys", "prompt", "data:image/png;base64,AA==")
    assert chat.usage_snapshot().calls == 1


def test_image_generator_retries_on_429(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("paperstage.features.writing.image_generator.time.sleep", lambda _: None)
    real_client = httpx.Client
    calls = {"n": 0}
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"data": [{"b64_json": png_b64}]})

    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    gen = OpenAICompatibleImageGenerator(model="img-1", api_key="k", base_url="https://example.test/v1")
    out = gen.generate("diagram", tmp_path / "out.png")
    assert out.is_file()
    assert calls["n"] == 2


def test_examiner_trims_payload_and_parses_braced_prose() -> None:
    project = build_demo_project()
    deck = project.require_deck()
    base_ev = project.require_evidence()
    extra_items = [
        EvidenceItem(
            evidence_id=f"EV-{100 + idx:03d}",
            kind=EvidenceKind.OTHER,
            section="Appendix",
            page=10,
            quote=f"Extra background detail {idx}",
        )
        for idx in range(40)
    ]
    big_ev = EvidenceIndex(paper=base_ev.paper, items=[*base_ev.items, *extra_items])
    captured: list[str] = []

    def complete(system: str, user: str) -> str:
        captured.append(user)
        payload = json.dumps(
            {
                "questions": [
                    {
                        "question": f"问题 {i}？",
                        "rationale": "考察依据",
                        "related_slide_ids": [deck.slides[0].slide_id],
                        "evidence_ids": [deck.slides[0].evidence_ids[0]],
                        "difficulty": "medium",
                        "answer_points": ["结合原文证据说明"],
                    }
                    for i in range(1, 4)
                ],
                "weak_points": ["边界条件"],
            },
            ensure_ascii=False,
        )
        return f"说明：以下为 {{审查结果}}\n```json\n{payload}\n```"

    report = OpenAICompatibleExaminer(complete=complete, max_evidence=10).examine(deck, big_ev)
    assert len(report.questions) == 3
    sent = json.loads(captured[0])
    assert "layouts" not in sent["deck"]
    assert "design" not in sent["deck"]
    assert len(sent["evidence"]) == 10
    cited_ids = {eid for slide in deck.slides for eid in slide.evidence_ids}
    sent_ids = {item["evidence_id"] for item in sent["evidence"]}
    assert cited_ids.issubset(sent_ids)


def test_director_and_table_reader_handle_fenced_json_with_braces(tmp_path: Path) -> None:
    assert OpenAICompatibleDirector._json_object('注意 {格式}\n```json\n{"slides": []}\n```') == {"slides": []}
    img = tmp_path / "t.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    prompts: list[str] = []

    def complete(prompt: str, path: str) -> str:
        prompts.append(prompt)
        if len(prompts) == 1:
            return '{"rows": [["only_one_col"]]}'
        return '提示 {表格}\n```json\n{"rows": [["M", "Acc"], ["Ours", "91%"]]}\n```'

    rows = TableReader(complete=complete).read(img)
    assert rows == [["M", "Acc"], ["Ours", "91%"]]
    assert len(prompts) == 2
    assert "上次输出不合格" in prompts[1]


def test_agents_pass_validation_error_feedback_on_retry() -> None:
    project = build_demo_project()
    deck = project.require_deck()
    evidence = project.require_evidence()
    slide_spec = deck.slides[0]
    outline_slide = project.require_outline().slides[0]

    # TextSlideAgent retry feedback
    text_prompts: list[str] = []

    def text_complete(system: str, user: str) -> str:
        text_prompts.append(user)
        if len(text_prompts) == 1:
            return '{"slide": {"bullets": ["only one"], "speaker_notes": "note"}}'
        return json.dumps(
            {
                "slide": {
                    "slide_id": outline_slide.slide_id,
                    "title": outline_slide.title,
                    "key_message": "核心结论明确",
                    "bullets": ["要点一支撑结论", "要点二补充证据"],
                    "speaker_notes": "先给结论，再结合证据说明并回应评委可能追问的细节。",
                    "evidence_ids": outline_slide.evidence_ids,
                }
            },
            ensure_ascii=False,
        )

    res = TextSlideAgent(ChatClient(complete=text_complete)).plan(
        project.require_outline(), outline_slide, evidence, deck.design, []
    )
    assert len(res.bullets) == 2
    assert len(text_prompts) == 2
    assert "上次输出不合格" in text_prompts[1]

    # LLMSlideReviser retry feedback
    rev_prompts: list[str] = []

    def rev_complete(system: str, user: str) -> str:
        rev_prompts.append(user)
        if len(rev_prompts) == 1:
            return '{"slide": {"bullets": ["too few"]}}'
        return json.dumps(
            {
                "slide": {
                    "title": slide_spec.title,
                    "key_message": "修订后的核心结论",
                    "bullets": ["压缩后要点一", "压缩后要点二"],
                    "speaker_notes": "修订后的演讲备注，突出证据支撑。",
                }
            },
            ensure_ascii=False,
        )

    revised = LLMSlideReviser(ChatClient(complete=rev_complete)).revise(
        slide_spec, RevisionRequest(slide_id=slide_spec.slide_id, messages=["文字过多"], trigger="QA")
    )
    assert revised.key_message == "修订后的核心结论"
    assert len(rev_prompts) == 2
    assert "上次输出不合格" in rev_prompts[1]

    # LLMSlideJudge retry feedback
    judge_prompts: list[str] = []

    def judge_complete(system: str, user: str) -> str:
        judge_prompts.append(user)
        if len(judge_prompts) == 1:
            return '{"slides": "not_a_list"}'
        return json.dumps(
            {
                "slides": [
                    {
                        "slide_id": s.slide_id,
                        "faithfulness": 4.5,
                        "narrative": 4.0,
                        "readability": 4.5,
                        "messages": [],
                    }
                    for s in deck.slides
                ]
            }
        )

    verdicts = LLMSlideJudge(ChatClient(complete=judge_complete)).review(deck, evidence)
    assert len(verdicts) == len(deck.slides)
    assert len(judge_prompts) == 2
    assert "上次输出不合格" in judge_prompts[1]


def test_login_throttle_prunes_and_caps_memory() -> None:
    throttle = LoginThrottle(limit=3, window=60.0, max_entries=5)
    for i in range(20):
        throttle.record_failure(f"user_{i}", now=100.0 + i)
    assert len(throttle._failures) <= 5
    # Expired entries are removed on retry_after
    assert throttle.retry_after("user_19", now=500.0) == 0.0
    assert "user_19" not in throttle._failures

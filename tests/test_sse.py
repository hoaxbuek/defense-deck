"""SSE 状态流：变化才推送、空闲发心跳、可按次数关闭。"""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from paperstage.app import web
from paperstage.domain.models import ProjectStage
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.store import ProjectStore

PROJECT_ID = "abcdef123456"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _save_demo() -> None:
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True, exist_ok=True)
    ProjectStore(directory / "project.json").save(build_demo_project())
    (directory / "options.json").write_text('{"offline": true}', encoding="utf-8")


def _events(client, query: str) -> list[str]:
    with client.stream("GET", f"/api/projects/{PROJECT_ID}/events?{query}") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        return [line for line in response.iter_lines() if line]


def test_streams_one_full_status_then_closes(client):
    _save_demo()

    lines = _events(client, "once=1&interval=0.2")

    assert lines[0] == "event: status"
    assert lines[1].startswith("data: ")
    payload = json.loads(lines[1][len("data: "):])
    assert payload["project_id"] == PROJECT_ID
    assert payload["stage"] == "reviewed"
    assert payload["updated_ts"]
    assert len(lines) == 2


def test_second_push_happens_only_after_a_change():
    _save_demo()

    async def collect():
        response = await web.project_events(PROJECT_ID, once=2, interval=0.2)
        stream = response.body_iterator
        first = await anext(stream)
        project = web._project(PROJECT_ID)
        web._save(PROJECT_ID, project.model_copy(update={"stage": ProjectStage.RENDERED}))
        second = await anext(stream)
        await stream.aclose()
        return first, second

    first, second = asyncio.run(collect())

    assert first.startswith("event: status")
    assert second.startswith("event: status")
    payload = json.loads(second.split("data: ", 1)[1])
    assert payload["stage"] == "rendered"


def test_unknown_project_is_404_before_streaming(client):
    response = client.get("/api/projects/ffffffffffff/events?once=1")

    assert response.status_code == 404


def test_gone_event_when_state_disappears_mid_stream(client, monkeypatch):
    _save_demo()
    real = web.project_status
    state = {"first": True}

    def flaky(project_id: str) -> dict:
        if state["first"]:
            state["first"] = False
            return real(project_id)
        from fastapi import HTTPException

        raise HTTPException(404, "项目状态尚未生成")

    monkeypatch.setattr(web, "project_status", flaky)

    lines = _events(client, "once=0&interval=0.2")

    assert "event: status" in lines
    assert "event: gone" in lines


def test_fingerprint_ignores_noise_but_tracks_jobs():
    base = {
        "stage": "rendered",
        "gates": {"outline": "approved", "export": "pending"},
        "job": {"status": "running", "phase": "write", "message": "写第 2 页", "finished_at": ""},
        "pptx_url": None,
        "preview_url": None,
        "has_deck": True,
        "has_pptx": True,
        "qa": {"passed": True},
        "pages": [1, 2],
        "slides": [1, 2],
        "updated_ts": 1.0,
        "project_id": "abcdef123456",
        "outline_language": {"current": "zh"},
        "screenshots": ["a", "b"],
    }
    assert web._status_fingerprint(base) == web._status_fingerprint({**base, "screenshots": ["c"]})

    moved = {**base, "job": {**base["job"], "phase": "render"}}
    assert web._status_fingerprint(base) != web._status_fingerprint(moved)

    resaved = {**base, "updated_ts": 2.0}
    assert web._status_fingerprint(base) != web._status_fingerprint(resaved)


def test_stream_slots_are_released_after_each_stream(client):
    _save_demo()
    before = web._sse_streams

    for _ in range(web.MAX_SSE_STREAMS):
        assert "event: status" in _events(client, "once=1&interval=0.2")

    assert web._sse_streams == before


def test_too_many_concurrent_streams_are_rejected(client, monkeypatch):
    _save_demo()
    monkeypatch.setattr(web, "MAX_SSE_STREAMS", 1)
    web._acquire_stream()
    try:
        response = client.get(f"/api/projects/{PROJECT_ID}/events?once=1&interval=0.2")
        assert response.status_code == 429
        assert "状态流过多" in response.json()["detail"]
    finally:
        web._release_stream()

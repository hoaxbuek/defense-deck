"""视觉 QA 端点：模型未配置、未渲染时拒绝；结果以不阻塞的提示并入质检。"""

import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from paperstage.app import web
from paperstage.domain.models import (
    IssueSeverity,
    ProjectStage,
    QACategory,
    QAIssue,
    QAReport,
    RenderReceipt,
    SlideReceipt,
)
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.approvals import EXPORT_GATE, OUTLINE_GATE, approve_gate, default_gates

PROJECT_ID = "abcdef123456"


class FakeChat:
    def __init__(self, payload=None):
        self.payload = payload or {
            "issues": [{"severity": "warning", "category": "layout", "message": "坐标轴字号偏小"}]
        }
        self.calls = 0

    def complete_vision(self, system, prompt, data_url):
        self.calls += 1
        return json.dumps(self.payload, ensure_ascii=False)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _rendered_project(*, approve_export: bool = True):
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True, exist_ok=True)
    project = build_demo_project()
    project.stage = ProjectStage.RENDERED
    project.approvals = default_gates()
    project = approve_gate(project, OUTLINE_GATE, "tester")
    if approve_export:
        project = approve_gate(project, EXPORT_GATE, "tester")
        project = project.model_copy(update={"stage": ProjectStage.REVIEWED})
    shots = []
    for index, slide in enumerate(project.require_deck().slides):
        path = directory / "out" / "screenshots" / f"slide-{index + 1:02d}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (640, 360), (240, 240, 240)).save(path)
        shots.append(str(path))
    slides = [
        SlideReceipt(slide_id=slide.slide_id, image_path=path)
        for slide, path in zip(project.require_deck().slides, shots)
    ]
    pptx_path = directory / "out" / "deck.pptx"
    pptx_path.write_bytes(b"")
    project.render = RenderReceipt(
        renderer="test",
        pptx_path=str(pptx_path),
        slide_count=len(slides),
        slides=slides,
    )
    project.qa = QAReport()
    web._save(PROJECT_ID, project)
    (directory / "options.json").write_text('{"offline": false}', encoding="utf-8")
    return project


def _url() -> str:
    return f"/api/projects/{PROJECT_ID}"


def _wait(client, timeout=8):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(_url()).json()
        if data["job"] and data["job"]["status"] in {"completed", "failed"}:
            return data
        time.sleep(0.05)
    raise AssertionError("等待视觉检查结束超时")


def test_requires_model_configuration(client, monkeypatch):
    _rendered_project()
    monkeypatch.setattr(web, "_model_configured", lambda: False)

    response = client.post(f"{_url()}/vision-qa", json={"max_slides": 3})

    assert response.status_code == 409
    assert "LLM_API_KEY" in response.json()["detail"]


def test_requires_a_rendered_deck(client, monkeypatch):
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True, exist_ok=True)
    project = build_demo_project()
    web._save(PROJECT_ID, project)
    (directory / "options.json").write_text('{"offline": true}', encoding="utf-8")
    monkeypatch.setattr(web, "_model_configured", lambda: True)

    response = client.post(f"{_url()}/vision-qa", json={"max_slides": 3})

    assert response.status_code == 409
    assert "渲染" in response.json()["detail"]


def test_findings_merge_into_qa_without_blocking(client, monkeypatch):
    project = _rendered_project()
    monkeypatch.setattr(web, "_model_configured", lambda: True)
    chat = FakeChat()
    monkeypatch.setattr(web, "ChatClient", lambda *args, **kwargs: chat)

    response = client.post(f"{_url()}/vision-qa", json={"max_slides": 2})

    assert response.status_code == 202
    done = _wait(client)
    assert done["job"]["status"] == "completed", done["job"]
    assert done["job"]["kind"] == "vision_qa"
    assert chat.calls == 2

    saved = web._project(PROJECT_ID)
    # 两条视觉提示 + 一条「只看了前 2 页」的截断提示。
    assert len(saved.qa.issues) == 3
    issue = saved.qa.issues[0]
    assert issue.issue_id == "QA-901"
    assert issue.category == QACategory.LAYOUT
    assert issue.severity == IssueSeverity.WARNING
    assert issue.message == "坐标轴字号偏小"
    assert saved.qa.passed is True
    assert saved.qa.blocking == []
    assert "只看了前 2 页" in saved.qa.issues[-1].message


def test_visual_warnings_do_not_block_an_approved_export(client, monkeypatch):
    _rendered_project(approve_export=True)
    monkeypatch.setattr(web, "_model_configured", lambda: True)
    monkeypatch.setattr(web, "ChatClient", lambda *args, **kwargs: FakeChat())

    client.post(f"{_url()}/vision-qa", json={"max_slides": 1})
    done = _wait(client)

    assert done["gates"]["export"] == "approved"
    assert done["stage"] == "reviewed"
    assert done["qa"]["passed"] is True
    assert done["qa"]["blocking"] == 0


def test_page_failures_are_reported_as_warnings(client, monkeypatch):
    _rendered_project()

    class BrokenChat:
        def complete_vision(self, system, prompt, data_url):
            raise RuntimeError("网关 502")

    monkeypatch.setattr(web, "_model_configured", lambda: True)
    monkeypatch.setattr(web, "ChatClient", lambda *args, **kwargs: BrokenChat())

    client.post(f"{_url()}/vision-qa", json={"max_slides": 3})
    done = _wait(client)

    assert done["job"]["status"] == "completed"
    saved = web._project(PROJECT_ID)
    assert saved.qa.passed is True
    messages = [issue.message for issue in saved.qa.issues]
    assert any("视觉检查未完成" in message and "网关 502" in message for message in messages)


def test_previous_qa_ids_are_not_reused(client, monkeypatch):
    project = _rendered_project()
    project = project.model_copy(
        update={
            "qa": QAReport(
                issues=[
                    QAIssue(
                        issue_id="QA-901",
                        category=QACategory.LAYOUT,
                        severity=IssueSeverity.WARNING,
                        message="旧问题",
                    )
                ]
            )
        }
    )
    web._save(PROJECT_ID, project)
    monkeypatch.setattr(web, "_model_configured", lambda: True)
    monkeypatch.setattr(web, "ChatClient", lambda *args, **kwargs: FakeChat())

    client.post(f"{_url()}/vision-qa", json={"max_slides": 1})
    _wait(client)

    ids = [issue.issue_id for issue in web._project(PROJECT_ID).qa.issues]
    assert ids == ["QA-901", "QA-902", "QA-903"]

"""单页重新生成：按重点/自定义要求重写一页，并保留可撤销的历史版本。"""

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pptx import Presentation

from paperstage.app import web
from paperstage.domain.models import ProjectStage, SlideSpec
from paperstage.features.slide_review.revision import build_regenerate_request
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.renderer import FixedTemplateRenderer
from paperstage.workflow.approvals import EXPORT_GATE, OUTLINE_GATE, approve_gate, default_gates

PROJECT_ID = "123456789abd"


def _wait_for_job(client, url, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(url).json()
        if data["job"]["status"] in {"completed", "failed"}:
            return data
        time.sleep(0.1)
    raise AssertionError("等待任务结束超时")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
    monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))
    with TestClient(web.app) as http:
        yield http


def _renderable_project(client) -> str:
    project_dir = web.PROJECTS_ROOT / PROJECT_ID
    project_dir.mkdir(parents=True, exist_ok=True)
    project = build_demo_project()
    project.stage = ProjectStage.RENDERED
    project.approvals = default_gates()
    project = approve_gate(project, OUTLINE_GATE, "tester")
    project = approve_gate(project, EXPORT_GATE, "tester")
    project.render = FixedTemplateRenderer().render(project.require_deck(), project_dir / "out")
    web._save(PROJECT_ID, project)
    (project_dir / "options.json").write_text(json.dumps({"offline": True}), encoding="utf-8")
    return PROJECT_ID


def _slide_url(slide_id: str = "S01") -> str:
    return f"/api/projects/{PROJECT_ID}/slides/{slide_id}"


def _set_slide(project_id: str, slide_id: str, **changes) -> SlideSpec:
    project = web._project(project_id)
    deck = project.require_deck()
    slides = [
        slide.model_copy(update=changes) if slide.slide_id == slide_id else slide
        for slide in deck.slides
    ]
    web._save(project_id, project.model_copy(update={"deck": deck.model_copy(update={"slides": slides})}))
    return next(slide for slide in slides if slide.slide_id == slide_id)


LONG_BULLETS = [
    "复杂任务需要规划、执行和审核等多重能力，单 Agent 在长流程里很容易把上下文挤爆，错误也难以定位",
    "主管角色负责拆解任务并把子任务分给执行 Agent，执行 Agent 只关心自己的输入输出边界",
    "审核 Agent 独立验收结果，避免执行方自己给自己打分，也就避免了职责冲突带来的漏检",
]
LONG_NOTES = "这一页先把问题讲清楚，再说明为什么需要多 Agent：" + "复杂任务的上下文会不断膨胀。" * 12


class TestRegenerateRequest:
    def test_focus_and_instruction_come_first(self):
        deck = build_demo_project().require_deck()
        request = build_regenerate_request(
            slide=deck.slides[0],
            focus="concise",
            instruction="把方法讲成三步",
            language="zh",
            qa_messages=("这一页文字溢出",),
            questions=("为什么需要审核 Agent？",),
        )
        assert request.slide_id == "S01"
        assert request.trigger == "regenerate"
        assert request.messages[0] == "把方法讲成三步"
        assert "文字过多" in request.messages[1]
        assert "这一页文字溢出" in request.messages
        assert any(message.startswith("预答辩关注：") for message in request.messages)

    def test_english_deck_gets_english_focus(self):
        deck = build_demo_project().require_deck()
        request = build_regenerate_request(slide=deck.slides[0], focus="evidence", language="en")
        assert "evidence" in request.messages[0]

    def test_unknown_focus_falls_back_to_rewrite(self):
        deck = build_demo_project().require_deck()
        request = build_regenerate_request(slide=deck.slides[0], focus="nope", language="zh")
        assert "重写" in request.messages[0]


def test_regenerate_shortens_a_verbose_slide(client):
    project_id = _renderable_project(client)
    _set_slide(project_id, "S01", bullets=LONG_BULLETS, speaker_notes=LONG_NOTES)
    before = client.get(_slide_url()).json()

    response = client.post(
        f"{_slide_url()}/regenerate", json={"version": before["version"], "focus": "concise"}
    )
    assert response.status_code == 202
    done = _wait_for_job(client, f"/api/projects/{PROJECT_ID}")
    assert done["job"]["status"] == "completed", done["job"]
    assert done["gates"]["export"] == "pending"

    after = client.get(_slide_url()).json()
    assert after["version"] != before["version"]
    assert after["slide"]["title"] == before["slide"]["title"]
    assert after["slide"]["bullets"] != before["slide"]["bullets"]
    assert all(len(bullet) <= 29 for bullet in after["slide"]["bullets"])
    assert len(after["slide"]["speaker_notes"]) < len(before["slide"]["speaker_notes"])
    assert after["previous"]["bullets"] == before["slide"]["bullets"]

    saved = web._project(project_id)
    assert saved.deck.slides[0].bullets == after["slide"]["bullets"]
    assert saved.deck.slides[1] == build_demo_project().require_deck().slides[1]
    assert Path(saved.render.pptx_path).is_file()


def test_regenerate_appends_answer_prep_for_flagged_slide(client):
    project_id = _renderable_project(client)
    before = client.get(_slide_url("S02")).json()
    # S02 挂着一条预答辩问题，离线规则会把问题写进备注。
    question = next(
        question["question"] for question in before["questions"] if "S02" in question["related_slide_ids"]
    )

    response = client.post(
        f"{_slide_url('S02')}/regenerate", json={"focus": "rewrite", "instruction": ""}
    )
    assert response.status_code == 202
    done = _wait_for_job(client, f"/api/projects/{PROJECT_ID}")
    assert done["job"]["status"] == "completed", done["job"]

    after = client.get(_slide_url("S02")).json()
    assert "预答辩准备：" in after["slide"]["speaker_notes"]
    assert question in after["slide"]["speaker_notes"]
    assert after["slide"]["speaker_notes"].startswith(before["slide"]["speaker_notes"])


def test_regenerate_without_any_change_fails_clearly(client):
    project_id = _renderable_project(client)
    _set_slide(project_id, "S01", bullets=["短要点"], speaker_notes="很短。")
    before = client.get(_slide_url()).json()

    assert client.post(
        f"{_slide_url()}/regenerate", json={"version": before["version"], "focus": "concise"}
    ).status_code == 202
    done = _wait_for_job(client, f"/api/projects/{PROJECT_ID}")

    assert done["job"]["status"] == "failed"
    assert "离线规则" in done["job"]["error"]


@pytest.mark.parametrize(
    ("new_claim", "reported_claim"),
    [
        ("准确率达到 98765%。", "98765%"),
        ("准确率 84%，召回率 91%。", "准确率 84%，召回率 91%"),
    ],
)
def test_regenerate_rejects_unsupported_numbers_without_changing_project(
    client, monkeypatch, new_claim, reported_claim,
):
    class FakeReviser:
        def revise(self, slide, request):
            return slide.model_copy(update={"bullets": [new_claim]})

    project_id = _renderable_project(client)
    _set_slide(project_id, "S01", bullets=["准确率 91%，召回率 84%。"])
    previous_project = web._project(project_id)
    monkeypatch.setattr(web, "build_slide_reviser", lambda **kwargs: FakeReviser())
    before = client.get(_slide_url()).json()

    assert client.post(
        f"{_slide_url()}/regenerate", json={"version": before["version"], "focus": "rewrite"}
    ).status_code == 202
    done = _wait_for_job(client, f"/api/projects/{project_id}")

    assert done["job"]["status"] == "failed"
    assert reported_claim in done["job"]["error"]
    assert web._project(project_id) == previous_project


def test_regenerate_rejects_stale_version(client):
    project_id = _renderable_project(client)
    response = client.post(f"{_slide_url()}/regenerate", json={"version": "a" * 64})
    assert response.status_code == 409
    assert "已经改变" in response.json()["detail"]


def test_regenerate_validates_focus_and_requires_render(client):
    project_dir = web.PROJECTS_ROOT / PROJECT_ID
    project_dir.mkdir(parents=True, exist_ok=True)
    project = build_demo_project()
    web._save(PROJECT_ID, project)
    (project_dir / "options.json").write_text(json.dumps({"offline": True}), encoding="utf-8")

    assert client.post(f"{_slide_url()}/regenerate", json={"focus": "concise"}).status_code == 409
    assert "成稿" in client.post(f"{_slide_url()}/regenerate", json={"focus": "concise"}).json()["detail"]

    project_id = _renderable_project(client)
    assert client.post(
        f"{_slide_url()}/regenerate", json={"focus": "不认识的"}
    ).status_code == 422


def test_regenerate_output_is_editable_pptx(client):
    project_id = _renderable_project(client)
    _set_slide(project_id, "S01", bullets=LONG_BULLETS, speaker_notes=LONG_NOTES)
    before = client.get(_slide_url()).json()
    client.post(f"{_slide_url()}/regenerate", json={"version": before["version"], "focus": "concise"})
    _wait_for_job(client, f"/api/projects/{PROJECT_ID}")

    saved = web._project(project_id)
    presentation = Presentation(saved.render.pptx_path)
    assert len(presentation.slides) >= 3
    notes = presentation.slides[0].notes_slide.notes_text_frame.text
    assert notes.strip()

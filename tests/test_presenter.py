"""演讲模式（提词器）接口：逐页备注、建议时长与截图映射。"""

import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from paperstage.app import web
from paperstage.domain.models import RenderReceipt, SlideReceipt
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.renderer import FixedTemplateRenderer

PROJECT_ID = "abcdef123456"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _write_png(path, color=(240, 240, 240)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (48, 27), color).save(path)
    return path


def _save_project(project, options=None):
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True, exist_ok=True)
    web._save(PROJECT_ID, project)
    (directory / "options.json").write_text(
        json.dumps({"offline": True, **(options or {})}), encoding="utf-8"
    )
    return directory


def test_presenter_returns_notes_durations_and_screenshots(client):
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True, exist_ok=True)
    project = build_demo_project()
    out = directory / "out"
    out.mkdir(parents=True, exist_ok=True)
    receipt = FixedTemplateRenderer().render(project.require_deck(), out)
    shots = []
    for index, page in enumerate(receipt.slides):
        image = _write_png(out / "screenshots" / f"slide-{index + 1:02d}.png")
        shots.append(image)
    receipt = receipt.model_copy(
        update={
            "slides": [
                page.model_copy(update={"image_path": str(path)})
                for page, path in zip(receipt.slides, shots)
            ]
        }
    )
    project.render = receipt
    _save_project(project)

    response = client.get(f"/api/projects/{PROJECT_ID}/presenter")
    assert response.status_code == 200
    data = response.json()

    assert data["paper_title"] == project.paper.title
    assert data["language"] == "zh"
    assert data["target_duration_seconds"] == 900
    assert data["total_duration_seconds"] == 900
    assert [page["slide_id"] for page in data["pages"]] == ["S00", "S01", "S02", "S03"]
    assert [page["number"] for page in data["pages"]] == [1, 2, 3, 4]
    assert [page["duration_seconds"] for page in data["pages"]] == [None, 180, 360, 360]
    assert data["pages"][0]["notes"] == ""
    assert data["pages"][1]["notes"] == "先说明问题，再引出为什么需要多 Agent。"
    assert all(page["screenshot_url"] for page in data["pages"])
    assert data["pages"][0]["screenshot_url"].startswith(
        f"/api/projects/{PROJECT_ID}/screenshots/0"
    )
    assert data["pages"][2]["question_count"] == 1
    assert data["pages"][1]["question_count"] == 0


def test_presenter_repeats_notes_for_continuation_pages(client):
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True, exist_ok=True)
    project = build_demo_project()
    images = [
        _write_png(directory / "out" / "screenshots" / f"page-{index + 1:02d}.png")
        for index in range(4)
    ]
    slides = [
        SlideReceipt(slide_id="S01", part=1, parts=1, image_path=str(images[0])),
        SlideReceipt(slide_id="S02", part=1, parts=1, image_path=str(images[1])),
        SlideReceipt(slide_id="S03", part=1, parts=2, image_path=str(images[2])),
        SlideReceipt(slide_id="S03", part=2, parts=2, image_path=str(images[3])),
    ]
    project.render = RenderReceipt(
        renderer="test",
        pptx_path=str(directory / "out" / "deck.pptx"),
        slide_count=len(slides),
        slides=slides,
    )
    _save_project(project)

    data = client.get(f"/api/projects/{PROJECT_ID}/presenter").json()
    pages = data["pages"]

    assert [page["number"] for page in pages] == [1, 2, 3, 4]
    assert [page["slide_id"] for page in pages] == ["S01", "S02", "S03", "S03"]
    continuation = pages[3]
    assert (continuation["part"], continuation["parts"]) == (2, 2)
    assert continuation["notes"] == project.require_deck().slides[2].speaker_notes
    assert continuation["duration_seconds"] == 360
    assert continuation["title"].endswith("（2/2）")
    assert continuation["screenshot_url"].startswith(
        f"/api/projects/{PROJECT_ID}/screenshots/3"
    )
    assert data["total_duration_seconds"] == 900


def test_presenter_needs_a_rendered_deck(client):
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True, exist_ok=True)

    no_deck = client.get(f"/api/projects/{PROJECT_ID}/presenter")
    assert no_deck.status_code == 404

    project = build_demo_project()
    project.deck = None
    _save_project(project)
    assert client.get(f"/api/projects/{PROJECT_ID}/presenter").status_code == 409
    assert "成稿" in client.get(f"/api/projects/{PROJECT_ID}/presenter").json()["detail"]

    project = build_demo_project()
    _save_project(project)
    response = client.get(f"/api/projects/{PROJECT_ID}/presenter")
    assert response.status_code == 409
    assert "渲染" in response.json()["detail"]

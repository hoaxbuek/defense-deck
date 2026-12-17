import json
import time

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from paperstage.app import web
from paperstage.domain.models import ProjectStage
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.renderer import FixedTemplateRenderer


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _wait(client, url, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(url).json()
        if data["job"]["status"] in {"completed", "failed"}:
            return data
        time.sleep(0.1)
    raise AssertionError("等待任务结束超时")


def _preview_project(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
    monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))
    project_id = "aacdef123456"
    directory = web.PROJECTS_ROOT / project_id
    directory.mkdir()
    project = build_demo_project()
    receipt = FixedTemplateRenderer().render(project.require_deck(), directory / "out")
    image = directory / "out" / "slide-03.png"
    Image.new("RGB", (320, 180), "#3366aa").save(image)
    pages = list(receipt.slides)
    index = next(position for position, page in enumerate(pages) if page.slide_id == "S03")
    pages[index] = pages[index].model_copy(update={"image_path": str(image)})
    project.render = receipt.model_copy(update={"slides": pages})
    project.stage = ProjectStage.RENDERED
    web._save(project_id, project)
    (directory / "options.json").write_text(json.dumps({"offline": True}), encoding="utf-8")
    return project_id


def test_slide_history_compares_and_restores(client, tmp_path, monkeypatch):
    project_id = _preview_project(tmp_path, monkeypatch)
    slide_url = f"/api/projects/{project_id}/slides/S03"
    status_url = f"/api/projects/{project_id}"

    detail = client.get(slide_url).raise_for_status().json()
    original_message = detail["slide"]["key_message"]
    edit = {
        "version": detail["version"],
        "title": detail["slide"]["title"],
        "key_message": "修改后的关键结论",
        "bullets": detail["slide"]["bullets"] or ["修改后的要点"],
        "speaker_notes": detail["slide"]["speaker_notes"] + "\n补充说明",
    }
    response = client.put(slide_url, json=edit)
    assert response.status_code == 202, response.text
    _wait(client, status_url)

    edited = client.get(slide_url).raise_for_status().json()
    assert edited["previous"]["key_message"] == original_message
    assert edited["previous_image_url"]
    assert client.get(edited["previous_image_url"]).status_code == 200

    client.post(f"{slide_url}/restore", json={"version": edited["version"]}).raise_for_status()
    _wait(client, status_url)

    restored = client.get(slide_url).raise_for_status().json()
    assert restored["slide"]["key_message"] == original_message
    assert restored["previous"]["key_message"] == "修改后的关键结论"


def test_restore_rejects_stale_version(client, tmp_path, monkeypatch):
    project_id = _preview_project(tmp_path, monkeypatch)
    slide_url = f"/api/projects/{project_id}/slides/S03"

    response = client.post(f"{slide_url}/restore", json={"version": "a" * 64})

    assert response.status_code == 409

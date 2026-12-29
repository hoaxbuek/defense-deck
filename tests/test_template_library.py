"""PPTX 模板库：上传/列表/删除/校验、项目选择模板渲染与母版保留。"""

import json
import re
import time
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pptx import Presentation
from pptx.opc.constants import RELATIONSHIP_TYPE as RT
from pptx.util import Inches

from paperstage.app import auth, web
from paperstage.domain.models import DeckProject, ProjectStage, QAReport
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.renderer import FixedTemplateRenderer
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.template import TemplateFillerRenderer
from paperstage.rendering.template_library import TemplateLibrary
from paperstage.workflow.approvals import OUTLINE_GATE, approve_gate, default_gates

PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


def _template_bytes(count: int = 3, *, tokens: bool = True, layout_name: str = "School Layout") -> bytes:
    presentation = Presentation()
    presentation.slide_width = Inches(13.333)
    presentation.slide_height = Inches(7.5)
    layout = presentation.slide_layouts[1]
    layout.name = layout_name
    for index in range(count):
        if tokens and index == count - 1:
            slide = presentation.slides.add_slide(presentation.slide_layouts[6])
            box = slide.shapes.add_textbox(Inches(0.5), Inches(0.5), Inches(8), Inches(4))
            frame = box.text_frame
            frame.text = "{{title}}"
            for token in ("{{key_message}}", "{{bullets}}", "{{footer}}"):
                frame.add_paragraph().text = token
        else:
            slide = presentation.slides.add_slide(layout)
            slide.shapes.title.text = "模板标题"
            slide.placeholders[1].text = "模板正文"
    stream = BytesIO()
    presentation.save(stream)
    return stream.getvalue()


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setattr(web.app.state, "signer", None, raising=False)
    monkeypatch.delenv("PAPERSTAGE_TEMPLATES_DIR", raising=False)
    monkeypatch.delenv("PAPERSTAGE_TEMPLATE", raising=False)
    with TestClient(web.app) as http:
        yield http


def _upload(client, name: str = "School Template.PPTX", data: bytes | None = None):
    return client.post(
        "/api/templates",
        files={"template": (name, data if data is not None else _template_bytes(), PPTX_MIME)},
    )


def _wait_job(client, project_id: str, timeout: float = 8) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(f"/api/projects/{project_id}").json()
        job = data.get("job")
        if job and job["status"] in {"completed", "failed"}:
            return data
        time.sleep(0.05)
    raise AssertionError("等待任务结束超时")


class TestTemplateLibraryApi:
    def test_upload_list_inspect_and_delete(self, client, tmp_path):
        data = _template_bytes(3, tokens=True)
        response = _upload(client, "School Template.PPTX", data)

        assert response.status_code == 201, response.text
        meta = response.json()["template"]
        template_id = meta["template_id"]
        assert re.fullmatch(r"[0-9a-f]{12}", template_id)
        assert meta["name"] == "School Template.PPTX"
        assert meta["size_bytes"] == len(data)
        assert meta["slide_count"] == 3
        assert meta["width_inches"] == pytest.approx(13.33, abs=0.01)
        assert meta["height_inches"] == pytest.approx(7.5, abs=0.01)
        assert "School Layout" in meta["layouts"]
        assert meta["masters"][0]["layouts"] == meta["layouts"]
        assert meta["slide_layouts"] == ["School Layout", "School Layout", "Blank"]
        assert meta["has_placeholders"] is True
        assert meta["placeholders"]["title"] == 2
        assert meta["placeholders"]["body"] == 2
        assert meta["placeholder_count"] == 4
        assert meta["has_tokens"] is True
        assert meta["tokens"] == ["bullets", "footer", "key_message", "title"]
        stored = tmp_path / "templates" / template_id
        assert (stored / "template.pptx").is_file()
        assert (stored / "meta.json").is_file()

        listing = client.get("/api/templates")
        assert listing.status_code == 200
        assert listing.json()["total"] == 1
        assert listing.json()["templates"][0]["template_id"] == template_id

        detail = client.get(f"/api/templates/{template_id}")
        assert detail.status_code == 200
        assert detail.json()["template"]["template_id"] == template_id
        assert detail.json()["template"]["layouts"] == meta["layouts"]

        deleted = client.delete(f"/api/templates/{template_id}")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert not stored.exists()
        assert client.get("/api/templates").json() == {"templates": [], "total": 0}
        assert client.get(f"/api/templates/{template_id}").status_code == 404
        assert client.delete(f"/api/templates/{template_id}").status_code == 404

    def test_upload_validation(self, client, monkeypatch):
        assert _upload(client, "notes.txt", b"plain text").status_code == 400
        assert "pptx" in _upload(client, "notes.txt", b"plain text").json()["detail"]

        empty = _upload(client, "empty.pptx", b"")
        assert empty.status_code == 400
        assert "为空" in empty.json()["detail"]

        broken = _upload(client, "broken.pptx", b"not a zip archive")
        assert broken.status_code == 400
        assert "PPTX" in broken.json()["detail"]

        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("hello.txt", "not a presentation")
        missing_part = _upload(client, "missing.pptx", buffer.getvalue())
        assert missing_part.status_code == 400
        assert "presentation.xml" in missing_part.json()["detail"]

        no_slides = BytesIO()
        Presentation().save(no_slides)
        zero = _upload(client, "zero.pptx", no_slides.getvalue())
        assert zero.status_code == 400
        assert "至少需要 1 页" in zero.json()["detail"]

        monkeypatch.setattr(web, "MAX_TEMPLATE_BYTES", 100)
        too_large = _upload(client, "large.pptx", _template_bytes())
        assert too_large.status_code == 413
        assert client.get("/api/templates").json()["total"] == 0

    def test_template_name_is_sanitized_for_storage(self, client, tmp_path):
        response = _upload(client, "..\\..\\evil\\My School.PPTX", _template_bytes())
        assert response.status_code == 201
        meta = response.json()["template"]
        assert meta["name"] == "My School.PPTX"
        assert meta["filename"] == "My School.PPTX"

        root = tmp_path / "templates"
        entries = list(root.iterdir())
        assert [entry.name for entry in entries] == [meta["template_id"]]
        assert sorted(path.name for path in entries[0].iterdir()) == ["meta.json", "template.pptx"]
        assert not (tmp_path / "evil").exists()

    def test_template_ownership_isolated_when_auth_enabled(self, client, tmp_path, monkeypatch):
        alice_hash = auth.hash_password("alice-pass", iterations=1000)
        bob_hash = auth.hash_password("bob-pass", iterations=1000)
        monkeypatch.setenv("PAPERSTAGE_AUTH", "1")
        monkeypatch.setenv("PAPERSTAGE_USERS", f"alice:{alice_hash},bob:{bob_hash}")
        monkeypatch.setenv("PAPERSTAGE_SECRET", "test-secret")
        monkeypatch.setattr(web, "_outline_job", lambda *args, **kwargs: None)

        assert client.post("/api/login", json={"username": "alice", "password": "alice-pass"}).status_code == 200
        uploaded = _upload(client, "alice.pptx")
        assert uploaded.status_code == 201
        template_id = uploaded.json()["template"]["template_id"]
        assert uploaded.json()["template"]["owner"] == "alice"

        client.post("/api/logout")
        assert client.post("/api/login", json={"username": "bob", "password": "bob-pass"}).status_code == 200
        assert client.get("/api/templates").json()["total"] == 0
        assert client.get(f"/api/templates/{template_id}").status_code == 403
        assert client.delete(f"/api/templates/{template_id}").status_code == 403
        forbidden = client.post(
            "/api/projects",
            files={"paper": ("paper.pdf", b"%PDF-1.4 test", "application/pdf")},
            data={"offline": "true", "template_id": template_id},
        )
        assert forbidden.status_code == 403

        client.post("/api/logout")
        assert client.post("/api/login", json={"username": "alice", "password": "alice-pass"}).status_code == 200
        assert client.get("/api/templates").json()["total"] == 1
        created = client.post(
            "/api/projects",
            files={"paper": ("paper.pdf", b"%PDF-1.4 test", "application/pdf")},
            data={"offline": "true", "template_id": template_id},
        )
        assert created.status_code == 200, created.text
        project_id = created.json()["project_id"]
        assert auth.read_owner(tmp_path / project_id) == "alice"
        options = json.loads((tmp_path / project_id / "options.json").read_text(encoding="utf-8"))
        assert options["template_id"] == template_id
        assert options["template_name"] == "alice.pptx"
        for _ in range(100):
            status = client.get(f"/api/projects/{project_id}").json()["job"]["status"]
            if status in {"completed", "failed"}:
                break
            time.sleep(0.02)
        assert status == "completed"
        assert client.put(
            f"/api/projects/{project_id}/template", json={"template_id": template_id}
        ).status_code in {200, 202}
        assert client.delete(f"/api/templates/{template_id}").status_code == 200


class TestProjectTemplateRendering:
    def _project_with_render(self, root: Path) -> tuple[str, DeckProject]:
        project_id = "abcabcabc123"
        directory = root / project_id
        directory.mkdir()
        project = build_demo_project()
        project.stage = ProjectStage.RENDERED
        project.qa = QAReport()
        project.render = FixedTemplateRenderer().render(
            project.require_deck(), directory / "renders" / "initial"
        )
        web._save(project_id, project)
        (directory / "options.json").write_text(
            json.dumps({"offline": True, "paper_filename": "paper.pdf"}), encoding="utf-8"
        )
        return project_id, project

    def test_select_template_rerenders_and_preserves_master(self, client, tmp_path, monkeypatch):
        uploaded = _upload(client)
        assert uploaded.status_code == 201
        meta = uploaded.json()["template"]
        template_id = meta["template_id"]
        template_path = tmp_path / "templates" / template_id / "template.pptx"
        project_id, project = self._project_with_render(tmp_path)
        previous_pptx = project.render.pptx_path
        monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
        monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))

        response = client.put(f"/api/projects/{project_id}/template", json={"template_id": template_id})
        assert response.status_code == 202, response.text
        payload = response.json()
        assert payload["template"] == {
            "template_id": template_id,
            "name": "School Template.PPTX",
            "missing": False,
        }
        assert payload["job"]["kind"] == "rerender"

        status = _wait_job(client, project_id)
        assert status["job"]["status"] == "completed", status["job"]
        assert status["template"] == {
            "template_id": template_id,
            "name": "School Template.PPTX",
            "missing": False,
        }
        updated = web._project(project_id)
        assert updated.render.renderer == "TemplateFillerRenderer"
        assert updated.render.pptx_path != previous_pptx
        assert updated.stage == ProjectStage.RENDERED
        assert updated.generation_phase is None

        template_presentation = Presentation(str(template_path))
        rendered = Presentation(updated.render.pptx_path)
        assert rendered.slide_width == template_presentation.slide_width
        assert rendered.slide_height == template_presentation.slide_height
        assert len(rendered.slide_masters) == len(template_presentation.slide_masters)
        assert [layout.name for layout in rendered.slide_layouts] == [
            layout.name for layout in template_presentation.slide_layouts
        ]
        assert [slide.slide_layout.name for slide in rendered.slides] == [
            slide.slide_layout.name for slide in template_presentation.slides
        ]
        theme = lambda presentation: presentation.slide_masters[0].part.part_related_by(RT.THEME).blob
        assert theme(rendered) == theme(template_presentation)
        assert rendered.slides[0].shapes.title.text == updated.require_deck().slides[0].title
        assert updated.require_deck().slides[0].speaker_notes in rendered.slides[0].notes_slide.notes_text_frame.text

        options = json.loads((tmp_path / project_id / "options.json").read_text(encoding="utf-8"))
        assert options["template_id"] == template_id
        assert options["template_name"] == "School Template.PPTX"

        cleared = client.put(f"/api/projects/{project_id}/template", json={"template_id": None})
        assert cleared.status_code == 202
        assert cleared.json()["template"] == {"template_id": None, "name": None, "missing": False}
        status = _wait_job(client, project_id)
        assert status["job"]["status"] == "completed", status["job"]
        assert web._project(project_id).render.renderer != "TemplateFillerRenderer"

    def test_missing_selected_template_never_falls_back(self, client, tmp_path, monkeypatch):
        uploaded = _upload(client)
        template_id = uploaded.json()["template"]["template_id"]
        project_id, _ = self._project_with_render(tmp_path)
        options_path = tmp_path / project_id / "options.json"
        options = json.loads(options_path.read_text(encoding="utf-8"))
        options["template_id"] = template_id
        options["template_name"] = "School Template.PPTX"
        options_path.write_text(json.dumps(options), encoding="utf-8")
        assert client.delete(f"/api/templates/{template_id}").status_code == 200

        status = client.get(f"/api/projects/{project_id}").json()
        assert status["template"] == {
            "template_id": template_id,
            "name": "School Template.PPTX",
            "missing": True,
        }
        with pytest.raises(FileNotFoundError, match="所选模板不存在"):
            web._project_template_path(project_id)
        with pytest.raises(FileNotFoundError, match="所选模板不存在"):
            web._build_renderer(project_id=project_id, screenshots=False)

        # 即使配置了全局模板，项目选中的模板缺失时也不能悄悄换回全局或固定模板。
        global_template = tmp_path / "global.pptx"
        global_template.write_bytes(_template_bytes())
        monkeypatch.setenv("PAPERSTAGE_TEMPLATE", str(global_template))
        with pytest.raises(FileNotFoundError, match="所选模板不存在"):
            web._build_renderer(project_id=project_id, screenshots=False)

        monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
        monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))
        response = client.put(f"/api/projects/{project_id}/template", json={"template_id": None})
        assert response.status_code == 202
        status = _wait_job(client, project_id)
        assert status["job"]["status"] == "completed", status["job"]
        renderer = web._build_renderer(project_id=project_id, screenshots=False)
        assert isinstance(renderer, TemplateFillerRenderer)
        assert renderer.template_path == global_template

    def test_generate_fails_fast_when_selected_template_missing(self, client, tmp_path):
        sample = build_demo_project()
        project_id = "123456789ac0"
        directory = tmp_path / project_id
        directory.mkdir()
        project = DeckProject(
            paper=sample.paper,
            stage=ProjectStage.OUTLINE_READY,
            evidence=sample.evidence,
            outline=sample.outline,
            approvals=default_gates(),
        )
        web._save(project_id, approve_gate(project, OUTLINE_GATE, "tester"))
        (directory / "options.json").write_text(
            json.dumps({
                "offline": True,
                "writer_workers": 1,
                "writer_mode": "unified",
                "template_id": "aaaaaaaaaaaa",
            }),
            encoding="utf-8",
        )

        response = client.post(f"/api/projects/{project_id}/generate")

        assert response.status_code == 409
        assert "所选模板不存在" in response.json()["detail"]
        assert client.get(f"/api/projects/{project_id}").json()["job"] is None

    def test_selected_template_overrides_global_and_uses_owned_file(self, client, tmp_path, monkeypatch):
        uploaded = _upload(client)
        template_id = uploaded.json()["template"]["template_id"]
        global_template = tmp_path / "global.pptx"
        global_template.write_bytes(_template_bytes())
        monkeypatch.setenv("PAPERSTAGE_TEMPLATE", str(global_template))
        project_id, _ = self._project_with_render(tmp_path)
        options_path = tmp_path / project_id / "options.json"
        options = json.loads(options_path.read_text(encoding="utf-8"))
        options["template_id"] = template_id
        options_path.write_text(json.dumps(options), encoding="utf-8")

        renderer = web._build_renderer(project_id=project_id, screenshots=False)

        assert isinstance(renderer, TemplateFillerRenderer)
        assert renderer.template_path == tmp_path / "templates" / template_id / "template.pptx"

    def test_project_render_from_scratch_uses_selected_template(self, client, tmp_path, monkeypatch):
        uploaded = _upload(client)
        template_id = uploaded.json()["template"]["template_id"]
        monkeypatch.setattr(web, "_outline_job", lambda *args, **kwargs: None)
        created = client.post(
            "/api/projects",
            files={"paper": ("paper.pdf", b"%PDF-1.4 test", "application/pdf")},
            data={"offline": "true", "template_id": template_id},
        )
        assert created.status_code == 200, created.text
        project_id = created.json()["project_id"]
        options = json.loads((tmp_path / project_id / "options.json").read_text(encoding="utf-8"))
        assert options["template_id"] == template_id
        assert _wait_job(client, project_id)["job"]["status"] == "completed"

        # 项目还没有成稿时只保存模板选择，不启动重渲染任务。
        switched = client.put(f"/api/projects/{project_id}/template", json={"template_id": template_id})
        assert switched.status_code == 202
        assert switched.json()["job"] is None
        assert switched.json()["template"]["template_id"] == template_id


class TestCliTemplateId:
    def test_cli_render_uses_template_library_id(self, tmp_path, monkeypatch):
        from paperstage.app import cli
        from paperstage.workflow.store import ProjectStore

        library = TemplateLibrary(tmp_path / "library")
        meta = library.add("school.pptx", _template_bytes())
        monkeypatch.setenv("PAPERSTAGE_TEMPLATES_DIR", str(tmp_path / "library"))
        monkeypatch.setattr(cli, "PowerPointScreenshotExporter", lambda: None)
        store = ProjectStore(tmp_path / "project.json")
        store.save(build_demo_project())
        monkeypatch.setattr(
            "sys.argv",
            [
                "paperstage", "--project", str(tmp_path / "project.json"),
                "--render", str(tmp_path / "out"), "--template-id", meta["template_id"], "--json",
            ],
        )

        assert cli.main() == 0
        saved = store.load()
        assert saved.render.renderer == "TemplateFillerRenderer"

    def test_cli_rejects_unknown_template_id(self, tmp_path, monkeypatch):
        from paperstage.app import cli

        monkeypatch.setenv("PAPERSTAGE_TEMPLATES_DIR", str(tmp_path / "library"))
        monkeypatch.setattr(
            "sys.argv",
            [
                "paperstage", "--project", str(tmp_path / "project.json"),
                "--render", str(tmp_path / "out"), "--template-id", "ffffffffffff",
            ],
        )
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 2

    def test_cli_template_id_requires_render(self, tmp_path, monkeypatch):
        from paperstage.app import cli

        monkeypatch.setattr("sys.argv", ["paperstage", "--template-id", "ffffffffffff"])
        with pytest.raises(SystemExit) as excinfo:
            cli.main()
        assert excinfo.value.code == 2

"""批量上传：多文件建项目、逐文件错误、选项透传与多用户归属隔离。"""

import json
import re
import time
from io import BytesIO

import pytest
from docx import Document
from fastapi.testclient import TestClient

from paperstage.app import auth, web

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setattr(web.app.state, "signer", None, raising=False)
    monkeypatch.delenv("PAPERSTAGE_TEMPLATES_DIR", raising=False)
    with TestClient(web.app) as http:
        yield http


def _docx_bytes() -> bytes:
    document = Document()
    document.add_paragraph("Batch paper body")
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _pptx_bytes() -> bytes:
    from pptx import Presentation

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "Template"
    slide.placeholders[1].text = "Body"
    for _ in range(2):
        extra = presentation.slides.add_slide(presentation.slide_layouts[6])
        box = extra.shapes.add_textbox(0, 0, 100, 100)
        box.text_frame.text = "{{title}}"
    buffer = BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def _wait_job(client, project_id: str, timeout: float = 8) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(f"/api/projects/{project_id}").json()
        job = data.get("job")
        if job and job["status"] in {"completed", "failed"}:
            return data
        time.sleep(0.05)
    raise AssertionError("等待任务结束超时")


def test_batch_creates_one_project_per_valid_file_and_reports_errors(client, tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(web, "_outline_job", lambda project_id, options, job_id: called.append(project_id))
    pdf_bytes = b"%PDF-1.4 batch alpha"
    docx_bytes = _docx_bytes()

    response = client.post(
        "/api/projects/batch",
        files=[
            ("papers", ("alpha.pdf", pdf_bytes, "application/pdf")),
            ("papers", ("notes.txt", b"not a paper", "text/plain")),
            ("papers", ("beta.docx", docx_bytes, DOCX_MIME)),
            ("papers", ("empty.pdf", b"", "application/pdf")),
        ],
        data={
            "offline": "true",
            "audience": "Committee",
            "duration_seconds": "600",
            "writer_workers": "1",
            "revision_rounds": "1",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["created"] == 2 and payload["failed"] == 2
    assert [item["filename"] for item in payload["projects"]] == ["alpha.pdf", "beta.docx"]
    assert payload["project_ids"] == [item["project_id"] for item in payload["projects"]]
    errors = {item["filename"]: item["error"] for item in payload["errors"]}
    assert set(errors) == {"notes.txt", "empty.pdf"}
    assert "只支持" in errors["notes.txt"]
    assert "为空" in errors["empty.pdf"]

    expected_files = {"alpha.pdf": pdf_bytes, "beta.docx": docx_bytes}
    for item in payload["projects"]:
        project_id = item["project_id"]
        assert re.fullmatch(r"[0-9a-f]{12}", project_id)
        directory = tmp_path / project_id
        options = json.loads((directory / "options.json").read_text(encoding="utf-8"))
        assert options["offline"] is True
        assert options["audience"] == "Committee"
        assert options["duration_seconds"] == 600
        assert options["writer_workers"] == 1
        assert options["revision_rounds"] == 1
        assert options["paper_filename"] == directory.joinpath(
            "paper" + ("." + item["filename"].rsplit(".", 1)[-1])
        ).name
        assert (directory / options["paper_filename"]).read_bytes() == expected_files[item["filename"]]
        assert item["job"]["kind"] == "outline"
        assert _wait_job(client, project_id)["job"]["status"] == "completed"

    # 失败文件不残留项目目录，只有两个成功项目。
    project_dirs = {path.name for path in tmp_path.iterdir() if path.is_dir()}
    assert project_dirs == set(payload["project_ids"])
    assert sorted(called) == sorted(payload["project_ids"])


def test_batch_options_validation_is_global_and_creates_nothing(client, tmp_path):
    response = client.post(
        "/api/projects/batch",
        files=[("papers", ("alpha.pdf", b"%PDF-1.4 a", "application/pdf"))],
        data={"duration_seconds": "10", "offline": "true"},
    )

    assert response.status_code == 400
    assert "目标时长" in response.json()["detail"]
    assert not any(path.is_dir() for path in tmp_path.iterdir())


def test_batch_rejects_too_many_files(client):
    files = [
        ("papers", (f"paper-{index}.pdf", b"%PDF-1.4", "application/pdf"))
        for index in range(web.MAX_BATCH_FILES + 1)
    ]
    response = client.post("/api/projects/batch", files=files, data={"offline": "true"})

    assert response.status_code == 400
    assert str(web.MAX_BATCH_FILES) in response.json()["detail"]


def test_batch_all_invalid_files_returns_per_file_errors_without_creating_projects(client, tmp_path):
    response = client.post(
        "/api/projects/batch",
        files=[
            ("papers", ("notes.txt", b"text", "text/plain")),
            ("papers", ("empty.pdf", b"", "application/pdf")),
        ],
        data={"offline": "true"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["created"] == 0 and payload["failed"] == 2
    assert payload["projects"] == [] and payload["project_ids"] == []
    assert {item["filename"] for item in payload["errors"]} == {"notes.txt", "empty.pdf"}
    assert not any(path.is_dir() for path in tmp_path.iterdir())


def test_batch_missing_template_fails_before_creating_projects(client, tmp_path):
    response = client.post(
        "/api/projects/batch",
        files=[("papers", ("alpha.pdf", b"%PDF-1.4 a", "application/pdf"))],
        data={"offline": "true", "template_id": "aaaaaaaaaaaa"},
    )

    assert response.status_code == 404
    assert "模板不存在" in response.json()["detail"]
    assert not any(path.is_dir() for path in tmp_path.iterdir())


def test_batch_keeps_selected_template_and_owner_isolation(client, tmp_path, monkeypatch):
    alice_hash = auth.hash_password("alice-pass", iterations=1000)
    bob_hash = auth.hash_password("bob-pass", iterations=1000)
    monkeypatch.setattr(web, "_outline_job", lambda *args, **kwargs: None)
    # 文档内上传的模板挂在临时数据根下，先登录 alice 再上传模板。
    monkeypatch.setenv("PAPERSTAGE_AUTH", "1")
    monkeypatch.setenv("PAPERSTAGE_USERS", f"alice:{alice_hash},bob:{bob_hash}")
    monkeypatch.setenv("PAPERSTAGE_SECRET", "test-secret")

    assert client.post("/api/login", json={"username": "alice", "password": "alice-pass"}).status_code == 200
    uploaded = client.post(
        "/api/templates",
        files={"template": ("school.pptx", _pptx_bytes(), PPTX_MIME)},
    )
    assert uploaded.status_code == 201, uploaded.text
    template_id = uploaded.json()["template"]["template_id"]

    response = client.post(
        "/api/projects/batch",
        files=[
            ("papers", ("one.pdf", b"%PDF-1.4 one", "application/pdf")),
            ("papers", ("two.docx", _docx_bytes(), DOCX_MIME)),
        ],
        data={"offline": "true", "template_id": template_id},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["created"] == 2 and payload["failed"] == 0
    for item in payload["projects"]:
        project_id = item["project_id"]
        directory = tmp_path / project_id
        assert auth.read_owner(directory) == "alice"
        options = json.loads((directory / "options.json").read_text(encoding="utf-8"))
        assert options["template_id"] == template_id
        assert options["template_name"] == "school.pptx"

    client.post("/api/logout")
    assert client.post("/api/login", json={"username": "bob", "password": "bob-pass"}).status_code == 200
    assert client.get("/api/projects").json()["projects"] == []
    for project_id in payload["project_ids"]:
        assert client.get(f"/api/projects/{project_id}").status_code == 403
        assert client.delete(f"/api/projects/{project_id}").status_code == 403
    # Bob 也不能用 Alice 的模板批量建项目。
    forbidden = client.post(
        "/api/projects/batch",
        files=[("papers", ("three.pdf", b"%PDF-1.4 three", "application/pdf"))],
        data={"offline": "true", "template_id": template_id},
    )
    assert forbidden.status_code == 403

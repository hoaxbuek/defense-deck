"""PDF 导出：可注入 PowerPoint 服务、项目接口、CLI 与错误处理。"""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from paperstage.app import auth, cli, web
from paperstage.domain.models import RenderReceipt, SlideReceipt
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering import pdf_export
from paperstage.rendering.pdf_export import PowerPointPDFExporter
from paperstage.workflow.approvals import EXPORT_GATE, approve_gate, default_gates, reset_gate
from paperstage.workflow.store import ProjectStore

PROJECT_ID = "abcdef123456"
PDF_BYTES = b"%PDF-1.4\nfake-pdf\n"


class FakePDFExporter:
    def __init__(self):
        self.calls = []

    def export(self, pptx_path, output_path=None):
        self.calls.append((Path(pptx_path), Path(output_path)))
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(PDF_BYTES)
        return output


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setattr(web.app.state, "signer", None, raising=False)
    with TestClient(web.app) as http:
        yield http


def _rendered_project(
    project_id: str = PROJECT_ID, *, owner: str | None = None, approved: bool = True
) -> Path:
    directory = web.PROJECTS_ROOT / project_id
    directory.mkdir(parents=True, exist_ok=True)
    project = build_demo_project().model_copy(update={"approvals": default_gates()})
    if approved:
        project = approve_gate(project, EXPORT_GATE, "tester")
    run_dir = directory / "renders" / ("a" * 24)
    run_dir.mkdir(parents=True, exist_ok=True)
    pptx = run_dir / "deck.pptx"
    pptx.write_bytes(b"pptx-bytes")
    project.render = RenderReceipt(
        renderer="test",
        pptx_path=str(pptx),
        slide_count=1,
        slides=[SlideReceipt(slide_id="S01")],
    )
    ProjectStore(directory / "project.json").save(project)
    (directory / "options.json").write_text('{"offline": true}', encoding="utf-8")
    if owner:
        auth.write_owner(directory, owner)
    return directory


class TestPowerPointPDFExporter:
    def _fake_run(self, calls, *, returncode=0, write=True, error=None):
        def run(command, **kwargs):
            calls.append((command, kwargs))
            env = kwargs["env"]
            if write:
                Path(env["PAPERSTAGE_PDF_OUTPUT"]).write_bytes(PDF_BYTES)
            if error is not None:
                (Path(env["PAPERSTAGE_PDF_DIR"]) / "pdf-error.txt").write_text(error, encoding="utf-8")
            return SimpleNamespace(returncode=returncode)
        return run

    def test_exports_with_save_as_pdf(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        calls = []
        monkeypatch.setattr(pdf_export.subprocess, "run", self._fake_run(calls))
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        output = tmp_path / "out" / "deck.pdf"

        result = PowerPointPDFExporter(timeout=15).export(source, output)

        assert result == output.resolve()
        assert output.read_bytes() == PDF_BYTES
        command, kwargs = calls[0]
        assert "$presentation.SaveAs($env:PAPERSTAGE_PDF_OUTPUT, 32)" in command[-1]
        assert "$presentation.ExportAsFixedFormat(" not in command[-1]
        assert kwargs["timeout"] == 15
        assert kwargs["env"]["PAPERSTAGE_PDF_INPUT"] != str(source.resolve())
        assert Path(kwargs["env"]["PAPERSTAGE_PDF_INPUT"]).parent != tmp_path
        assert not Path(kwargs["env"]["PAPERSTAGE_PDF_INPUT"]).exists()

    @pytest.mark.skipif(
        os.getenv("PAPERSTAGE_ACCEPTANCE_POWERPOINT") != "1", reason="requires PowerPoint",
    )
    def test_real_powerpoint_pdf_export(self, tmp_path):
        import fitz
        from pptx import Presentation

        source = tmp_path / "source.pptx"
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text = "Real PDF export"
        slide.placeholders[1].text = "PowerPoint COM acceptance"
        presentation.save(source)

        output = PowerPointPDFExporter().export(source, tmp_path / "exported.pdf")

        with fitz.open(output) as document:
            assert document.page_count == 1
            assert "Real PDF export" in document[0].get_text()

    def test_default_output_is_next_to_pptx(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(pdf_export.subprocess, "run", self._fake_run([]))
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")

        assert PowerPointPDFExporter().export(source) == (tmp_path / "deck.pdf").resolve()

    def test_non_windows_fails_clearly(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(pdf_export, "find_soffice", lambda: None)
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")

        with pytest.raises(RuntimeError, match="Windows 和 PowerPoint"):
            PowerPointPDFExporter().export(source, tmp_path / "deck.pdf")

    def test_powershell_failure_is_reported(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(pdf_export, "find_soffice", lambda: None)
        calls = []
        monkeypatch.setattr(
            pdf_export.subprocess,
            "run",
            self._fake_run(calls, returncode=1, write=False, error="PowerPoint COM 不可用"),
        )
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        output = tmp_path / "deck.pdf"

        with pytest.raises(RuntimeError, match="PowerPoint COM 不可用"):
            PowerPointPDFExporter().export(source, output)
        assert not output.exists()

    def test_missing_output_is_rejected(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(pdf_export, "find_soffice", lambda: None)
        monkeypatch.setattr(pdf_export.subprocess, "run", self._fake_run([], write=False))
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")

        with pytest.raises(RuntimeError, match="没有生成 PDF"):
            PowerPointPDFExporter().export(source, tmp_path / "deck.pdf")

    def test_timeout_and_bad_inputs(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(pdf_export, "find_soffice", lambda: None)

        def timeout(*args, **kwargs):
            raise pdf_export.subprocess.TimeoutExpired(cmd="powershell", timeout=1)

        monkeypatch.setattr(pdf_export.subprocess, "run", timeout)
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        with pytest.raises(RuntimeError, match="超时"):
            PowerPointPDFExporter().export(source, tmp_path / "deck.pdf")

        with pytest.raises(RuntimeError, match="PPTX 不存在"):
            PowerPointPDFExporter().export(tmp_path / "missing.pptx", tmp_path / "deck.pdf")
        with pytest.raises(ValueError, match="\\.pdf"):
            PowerPointPDFExporter().export(source, tmp_path / "deck.txt")


def test_pdf_export_endpoint_and_download(client, monkeypatch):
    directory = _rendered_project()
    fake = FakePDFExporter()
    monkeypatch.setattr(web, "PowerPointPDFExporter", lambda: fake)
    url = f"/api/projects/{PROJECT_ID}"

    assert client.get(f"{url}/export/pdf").status_code == 404
    assert client.get(url).json()["pdf_url"] is None

    response = client.post(f"{url}/export/pdf")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["project_id"] == PROJECT_ID
    assert body["filename"] == "deck.pdf"
    assert body["bytes"] == len(PDF_BYTES)
    assert body["exported_at"]
    assert body["download_url"] == f"{url}/export/pdf"
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == Path(web._project(PROJECT_ID).render.pptx_path)
    assert fake.calls[0][1] == directory / "exports" / "deck.pdf"

    record = json.loads((directory / "exports" / "pdf-export.json").read_text(encoding="utf-8"))
    assert record["file"] == "exports/deck.pdf"
    assert record["source_pptx"] == "deck.pptx"

    assert client.get(url).json()["pdf_url"] == f"{url}/export/pdf"
    download = client.get(f"{url}/export/pdf")
    assert download.status_code == 200
    assert download.headers["content-type"].startswith("application/pdf")
    assert download.content == PDF_BYTES
    assert "deck.pdf" in download.headers["content-disposition"]

    timeline = client.get(f"{url}/timeline").json()["events"]
    pdf_event = next(event for event in timeline if event["kind"] == "pdf_exported")
    assert pdf_event["timestamp"] == body["exported_at"]
    assert "deck.pdf" in pdf_event["summary"]


def test_pdf_export_requires_pptx_and_reports_unavailable(client, monkeypatch):
    project = build_demo_project()
    directory = web.PROJECTS_ROOT / PROJECT_ID
    directory.mkdir(parents=True, exist_ok=True)
    ProjectStore(directory / "project.json").save(project)

    response = client.post(f"/api/projects/{PROJECT_ID}/export/pdf")
    assert response.status_code == 404
    assert "PPTX" in response.json()["detail"]

    _rendered_project()

    class BrokenExporter:
        def export(self, pptx_path, output_path=None):
            raise RuntimeError("PowerPoint COM 不可用")

    monkeypatch.setattr(web, "PowerPointPDFExporter", lambda: BrokenExporter())
    response = client.post(f"/api/projects/{PROJECT_ID}/export/pdf")
    assert response.status_code == 503
    assert "PowerPoint COM 不可用" in response.json()["detail"]
    assert client.get(f"/api/projects/{PROJECT_ID}").json()["pdf_url"] is None
    assert client.get(f"/api/projects/{PROJECT_ID}/export/pdf").status_code == 404


def test_pdf_export_and_download_require_export_approval(client, monkeypatch):
    _rendered_project(approved=False)
    monkeypatch.setattr(web, "PowerPointPDFExporter", lambda: FakePDFExporter())
    url = f"/api/projects/{PROJECT_ID}"

    blocked = client.post(f"{url}/export/pdf")
    assert blocked.status_code == 403
    assert "批准导出" in blocked.json()["detail"]
    assert client.get(url).json()["pdf_url"] is None

    web._save(PROJECT_ID, approve_gate(web._project(PROJECT_ID), EXPORT_GATE, "tester"))
    assert client.post(f"{url}/export/pdf").status_code == 200
    assert client.get(url).json()["pdf_url"] == f"{url}/export/pdf"
    assert client.get(f"{url}/export/pdf").status_code == 200

    web._save(PROJECT_ID, reset_gate(web._project(PROJECT_ID), EXPORT_GATE))
    assert client.get(f"{url}/export/pdf").status_code == 403
    assert client.get(url).json()["pdf_url"] is None


def test_pdf_export_rejects_output_outside_exports(tmp_path, client, monkeypatch):
    directory = _rendered_project()

    class OutsideExporter:
        def export(self, pptx_path, output_path=None):
            outside = tmp_path / "outside.pdf"
            outside.write_bytes(PDF_BYTES)
            return outside

    monkeypatch.setattr(web, "PowerPointPDFExporter", lambda: OutsideExporter())
    response = client.post(f"/api/projects/{PROJECT_ID}/export/pdf")
    assert response.status_code == 503
    assert "导出目录" in response.json()["detail"]
    assert not (directory / "exports" / "pdf-export.json").exists()


def test_pdf_export_requires_login_and_ownership(client, monkeypatch):
    alice_hash = auth.hash_password("alice-pass", iterations=1000)
    bob_hash = auth.hash_password("bob-pass", iterations=1000)
    monkeypatch.setenv("PAPERSTAGE_AUTH", "1")
    monkeypatch.setenv("PAPERSTAGE_USERS", f"alice:{alice_hash},bob:{bob_hash}")
    monkeypatch.setenv("PAPERSTAGE_SECRET", "test-secret")
    _rendered_project(owner="alice")
    monkeypatch.setattr(web, "PowerPointPDFExporter", lambda: FakePDFExporter())

    assert client.post(f"/api/projects/{PROJECT_ID}/export/pdf").status_code == 401
    assert client.post("/api/login", json={"username": "bob", "password": "bob-pass"}).status_code == 200
    assert client.post(f"/api/projects/{PROJECT_ID}/export/pdf").status_code == 403
    assert client.get(f"/api/projects/{PROJECT_ID}/export/pdf").status_code == 403
    client.post("/api/logout")
    assert client.post("/api/login", json={"username": "alice", "password": "alice-pass"}).status_code == 200
    assert client.post(f"/api/projects/{PROJECT_ID}/export/pdf").status_code == 200


def test_cli_exports_pdf_for_existing_project(tmp_path, monkeypatch, capsys):
    store = ProjectStore(tmp_path / "project.json")
    project = build_demo_project()
    pptx = tmp_path / "renders" / "run" / "deck.pptx"
    pptx.parent.mkdir(parents=True)
    pptx.write_bytes(b"pptx")
    project.render = RenderReceipt(
        renderer="test",
        pptx_path=str(pptx),
        slide_count=1,
        slides=[SlideReceipt(slide_id="S01")],
    )
    store.save(project)
    output = tmp_path / "out" / "custom.pdf"

    class FakeExporter:
        def export(self, pptx_path, output_path=None):
            output = Path(output_path)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(PDF_BYTES)
            return output

    monkeypatch.setattr(cli, "PowerPointPDFExporter", lambda: FakeExporter())
    monkeypatch.setattr(sys, "argv", [
        "paperstage", "--project", str(tmp_path / "project.json"),
        "--export-pdf", "--pdf-out", str(output),
    ])

    assert cli.main() == 0
    assert output.read_bytes() == PDF_BYTES
    assert "PDF：" in capsys.readouterr().out


def test_cli_reports_pdf_failure_clearly(tmp_path, monkeypatch, capsys):
    store = ProjectStore(tmp_path / "project.json")
    project = build_demo_project()
    pptx = tmp_path / "renders" / "run" / "deck.pptx"
    pptx.parent.mkdir(parents=True)
    pptx.write_bytes(b"pptx")
    project.render = RenderReceipt(
        renderer="test", pptx_path=str(pptx), slide_count=1,
        slides=[SlideReceipt(slide_id="S01")],
    )
    store.save(project)

    class BrokenExporter:
        def export(self, pptx_path, output_path=None):
            raise RuntimeError("PowerPoint 不可用")

    monkeypatch.setattr(cli, "PowerPointPDFExporter", lambda: BrokenExporter())
    monkeypatch.setattr(sys, "argv", [
        "paperstage", "--project", str(tmp_path / "project.json"), "--export-pdf",
    ])

    assert cli.main() == 1
    assert "[PDF 导出失败]" in capsys.readouterr().err

    project.render = None
    store.save(project)
    monkeypatch.setattr(sys, "argv", [
        "paperstage", "--project", str(tmp_path / "project.json"), "--export-pdf",
    ])
    assert cli.main() == 2
    assert "需要先渲染成稿" in capsys.readouterr().err

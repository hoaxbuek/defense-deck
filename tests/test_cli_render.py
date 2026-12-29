import sys

from PIL import Image

from paperstage.app import cli
from paperstage.domain.models import ApprovalStatus
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.approvals import EXPORT_GATE, default_gates, gate_status
from paperstage.workflow.store import ProjectStore


class FakeExporter:
    def export(self, pptx_path, output_dir, width=1280, height=720):
        output_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for index in range(1, 4):
            path = output_dir / f"slide-{index:02d}.png"
            Image.new("RGB", (width, height), "white").save(path)
            paths.append(path)
        return paths


def test_cli_render_preserves_language_and_web_fields(tmp_path, monkeypatch):
    store = ProjectStore(tmp_path / "project.json")
    project = build_demo_project().model_copy(
        update={
            "output_language": "en",
            "translate_for_output": True,
            "generation_phase": "render",
            "last_web_job_id": "job-42",
        }
    )
    store.save(project)
    monkeypatch.setattr(cli, "PowerPointScreenshotExporter", lambda: FakeExporter())
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "paperstage",
            "--project",
            str(tmp_path / "project.json"),
            "--render",
            str(tmp_path / "out"),
            "--json",
        ],
    )

    assert cli.main() == 0

    saved = store.load()
    assert saved.output_language == "en"
    assert saved.translate_for_output is True
    assert saved.generation_phase == "render"
    assert saved.last_web_job_id == "job-42"
    assert saved.render is not None


def test_cli_export_approval_audits_claims_and_requires_acknowledgment(tmp_path, monkeypatch):
    store = ProjectStore(tmp_path / "project.json")
    store.save(build_demo_project().model_copy(update={"approvals": default_gates()}))
    # 模型凭据和 load_dotenv 由 tests/conftest.py 统一隔离
    argv = ["paperstage", "--project", str(tmp_path / "project.json"), "--approve-export"]

    monkeypatch.setattr(sys, "argv", argv)
    assert cli.main() == 2

    blocked = store.load()
    assert blocked.claim_audit is not None and blocked.claim_audit.complete is False
    assert gate_status(blocked, EXPORT_GATE) == ApprovalStatus.PENDING

    monkeypatch.setattr(sys, "argv", [*argv, "--acknowledge-unverified"])
    assert cli.main() == 0

    approved = store.load()
    assert gate_status(approved, EXPORT_GATE) == ApprovalStatus.APPROVED
    assert "未做语义核验" in approved.require_approval(EXPORT_GATE).note

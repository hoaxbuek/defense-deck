import sys

from PIL import Image

from paperstage.app import cli
from paperstage.fixtures.demo import build_demo_project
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

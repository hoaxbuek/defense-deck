import json
import sys

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from paperstage.app import cli, web, web_jobs
from paperstage.domain.models import DeckProject, THEME_PRESETS
from paperstage.fixtures.demo import build_demo_project


def test_cli_slides_threads_style_and_theme_end_to_end(tmp_path, monkeypatch):
    demo = build_demo_project()
    evidence = demo.require_evidence()

    class FakeExtractor:
        def extract(self, paper, asset_dir=None):
            return evidence

    original_director = cli.build_director
    original_writer = cli.build_slide_writer
    seen: dict[str, str] = {}

    def spy_director(**kwargs):
        seen["director_style"] = kwargs.get("style")
        return original_director(**kwargs)

    def spy_writer(**kwargs):
        seen["writer_style"] = kwargs.get("style")
        return original_writer(**kwargs)

    monkeypatch.setattr(cli, "LocalPaperExtractor", FakeExtractor)
    monkeypatch.setattr(cli, "build_director", spy_director)
    monkeypatch.setattr(cli, "build_slide_writer", spy_writer)
    project_path = tmp_path / "project.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "paperstage", "--paper", str(tmp_path / "paper.pdf"),
            "--project", str(project_path), "--slides", "--offline", "--approve-outline",
            "--style", "pitch", "--theme", "crimson",
        ],
    )

    assert cli.main() == 0
    assert seen == {"director_style": "pitch", "writer_style": "pitch"}
    saved = web.ProjectStore(project_path).load()
    assert saved.deck.theme == "crimson"
    assert saved.deck.design.theme_name == "crimson"
    assert saved.deck.design.primary_color == THEME_PRESETS["crimson"]["primary_color"]


@pytest.mark.parametrize(
    "extra_args",
    [["--style", "unknown"], ["--theme", "neon"]],
)
def test_cli_rejects_invalid_style_and_theme_choices(monkeypatch, extra_args):
    monkeypatch.setattr(sys, "argv", ["paperstage", "--paper", "x.pdf", "--slides", *extra_args])
    with pytest.raises(SystemExit) as exc_info:
        cli.main()
    assert exc_info.value.code == 2


def _base_options(**overrides) -> dict:
    kwargs = dict(
        audience="答辩委员会", duration_seconds=900, writer_mode="specialist",
        writer_workers=3, table_ocr="false", generate_images="false",
        revision_rounds=0, offline="true",
    )
    kwargs.update(overrides)
    return kwargs


def test_parse_project_options_defaults_and_validation():
    defaults = web._parse_project_options(**_base_options())
    assert defaults["style"] == "academic"
    assert defaults["theme"] == "academic"

    chosen = web._parse_project_options(**_base_options(style="Review", theme="FOREST"))
    assert chosen["style"] == "review"
    assert chosen["theme"] == "forest"

    for bad in ({"style": "neon"}, {"theme": "pitch"}):
        with pytest.raises(HTTPException) as exc_info:
            web._parse_project_options(**_base_options(**bad))
        assert exc_info.value.status_code == 400


def test_web_project_creation_persists_style_and_theme_and_rejects_invalid(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)

    class _Job:
        def as_dict(self):
            return {"job_id": "j-1", "kind": "outline", "status": "queued"}

    with TestClient(web.app) as client:
        monkeypatch.setattr(web.app.state.jobs, "start", lambda *args, **kwargs: _Job())
        resp = client.post(
            "/api/projects",
            files={"paper": ("paper.pdf", b"%PDF-1.4 fake", "application/pdf")},
            data={"offline": "true", "style": "pitch", "theme": "navy"},
        )
        assert resp.status_code == 200, resp.text
        project_id = resp.json()["project_id"]
        saved_options = json.loads((tmp_path / project_id / "options.json").read_text(encoding="utf-8"))
        assert saved_options["style"] == "pitch"
        assert saved_options["theme"] == "navy"

        # 不传时默认 academic（向后兼容）
        resp_default = client.post(
            "/api/projects",
            files={"paper": ("paper.pdf", b"%PDF-1.4 fake", "application/pdf")},
            data={"offline": "true"},
        )
        assert resp_default.status_code == 200
        default_options = json.loads(
            (tmp_path / resp_default.json()["project_id"] / "options.json").read_text(encoding="utf-8")
        )
        assert default_options["style"] == "academic" and default_options["theme"] == "academic"

        bad = client.post(
            "/api/projects",
            files={"paper": ("paper.pdf", b"%PDF-1.4 fake", "application/pdf")},
            data={"offline": "true", "style": "bogus"},
        )
        assert bad.status_code == 400


def test_plan_outline_passes_style_from_options(monkeypatch):
    demo = build_demo_project()
    evidence = demo.require_evidence()
    seen = {}

    class _Director:
        def plan(self, index, audience, duration):
            return demo.require_outline()

    def fake_build_director(*, offline, language, style, focus_prompt=None):
        seen.update(offline=offline, language=language, style=style, focus_prompt=focus_prompt)
        return _Director()

    monkeypatch.setattr(web, "build_director", fake_build_director)
    options = _base_options(audience="答辩委员会", style="review")
    web._plan_outline(evidence, options, "zh", offline=True)
    assert seen == {"offline": True, "language": "zh", "style": "review", "focus_prompt": None}


def test_write_deck_uses_style_for_writer_and_theme_for_design(tmp_path, monkeypatch):
    demo = build_demo_project()
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)

    # 让 web._save 落在 tmp_path 对应目录下且不依赖外部初始化
    monkeypatch.setattr(web.app.state.jobs, "update", lambda *args, **kwargs: None, raising=False)
    captured: dict = {}

    class _FakeWriter:
        def write(self, outline, evidence, design, layouts, asset_dir=None):
            captured["design_in_writer"] = design
            return demo.require_deck().slides

    def fake_build_slide_writer(**kwargs):
        captured["style"] = kwargs.get("style")
        return _FakeWriter()

    monkeypatch.setattr(web, "build_slide_writer", fake_build_slide_writer)
    saved_projects = []
    monkeypatch.setattr(web, "_save", lambda pid, proj: saved_projects.append(proj))

    options = _base_options(style="pitch", theme="forest")
    updated = web_jobs._write_deck("p-1", demo, options, project_dir)

    assert captured["style"] == "pitch"
    assert updated.deck.theme == "forest"
    assert updated.deck.design.primary_color == THEME_PRESETS["forest"]["primary_color"]
    assert captured["design_in_writer"].primary_color == updated.deck.design.primary_color
    assert saved_projects and saved_projects[-1].deck.theme == "forest"


def test_frontend_form_sends_style_and_theme():
    from pathlib import Path
    web_dir = Path(web.__file__).resolve().parent / "web"
    html_text = (web_dir / "index.html").read_text(encoding="utf-8")
    script = (web_dir / "app.js").read_text(encoding="utf-8")
    assert 'id="stylePreset"' in html_text and 'id="themePreset"' in html_text
    assert 'body.append("style", $("stylePreset").value)' in script
    assert 'body.append("theme", $("themePreset").value)' in script

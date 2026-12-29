"""版本列表与历史截图：并排对比所需的数据与访问控制。"""

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from paperstage.app import web
from paperstage.domain.models import RenderReceipt, SlideReceipt, SlideReviewHistory
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.renderer import record_render_pages
from paperstage.workflow.store import ProjectStore

PROJECT_ID = "abcdef123456"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _project_dir():
    return web.PROJECTS_ROOT / PROJECT_ID


def _make_run(pages: int = 2, *, pptx: bool = True, run_path: str | None = None) -> str:
    run_id = run_path or uuid.uuid4().hex
    directory = _project_dir() / "renders" / run_id
    shots = directory / "screenshots"
    shots.mkdir(parents=True)
    for index in range(pages):
        Image.new("RGB", (16, 9), (200, 200, 200)).save(shots / f"slide-{index + 1:02d}.png")
    if pptx:
        (directory / "deck.pptx").write_bytes(b"")
    return run_id


def _save_project(current_run: str | None = None, pages: int = 2) -> None:
    directory = _project_dir()
    directory.mkdir(parents=True, exist_ok=True)
    project = build_demo_project()
    if current_run:
        slides = [
            SlideReceipt(slide_id=f"S{index:02d}", image_path=str(
                directory / "renders" / current_run / "screenshots" / f"slide-{index:02d}.png"
            ))
            for index in range(1, pages + 1)
        ]
        project.render = RenderReceipt(
            renderer="test",
            pptx_path=str(directory / "renders" / current_run / "deck.pptx"),
            slide_count=len(slides),
            slides=slides,
        )
    ProjectStore(directory / "project.json").save(project)
    (directory / "options.json").write_text(json.dumps({"offline": True}), encoding="utf-8")


def _url() -> str:
    return f"/api/projects/{PROJECT_ID}/renders"


def test_lists_runs_newest_first_and_marks_current(client):
    older = _make_run(pages=2)
    current = _make_run(pages=3)
    _save_project(current, pages=3)
    import os
    import time

    stamp = time.time()
    os.utime(_project_dir() / "renders" / older, (stamp - 100, stamp - 100))

    data = client.get(_url()).json()

    assert data["current_run_id"] == current
    assert [run["run_id"] for run in data["runs"]] == [current, older]
    assert data["runs"][0]["pages"] == 3
    assert data["runs"][0]["is_current"] is True
    assert data["runs"][1]["is_current"] is False
    assert data["runs"][0]["screenshots"][0] == f"/api/projects/{PROJECT_ID}/renders/{current}/screenshots/0"
    assert data["runs"][0]["created_at"]


def test_ignores_empty_and_foreign_directories(client):
    _make_run()
    _project_dir().mkdir(parents=True, exist_ok=True)
    (_project_dir() / "renders" / "not-a-run").mkdir()
    (_project_dir() / "renders" / uuid.uuid4().hex).mkdir()
    _save_project()

    data = client.get(_url()).json()

    assert len(data["runs"]) == 1


def test_empty_project_has_no_runs(client):
    _project_dir().mkdir(parents=True)
    assert client.get(_url()).json()["runs"] == []


def test_serves_historical_screenshot(client):
    run_id = _make_run(pages=2)
    _save_project(run_id)

    response = client.get(f"/api/projects/{PROJECT_ID}/renders/{run_id}/screenshots/1")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/png")


def test_lists_revision_rounds_and_serves_their_screenshots(client):
    original = _make_run()
    batch = uuid.uuid4().hex
    chosen = _make_run(pages=1, run_path=f"{batch}/round-01")
    later = _make_run(pages=3, run_path=f"{batch}/round-02")
    _save_project(chosen, pages=1)

    data = client.get(_url()).json()
    runs = {run["run_id"]: run for run in data["runs"]}
    assert data["current_run_id"] == f"{batch}-round-01"
    assert set(runs) == {original, f"{batch}-round-01", f"{batch}-round-02"}
    assert runs[f"{batch}-round-01"]["is_current"]
    assert not runs[f"{batch}-round-02"]["is_current"]
    response = client.get(runs[f"{batch}-round-02"]["screenshots"][2])
    assert response.status_code == 200
    assert response.content == (
        _project_dir() / "renders" / later / "screenshots" / "slide-03.png"
    ).read_bytes()


def test_version_page_refs_keep_continuations_separate(client):
    previous = _make_run(pages=4)
    directory = _project_dir() / "renders" / previous
    physical_pages = [("S01", 1, 1), ("S02", 1, 2), ("S02", 2, 2), ("S03", 1, 1)]
    receipt = RenderReceipt(
        renderer="test", pptx_path=str(directory / "deck.pptx"), slide_count=4,
        slides=[
            SlideReceipt(slide_id=slide_id, part=part, parts=parts,
                         image_path=str(directory / "screenshots" / f"slide-{index:02d}.png"))
            for index, (slide_id, part, parts) in enumerate(physical_pages, start=1)
        ],
    )
    record_render_pages(receipt)
    current = _make_run(pages=3)
    legacy = _make_run(pages=4)
    _save_project(current, pages=3)

    data = client.get(_url()).json()
    runs = {run["run_id"]: run for run in data["runs"]}
    assert runs[previous]["page_refs"][2:] == [
        {"slide_id": "S02", "part": 2}, {"slide_id": "S03", "part": 1},
    ]
    assert runs[current]["page_refs"][2] == {"slide_id": "S03", "part": 1}
    assert runs[legacy]["page_refs"] is None
    assert len(runs[legacy]["screenshots"]) == 4


@pytest.mark.parametrize(
    "path",
    [
        "/api/projects/{pid}/renders/../../screenshots/0",
        "/api/projects/{pid}/renders/zzzz/screenshots/0",
        "/api/projects/{pid}/renders/{run}/screenshots/9",
        "/api/projects/{pid}/renders/{run}/screenshots/-1",
    ],
)
def test_rejects_bad_run_or_index(client, path):
    run_id = _make_run(pages=2)
    _save_project(run_id)

    response = client.get(path.format(pid=PROJECT_ID, run=run_id))

    assert response.status_code in {404, 422}


def test_missing_screenshot_directory(client):
    run_id = uuid.uuid4().hex
    (_project_dir() / "renders" / run_id).mkdir(parents=True)
    _save_project()

    response = client.get(f"/api/projects/{PROJECT_ID}/renders/{run_id}/screenshots/0")

    assert response.status_code == 404


def test_unknown_project(client):
    assert client.get("/api/projects/ffffffffffff/renders").status_code == 404


def _age(directory, seconds: float) -> None:
    import os
    import time

    stamp = time.time() - seconds
    os.utime(directory, (stamp, stamp))


def _batches() -> list[str]:
    base = _project_dir() / "renders"
    return sorted(item.name for item in base.iterdir() if item.is_dir())


def test_prune_keeps_newest_batches_and_drops_older(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setenv("PAPERSTAGE_KEEP_RENDERS", "2")
    _project_dir().mkdir(parents=True, exist_ok=True)
    runs = []
    for index in range(4):
        run_id = _make_run(pages=1)
        _age(_project_dir() / "renders" / run_id, 100 * (4 - index))
        runs.append(run_id)
    _save_project(runs[-1], pages=1)

    removed = web.prune_render_runs(_project_dir(), web._project(PROJECT_ID))

    # 删除顺序是从新到旧，所以先删 runs[1] 再删 runs[0]
    assert removed == [runs[1], runs[0]]
    assert _batches() == sorted(runs[2:])


def test_prune_never_drops_current_or_history_batches(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setenv("PAPERSTAGE_KEEP_RENDERS", "1")
    _project_dir().mkdir(parents=True, exist_ok=True)
    current = _make_run(pages=1)
    history = _make_run(pages=1)
    stale = _make_run(pages=1)
    _age(_project_dir() / "renders" / current, 500)
    _age(_project_dir() / "renders" / history, 400)
    _age(_project_dir() / "renders" / stale, 900)
    _save_project(current, pages=1)
    project = web._project(PROJECT_ID)
    project.slide_review_history = {
        "S01": SlideReviewHistory(
            previous=project.require_deck().slides[0],
            previous_image_path=str(
                _project_dir() / "renders" / history / "screenshots" / "slide-01.png"
            ),
        )
    }

    removed = web.prune_render_runs(_project_dir(), project)

    assert removed == [stale]
    assert set(_batches()) == {current, history}


def test_prune_disabled_when_keep_is_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setenv("PAPERSTAGE_KEEP_RENDERS", "0")
    _project_dir().mkdir(parents=True, exist_ok=True)
    for _ in range(3):
        _make_run(pages=1)

    assert web.prune_render_runs(_project_dir(), None) == []
    assert len(_batches()) == 3


def test_prune_removes_revision_rounds_with_their_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setenv("PAPERSTAGE_KEEP_RENDERS", "1")
    _project_dir().mkdir(parents=True, exist_ok=True)
    keep = _make_run(pages=1)
    old = _make_run(pages=1)
    (_project_dir() / "renders" / old / "round-01").mkdir()
    _age(_project_dir() / "renders" / old, 500)
    _save_project(keep, pages=1)

    web.prune_render_runs(_project_dir(), web._project(PROJECT_ID))

    assert _batches() == [keep]
    assert not (_project_dir() / "renders" / old).exists()

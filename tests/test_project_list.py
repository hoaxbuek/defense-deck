"""项目列表与删除：最近项目排序、目录清理和运行中保护。"""

import json
import os
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from paperstage.app import web
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.approvals import OUTLINE_GATE, approve_gate, default_gates
from paperstage.workflow.jobs import JobManager
from paperstage.workflow.store import ProjectStore

IDS = ["aaaaaaaaaaa1", "bbbbbbbbbbb2", "ccccccccccc3"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _make_project(project_id: str, *, age_seconds: float = 0, title: str | None = None) -> None:
    directory = web.PROJECTS_ROOT / project_id
    directory.mkdir(parents=True, exist_ok=True)
    project = build_demo_project()
    if title:
        project.paper.title = title
    ProjectStore(directory / "project.json").save(project)
    (directory / "options.json").write_text(json.dumps({"offline": True}), encoding="utf-8")
    if age_seconds:
        stamp = time.time() - age_seconds
        os.utime(directory / "project.json", (stamp, stamp))


def test_list_projects_orders_by_recent_update(client):
    _make_project(IDS[0], age_seconds=3600, title="一小时前")
    _make_project(IDS[1], age_seconds=60, title="一分钟前")
    _make_project(IDS[2], age_seconds=0, title="刚刚")

    data = client.get("/api/projects").json()

    assert [item["project_id"] for item in data["projects"]] == [IDS[2], IDS[1], IDS[0]]
    assert [item["title"] for item in data["projects"]] == ["刚刚", "一分钟前", "一小时前"]
    assert data["total"] == 3
    first = data["projects"][0]
    assert first["stage"] == "reviewed"
    assert first["slide_count"] == 3
    assert first["output_language"] == "zh"
    assert first["running"] is False
    assert first["updated_at"]


def test_list_projects_ignores_files_and_foreign_directories(client):
    _make_project(IDS[0])
    (web.PROJECTS_ROOT / "not-a-project").mkdir()
    (web.PROJECTS_ROOT / "other.sqlite3").write_bytes(b"")
    (web.PROJECTS_ROOT / "readme.txt").write_text("hi", encoding="utf-8")

    data = client.get("/api/projects").json()

    assert [item["project_id"] for item in data["projects"]] == [IDS[0]]


def test_list_projects_reports_unreadable_state(client):
    directory = web.PROJECTS_ROOT / IDS[0]
    directory.mkdir()
    (directory / "project.json").write_text("{ not json", encoding="utf-8")

    item = client.get("/api/projects").json()["projects"][0]

    assert item["project_id"] == IDS[0]
    assert item["error"] == "项目状态不可读"
    assert item["title"] == ""


def test_list_projects_respects_limit(client):
    for index, project_id in enumerate(IDS):
        _make_project(project_id, age_seconds=index)

    assert len(client.get("/api/projects", params={"limit": 2}).json()["projects"]) == 2
    assert client.get("/api/projects", params={"limit": 0}).json()["projects"]
    assert client.get("/api/projects").json()["total"] == 3


def test_list_projects_is_empty_without_projects(client):
    assert client.get("/api/projects").json() == {"projects": [], "total": 0}


def test_delete_project_removes_directory_and_job_row(client):
    _make_project(IDS[0])
    assert client.get("/api/projects").json()["total"] == 1

    response = client.delete(f"/api/projects/{IDS[0]}")

    assert response.status_code == 200
    assert response.json() == {"project_id": IDS[0], "deleted": True}
    assert not (web.PROJECTS_ROOT / IDS[0]).exists()
    assert client.get("/api/projects").json()["total"] == 0
    assert client.get(f"/api/projects/{IDS[0]}").status_code == 404


def test_delete_project_rejects_running_job(client, monkeypatch):
    _make_project(IDS[0])
    monkeypatch.setattr(web, "_job_active", lambda job: True)

    response = client.delete(f"/api/projects/{IDS[0]}")

    assert response.status_code == 409
    assert "任务运行中" in response.json()["detail"]
    assert (web.PROJECTS_ROOT / IDS[0]).exists()


def test_delete_unknown_project_returns_404(client):
    assert client.delete("/api/projects/ffffffffffff").status_code == 404
    assert client.delete("/api/projects/not-an-id").status_code == 404


def test_delete_serializes_with_job_start(client, monkeypatch):
    _make_project(IDS[0])
    project = web._project(IDS[0])
    project.approvals = default_gates()
    project = approve_gate(project, OUTLINE_GATE, "tester")
    web._save(IDS[0], project)

    entered = threading.Event()
    release = threading.Event()
    original = web.shutil.rmtree

    def slow_rmtree(path, *args, **kwargs):
        entered.set()
        release.wait(5)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(web.shutil, "rmtree", slow_rmtree)
    result = {}

    def run_delete():
        result["delete"] = client.delete(f"/api/projects/{IDS[0]}")

    def run_start():
        result["start"] = client.post(f"/api/projects/{IDS[0]}/generate")

    deleter = threading.Thread(target=run_delete)
    deleter.start()
    assert entered.wait(3), "删除没有进入 rmtree"
    starter = threading.Thread(target=run_start)
    starter.start()
    time.sleep(0.2)
    assert "start" not in result, "删除进行中不应接受新任务"
    release.set()
    deleter.join(5)
    starter.join(5)
    assert not deleter.is_alive() and not starter.is_alive()
    assert result["delete"].status_code == 200
    assert result["start"].status_code == 404
    assert web.app.state.jobs.get(IDS[0]) is None
    assert not (web.PROJECTS_ROOT / IDS[0]).exists()


def test_job_manager_forget_only_removes_finished_jobs(tmp_path):
    manager = JobManager(tmp_path / "jobs.sqlite3")
    manager.start("aaaaaaaaaaa1", "outline")
    assert manager.get("aaaaaaaaaaa1") is not None

    assert manager.forget("aaaaaaaaaaa1") is False
    assert manager.get("aaaaaaaaaaa1") is not None

    with sqlite3.connect(tmp_path / "jobs.sqlite3") as db:
        db.execute("UPDATE jobs SET status='completed' WHERE project_id='aaaaaaaaaaa1'")

    assert manager.forget("aaaaaaaaaaa1") is True
    assert manager.get("aaaaaaaaaaa1") is None
    assert manager.forget("aaaaaaaaaaa1") is True


def test_list_projects_only_loads_the_newest_states(client, monkeypatch):
    _make_project(IDS[0], age_seconds=3600, title="最旧")
    _make_project(IDS[1], age_seconds=60, title="中间")
    _make_project(IDS[2], age_seconds=0, title="最新")

    loaded: list[str] = []
    real_load = ProjectStore.load

    def counting_load(self):
        loaded.append(self.path.parent.name)
        return real_load(self)

    monkeypatch.setattr(ProjectStore, "load", counting_load)

    data = client.get("/api/projects?limit=1").json()

    assert data["total"] == 3
    assert [item["title"] for item in data["projects"]] == ["最新"]
    assert loaded == [IDS[2]]

"""单页评论：持久化、输入校验、回复/解决/删除与多用户隔离。"""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from paperstage.app import auth, web
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.store import ProjectStore

PROJECT_ID = "abcdef123456"
SHARED_ID = "abcdef123457"
OTHER_ID = "abcdef123458"

ALICE_HASH = auth.hash_password("alice-pass", iterations=1000)
BOB_HASH = auth.hash_password("bob-pass", iterations=1000)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setattr(web.app.state, "signer", None, raising=False)
    with TestClient(web.app) as http:
        yield http


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setenv("PAPERSTAGE_AUTH", "1")
    monkeypatch.setenv("PAPERSTAGE_USERS", f"alice:{ALICE_HASH},bob:{BOB_HASH}")
    monkeypatch.setenv("PAPERSTAGE_SECRET", "test-secret")


def _make_project(project_id: str, owner: str | None = None) -> Path:
    directory = web.PROJECTS_ROOT / project_id
    directory.mkdir(parents=True, exist_ok=True)
    ProjectStore(directory / "project.json").save(build_demo_project())
    (directory / "options.json").write_text('{"offline": true}', encoding="utf-8")
    if owner:
        auth.write_owner(directory, owner)
    return directory


def _url(project_id: str = PROJECT_ID) -> str:
    return f"/api/projects/{project_id}/comments"


def _login(http, username: str, password: str):
    response = http.post("/api/login", json={"username": username, "password": password})
    assert response.status_code == 200
    return response


def test_comment_lifecycle_is_persisted_under_project(client):
    directory = _make_project(PROJECT_ID)
    comments_file = directory / "comments.json"
    assert client.get(_url()).json() == {"project_id": PROJECT_ID, "comments": [], "count": 0}

    created = client.post(_url(), json={
        "slide_id": "S01", "text": "  第一页结论需要更直接  ", "author": "reviewer",
    })
    assert created.status_code == 201
    comment = created.json()["comment"]
    assert comment["id"].startswith("c-")
    assert comment["slide_id"] == "S01"
    assert comment["text"] == "第一页结论需要更直接"
    assert comment["author"] == "reviewer"
    assert comment["created_at"]
    assert comment["resolved"] is False
    assert comment["resolved_by"] is None
    assert comment["replies"] == []

    listed = client.get(_url(), params={"slide_id": "S01"}).json()
    assert listed["count"] == 1 and listed["comments"][0]["id"] == comment["id"]
    assert client.get(_url(), params={"slide_id": "S02"}).json()["comments"] == []

    replied = client.post(f"{_url()}/{comment['id']}/replies", json={
        "text": "已修改，请复核", "author": "writer",
    })
    assert replied.status_code == 201
    reply = replied.json()["comment"]["replies"][0]
    assert reply["id"].startswith("r-")
    assert reply["author"] == "writer" and reply["text"] == "已修改，请复核"
    assert reply["created_at"]

    resolved = client.post(f"{_url()}/{comment['id']}/resolve", json={"resolved": True})
    assert resolved.status_code == 200
    assert resolved.json()["comment"]["resolved"] is True
    assert resolved.json()["comment"]["resolved_by"] == "local"
    assert resolved.json()["comment"]["resolved_at"]

    on_disk = json.loads(comments_file.read_text(encoding="utf-8"))
    assert on_disk["schema"] == 1
    assert on_disk["comments"][0]["author"] == "reviewer"
    assert on_disk["comments"][0]["replies"][0]["text"] == "已修改，请复核"
    assert not list(directory.glob("*.tmp"))

    reopened = client.post(f"{_url()}/{comment['id']}/resolve", json={"resolved": False})
    assert reopened.json()["comment"]["resolved"] is False
    assert reopened.json()["comment"]["resolved_by"] is None
    assert reopened.json()["comment"]["resolved_at"] is None

    deleted = client.delete(f"{_url()}/{comment['id']}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.get(_url()).json()["count"] == 0


@pytest.mark.parametrize("text,status", [
    ("   ", 422),
    ("x" * 2001, 422),
])
def test_comment_text_is_validated(client, text, status):
    _make_project(PROJECT_ID)
    assert client.post(_url(), json={"slide_id": "S01", "text": text}).status_code == status


def test_comment_target_and_ids_are_validated(client):
    directory = _make_project(PROJECT_ID)
    assert client.post(_url(), json={"slide_id": "X01", "text": "ok"}).status_code == 422
    assert client.post(_url(), json={"slide_id": "S99", "text": "ok"}).status_code == 404
    assert client.get(_url(), params={"slide_id": "S1"}).status_code == 404

    comment = client.post(_url(), json={"slide_id": "S02", "text": "ok"}).json()["comment"]
    for bad in ("c-000000000000", "not-an-id", "c-../../secret"):
        assert client.post(f"{_url()}/{bad}/replies", json={"text": "x"}).status_code == 404
        assert client.post(f"{_url()}/{bad}/resolve", json={"resolved": True}).status_code == 404
        assert client.delete(f"{_url()}/{bad}").status_code == 404
    assert client.post(f"{_url()}/{comment['id']}/replies", json={"text": "  "}).status_code == 422
    assert client.post(f"{_url()}/{comment['id']}/replies", json={"text": "x" * 2001}).status_code == 422

    (directory / "comments.json").write_text("{not json", encoding="utf-8")
    assert client.get(_url()).status_code == 409


def test_comment_routes_require_existing_project(client):
    assert client.get(_url("ffffffffffff")).status_code == 404
    assert client.post(_url("ffffffffffff"), json={"slide_id": "S01", "text": "ok"}).status_code == 404


def test_comments_require_login_and_project_ownership(client, auth_on):
    alice_dir = _make_project(PROJECT_ID, owner="alice")
    shared_dir = _make_project(SHARED_ID)
    _make_project(OTHER_ID, owner="bob")

    assert client.get(_url(PROJECT_ID)).status_code == 401
    assert client.post(_url(PROJECT_ID), json={"slide_id": "S01", "text": "ok"}).status_code == 401

    _login(client, "bob", "bob-pass")
    assert client.get(_url(PROJECT_ID)).status_code == 403
    assert client.post(_url(PROJECT_ID), json={"slide_id": "S01", "text": "ok"}).status_code == 403
    assert client.post(f"{_url(PROJECT_ID)}/c-000000000000/replies", json={"text": "x"}).status_code == 403
    assert client.post(f"{_url(PROJECT_ID)}/c-000000000000/resolve", json={"resolved": True}).status_code == 403
    assert client.delete(f"{_url(PROJECT_ID)}/c-000000000000").status_code == 403

    # Shared legacy project: any signed-in user may comment, author comes from the session.
    created = client.post(_url(SHARED_ID), json={
        "slide_id": "S01", "text": "共享项目评论", "author": "mallory",
    })
    assert created.status_code == 201
    comment = created.json()["comment"]
    assert comment["author"] == "bob"
    reply = client.post(f"{_url(SHARED_ID)}/{comment['id']}/replies", json={
        "text": "回复", "author": "mallory",
    }).json()["comment"]["replies"][0]
    assert reply["author"] == "bob"
    resolved = client.post(f"{_url(SHARED_ID)}/{comment['id']}/resolve", json={"resolved": True})
    assert resolved.json()["comment"]["resolved_by"] == "bob"

    # Alice owns PROJECT_ID: spoofed author in the body is ignored.
    client.post("/api/logout")
    _login(client, "alice", "alice-pass")
    own = client.post(_url(PROJECT_ID), json={
        "slide_id": "S03", "text": "需要补充结论", "author": "bob",
    })
    assert own.status_code == 201
    assert own.json()["comment"]["author"] == "alice"
    resolved = client.post(f"{_url(PROJECT_ID)}/{own.json()['comment']['id']}/resolve")
    assert resolved.status_code == 200
    assert resolved.json()["comment"]["resolved_by"] == "alice"
    assert json.loads((alice_dir / "comments.json").read_text(encoding="utf-8"))["comments"][0]["author"] == "alice"
    assert json.loads((shared_dir / "comments.json").read_text(encoding="utf-8"))["comments"][0]["author"] == "bob"

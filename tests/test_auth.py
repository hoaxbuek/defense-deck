"""多用户：口令摘要、会话签名、登录接口、项目归属隔离。"""

import json
import time

import pytest
from fastapi.testclient import TestClient

from paperstage.app import auth, web
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.store import ProjectStore

ALICE_HASH = auth.hash_password("alice-pass", iterations=1000)
BOB_HASH = auth.hash_password("bob-pass", iterations=1000)

ALICE_ID = "aaaaaaaaaaa1"
BOB_ID = "bbbbbbbbbbb2"
SHARED_ID = "ccccccccccc3"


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


def _project(project_id: str, owner: str | None = None) -> None:
    directory = web.PROJECTS_ROOT / project_id
    directory.mkdir(parents=True, exist_ok=True)
    ProjectStore(directory / "project.json").save(build_demo_project())
    (directory / "options.json").write_text('{"offline": true}', encoding="utf-8")
    if owner:
        auth.write_owner(directory, owner)


def _login(http, username: str, password: str):
    return http.post("/api/login", json={"username": username, "password": password})


class TestPasswords:
    def test_hash_roundtrip(self):
        stored = auth.hash_password("s3cret")
        assert stored.startswith("pbkdf2_sha256$")
        assert auth.verify_password("s3cret", stored) is True
        assert auth.verify_password("wrong", stored) is False

    def test_missing_or_garbage_hash(self):
        assert auth.verify_password("", "x") is False
        assert auth.verify_password("x", "") is False
        assert auth.verify_password("x", "pbkdf2_sha256$not-enough") is False
        assert auth.verify_password("x", "pbkdf2_sha256$1$@@@$@@@") is False

    def test_salt_makes_hashes_unique(self):
        assert auth.hash_password("same") != auth.hash_password("same")

    def test_plaintext_is_supported_for_local_use(self):
        assert auth.verify_password("dev", "dev") is True
        assert auth.verify_password("dev", "plain:dev") is True
        assert auth.verify_password("nope", "plain:dev") is False

    def test_empty_password_is_rejected(self):
        with pytest.raises(ValueError):
            auth.hash_password("")

    def test_cli_prints_copyable_hash(self, capsys):
        assert auth._main(["s3cret"]) == 0
        captured = capsys.readouterr()
        digest = captured.out.strip()
        assert digest.startswith("pbkdf2_sha256$")
        assert "：" not in digest
        assert auth.verify_password("s3cret", digest) is True
        assert "alice:" in captured.err


class TestUserDirectory:
    def test_parses_env(self, monkeypatch):
        monkeypatch.setenv("PAPERSTAGE_USERS", f"alice:{ALICE_HASH}, bob:{BOB_HASH}")
        directory = auth.UserDirectory.from_env()

        assert directory.names() == ["alice", "bob"]
        assert len(directory) == 2
        assert directory.authenticate("alice", "alice-pass").name == "alice"
        assert directory.authenticate("alice", "bad") is None
        assert directory.authenticate("carol", "alice-pass") is None

    def test_skips_broken_entries(self, monkeypatch):
        monkeypatch.setenv("PAPERSTAGE_USERS", f"alice:{ALICE_HASH},broken,,:x")
        assert auth.UserDirectory.from_env().names() == ["alice"]

    def test_empty_when_unset(self, monkeypatch):
        monkeypatch.delenv("PAPERSTAGE_USERS", raising=False)
        assert len(auth.UserDirectory.from_env()) == 0


class TestSessionSigner:
    def test_roundtrip(self):
        signer = auth.SessionSigner(b"secret")
        token = signer.issue("alice")
        assert signer.read(token) == "alice"

    def test_tampered_token_is_rejected(self):
        signer = auth.SessionSigner(b"secret")
        token = signer.issue("alice")
        assert signer.read(token[:-2] + "xx") is None
        assert signer.read("garbage") is None
        assert signer.read(None) is None

    def test_expired_token_is_rejected(self):
        signer = auth.SessionSigner(b"secret", ttl=10)
        issued = time.time() - 60
        assert signer.read(signer.issue("alice", now=issued), now=time.time()) is None

    def test_wrong_secret_cannot_read(self):
        token = auth.SessionSigner(b"one").issue("alice")
        assert auth.SessionSigner(b"two").read(token) is None

    def test_secret_file_is_created_and_reused(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PAPERSTAGE_SECRET", raising=False)
        secret = b" " + b"a" * 30 + b"\n"
        monkeypatch.setattr(auth.secrets, "token_bytes", lambda size: secret)
        first = auth.SessionSigner.from_project_root(tmp_path)
        secret_file = tmp_path / ".session-secret"
        assert secret_file.read_bytes() == secret
        second = auth.SessionSigner.from_project_root(tmp_path)
        assert second.read(first.issue("alice")) == "alice"

    def test_env_secret_wins(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PAPERSTAGE_SECRET", "from-env")
        signer = auth.SessionSigner.from_project_root(tmp_path)
        assert signer.secret == b"from-env"
        assert not (tmp_path / ".session-secret").exists()


class TestOwnershipFiles:
    def test_write_and_read(self, tmp_path):
        auth.write_owner(tmp_path, "alice")
        assert auth.read_owner(tmp_path) == "alice"

    def test_missing_returns_none_and_broken_raises(self, tmp_path):
        assert auth.read_owner(tmp_path) is None

    @pytest.mark.parametrize("raw", [
        "{not json",
        "",
        "[]",
        "null",
        '{"owner": ""}',
        '{"owner": "   "}',
        '{"owner": 123}',
        '{"owner": null}',
    ])
    def test_invalid_owner_file_raises(self, tmp_path, raw):
        (tmp_path / "owner.json").write_text(raw, encoding="utf-8")
        with pytest.raises(auth.OwnerFileError):
            auth.read_owner(tmp_path)

    def test_write_owner_rejects_invalid_and_is_atomic(self, tmp_path):
        for value in ("", "  ", None, 123):
            with pytest.raises(auth.OwnerFileError):
                auth.write_owner(tmp_path, value)
        assert not (tmp_path / "owner.json").exists()
        auth.write_owner(tmp_path, "alice")
        assert auth.read_owner(tmp_path) == "alice"
        assert not list(tmp_path.glob("*.tmp"))


class TestAuthOff:
    def test_single_user_mode_has_no_login(self, client):
        _project(ALICE_ID)

        assert client.get("/api/session").json() == {"auth": False, "user": None, "users": []}
        assert client.get("/api/projects").status_code == 200
        assert client.get(f"/api/projects/{ALICE_ID}").status_code == 200
        assert client.post("/api/login", json={"username": "a", "password": "b"}).json() == {
            "auth": False,
            "user": None,
        }


class TestAuthOn:
    def test_api_requires_login_but_shell_is_public(self, client, auth_on):
        _project(ALICE_ID)

        assert client.get("/").status_code == 200
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/session").json()["auth"] is True
        assert client.get("/api/projects").status_code == 401
        assert client.get(f"/api/projects/{ALICE_ID}").status_code == 401

    def test_login_sets_cookie_and_unlocks_api(self, client, auth_on):
        _project(ALICE_ID)

        assert _login(client, "alice", "wrong").status_code == 401
        assert client.get("/api/session").json()["users"] == []
        response = _login(client, "alice", "alice-pass")
        assert response.status_code == 200
        assert response.json() == {"auth": True, "user": "alice"}
        assert client.get("/api/session").json()["user"] == "alice"
        assert client.get("/api/session").json()["users"] == ["alice", "bob"]
        assert client.get("/api/projects").status_code == 200
        assert client.get(f"/api/projects/{ALICE_ID}").status_code == 200

    def test_stream_rechecks_membership_and_ownership(self, client, auth_on, monkeypatch):
        _project(ALICE_ID, owner="alice")
        _login(client, "alice", "alice-pass")
        from starlette.requests import Request

        token = client.cookies.get(web.COOKIE_NAME)
        request = Request({
            "type": "http", "method": "GET", "path": f"/api/projects/{ALICE_ID}/events",
            "headers": [(b"cookie", f"{web.COOKIE_NAME}={token}".encode())],
            "app": web.app, "client": ("test", 123), "server": ("testserver", 80), "scheme": "http",
        })
        assert web._stream_allowed(request, ALICE_ID) is True

        monkeypatch.setenv("PAPERSTAGE_USERS", f"bob:{BOB_HASH}")
        assert web._stream_allowed(request, ALICE_ID) is False

    def test_stream_rejects_other_owner(self, client, auth_on):
        _project(BOB_ID, owner="bob")
        _login(client, "alice", "alice-pass")
        from starlette.requests import Request

        token = client.cookies.get(web.COOKIE_NAME)
        request = Request({
            "type": "http", "method": "GET", "path": f"/api/projects/{BOB_ID}/events",
            "headers": [(b"cookie", f"{web.COOKIE_NAME}={token}".encode())],
            "app": web.app, "client": ("test", 123), "server": ("testserver", 80), "scheme": "http",
        })
        assert web._stream_allowed(request, BOB_ID) is False

    def test_logout_clears_session(self, client, auth_on):
        _project(ALICE_ID)
        _login(client, "alice", "alice-pass")

        client.post("/api/logout")

        assert client.get("/api/session").json()["user"] is None
        assert client.get("/api/projects").status_code == 401

    def test_corrupt_owner_file_fails_closed_for_http_list_and_sse(self, client, auth_on):
        from starlette.requests import Request

        bad_payloads = ["{broken", "", "[]", '{"owner": ""}', '{"owner": 123}']
        bad_ids = [f"ddddddddddd{i:x}" for i in range(1, len(bad_payloads) + 1)]
        for project_id, raw in zip(bad_ids, bad_payloads):
            _project(project_id, owner="alice")
            (web.PROJECTS_ROOT / project_id / "owner.json").write_text(raw, encoding="utf-8")
        _project(SHARED_ID)

        _login(client, "alice", "alice-pass")
        listed = {item["project_id"] for item in client.get("/api/projects").json()["projects"]}
        assert listed == {SHARED_ID}
        for project_id in bad_ids:
            assert client.get(f"/api/projects/{project_id}").status_code == 403
            token = client.cookies.get(web.COOKIE_NAME)
            request = Request({
                "type": "http", "method": "GET", "path": f"/api/projects/{project_id}/events",
                "headers": [(b"cookie", f"{web.COOKIE_NAME}={token}".encode())],
                "app": web.app, "client": ("test", 123), "server": ("testserver", 80), "scheme": "http",
            })
            assert web._stream_allowed(request, project_id) is False

    def test_projects_are_isolated_between_users(self, client, auth_on):
        _project(ALICE_ID, owner="alice")
        _project(BOB_ID, owner="bob")
        _project(SHARED_ID)  # 旧项目没有归属文件

        _login(client, "bob", "bob-pass")
        listed = client.get("/api/projects").json()["projects"]
        assert {item["project_id"] for item in listed} == {BOB_ID, SHARED_ID}
        assert client.get(f"/api/projects/{ALICE_ID}").status_code == 403
        assert client.get(f"/api/projects/{BOB_ID}").status_code == 200
        assert client.get(f"/api/projects/{SHARED_ID}").status_code == 200
        assert client.delete(f"/api/projects/{ALICE_ID}").status_code == 403

    def test_screenshots_follow_project_ownership(self, client, auth_on):
        _project(ALICE_ID, owner="alice")
        _project(BOB_ID, owner="bob")
        _login(client, "bob", "bob-pass")

        assert client.get(f"/api/projects/{ALICE_ID}/renders").status_code == 403
        assert client.get(f"/api/projects/{BOB_ID}/renders").status_code == 200

    def test_new_project_belongs_to_creator(self, client, auth_on, monkeypatch):
        monkeypatch.setattr(web, "_outline_job", lambda *args, **kwargs: None)
        _login(client, "alice", "alice-pass")

        response = client.post(
            "/api/projects",
            files={"paper": ("paper.pdf", b"%PDF-1.4 test", "application/pdf")},
            data={"offline": "true"},
        )

        assert response.status_code == 200, response.text
        project_id = response.json()["project_id"]
        assert auth.read_owner(web.PROJECTS_ROOT / project_id) == "alice"

    def test_events_stream_requires_login(self, client, auth_on):
        _project(ALICE_ID, owner="alice")

        assert client.get(f"/api/projects/{ALICE_ID}/events?once=1").status_code == 401
        _login(client, "alice", "alice-pass")
        response = client.get(f"/api/projects/{ALICE_ID}/events?once=1&interval=0.2")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")


class TestLoginHardening:
    def test_repeated_failures_lock_the_account(self, client, auth_on, monkeypatch):
        monkeypatch.setattr(web, "_login_throttle", auth.LoginThrottle(limit=3, window=60))

        for _ in range(3):
            assert _login(client, "alice", "wrong").status_code == 401

        locked = _login(client, "alice", "alice-pass")
        assert locked.status_code == 429
        assert "登录失败次数过多" in locked.json()["detail"]
        # 其他账号不受影响
        assert _login(client, "bob", "bob-pass").status_code == 200

    def test_successful_login_clears_failures(self, client, auth_on, monkeypatch):
        monkeypatch.setattr(web, "_login_throttle", auth.LoginThrottle(limit=2, window=60))

        assert _login(client, "alice", "wrong").status_code == 401
        assert _login(client, "alice", "alice-pass").status_code == 200
        assert _login(client, "alice", "wrong").status_code == 401
        assert _login(client, "alice", "alice-pass").status_code == 200

    def test_logout_revokes_the_issued_token(self, client, auth_on):
        assert _login(client, "alice", "alice-pass").status_code == 200
        token = client.cookies.get(auth.COOKIE_NAME)
        assert client.get("/api/session").json()["user"] == "alice"

        client.cookies.clear()
        client.cookies.set(auth.COOKIE_NAME, token)
        assert client.post("/api/logout").status_code == 200

        client.cookies.clear()
        client.cookies.set(auth.COOKIE_NAME, token)
        assert client.get("/api/session").json()["user"] is None
        assert client.get(f"/api/projects/{ALICE_ID}").status_code == 401

    def test_revoked_token_is_rejected_by_signer(self):
        signer = auth.SessionSigner(b"secret")
        token = signer.issue("alice")
        assert signer.read(token) == "alice"
        signer.revoke(token)
        assert signer.read(token) is None
        # 重新签发的令牌必须可用，即使和被吊销的那个在同一秒内
        assert signer.read(signer.issue("alice")) == "alice"

    def test_plaintext_accounts_need_explicit_opt_in(self, monkeypatch):
        monkeypatch.setenv("PAPERSTAGE_USERS", f"alice:{ALICE_HASH},dev:plain:dev")

        assert auth.UserDirectory.from_env().names() == ["alice"]

        monkeypatch.setenv("PAPERSTAGE_ALLOW_PLAINTEXT", "1")
        assert auth.UserDirectory.from_env().names() == ["alice", "dev"]

    def test_refuses_public_host_without_auth(self, monkeypatch):
        monkeypatch.delenv("PAPERSTAGE_AUTH", raising=False)
        monkeypatch.setenv("PAPERSTAGE_WEB_HOST", "0.0.0.0")

        with pytest.raises(SystemExit, match="无认证模式"):
            web.main()

    def test_allows_loopback_without_auth(self, monkeypatch):
        monkeypatch.delenv("PAPERSTAGE_AUTH", raising=False)
        monkeypatch.setenv("PAPERSTAGE_WEB_HOST", "127.0.0.1")
        calls = []
        monkeypatch.setattr(
            web.uvicorn if hasattr(web, "uvicorn") else __import__("uvicorn"),
            "run",
            lambda *args, **kwargs: calls.append(kwargs),
        )

        web.main()

        assert calls and calls[0]["host"] == "127.0.0.1"

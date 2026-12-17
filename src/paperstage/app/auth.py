"""可选的多用户认证：口令摘要、会话签名和项目归属。

设计原则：
- 默认关闭。不设置 `PAPERSTAGE_AUTH=1` 时，服务行为与单用户版本完全一致。
- 口令只存 PBKDF2-HMAC-SHA256 摘要（盐随机、迭代次数写进配置），不存明文。
- 会话用 HMAC 签名的 cookie（不引入新依赖），密钥来自 `PAPERSTAGE_SECRET`，
  缺省时在项目根目录生成一次并复用。
- 归属信息写在项目目录的 `owner.json`。旧项目没有归属文件时视为「共享」，已登录用户都能访问。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path

COOKIE_NAME = "paperstage_session"
SESSION_TTL_SECONDS = 12 * 3600
ITERATIONS = 200_000
_HASH_PREFIX = "pbkdf2_sha256"

logger = logging.getLogger(__name__)


def hash_password(password: str, *, iterations: int = ITERATIONS, salt: bytes | None = None) -> str:
    """生成 `pbkdf2_sha256$迭代次数$盐$摘要`，可直接写进 PAPERSTAGE_USERS。"""
    if not password:
        raise ValueError("口令不能为空")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "$".join(
        (
            _HASH_PREFIX,
            str(iterations),
            base64.urlsafe_b64encode(salt).decode("ascii").rstrip("="),
            base64.urlsafe_b64encode(digest).decode("ascii").rstrip("="),
        )
    )


def _decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def verify_password(password: str, stored: str) -> bool:
    """校验口令。支持 `pbkdf2_sha256$...` 与开发用的明文 `plain:xxx`。"""
    if not password or not stored:
        return False
    if stored.startswith(_HASH_PREFIX + "$"):
        try:
            _prefix, iterations, salt, digest = stored.split("$", 3)
            expected = _decode(digest)
            actual = hashlib.pbkdf2_hmac(
                "sha256", password.encode("utf-8"), _decode(salt), int(iterations)
            )
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(actual, expected)
    plain = stored[len("plain:"):] if stored.startswith("plain:") else stored
    return hmac.compare_digest(plain.encode("utf-8"), password.encode("utf-8"))


@dataclass(frozen=True)
class User:
    name: str
    password_hash: str


class UserDirectory:
    """从 `PAPERSTAGE_USERS`（`alice:摘要,bob:摘要`）读取账号。"""

    def __init__(self, users: dict[str, str] | None = None) -> None:
        self._users = dict(users or {})

    @classmethod
    def from_env(cls) -> "UserDirectory":
        raw = os.getenv("PAPERSTAGE_USERS", "").strip()
        users: dict[str, str] = {}
        for chunk in raw.split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            if ":" not in chunk:
                logger.warning("跳过无法解析的账号配置：%s", chunk[:3] + "…")
                continue
            name, stored = chunk.split(":", 1)
            name = name.strip()
            if not name:
                continue
            if not stored.startswith(_HASH_PREFIX + "$"):
                logger.warning(
                    "账号 %s 使用明文口令，仅适合本机调试；请改用 hash_password() 生成摘要。", name
                )
            users[name] = stored.strip()
        return cls(users)

    def __len__(self) -> int:
        return len(self._users)

    def names(self) -> list[str]:
        return sorted(self._users)

    def authenticate(self, name: str, password: str) -> User | None:
        stored = self._users.get((name or "").strip())
        if stored is None:
            return None
        return User(name.strip(), stored) if verify_password(password, stored) else None


class SessionSigner:
    """HMAC 签名的会话 cookie：`base64(payload).signature`。"""

    def __init__(self, secret: bytes, *, ttl: int = SESSION_TTL_SECONDS) -> None:
        if not secret:
            raise ValueError("会话密钥不能为空")
        self.secret = secret
        self.ttl = ttl

    @classmethod
    def from_project_root(cls, root: Path) -> "SessionSigner":
        raw = os.getenv("PAPERSTAGE_SECRET", "").strip()
        if raw:
            return cls(raw.encode("utf-8"))
        path = Path(root) / ".session-secret"
        if path.is_file():
            return cls(path.read_bytes())
        root.mkdir(parents=True, exist_ok=True)
        secret = secrets.token_bytes(32)
        path.write_bytes(secret)
        try:
            path.chmod(0o600)
        except OSError:
            pass
        logger.info("已生成会话密钥：%s", path)
        return cls(secret)

    def issue(self, user: str, *, now: float | None = None) -> str:
        issued = int(now if now is not None else time.time())
        payload = json.dumps({"u": user, "t": issued}, ensure_ascii=False).encode("utf-8")
        body = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        return f"{body}.{self._sign(body)}"

    def read(self, token: str | None, *, now: float | None = None) -> str | None:
        """校验签名和有效期，返回用户名；无效返回 None。"""
        if not token or "." not in token:
            return None
        body, signature = token.rsplit(".", 1)
        if not hmac.compare_digest(self._sign(body), signature):
            return None
        try:
            payload = json.loads(_decode(body).decode("utf-8"))
            user = str(payload["u"])
            issued = int(payload["t"])
        except (ValueError, KeyError, TypeError):
            return None
        current = int(now if now is not None else time.time())
        if current - issued > self.ttl:
            return None
        return user

    def _sign(self, body: str) -> str:
        digest = hmac.new(self.secret, body.encode("ascii"), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def auth_enabled() -> bool:
    return os.getenv("PAPERSTAGE_AUTH", "").strip().lower() in {"1", "true", "yes", "on"}


def read_owner(project_dir: Path) -> str | None:
    path = Path(project_dir) / "owner.json"
    if not path.is_file():
        return None
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("owner") or "") or None
    except (ValueError, OSError):
        return None


def write_owner(project_dir: Path, owner: str) -> None:
    path = Path(project_dir) / "owner.json"
    payload = {"owner": owner, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _main(argv: list[str]) -> int:
    """`python -m paperstage.app.auth <口令>`：打印可直接放进 PAPERSTAGE_USERS 的摘要。"""
    import sys

    if len(argv) != 1:
        print("用法：python -m paperstage.app.auth <口令>", file=sys.stderr)
        return 2
    print(hash_password(argv[0]))
    print("把上面的摘要拼成 alice:<摘要> 写进 PAPERSTAGE_USERS。", file=sys.stderr)
    return 0


if __name__ == "__main__":  # pragma: no cover - 手工工具
    import sys

    raise SystemExit(_main(sys.argv[1:]))

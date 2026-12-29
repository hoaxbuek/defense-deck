"""可选的多用户认证：口令摘要、会话签名和项目归属。

设计原则：
- 默认关闭。不设置 `PAPERSTAGE_AUTH=1` 时，服务行为与单用户版本完全一致。
- 口令只存 PBKDF2-HMAC-SHA256 摘要（盐随机、迭代次数写进配置），不存明文。
- 会话用 HMAC 签名的 cookie（不引入新依赖），密钥来自 `PAPERSTAGE_SECRET`，
  缺省时在项目根目录生成一次并复用。
- 归属信息写在项目目录的 `owner.json`。仅文件不存在时按旧项目共享；文件存在但损坏或非法时拒绝访问。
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
from threading import Lock
from pathlib import Path

COOKIE_NAME = "paperstage_session"
SESSION_TTL_SECONDS = 12 * 3600
ITERATIONS = 200_000
_HASH_PREFIX = "pbkdf2_sha256"
LOGIN_LIMIT = 5
LOGIN_WINDOW_SECONDS = 300.0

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
        allow_plaintext = os.getenv("PAPERSTAGE_ALLOW_PLAINTEXT", "").strip().lower() in {
            "1", "true", "yes", "on",
        }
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
                if not allow_plaintext:
                    logger.error(
                        "账号 %s 使用明文口令，已拒绝加载；请用 hash_password() 生成摘要，"
                        "或设置 PAPERSTAGE_ALLOW_PLAINTEXT=1（仅本机调试）。",
                        name,
                    )
                    continue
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


class LoginThrottle:
    """按用户名的失败计数，超过阈值后锁定一段时间（进程内，带过期清理与容量上限）。"""

    def __init__(
        self,
        limit: int = LOGIN_LIMIT,
        window: float = LOGIN_WINDOW_SECONDS,
        max_entries: int = 10_000,
    ) -> None:
        self.limit = limit
        self.window = window
        self.max_entries = max(1, max_entries)
        self._failures: dict[str, list[float]] = {}
        self._lock = Lock()

    def _prune(self, current: float) -> None:
        expired = [
            key
            for key, timestamps in self._failures.items()
            if not any(current - ts < self.window for ts in timestamps)
        ]
        for key in expired:
            self._failures.pop(key, None)
        while len(self._failures) > self.max_entries:
            oldest_key = min(
                self._failures,
                key=lambda k: self._failures[k][-1] if self._failures[k] else 0.0,
            )
            self._failures.pop(oldest_key, None)

    def retry_after(self, name: str, *, now: float | None = None) -> float:
        """返回还需等待的秒数；0 表示可以继续尝试。"""
        current = now if now is not None else time.time()
        with self._lock:
            attempts = [item for item in self._failures.get(name, []) if current - item < self.window]
            if attempts:
                self._failures[name] = attempts
            else:
                self._failures.pop(name, None)
            if len(attempts) < self.limit:
                return 0.0
            return self.window - (current - attempts[0])

    def record_failure(self, name: str, *, now: float | None = None) -> None:
        current = now if now is not None else time.time()
        with self._lock:
            attempts = [item for item in self._failures.get(name, []) if current - item < self.window]
            attempts.append(current)
            self._failures[name] = attempts
            if len(self._failures) > self.max_entries:
                self._prune(current)

    def reset(self, name: str) -> None:
        with self._lock:
            self._failures.pop(name, None)


class SessionSigner:
    """HMAC 签名的会话 cookie：`base64(payload).signature`。"""

    def __init__(self, secret: bytes, *, ttl: int = SESSION_TTL_SECONDS) -> None:
        if not secret:
            raise ValueError("会话密钥不能为空")
        self.secret = secret
        self.ttl = ttl
        self._revoked: dict[str, float] = {}
        self._lock = Lock()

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
        # nonce 让每次签发的令牌唯一：否则同一秒内重新登录会拿到已被吊销的令牌。
        payload = json.dumps(
            {"u": user, "t": issued, "n": secrets.token_hex(8)}, ensure_ascii=False
        ).encode("utf-8")
        body = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        return f"{body}.{self._sign(body)}"

    def revoke(self, token: str | None) -> None:
        """作废一个已签发的会话令牌（进程内有效，进程重启后失效）。"""
        if not token:
            return
        current = time.time()
        with self._lock:
            self._revoked[hashlib.sha256(token.encode("utf-8")).hexdigest()] = current
            for digest, issued in list(self._revoked.items()):
                if current - issued > self.ttl:
                    self._revoked.pop(digest, None)

    def _is_revoked(self, token: str) -> bool:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        with self._lock:
            return digest in self._revoked

    def read(self, token: str | None, *, now: float | None = None) -> str | None:
        """校验签名、有效期和吊销状态，返回用户名；无效返回 None。"""
        if not token or "." not in token:
            return None
        if self._is_revoked(token):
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


def _valid_owner_name(value) -> str:
    if not isinstance(value, str) or not value.strip() or not value.strip().isprintable():
        raise OwnerFileError("归属文件缺少有效的 owner 字符串")
    return value.strip()


class OwnerFileError(ValueError):
    """owner.json 存在但不可信，调用方必须拒绝访问。"""


def read_owner(project_dir: Path) -> str | None:
    path = Path(project_dir) / "owner.json"
    if not path.exists():
        return None
    if not path.is_file():
        raise OwnerFileError("归属文件不是普通文件")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError, OSError) as exc:
        raise OwnerFileError("归属文件损坏或不可读取") from exc
    if not isinstance(raw, dict):
        raise OwnerFileError("归属文件顶层必须是对象")
    return _valid_owner_name(raw.get("owner"))


def write_owner(project_dir: Path, owner: str) -> None:
    clean = _valid_owner_name(owner)
    directory = Path(project_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "owner.json"
    temporary = directory / f"owner.json.{os.getpid()}.tmp"
    payload = {"owner": clean, "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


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

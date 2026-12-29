import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from ..domain.models import DeckProject
from .fencing import check_write_guard

CURRENT_STATE_VERSION = 2
LEGACY_STATE_VERSION = 1


def _migrate_v1_to_v2(data: dict) -> dict:
    return data


_MIGRATIONS = {
    LEGACY_STATE_VERSION: _migrate_v1_to_v2,
}


def write_json_atomic(path: Path, value: dict) -> None:
    check_write_guard()
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        check_write_guard()
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class ProjectStore:
    def __init__(
        self,
        path: Path | str,
        lock_timeout: float = 5.0,
    ) -> None:
        self.path = Path(path)
        self.lock_timeout = lock_timeout

    @property
    def writing_checkpoint_path(self) -> Path:
        return self.path.with_name(self.path.name + ".writing.json")

    @contextmanager
    def lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_name(self.path.name + ".lock")
        handle = open(lock_path, "a+b")
        deadline = time.monotonic() + self.lock_timeout
        acquired = False
        try:
            while True:
                try:
                    self._acquire(handle)
                    acquired = True
                    break
                except (BlockingIOError, OSError):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"等待项目文件锁超时：{lock_path}"
                        ) from None
                    time.sleep(0.05)
            yield
        finally:
            if acquired:
                try:
                    self._release(handle)
                except OSError:
                    pass
            handle.close()

    @staticmethod
    def _acquire(handle) -> None:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            if handle.read(1) == b"":
                handle.seek(0)
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def _release(handle) -> None:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def load(self) -> DeckProject | None:
        if not self.path.exists():
            return None
        with self.lock():
            text = self.path.read_text(encoding="utf-8")
        return self._decode(text)

    def update(self, mutate) -> DeckProject:
        """Read-modify-write under the file lock so concurrent writers cannot drop state."""
        with self.lock():
            check_write_guard()
            project = self._load_unlocked()
            if project is None:
                raise ValueError("项目状态尚未生成")
            updated = mutate(project)
            if updated is None:
                raise ValueError("修改函数必须返回项目状态")
            check_write_guard()
            self._save_unlocked(updated)
            return updated

    def _load_unlocked(self) -> DeckProject | None:
        if not self.path.exists():
            return None
        text = self.path.read_text(encoding="utf-8")
        return self._decode(text)

    def _save_unlocked(self, project: DeckProject) -> None:
        check_write_guard()
        payload = {
            "state_version": CURRENT_STATE_VERSION,
            "project": project.model_dump(mode="json"),
        }
        write_json_atomic(self.path, payload)

    def save(self, project: DeckProject) -> None:
        with self.lock():
            check_write_guard()
            self._save_unlocked(project)

    @staticmethod
    def _decode(text: str) -> DeckProject:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"项目文件不是合法 JSON：{exc.msg}") from exc
        if not isinstance(raw, dict):
            raise ValueError("项目文件顶层必须是对象")

        if "state_version" in raw:
            version = raw.get("state_version")
            if isinstance(version, bool) or not isinstance(version, int):
                raise ValueError("state_version 必须是整数")
            data = raw.get("project")
            if not isinstance(data, dict):
                raise ValueError("项目文件缺少 project 对象")
        else:
            version = LEGACY_STATE_VERSION
            data = raw

        if version < 1:
            raise ValueError("state_version 必须大于 0")
        if version > CURRENT_STATE_VERSION:
            raise ValueError(
                f"项目文件版本 {version} 高于当前支持的 {CURRENT_STATE_VERSION}"
            )

        while version < CURRENT_STATE_VERSION:
            migration = _MIGRATIONS.get(version)
            if migration is None:
                raise ValueError(f"缺少从版本 {version} 开始的迁移")
            data = migration(data)
            version += 1
        return DeckProject.model_validate(data)

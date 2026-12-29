import json
from hashlib import sha256
from pathlib import Path

from ...workflow.fencing import check_write_guard
from ...workflow.store import ProjectStore, write_json_atomic

CHECKPOINT_VERSION = 2


class WritingCheckpoint:
    """Progress for one unfinished specialist run, protected by a file lock."""

    def __init__(self, path: Path, inputs: dict) -> None:
        self.path = path
        payload = json.dumps(inputs, ensure_ascii=False, sort_keys=True)
        self.signature = sha256(payload.encode("utf-8")).hexdigest()
        self.records: dict[str, object] = {}

    def lock(self):
        return ProjectStore(self.path).lock()

    def load(self) -> None:
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (json.JSONDecodeError, UnicodeDecodeError):
            saved = None
        if (
            isinstance(saved, dict)
            and saved.get("version") == CHECKPOINT_VERSION
            and saved.get("signature") == self.signature
            and isinstance(saved.get("results"), dict)
        ):
            self.records = saved["results"]
        else:
            self.finish()

    def save(self) -> None:
        write_json_atomic(self.path, {
            "version": CHECKPOINT_VERSION,
            "signature": self.signature,
            "results": self.records,
        })

    def finish(self) -> None:
        check_write_guard()
        self.path.unlink(missing_ok=True)

import json

import pytest

from defense_deck.workflow.approvals import approve_gate, default_gates
from defense_deck.fixtures.demo import build_demo_project
from defense_deck.workflow.store import CURRENT_STATE_VERSION, ProjectStore


def test_project_store_round_trip_and_version(tmp_path) -> None:
    project = build_demo_project()
    project = project.model_copy(update={"approvals": default_gates()})
    project = approve_gate(project, "GATE-OUTLINE", "tester", "确认大纲")
    path = tmp_path / "state" / "project.json"
    store = ProjectStore(path)

    store.save(project)
    loaded = store.load()

    assert loaded is not None
    assert loaded.paper.title == project.paper.title
    assert loaded.require_approval("GATE-OUTLINE").decided_by == "tester"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    assert envelope["state_version"] == CURRENT_STATE_VERSION
    assert not (tmp_path / "state" / "project.json.tmp").exists()


def test_project_store_loads_legacy_raw_project(tmp_path) -> None:
    project = build_demo_project()
    path = tmp_path / "project.json"
    path.write_text(
        json.dumps(project.model_dump(mode="json"), ensure_ascii=False),
        encoding="utf-8",
    )

    loaded = ProjectStore(path).load()

    assert loaded is not None
    assert loaded.paper.title == project.paper.title


def test_project_store_missing_returns_none(tmp_path) -> None:
    assert ProjectStore(tmp_path / "missing.json").load() is None


def test_project_store_rejects_corrupted_or_future_json(tmp_path) -> None:
    path = tmp_path / "project.json"
    path.write_text("{invalid", encoding="utf-8")

    with pytest.raises(ValueError):
        ProjectStore(path).load()

    future = {
        "state_version": CURRENT_STATE_VERSION + 1,
        "project": {},
    }
    path.write_text(json.dumps(future), encoding="utf-8")
    with pytest.raises(ValueError, match="高于当前支持"):
        ProjectStore(path).load()


def test_project_store_lock_blocks_second_writer(tmp_path) -> None:
    path = tmp_path / "project.json"
    first = ProjectStore(path, lock_timeout=0.2)
    second = ProjectStore(path, lock_timeout=0.1)

    with first.lock():
        with pytest.raises(TimeoutError, match="锁超时"):
            second.save(build_demo_project())

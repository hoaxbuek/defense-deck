"""版本语义对比与审计时间线：快照、历史回退、截图回退和网页流程落盘。"""

import json
import os
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from paperstage.app import web
from paperstage.domain.models import (
    ProjectStage,
    QAReport,
    RenderReceipt,
    RevisionRecord,
    SlideReceipt,
    SlideReviewHistory,
)
from paperstage.features.versioning.snapshots import build_deck_snapshot, write_snapshot
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.renderer import FixedTemplateRenderer
from paperstage.workflow.approvals import (
    EXPORT_GATE,
    OUTLINE_GATE,
    approve_gate,
    default_gates,
)
from paperstage.workflow.store import ProjectStore

PROJECT_ID = "abcdef123456"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _project_dir() -> Path:
    return web.PROJECTS_ROOT / PROJECT_ID


def _make_run(run_id: str | None = None, pages: int = 3, *, snapshot: dict | None = None) -> str:
    run_id = run_id or uuid.uuid4().hex
    directory = _project_dir() / "renders" / run_id
    shots = directory / "screenshots"
    shots.mkdir(parents=True)
    for index in range(pages):
        Image.new("RGB", (32, 18), (220, 220, 220)).save(shots / f"slide-{index + 1:02d}.png")
    (directory / "deck.pptx").write_bytes(b"pptx")
    if snapshot is not None:
        write_snapshot(snapshot, directory)
    return run_id


def _receipt(run_id: str, pages: int = 3) -> RenderReceipt:
    directory = _project_dir() / "renders" / run_id
    slides = [
        SlideReceipt(
            slide_id=f"S{index:02d}",
            image_path=str(directory / "screenshots" / f"slide-{index:02d}.png"),
        )
        for index in range(1, pages + 1)
    ]
    return RenderReceipt(
        renderer="test",
        pptx_path=str(directory / "deck.pptx"),
        slide_count=len(slides),
        slides=slides,
    )


def _save(project, *, options: dict | None = None) -> None:
    directory = _project_dir()
    directory.mkdir(parents=True, exist_ok=True)
    ProjectStore(directory / "project.json").save(project)
    (directory / "options.json").write_text(
        json.dumps(options or {"offline": True}), encoding="utf-8"
    )


def _demo_project() -> object:
    project = build_demo_project()
    project.stage = ProjectStage.RENDERED
    project.created_at = "2026-01-01T08:00:00+00:00"
    project.outline_generated_at = "2026-01-01T08:05:00+00:00"
    project.approvals = default_gates()
    project = approve_gate(project, OUTLINE_GATE, "alice")
    project.qa = QAReport()
    return project


def _set_mtime(path: Path, stamp: float) -> None:
    os.utime(path, (stamp, stamp))


def test_timeline_lists_project_events_newest_first(client):
    project = _demo_project()
    project = approve_gate(project, EXPORT_GATE, "alice")
    project = project.model_copy(update={"stage": ProjectStage.REVIEWED})
    project.revisions = [
        RevisionRecord(
            round=1, slide_ids=["S01"], trigger="QA", before_blocking=1,
            after_blocking=0, before_overflow=0, after_overflow=0, passed=True,
        )
    ]
    # Old snapshot with an older title and a failing QA report.
    before_project = project.model_copy(deep=True)
    before_project.stage = ProjectStage.RENDERED
    before_project.deck.slides[0].title = "旧标题"
    before_project.deck.slides[0].key_message = "旧结论"
    before_project.deck.slides[0].evidence_ids = ["EV-001"]
    before_project.qa = QAReport()

    old_snapshot = build_deck_snapshot(before_project, run_id="old", created_at="2026-01-01T08:10:00+00:00")
    old_snapshot["qa"] = {
        "passed": False, "blocking": 1,
        "issues": [{"issue_id": "QA-001", "slide_id": "S01", "category": "layout",
                    "severity": "error", "message": "旧错误"}],
    }
    old_run = _make_run(snapshot=old_snapshot)

    batch = uuid.uuid4().hex
    _make_run(
        run_id=f"{batch}/round-01",
        snapshot=build_deck_snapshot(before_project, run_id=f"{batch}-round-01"),
    )
    round_dir = _project_dir() / "renders" / batch / "round-01"

    current_run = _make_run(snapshot=None)
    project.render = _receipt(current_run)
    project.deck.slides[0].title = "新标题"
    project.deck.slides[0].key_message = "新结论"
    project.deck.slides[0].bullets = ["新要点一", "新要点二"]
    project.deck.slides[0].evidence_ids = ["EV-001", "EV-002"]
    project.slide_review_history = {
        "S01": SlideReviewHistory(
            previous=before_project.deck.slides[0],
            previous_image_path=str(_project_dir() / "renders" / old_run / "screenshots" / "slide-01.png"),
            edited_at="2026-01-01T09:30:00+00:00",
        )
    }
    _save(project)
    web._record_snapshot(project)

    stamp = 1_700_000_000.0
    _set_mtime(_project_dir() / "renders" / old_run, stamp)
    _set_mtime(round_dir, stamp + 60)
    _set_mtime(_project_dir() / "renders" / current_run, stamp + 120)
    _set_mtime(_project_dir() / "renders" / old_run / "deck-snapshot.json", stamp + 1)
    _set_mtime(_project_dir() / "renders" / current_run / "deck-snapshot.json", stamp + 121)

    comment = client.post(f"/api/projects/{PROJECT_ID}/comments", json={
        "slide_id": "S01", "text": "请把结论提前",
    }).json()["comment"]
    client.post(f"/api/projects/{PROJECT_ID}/comments/{comment['id']}/resolve", json={"resolved": True})
    exports = _project_dir() / "exports"
    exports.mkdir(parents=True, exist_ok=True)
    (exports / "pdf-export.json").write_text(json.dumps({
        "exported_at": "2026-01-01T10:00:00+00:00",
        "filename": "deck.pdf",
    }), encoding="utf-8")

    data = client.get(f"/api/projects/{PROJECT_ID}/timeline").json()
    events = data["events"]
    kinds = [event["kind"] for event in events]

    for expected in (
        "project_created", "outline_generated", "outline_approved", "deck_generated",
        "render", "qa", "revision", "slide_edited", "export_approved", "comment",
        "comment_resolved", "pdf_exported",
    ):
        assert expected in kinds, expected

    render_events = [event for event in events if event["kind"] == "render"]
    assert {event["run_id"] for event in render_events} == {
        old_run, f"{batch}-round-01", current_run,
    }
    current_event = next(event for event in render_events if event["run_id"] == current_run)
    assert current_event["meta"]["is_current"] is True
    assert current_event["meta"]["has_snapshot"] is True

    edited = next(event for event in events if event["kind"] == "slide_edited")
    assert edited["slide_id"] == "S01"
    assert edited["timestamp"] == "2026-01-01T09:30:00+00:00"
    assert "旧标题" in edited["summary"] and "新标题" in edited["summary"]

    revision = next(event for event in events if event["kind"] == "revision")
    assert revision["meta"]["round"] == 1
    assert revision["run_id"] == f"{batch}-round-01"
    assert revision["timestamp"]

    generated = next(event for event in events if event["kind"] == "outline_generated")
    assert generated["timestamp"] == "2026-01-01T08:05:00+00:00"
    approved = next(event for event in events if event["kind"] == "outline_approved")
    assert approved["timestamp"] == next(
        gate.decided_at for gate in project.approvals if gate.gate_id == OUTLINE_GATE
    )

    # QA events come from snapshots (old failing + current passing) and are non-blocking info.
    qa_events = [event for event in events if event["kind"] == "qa"]
    assert len(qa_events) >= 2
    assert any(event["meta"]["passed"] is False for event in qa_events)

    timestamps = [event["timestamp"] for event in events if event["timestamp"]]
    assert timestamps == sorted(timestamps, reverse=True)
    assert data["count"] == len(events) == len(kinds)


def test_timeline_handles_minimal_project_without_render(client):
    project = build_demo_project()
    project.created_at = None
    project.outline_generated_at = None
    project.qa = None
    project.deck = None
    project.render = None
    _save(project)

    data = client.get(f"/api/projects/{PROJECT_ID}/timeline").json()

    kinds = [event["kind"] for event in data["events"]]
    assert "project_created" in kinds
    assert "outline_generated" in kinds
    assert "render" not in kinds and "qa" not in kinds
    assert data["events"][0]["timestamp"] is not None
    assert client.get("/api/projects/ffffffffffff/timeline").status_code == 404


def test_diff_between_two_snapshot_versions_reports_semantic_changes(client):
    project = _demo_project()
    before_project = project.model_copy(deep=True)
    before_project.deck.slides[0].title = "研究背景"
    before_project.deck.slides[0].key_message = "旧的关键结论"
    before_project.deck.slides[0].bullets = ["旧要点"]
    before_project.deck.slides[0].evidence_ids = ["EV-001"]
    before_qa = {
        "passed": False, "blocking": 1,
        "issues": [{"issue_id": "QA-001", "slide_id": "S01", "category": "layout",
                    "severity": "error", "message": "旧错误"}],
    }
    before_doc = build_deck_snapshot(before_project, run_id="before", created_at="2026-01-01T08:10:00+00:00")
    before_doc["qa"] = before_qa
    before_doc["gates"] = {"outline": "approved", "export": "pending"}
    before_doc["stage"] = "rendered"
    old_run = _make_run(snapshot=before_doc)

    current_run = _make_run(snapshot=None)
    project.render = _receipt(current_run)
    project.deck.slides[0].title = "研究背景与问题（修订）"
    project.deck.slides[0].key_message = "新的关键结论"
    project.deck.slides[0].bullets = ["新要点一", "新要点二"]
    project.deck.slides[0].evidence_ids = ["EV-001", "EV-002"]
    project.qa = QAReport()
    project = approve_gate(project, EXPORT_GATE, "alice")
    project = project.model_copy(update={"stage": ProjectStage.REVIEWED})
    _save(project)
    stamp = 1_700_000_000.0
    _set_mtime(_project_dir() / "renders" / old_run, stamp)
    _set_mtime(_project_dir() / "renders" / current_run, stamp + 30)

    data = client.get(
        f"/api/projects/{PROJECT_ID}/diff", params={"from_run": old_run, "to_run": current_run}
    ).json()

    assert data["available"] is True
    assert data["partial"] is False
    assert data["from"]["source"] == "snapshot"
    assert data["from"]["run_id"] == old_run
    assert data["to"]["source"] == "live"
    assert data["to"]["run_id"] == current_run
    assert data["summary"]["changed"] == 1
    assert data["summary"]["unchanged"] == 2
    changed = next(entry for entry in data["slides"] if entry["slide_id"] == "S01")
    assert changed["status"] == "changed"
    fields = {change["field"]: change for change in changed["changes"]}
    assert set(fields) == {"title", "key_message", "bullets", "evidence_ids"}
    assert fields["title"]["before"] == "研究背景"
    assert fields["title"]["after"] == "研究背景与问题（修订）"
    assert fields["bullets"]["before"] == ["旧要点"]
    assert fields["bullets"]["after"] == ["新要点一", "新要点二"]
    assert fields["evidence_ids"]["after"] == ["EV-001", "EV-002"]
    unchanged = next(entry for entry in data["slides"] if entry["slide_id"] == "S02")
    assert unchanged["status"] == "unchanged" and unchanged["changes"] == []

    assert data["qa"]["changed"] is True
    assert data["qa"]["before"] == {"passed": False, "blocking": 1, "issue_count": 1}
    assert data["qa"]["after"] == {"passed": True, "blocking": 0, "issue_count": 0}
    assert {change["field"] for change in data["qa"]["changes"]} >= {"passed", "blocking", "issues"}
    assert data["qa"]["removed_issues"][0]["message"] == "旧错误"

    assert data["approvals"]["changed"] is True
    approval_fields = {change["field"]: change for change in data["approvals"]["changes"]}
    assert approval_fields["export"] == {"field": "export", "before": "pending", "after": "approved"}
    assert approval_fields["stage"]["before"] == "rendered"
    assert approval_fields["stage"]["after"] == "reviewed"

    # Default selection picks the previous run as the base and the current run as target.
    default_diff = client.get(f"/api/projects/{PROJECT_ID}/diff").json()
    assert default_diff["from"]["run_id"] == old_run
    assert default_diff["to"]["run_id"] == current_run

    # Slide filter narrows the comparison to one slide.
    filtered = client.get(
        f"/api/projects/{PROJECT_ID}/diff",
        params={"from_run": old_run, "to_run": current_run, "slide_id": "S02"},
    ).json()
    assert [entry["slide_id"] for entry in filtered["slides"]] == ["S02"]
    assert filtered["slides"][0]["status"] == "unchanged"


def test_diff_falls_back_to_slide_review_history_for_older_runs(client):
    project = _demo_project()
    old_run = _make_run(snapshot=None)
    current_run = _make_run(snapshot=None)
    project.render = _receipt(current_run)

    previous_slide = project.deck.slides[0].model_copy(update={
        "title": "修改前标题",
        "key_message": "修改前结论",
        "bullets": ["旧要点"],
        "evidence_ids": ["EV-001"],
    })
    project.deck.slides[0].title = "修改后标题"
    project.deck.slides[0].key_message = "修改后结论"
    project.deck.slides[0].bullets = ["新要点"]
    project.slide_review_history = {
        "S01": SlideReviewHistory(
            previous=previous_slide,
            previous_image_path=str(
                _project_dir() / "renders" / old_run / "screenshots" / "slide-01.png"
            ),
            edited_at="2026-01-01T09:00:00+00:00",
        )
    }
    _save(project)
    stamp = 1_700_000_000.0
    _set_mtime(_project_dir() / "renders" / old_run, stamp)
    _set_mtime(_project_dir() / "renders" / current_run, stamp + 30)

    data = client.get(
        f"/api/projects/{PROJECT_ID}/diff", params={"from_run": old_run, "to_run": current_run}
    ).json()

    assert data["available"] is True
    assert data["partial"] is True
    assert data["from"]["source"] == "history"
    assert data["from"]["partial"] is True
    changed = next(entry for entry in data["slides"] if entry["slide_id"] == "S01")
    assert changed["status"] == "changed"
    fields = {change["field"]: change for change in changed["changes"]}
    assert fields["title"]["before"] == "修改前标题"
    assert fields["title"]["after"] == "修改后标题"
    assert fields["bullets"]["before"] == ["旧要点"]
    assert fields["bullets"]["after"] == ["新要点"]
    unknown = [entry for entry in data["slides"] if entry["slide_id"] != "S01"]
    assert unknown and all(entry["status"] == "unknown" for entry in unknown)
    assert any("单页修改历史" in note for note in data["notes"])

    # Explicit history mode compares the stored previous version with the live deck.
    history = client.get(
        f"/api/projects/{PROJECT_ID}/diff",
        params={"from_run": "history", "to_run": current_run},
    ).json()
    assert history["from"]["source"] == "history"
    assert history["available"] is True
    assert history["slides"][0]["status"] == "changed"


def test_diff_falls_back_to_screenshot_metadata_without_snapshots(client):
    project = _demo_project()
    old_run = _make_run(pages=2, snapshot=None)
    current_run = _make_run(pages=3, snapshot=None)
    project.render = _receipt(current_run, pages=3)
    _save(project)
    stamp = 1_700_000_000.0
    _set_mtime(_project_dir() / "renders" / old_run, stamp)
    _set_mtime(_project_dir() / "renders" / current_run, stamp + 30)

    data = client.get(
        f"/api/projects/{PROJECT_ID}/diff", params={"from_run": old_run, "to_run": current_run}
    ).json()

    assert data["available"] is False
    assert data["from"]["source"] == "screenshots"
    assert data["screenshots"]["pages_changed"] is True
    assert data["screenshots"]["before"]["pages"] == 2
    assert data["screenshots"]["after"]["pages"] == 3
    assert data["slides"] and all(entry["status"] == "unknown" for entry in data["slides"])
    assert any("截图" in note for note in data["notes"])


def test_diff_and_renders_validate_inputs(client):
    project = _demo_project()
    run = _make_run(snapshot=None)
    project.render = _receipt(run)
    _save(project)
    web._record_snapshot(project)

    runs = client.get(f"/api/projects/{PROJECT_ID}/renders").json()["runs"]
    assert runs[0]["run_id"] == run
    assert runs[0]["has_snapshot"] is True

    assert client.get(
        f"/api/projects/{PROJECT_ID}/diff", params={"from_run": "../../evil"}
    ).status_code == 404
    assert client.get(
        f"/api/projects/{PROJECT_ID}/diff", params={"from_run": "a" * 16}
    ).status_code == 404
    assert client.get(
        f"/api/projects/{PROJECT_ID}/diff", params={"slide_id": "S1"}
    ).status_code == 404
    assert client.get("/api/projects/ffffffffffff/diff").status_code == 404


def test_web_slide_edit_persists_snapshot_and_diff_works(client, monkeypatch):
    monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
    monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))
    project = _demo_project()
    batch = uuid.uuid4().hex
    old_run = _make_run(run_id=batch)
    project.render = _receipt(old_run)
    _save(project)
    _set_mtime(_project_dir() / "renders" / old_run, time.time() - 100)

    url = f"/api/projects/{PROJECT_ID}"
    slide_url = f"{url}/slides/S01"
    detail = client.get(slide_url).raise_for_status().json()
    edit = {key: detail["slide"][key] for key in ("title", "key_message", "bullets", "speaker_notes")}
    edit.update(version=detail["version"], bullets=["修改后的要点一", "修改后的要点二"],
                speaker_notes="修改后的备注")
    response = client.put(slide_url, json=edit)
    assert response.status_code == 202

    deadline = time.monotonic() + 10
    status = None
    while time.monotonic() < deadline:
        status = client.get(url).json()
        if status["job"] and status["job"]["status"] in {"completed", "failed"}:
            break
        time.sleep(0.05)
    assert status and status["job"]["status"] == "completed", status and status["job"]

    saved = web._project(PROJECT_ID)
    new_dir = Path(saved.render.pptx_path).parent
    assert new_dir != _project_dir() / "renders" / old_run
    assert (new_dir / "deck-snapshot.json").is_file()

    diff = client.get(f"{url}/diff").json()
    assert diff["partial"] is True
    assert diff["from"]["source"] == "history"
    assert diff["to"]["source"] == "live"
    changed = next(entry for entry in diff["slides"] if entry["slide_id"] == "S01")
    assert changed["status"] == "changed"
    fields = {change["field"]: change for change in changed["changes"]}
    assert fields["speaker_notes"]["after"] == "修改后的备注"
    assert fields["bullets"]["after"] == ["修改后的要点一", "修改后的要点二"]
    assert any(event["kind"] == "slide_edited" for event in client.get(f"{url}/timeline").json()["events"])

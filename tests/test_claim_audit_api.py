import json

import pytest
from fastapi.testclient import TestClient

from paperstage.app import web
from paperstage.domain.models import ProjectStage, QAReport
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.renderer import FixedTemplateRenderer
from paperstage.workflow.approvals import EXPORT_GATE, default_gates


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _seed_project(project_id: str, *, offline: bool = True, bad_number: bool = False):
    directory = web.PROJECTS_ROOT / project_id
    directory.mkdir(parents=True, exist_ok=True)
    project = build_demo_project()
    deck = project.require_deck()
    slides = []
    for slide in deck.slides:
        text = "本文方法在测试集上准确率达到 99.9%。" if (bad_number and slide.slide_id == "S01") else "本研究围绕复杂任务的方法与验证展开。"
        slides.append(slide.model_copy(update={
            "key_message": text, "bullets": ["研究结论需要结合评估范围理解。"], "evidence_ids": ["EV-001", "EV-002", "EV-003"],
        }))
    project.deck = deck.model_copy(update={"slides": slides})
    project.stage = ProjectStage.RENDERED
    project.generation_phase = "preview"
    project.qa = QAReport()
    project.approvals = default_gates()
    (directory / "options.json").write_text(json.dumps({
        "offline": offline, "writer_workers": 1, "writer_mode": "unified",
    }), encoding="utf-8")
    project.render = FixedTemplateRenderer().render(project.deck, directory / "out")
    web._save(project_id, project)
    return project


def test_offline_audit_blocks_numeric_hallucination_and_recovers_after_rewrite(client):
    clean_id = "abcdef123401"
    bad_id = "abcdef123402"
    _seed_project(clean_id, offline=True, bad_number=False)
    _seed_project(bad_id, offline=True, bad_number=True)

    clean_url = f"/api/projects/{clean_id}"
    blocked = client.post(f"{clean_url}/approve-export")
    assert blocked.status_code == 428, blocked.text
    assert client.get(f"{clean_url}/claim-audit").json()["summary"]["complete"] is False
    clean_approve = client.post(f"{clean_url}/approve-export", json={"acknowledge_unverified": True})
    assert clean_approve.status_code == 200, clean_approve.text
    assert "未做语义核验" in web._project(clean_id).require_approval(EXPORT_GATE).note

    bad_url = f"/api/projects/{bad_id}"
    rejected = client.post(f"{bad_url}/approve-export")
    assert rejected.status_code == 400
    audit = client.get(f"{bad_url}/claim-audit").json()
    assert audit["summary"]["passed"] is False and audit["stale"] is False
    assert any(item["verdict"] == "contradicted" for item in audit["claims"])
    assert client.get(f"{bad_url}").json()["pptx_url"] is None
    assert client.get(f"{bad_url}/download").status_code == 403

    project = web._project(bad_id)
    slide = project.deck.slides[0].model_copy(update={"key_message": "本研究围绕复杂任务的方法与验证展开。"})
    slides = [slide if item.slide_id == "S01" else item for item in project.deck.slides]
    project.deck = project.deck.model_copy(update={"slides": slides})
    web._save(bad_id, project)

    rerun = client.post(f"{bad_url}/claim-audit").json()
    assert rerun["summary"]["passed"] is True
    assert client.post(f"{bad_url}/approve-export").status_code == 428
    assert client.post(f"{bad_url}/approve-export", json={"acknowledge_unverified": True}).status_code == 200


def test_online_audit_reruns_when_deck_hash_changes(client, monkeypatch):
    project_id = "abcdef123403"
    _seed_project(project_id, offline=False, bad_number=False)
    monkeypatch.setattr(web, "_model_configured", lambda: True)
    calls = []

    def fake_complete(system, user):
        payload = json.loads(user)
        calls.append(len(payload["claims"]))
        return json.dumps({"results": [
            {"claim_id": item["claim_id"], "verdict": "supported",
             "evidence_ids": item["allowed_evidence_ids"], "reason": "原文直接支持"}
            for item in payload["claims"]
        ]}, ensure_ascii=False)

    monkeypatch.setattr(web, "_claim_completer", lambda options: fake_complete)
    url = f"/api/projects/{project_id}"
    assert client.post(f"{url}/approve-export").status_code == 200
    assert calls

    project = web._project(project_id)
    changed = project.deck.slides[0].model_copy(update={"key_message": "修改后的方法仍适用于已评估的任务范围。"})
    project.deck = project.deck.model_copy(update={"slides": [changed, *project.deck.slides[1:]]})
    web._save(project_id, project)
    stale_before = client.get(f"{url}/claim-audit").json()["stale"]
    assert stale_before is True

    calls.clear()
    assert client.post(f"{url}/approve-export").status_code == 200
    assert calls
    assert client.get(f"{url}/claim-audit").json()["stale"] is False

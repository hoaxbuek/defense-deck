import json
import os
import re
import sqlite3
import time
from collections import Counter
from pathlib import Path
from io import BytesIO
from threading import Event, local

import pytest
from docx import Document
from fastapi.testclient import TestClient
from PIL import Image
from pptx import Presentation

from paperstage.app import web
from paperstage.domain.models import (
    ExaminerReport, IssueSeverity, ProjectStage, QACategory, QAIssue, QAReport, SlideLayout,
    VisualKind, VisualSpec,
)
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.renderer import FixedTemplateRenderer
from paperstage.rendering.qa import RenderQA
from paperstage.rendering.screenshots import PowerPointScreenshotExporter
from paperstage.workflow.approvals import EXPORT_GATE, OUTLINE_GATE, approve_gate, default_gates
from paperstage.workflow.jobs import JobManager


def _page_index(receipt, slide_id: str) -> int:
    """封面页固定插在第 0 页，Deck 单页要按 slide_id 定位渲染页序。"""
    return next(index for index, page in enumerate(receipt.slides) if page.slide_id == slide_id)


def _wait_for_job(client, url, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(url).json()
        if data["job"]["status"] in {"completed", "failed"}:
            return data
        time.sleep(0.1)
    raise AssertionError("等待任务结束超时")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


def _rehearsal_demo(offline=True, language="zh"):
    project_id = "aacdef123456"
    directory = web.PROJECTS_ROOT / project_id
    directory.mkdir()
    project = build_demo_project()
    project.output_language = project.require_deck().output_language = language
    evidence = project.require_evidence().get("EV-004")
    evidence.table_rows = [["方法", "通过率"], ["基线", "60%"], ["本文方法", "78.6%"]]
    project.examiner.questions[0] = project.examiner.questions[0].model_copy(update={
        "question": "What were the main experimental results?" if language == "en" else "你的主要实验结果是什么？",
        "related_slide_ids": ["S03"], "evidence_ids": ["EV-004"],
    })
    web._save(project_id, project)
    (directory / "options.json").write_text(json.dumps({"offline": offline}), encoding="utf-8")
    slide = f"/api/projects/{project_id}/slides/S03"
    return project_id, project, slide


def test_rehearsal_completes_three_rounds_with_evidence_and_resume(client):
    project_id, project, slide = _rehearsal_demo()
    url = f"{slide}/rehearsal"
    version = client.get(slide).raise_for_status().json()["version"]
    assert client.get(url).raise_for_status().json() == {"attempt": None, "version": version, "language": "zh"}
    start = client.post(url, json={"version": version}).raise_for_status().json()["attempt"]
    assert start["question"] == project.examiner.questions[0].question
    assert start["sources"] == [] and start["turns"] == []
    question = start["question"]
    submission = {"attempt_id": start["attempt_id"], "round": 1, "answer": "本方法达到 78.6%。"}
    assert client.post(f"{url}/answer", json={**submission, "answer": "  "}).status_code == 422
    assert client.post(f"{url}/answer", json={**submission, "round": 2}).status_code == 409

    first = client.post(f"{url}/answer", json=submission).raise_for_status().json()["attempt"]
    assert first["question"] != question
    assert first["turns"][0]["mode"] == "checklist"
    source, = first["sources"]
    assert source["evidence_id"] == "EV-004" and source["page"] == 31
    assert source["table_rows"][1] == ["基线", "60%"]
    assert client.get(url).raise_for_status().json()["attempt"] == first
    assert client.post(f"{url}/answer", json=submission).raise_for_status().json()["attempt"] == first
    assert client.post(f"{url}/answer", json={**submission, "answer": "另一份回答"}).status_code == 409
    assert client.post(url, json={"version": version}).raise_for_status().json()["attempt"] == first

    for round_number in (2, 3):
        final = client.post(f"{url}/answer", json={
            **submission, "round": round_number, "answer": "结论限于论文给出的实验条件。",
        }).raise_for_status().json()["attempt"]
    assert len(final["turns"]) == final["round_count"] == 3 and final["question"] is None
    assert len(final["practice"]) == 2
    assert final["practice"][0]["question"] == final["turns"][1]["question"]
    assert len({turn["question"] for turn in final["turns"]}) == 3
    assert web._project(project_id) == project
    restarted = client.post(url, json={
        "version": version, "replace_attempt_id": start["attempt_id"],
    }).raise_for_status().json()["attempt"]
    assert restarted["attempt_id"] != start["attempt_id"] and restarted["turns"] == []
    assert client.post(f"{url}/answer", json=submission).status_code == 409

    project.require_deck().slides[2].speaker_notes = "修改后的单页。"
    web._save(project_id, project)
    assert client.get(url).raise_for_status().json()["attempt"] is None
    assert client.post(url, json={"version": version}).status_code == 409


def test_english_rehearsal_without_usable_seed_or_evidence(client):
    project_id, project, slide = _rehearsal_demo()
    url = f"{slide}/rehearsal"
    version = client.get(slide).raise_for_status().json()["version"]
    original = client.post(url, json={"version": version}).raise_for_status().json()["attempt"]
    path = web._project_dir(project_id) / "rehearsal" / "S03.json"
    saved = path.read_bytes()

    deck = project.require_deck()
    project.output_language = deck.output_language = "en"
    deck.slides[2].evidence_ids = []
    deck.slides[2].visual = None
    web._save(project_id, project)
    status = client.get(url).raise_for_status().json()
    assert status["language"] == "en" and status["attempt"] is None
    attempt = client.post(url, json={"version": status["version"]}).raise_for_status().json()["attempt"]
    assert attempt["attempt_id"] != original["attempt_id"]
    assert attempt["language"] == "en"
    assert "main claim" in attempt["question"] and "Slide S03" in attempt["question"]
    result = client.post(f"{url}/answer", json={
        "attempt_id": attempt["attempt_id"], "round": 1, "answer": "My answer needs evidence.",
    }).raise_for_status().json()["attempt"]
    feedback = result["turns"][0]["feedback"]
    assert "no linked evidence" in feedback["observation"]
    assert "Which passage or table" in result["question"]
    assert result["sources"] == [] and path.read_bytes() == saved


@pytest.mark.parametrize("mixed", [False, True])
def test_english_rehearsal_keeps_model_and_fallback_in_english(client, monkeypatch, mixed):
    from paperstage.features.slide_review import rehearsal

    _, _, slide = _rehearsal_demo(offline=False, language="en")
    monkeypatch.setenv("LLM_MODEL", "fixture")
    monkeypatch.setenv("LLM_API_KEY", "test-only")
    prompts = []

    def complete(self, system, user):
        prompts.append(system)
        assert json.loads(user)["answer"] == "基线 60%，本文方法 78.6%。"
        return json.dumps({
            "observation": "You gave both results. 补充单位。" if mixed else "You gave both results.",
            "improvement": "Name the metric and its unit.",
            "follow_up": "Which metric did you measure?",
            "evidence_ids": ["EV-004"],
        }, ensure_ascii=False)

    monkeypatch.setattr(rehearsal.ChatClient, "complete", complete)
    url = f"{slide}/rehearsal"
    version = client.get(slide).raise_for_status().json()["version"]
    attempt = client.post(url, json={"version": version}).raise_for_status().json()["attempt"]
    assert attempt["question"] == "What were the main experimental results?"
    result = client.post(f"{url}/answer", json={
        "attempt_id": attempt["attempt_id"], "round": 1, "answer": "基线 60%，本文方法 78.6%。",
    }).raise_for_status().json()["attempt"]
    turn, = result["turns"]
    assert len(prompts) == 1 and "in English throughout" in prompts[0]
    assert turn["mode"] == ("checklist" if mixed else "model")
    assert turn["answer"] == "基线 60%，本文方法 78.6%。"
    assert turn["feedback"]["evidence_ids"] == ["EV-004"]
    assert not re.search(r"[\u3400-\u9fff]", " ".join(
        [turn["feedback"]["observation"], turn["feedback"]["improvement"], result["question"]],
    ))


@pytest.mark.parametrize("valid_citation", [True, False])
def test_rehearsal_model_uses_current_answer_and_checks_citation(client, monkeypatch, valid_citation):
    from paperstage.features.slide_review import rehearsal

    _, _, slide = _rehearsal_demo(offline=False)
    monkeypatch.setenv("LLM_MODEL", "fixture")
    monkeypatch.setenv("LLM_API_KEY", "test-only")
    calls = []

    def complete(self, system, user):
        prompt = json.loads(user)
        calls.append(prompt)
        return json.dumps({
            "observation": "给出了本文方法的结果。",
            "improvement": "同时报出基线的通过率。",
            "evidence_ids": ["EV-004" if valid_citation else "EV-999"],
            "follow_up": "你提到本文方法的结果是多少，它和基线相差多少？",
        })

    monkeypatch.setattr(rehearsal.ChatClient, "complete", complete)
    url = f"{slide}/rehearsal"
    version = client.get(slide).raise_for_status().json()["version"]
    attempt = client.post(url, json={"version": version}).raise_for_status().json()["attempt"]
    response = client.post(f"{url}/answer", json={
        "attempt_id": attempt["attempt_id"], "round": 1, "answer": "本文方法通过率是 78.6%。",
    }).raise_for_status().json()["attempt"]
    prompt, = calls
    assert prompt["answer"] == "本文方法通过率是 78.6%。"
    assert prompt["evidence"][0]["table_rows"][-1] == ["本文方法", "78.6%"]
    assert response["turns"][0]["mode"] == ("model" if valid_citation else "checklist")
    assert "EV-999" not in json.dumps(response)


def test_rehearsal_uses_model_for_translated_project_even_if_options_offline(client, monkeypatch):
    from paperstage.features.slide_review import rehearsal

    project_id, project, slide = _rehearsal_demo(offline=True)
    assert project.translate_for_output is False
    project.translate_for_output = True
    web._save(project_id, project)
    monkeypatch.setenv("LLM_MODEL", "fixture")
    monkeypatch.setenv("LLM_API_KEY", "test-only")
    calls = []

    def complete(self, system, user):
        calls.append(json.loads(user))
        return json.dumps({
            "observation": "给出了本文方法的结果。",
            "improvement": "同时报出基线的通过率。",
            "evidence_ids": ["EV-004"],
            "follow_up": "本文方法的结果和基线相差多少？",
        }, ensure_ascii=False)

    monkeypatch.setattr(rehearsal.ChatClient, "complete", complete)
    url = f"{slide}/rehearsal"
    version = client.get(slide).raise_for_status().json()["version"]
    attempt = client.post(url, json={"version": version}).raise_for_status().json()["attempt"]
    response = client.post(f"{url}/answer", json={
        "attempt_id": attempt["attempt_id"], "round": 1, "answer": "本文方法通过率是 78.6%。",
    }).raise_for_status().json()["attempt"]
    assert len(calls) == 1
    assert response["turns"][0]["mode"] == "model"


def _mixed_outline_project(client):
    document = Document()
    document.core_properties.title = "Research on Task Scheduling"
    for heading, text in [
        ("1 Introduction", "Existing schedulers can be sensitive to workload composition in real applications."),
        ("2 Methods", "The proposed scheduler groups jobs by their resource requirements and assigned deadlines."),
        ("3 Results", "The experimental comparison evaluates completion times across several synthetic scheduling workloads."),
        ("研究背景", "任务调度需要在资源约束下分配任务。"),
        ("方法", "本文按任务特征分组并完成调度。"),
        ("结论", "实验结论适用于本文使用的工作负载。"),
    ]:
        document.add_heading(heading, level=1)
        document.add_paragraph(text)
    source = BytesIO()
    document.save(source)
    response = client.post(
        "/api/projects", files={"paper": ("mixed.docx", source.getvalue(),
                                         "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        data={"offline": "true"},
    )
    project_id = response.raise_for_status().json()["project_id"]
    url = f"/api/projects/{project_id}"
    status = _wait_for_job(client, url)
    assert status["job"]["status"] == "completed", status["job"]
    return project_id, url, status


@pytest.mark.parametrize("target", ["en", "zh"])
def test_pending_outline_switches_language_and_reuses_evidence(client, monkeypatch, target):
    project_id, url, original = _mixed_outline_project(client)
    previous = web._project(project_id)
    assert original["outline_language"]["editable"]
    assert original["outline_language"]["local_evidence"][target] > 0

    def reject_extraction(*args, **kwargs):
        pytest.fail("切换 PPT 语言不应重新抽取论文")

    monkeypatch.setattr(web.LocalPaperExtractor, "extract", reject_extraction)
    route = f"{url}/outline/language"
    if previous.output_language == target:
        other_language = "zh" if target == "en" else "en"
        client.post(route, json={"language": other_language, "version": original["outline_version"]}).raise_for_status()
        original = _wait_for_job(client, url)
        assert original["job"]["status"] == "completed"
        previous = web._project(project_id)
    original_version = original["outline_version"]
    payload = {"language": target, "version": original_version}
    assert client.post(route, json=payload).raise_for_status().status_code == 202
    updated = _wait_for_job(client, url)
    assert updated["job"]["status"] == "completed", updated["job"]
    assert updated["output_language"] == target
    assert updated["outline_version"] != original_version
    assert updated["gates"]["outline"] == "pending"
    project = web._project(project_id)
    assert project.paper == previous.paper and project.evidence == previous.evidence
    for slide in project.require_outline().slides:
        assert bool(re.search(r"[\u3400-\u9fff]", slide.title)) == (target == "zh")
        assert bool(re.search(r"[\u3400-\u9fff]", slide.key_message)) == (target == "zh")
    assert client.post(f"{url}/approve-outline", json={"version": original_version}).status_code == 409
    client.post(f"{url}/approve-outline", json={"version": updated["outline_version"]}).raise_for_status()
    assert client.get(url).raise_for_status().json()["outline_language"]["editable"] is False
    assert client.post(route, json={"language": previous.output_language,
                                   "version": updated["outline_version"]}).status_code == 409

    monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
    monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))
    client.post(f"{url}/generate").raise_for_status()
    deck_status = _wait_for_job(client, url)
    assert deck_status["job"]["status"] == "completed", deck_status["job"]
    assert deck_status["qa"]["passed"], deck_status["qa"]
    client.post(f"{url}/approve-export", json={"acknowledge_unverified": True}).raise_for_status()
    presentation = Presentation(BytesIO(client.get(f"{url}/download").raise_for_status().content))
    assert presentation.core_properties.language == target
    for slide in presentation.slides:
        texts = [shape.text for shape in slide.shapes if shape.has_text_frame]
        texts.append(slide.notes_slide.notes_text_frame.text)
        assert bool(re.search(r"[\u3400-\u9fff]", " ".join(texts))) == (target == "zh")


def test_failed_language_switch_keeps_current_outline(client, monkeypatch):
    project_id, url, pending = _mixed_outline_project(client)
    previous = web._project(project_id)
    target = "zh" if previous.output_language == "en" else "en"

    class FailingDirector:
        def plan(self, *args):
            raise RuntimeError("模拟写稿失败")

    monkeypatch.setattr(web, "build_director", lambda **kwargs: FailingDirector())
    client.post(f"{url}/outline/language", json={
        "language": target, "version": pending["outline_version"],
    }).raise_for_status()
    failed = _wait_for_job(client, url)
    assert failed["job"]["status"] == "failed"
    assert failed["outline_version"] == pending["outline_version"]
    assert web._project(project_id) == previous
    client.post(f"{url}/approve-outline", json={"version": pending["outline_version"]}).raise_for_status()


def test_cross_language_switch_asks_for_explicit_online_use_in_offline_project(client, monkeypatch):
    project_id, url, _ = _mixed_outline_project(client)
    project = web._project(project_id)
    original_evidence = project.require_evidence()
    chinese_only = web.evidence_in_language(original_evidence, "zh")
    project.evidence = original_evidence.model_copy(update={"items": chinese_only})
    project.output_language = "zh"
    options = web._options(project_id)
    project.outline = web._plan_outline(project.require_evidence(), options, "zh", offline=True)
    web._save(project_id, project)
    status = client.get(url).raise_for_status().json()
    request = {"language": "en", "version": status["outline_version"]}
    monkeypatch.setenv("LLM_MODEL", "fixture")
    monkeypatch.setenv("LLM_API_KEY", "test-only")
    assert client.post(f"{url}/outline/language", json=request).status_code == 422
    calls = []

    class EnglishDirector:
        def plan(self, evidence, audience, duration):
            calls.append((evidence, audience))
            slides = [slide.model_copy(update={
                "title": f"Slide {index}", "key_message": "Report the supported findings.",
                "objective": "Explain the evidence.",
            }) for index, slide in enumerate(project.require_outline().slides, start=1)]
            return project.require_outline().model_copy(update={"slides": slides, "audience": audience})

    def build(*, offline, language, style="academic", focus_prompt=None):
        assert not offline and language == "en"
        return EnglishDirector()

    monkeypatch.setattr(web, "build_director", build)
    client.post(f"{url}/outline/language", json={**request, "use_online_model": True}).raise_for_status()
    changed = _wait_for_job(client, url)
    assert changed["job"]["status"] == "completed", changed["job"]
    assert changed["output_language"] == "en"
    assert calls == [(project.require_evidence(), "Defense committee")]
    assert web._project(project_id).translate_for_output
    assert web._project(project_id).require_evidence() == project.require_evidence()


@pytest.mark.parametrize(("suffix", "writer_mode"), [
    ("docx", "specialist"), ("docx", "unified"), ("pdf", "specialist"),
])
def test_english_paper_exports_english_slides_and_notes(monkeypatch, client, suffix, writer_mode):
    from paperstage.features.outline.paper import LocalPaperExtractor

    powerpoint = os.getenv("PAPERSTAGE_ACCEPTANCE_POWERPOINT") == "1"
    if not powerpoint:
        monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
        monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))
    sections = [
        ("1 Introduction", "Existing classifiers require many examples and struggle with rare categories."),
        ("2 Method", "We train a compact classifier with a weighted loss and evaluate it against a baseline."),
        ("3 Results", "On the held-out benchmark the proposed method achieved 94% accuracy while the baseline achieved 91%."),
        ("4 Limitations", "The evaluation covers a single benchmark and does not establish performance on other datasets."),
    ]
    title = "An Evaluation of Compact Classifiers"
    if suffix == "docx":
        document = Document()
        document.core_properties.title = title
        document.add_heading("摘要", level=1)
        document.add_paragraph("本段中文摘要介绍研究背景以及实验方法，并描述公开数据集上的主要结果。")
        for heading, paragraph in sections:
            document.add_heading(heading, level=1)
            document.add_paragraph(paragraph)
        table = document.add_table(rows=3, cols=2)
        for row, columns in zip(table.rows, [("Method", "Accuracy (%)"), ("Baseline", "91"), ("Proposed", "94")]):
            for cell, text in zip(row.cells, columns):
                cell.text = text
        document.add_heading("References", level=1)
        document.add_paragraph("Reference material.")
        upload = BytesIO()
        document.save(upload)
        content = upload.getvalue()
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    else:
        import pymupdf

        with pymupdf.open() as document:
            document.set_metadata({"title": title})
            page = document.new_page()
            for number, (heading, paragraph) in enumerate(sections):
                page.insert_text((50, 65 + number * 90), heading, fontsize=13)
                page.insert_textbox((50, 85 + number * 90, 540, 125 + number * 90), paragraph)
            content = document.tobytes()
        mime = "application/pdf"

    response = client.post("/api/projects", files={"paper": (f"paper.{suffix}", content, mime)},
                           data={"offline": "true", "writer_mode": writer_mode, "revision_rounds": "1"})
    project_id = response.raise_for_status().json()["project_id"]
    url = "/api/projects/" + project_id
    outline = _wait_for_job(client, url)
    assert outline["job"]["status"] == "completed", outline["job"]
    assert outline["output_language"] == "en"
    assert outline["outline"][0]["title"] == "Background and Problem"
    index = LocalPaperExtractor().extract(web._project_dir(project_id) / f"paper.{suffix}")
    assert index.paper.language == "en"

    client.post(f"{url}/approve-outline").raise_for_status()
    client.post(f"{url}/generate").raise_for_status()
    generated = _wait_for_job(client, url, timeout=25 if powerpoint else 8)
    assert generated["job"]["status"] == "completed", generated["job"]
    assert generated["qa"]["passed"], generated["qa"]
    if powerpoint:
        assert len(generated["screenshots"]) == len(generated["pages"])
    client.post(f"{url}/approve-export", json={"acknowledge_unverified": True}).raise_for_status()
    presentation = Presentation(BytesIO(client.get(f"{url}/download").raise_for_status().content))
    assert presentation.core_properties.language == "en"
    for slide in presentation.slides:
        texts = [shape.text for shape in slide.shapes if shape.has_text_frame]
        texts.append(slide.notes_slide.notes_text_frame.text)
        assert any("Paper defense" in text for text in texts)
        assert not re.search(r"[\u3400-\u9fff]", " ".join(texts)), texts
    project = web._project(project_id)
    assert project.deck.output_language == "en"
    assert all(not re.search(r"[\u3400-\u9fff]", question.question) for question in project.examiner.questions)
    if suffix == "docx" and writer_mode == "specialist":
        result_slides = [slide for slide in project.deck.slides if slide.visual and slide.visual.result_table]
        assert result_slides
        result = result_slides[0]
        assert "94%" in result.key_message and "91%" in result.key_message
        assert "Source: Table" in result.speaker_notes
        assert result.visual.chart.title == "Accuracy (%) comparison"
        assert any(shape.has_chart for slide in presentation.slides for shape in slide.shapes)
        practice_url = f"{url}/slides/{result.slide_id}/rehearsal"
        ready = client.get(practice_url).raise_for_status().json()
        practice = client.post(practice_url, json={"version": ready["version"]}).raise_for_status().json()["attempt"]
        assert practice["language"] == "en"
        for number, answer in enumerate([
            "The proposed model reached 94% accuracy against the 91% baseline.",
            "Both values refer to accuracy. The difference is 3 percentage points.",
            "The evidence covers the held-out benchmark. Another dataset would test generalization.",
        ], start=1):
            practice = client.post(f"{practice_url}/answer", json={
                "attempt_id": practice["attempt_id"], "round": number, "answer": answer,
            }).raise_for_status().json()["attempt"]
        assert practice["question"] is None and len(practice["turns"]) == 3
        assert len(practice["practice"]) == 2
        for turn in practice["turns"]:
            assert turn["mode"] == "checklist"
            language_sample = [turn["question"], turn["feedback"]["observation"], turn["feedback"]["improvement"]]
            assert not re.search(r"[\u3400-\u9fff]", " ".join(language_sample))
        assert not re.search(r"[\u3400-\u9fff]", json.dumps(practice["practice"], ensure_ascii=False))
        assert practice["sources"][0]["table_rows"][-1] == ["Proposed", "94"]
        assert client.get(practice_url).raise_for_status().json()["attempt"] == practice


@pytest.mark.parametrize("dense", [False, True], ids=["chart", "dense-table"])
def test_upload_to_approved_editable_pptx(monkeypatch, client, dense):
    powerpoint = os.getenv("PAPERSTAGE_ACCEPTANCE_POWERPOINT") == "1"
    if not powerpoint:
        monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
        monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))
    document = Document()
    document.core_properties.title = "分工协作的复盘研究"
    for title, paragraph in [
        ("1 研究背景", "任务规模增长后，需要分解写作和审核职责。"),
        ("3 方法", "本文采用主管、执行、审核三层结构。"),
        ("5 实验结果", "实验使用同一测试集评估两种方法。"),
        ("6 局限与结论", "实验样本范围有限，后续需要补充真实环境验证。"),
    ]:
        document.add_heading(title, level=1)
        document.add_paragraph(paragraph)
    rows = [["方法", "召回率 (%)"], ["基线", "90"], ["本文方法", "93"]]
    if dense:
        rows = [["方法", *(f"指标 {col}" for col in range(1, 13))]]
        rows.extend([f"方法 {row}", *(str(row * 100 + col) for col in range(1, 13))] for row in range(1, 20))
    table = document.add_table(rows=len(rows), cols=len(rows[0]))
    for row, values in zip(table.rows, rows):
        for cell, value in zip(row.cells, values):
            cell.text = value
    upload = BytesIO()
    document.save(upload)
    response = client.post(
        "/api/projects",
        files={"paper": ("paper.docx", upload.getvalue(),
                         "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
        data={"offline": "true", "writer_mode": "specialist"},
    )
    url = "/api/projects/" + response.raise_for_status().json()["project_id"]
    outline = _wait_for_job(client, url)
    assert outline["job"]["status"] == "completed", outline["job"]
    assert client.post(f"{url}/generate").status_code == 400
    client.post(f"{url}/approve-outline").raise_for_status()
    client.post(f"{url}/generate").raise_for_status()
    generated = _wait_for_job(client, url, timeout=40 if powerpoint else 8)
    assert generated["job"]["status"] == "completed", generated["job"]
    assert generated["qa"]["passed"], generated["qa"]
    assert generated["examiner_count"] > 0
    if powerpoint:
        assert len(generated["screenshots"]) == len(generated["pages"])
        preview = client.get(generated["preview_url"]).raise_for_status()
        with Image.open(BytesIO(preview.content)) as image:
            assert image.width > 640 and image.height > 360

    result = next(page for page in generated["slides"] if page["title"] == "实验结果")
    reviewed = client.get(f"{url}/slides/{result['slide_id']}").raise_for_status().json()
    assert any(source["table_rows"] == rows for source in reviewed["evidence"])
    assert client.get(f"{url}/download").status_code == 403
    client.post(f"{url}/approve-export", json={"acknowledge_unverified": True}).raise_for_status()
    output = client.get(f"{url}/download").raise_for_status()
    presentation = Presentation(BytesIO(output.content))
    assert len(presentation.slides) == len(generated["pages"])
    if not dense:
        assert "90% 和 93%" in reviewed["slide"]["key_message"]
        facts = [fact for source in reviewed["evidence"] for fact in source["result_facts"]]
        assert [(fact["display_value"], fact["row"], fact["column"]) for fact in facts] == [("90%", 2, 2), ("93%", 3, 2)]
        comparison, *bullets = reviewed["result_links"]
        assert comparison["text"] == reviewed["slide"]["key_message"]
        assert [link["fact_ids"] for link in [comparison, *bullets]] == [
            [fact["fact_id"] for fact in facts], [facts[0]["fact_id"]], [facts[1]["fact_id"]],
        ]
        assert all(link["evidence_id"] == comparison["evidence_id"] for link in bullets)
        charts = [shape.chart for shape in presentation.slides[result["number"] - 1].shapes if shape.has_chart]
        assert len(charts) == 1
        assert tuple(charts[0].series[0].values) == (90, 93)
        return

    pages = reviewed["render_pages"]
    assert reviewed["result_links"] == []
    assert len(pages) == result["parts"] == 4
    seen = set()
    for page in pages:
        table = next(shape.table for shape in presentation.slides[page["number"] - 1].shapes if shape.has_table)
        row_indices = page["table_source"]["row_indices"]
        column_indices = page["table_source"]["column_indices"]
        assert row_indices[0] == column_indices[0] == 1
        assert len(row_indices) < 20 and len(column_indices) < 13
        assert table.cell(0, 0).text_frame.paragraphs[0].font.size.pt == 14
        for i, row_index in enumerate(row_indices):
            for j, col_index in enumerate(column_indices):
                assert table.cell(i, j).text == rows[row_index - 1][col_index - 1]
                seen.add((row_index, col_index))
    assert len(seen) == 20 * 13


def test_web_outline_and_approval(tmp_path, monkeypatch, client) -> None:
    monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
    monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))

    source = tmp_path / "paper.docx"
    document = Document()
    document.core_properties.title = "Web 测试论文"
    document.add_heading("1 研究背景", level=1)
    document.add_paragraph("复杂任务需要多 Agent 协作，单 Agent 容易出现上下文拥挤。")
    document.add_heading("3 方法", level=1)
    document.add_paragraph("本文采用主管、执行、审核三层结构。")
    document.add_heading("5 实验结果", level=1)
    document.add_paragraph("实验结果表明，方法相比基线提升了 18.6%。")
    table = document.add_table(rows=3, cols=2)
    for row, values in zip(table.rows, (("方法", "召回率 (%)"), ("基线", "90"), ("本文方法", "92"))):
        for cell, value in zip(row.cells, values):
            cell.text = value
    document.save(source)

    with source.open("rb") as handle:
        response = client.post(
            "/api/projects",
            files={"paper": ("paper.docx", handle, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={
                "audience": "答辩委员会",
                "duration_seconds": "900",
                "writer_mode": "specialist",
                "writer_workers": "2",
                "table_ocr": "false",
                "offline": "true",
            },
        )
    assert response.status_code == 200
    project_id = response.json()["project_id"]

    data = _wait_for_job(client, f"/api/projects/{project_id}")
    assert data["job"]["status"] == "completed"
    assert data["job"]["phase"] == "outline"
    assert data["stage"] == "outline_ready"
    assert data["gates"]["outline"] == "pending"
    assert len(data["outline"]) >= 6

    approved = client.post(f"/api/projects/{project_id}/approve-outline")
    assert approved.status_code == 200
    refreshed = client.get(f"/api/projects/{project_id}").json()
    assert refreshed["gates"]["outline"] == "approved"

    url = f"/api/projects/{project_id}"
    background_title = refreshed["outline"][0]["title"]
    build_writer = web.build_slide_writer
    role_calls = Counter()
    failure = {"role": "table"}

    def writer_with_failure(**kwargs):
        writer = build_writer(**kwargs)
        plan_text = writer.text_agent.plan
        plan_table = writer.table_agent.plan

        def text(outline, slide, *args):
            role_calls[slide.title, "text"] += 1
            if slide.title == "实验结果" and failure["role"] == "text":
                raise TimeoutError("写作超时")
            return plan_text(outline, slide, *args)

        def table(slide, evidence):
            role_calls[slide.title, "table"] += 1
            if slide.title == "实验结果" and failure["role"] == "table":
                raise TimeoutError("识别超时")
            return plan_table(slide, evidence)

        writer.text_agent.plan = text
        writer.table_agent.plan = table
        return writer

    monkeypatch.setattr(web, "build_slide_writer", writer_with_failure)
    assert client.post(f"{url}/generate").status_code == 200
    failed = _wait_for_job(client, url)
    assert failed["job"]["status"] == "failed"
    assert "table Agent" in failed["job"]["error"]
    assert failed["can_resume_writing"]
    assert role_calls[background_title, "text"] == 1
    assert role_calls["实验结果", "text"] == 0

    failure["role"] = "text"
    assert client.post(f"{url}/generate").status_code == 200
    failed = _wait_for_job(client, url)
    assert failed["job"]["status"] == "failed"
    assert "text Agent" in failed["job"]["error"]
    assert failed["can_resume_writing"]
    assert role_calls["实验结果", "table"] == 2

    failure["role"] = None

    def fail_save(project_id, project):
        raise OSError("模拟成稿保存失败")

    with monkeypatch.context() as patch:
        patch.setattr(web, "_save", fail_save)
        assert client.post(f"{url}/generate").status_code == 200
        failed = _wait_for_job(client, url)
        assert failed["job"]["status"] == "failed"
        assert "模拟成稿保存失败" in failed["job"]["error"]
        assert failed["can_resume_writing"]
    completed_calls = role_calls.copy()
    assert client.post(f"{url}/generate").status_code == 200
    generated = _wait_for_job(client, url)
    assert generated["job"]["status"] == "completed", generated["job"]
    metrics = generated["job"]["metrics"]
    assert set(metrics["phase_ms"]) >= {"write", "examine", "render", "qa", "preview"}
    assert metrics["agents"]["examiner"]["calls"] == 1
    assert metrics["models"] == []
    assert role_calls == completed_calls
    assert not generated["can_resume_writing"]
    assert role_calls[background_title, "text"] == 1
    assert role_calls["实验结果", "table"] == 2
    assert role_calls["实验结果", "text"] == 2
    slide_id = next(slide["slide_id"] for slide in generated["slides"] if slide["title"] == "实验结果")
    reviewed = client.get(f"{url}/slides/{slide_id}").json()
    assert "90% 和 92%" in reviewed["slide"]["key_message"]
    source = next(item for item in reviewed["evidence"] if item["result_facts"])
    assert source["figure_label"] == "表 1"
    assert source["result_facts"][1]["display_value"] == "92%"
    assert source["table_rows"][2][1] == "92"
    project = web._project(project_id)
    presentation = Presentation(project.render.pptx_path)
    index = _page_index(project.render, slide_id)
    chart = next(shape.chart for shape in presentation.slides[index].shapes if shape.has_chart)
    assert tuple(chart.series[0].values) == (90, 92)


def test_generation_resumes_each_saved_stage_after_restart(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
    project_id = "123456789abe"
    project_dir = tmp_path / project_id
    project_dir.mkdir()
    sample = build_demo_project()
    project = web.DeckProject(paper=sample.paper, stage=ProjectStage.OUTLINE_READY,
                              evidence=sample.evidence, outline=sample.outline, approvals=default_gates())
    web._save(project_id, approve_gate(project, OUTLINE_GATE, "tester"))
    (project_dir / "options.json").write_text(
        json.dumps({"offline": True, "writer_workers": 2, "writer_mode": "specialist", "revision_rounds": 1}),
        encoding="utf-8",
    )

    calls = Counter()
    failure = None

    def visit(phase):
        calls[phase] += 1
        if failure == phase:
            raise TimeoutError(f"模拟 {phase} 失败")

    build_writer = web.build_slide_writer
    render = FixedTemplateRenderer.render
    revise = web.RevisionLoop.run
    preview = web._make_contact_sheet

    def build(**kwargs):
        visit("write")
        return build_writer(**kwargs)

    class Examiner:
        def examine(self, deck, evidence):
            visit("examine")
            return ExaminerReport()

    class Reviewer:
        def review(self, deck, receipt):
            visit("qa")
            return QAReport()

    def screenshot(self, deck, output_dir):
        visit("render")
        receipt = render(self, deck, output_dir)
        path = Path(receipt.pptx_path).with_name("slide-01.png")
        Image.new("RGB", (32, 18)).save(path)
        receipt.slides[0].image_path = str(path)
        return receipt

    def revision_loop(self, *args, **kwargs):
        visit("revise")
        return revise(self, *args, **kwargs)

    def contact_sheet(project):
        visit("preview")
        return preview(project)

    monkeypatch.setattr(web, "build_slide_writer", build)
    monkeypatch.setattr(web, "build_examiner", lambda **kwargs: Examiner())
    monkeypatch.setattr(web, "RenderQA", Reviewer)
    monkeypatch.setattr(FixedTemplateRenderer, "render", screenshot)
    monkeypatch.setattr(web.RevisionLoop, "run", revision_loop)
    monkeypatch.setattr(web, "_make_contact_sheet", contact_sheet)
    url = f"/api/projects/{project_id}"
    phases = ("examine", "render", "qa", "revise", "preview")
    for index, failure in enumerate(phases):
        with TestClient(web.app) as client:
            if index:
                restarted = client.get(url).json()
                assert restarted["job"]["status"] == "failed"
                assert restarted["resume_phase"] == phases[index - 1]
            assert client.post(f"{url}/generate").status_code == 200
            state = _wait_for_job(client, url)
            assert state["job"]["status"] == "failed", state["job"]
            assert state["resume_phase"] == failure
            assert calls == {"write": 1, **dict.fromkeys(phases[:index], 2), failure: 1}
            assert state["pptx_url"] is None
            expected = 200 if failure == "preview" else 409
            assert client.post(f"{url}/approve-export", json={"acknowledge_unverified": True}).status_code == expected

    saved_pptx = web._project(project_id).require_render().pptx_path
    failure = None
    with TestClient(web.app) as client:
        assert client.post(f"{url}/generate").status_code == 200
        state = _wait_for_job(client, url)
        assert state["job"]["status"] == "completed", state["job"]
        assert state["resume_phase"] is None
        assert calls == {"write": 1, **dict.fromkeys(phases, 2)}
        assert web._project(project_id).require_render().pptx_path == saved_pptx
        assert client.get(state["preview_url"]).status_code == 200
        assert state["gates"]["export"] == "approved"
        assert client.get(f"{url}/download").status_code == 200


def test_queue_retries_transient_claim_and_finish_errors(tmp_path, monkeypatch):
    jobs = JobManager(tmp_path / "jobs.sqlite3")
    jobs.start("demo", "generate")
    progress = local()
    original_claim = jobs._claim
    original_db = jobs._db
    failures = Counter(claim=1, finish=4)
    executions = []

    def claim():
        if failures["claim"]:
            failures["claim"] -= 1
            raise sqlite3.OperationalError("temporary claim failure")
        return original_claim()

    def db():
        if getattr(progress, "handled", False) and failures["finish"]:
            failures["finish"] -= 1
            raise sqlite3.OperationalError("temporary finish failure")
        return original_db()

    def handle(job, payload):
        executions.append(job.job_id)
        progress.handled = True

    monkeypatch.setattr(jobs, "_claim", claim)
    monkeypatch.setattr(jobs, "_db", db)
    with jobs.workers(handle, 1):
        deadline = time.monotonic() + 8
        while jobs.get("demo").status != "completed" and time.monotonic() < deadline:
            time.sleep(0.05)
        assert jobs.get("demo").status == "completed"
        assert executions == [jobs.get("demo").job_id]
        assert not any(failures.values())


def test_queue_recovers_jobs_and_runs_different_projects_in_parallel(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setenv("PAPERSTAGE_WEB_WORKERS", "2")
    monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
    queue = web.JobManager(tmp_path / "jobs.sqlite3")
    committed, interrupted, waiting, later = ["123456789ab1", "123456789ab2", "123456789ab3", "123456789ab4"]
    jobs = {}
    for project_id in (committed, interrupted, waiting, later):
        path = tmp_path / project_id
        path.mkdir()
        (path / "options.json").write_text(
            '{"offline":true,"writer_workers":1,"writer_mode":"unified"}', encoding="utf-8",
        )
        sample = build_demo_project()
        sample.approvals = default_gates()
        project = approve_gate(sample, OUTLINE_GATE, "tester")
        if project_id != later:
            jobs[project_id] = queue.start(project_id, "generate")
        if project_id == committed:
            project.stage = ProjectStage.RENDERED
            project.last_web_job_id = jobs[project_id].job_id
        elif project_id == interrupted:
            project.stage = ProjectStage.DECK_READY
            project.generation_phase = "examine"
            project.examiner = None
        else:
            project.stage = ProjectStage.OUTLINE_READY
            project.deck = None
        web._save(project_id, project)

    # Model a process dying after claiming two jobs, one just after its final save.
    assert [queue._claim()[0].project_id for _ in range(2)] == [committed, interrupted]
    generate = web._generate_job
    entered = {project_id: Event() for project_id in (interrupted, waiting)}
    release = Event()

    def held_generate(project_id, options, job_id):
        if project_id in entered:
            entered[project_id].set()
            if not release.wait(8):
                raise TimeoutError("等待测试释放工作线程超时")
        generate(project_id, options, job_id)

    writer_builds = []
    build_writer = web.build_slide_writer

    def build(**kwargs):
        writer_builds.append(kwargs)
        return build_writer(**kwargs)

    monkeypatch.setattr(web, "_generate_job", held_generate)
    monkeypatch.setattr(web, "build_slide_writer", build)
    with TestClient(web.app) as client:
        try:
            assert all(event.wait(4) for event in entered.values())
            for project_id in entered:
                url = f"/api/projects/{project_id}"
                assert client.get(url).json()["job"]["status"] == "running"
                assert client.post(f"{url}/generate").status_code == 409
            later_url = f"/api/projects/{later}"
            assert client.post(f"{later_url}/generate").status_code == 200
            assert client.get(later_url).json()["job"]["status"] == "queued"
        finally:
            release.set()
        for project_id, job in jobs.items():
            result = _wait_for_job(client, f"/api/projects/{project_id}")["job"]
            assert result["status"] == "completed", result
            assert result["job_id"] == job.job_id
        assert _wait_for_job(client, later_url)["job"]["status"] == "completed"
    assert len(writer_builds) == 2
    with TestClient(web.app) as client:
        for project_id in jobs:
            assert client.get(f"/api/projects/{project_id}").json()["job"]["status"] == "completed"


def test_only_one_server_owns_the_queue(client) -> None:
    with pytest.raises(TimeoutError, match="jobs.sqlite3.lock"):
        with TestClient(web.app):
            pytest.fail("第二个服务不应接管同一队列")
    assert client.get("/api/health").status_code == 200


def test_download_requires_approval_for_each_render(tmp_path, monkeypatch, client) -> None:
    project_id = "123456789abc"
    project_dir = tmp_path / project_id
    project = build_demo_project()
    project.approvals = default_gates()
    project = approve_gate(project, OUTLINE_GATE, "tester")
    project.stage = ProjectStage.RENDERED
    project.render = FixedTemplateRenderer().render(project.require_deck(), project_dir / "out")
    screenshot = project_dir / "out" / "slide-02.png"
    Image.new("RGB", (20, 20)).save(screenshot)
    project.render.slides[1].image_path = str(screenshot)
    project.render.slides[2].image_path = str(project_dir / "out" / "missing.png")
    project.qa = QAReport(issues=[
        QAIssue(
            issue_id="QA-001",
            category=QACategory.RENDER,
            severity=IssueSeverity.ERROR,
            message="截图检查失败",
        )
    ])
    web._save(project_id, project)
    Image.new("RGB", (20, 20)).save(project_dir / "contact-sheet.png")
    (project_dir / "options.json").write_text(
        json.dumps({"offline": True, "writer_workers": 1, "writer_mode": "unified"}),
        encoding="utf-8",
    )

    url = f"/api/projects/{project_id}"
    initial = client.get(url).json()
    assert initial["has_pptx"]
    assert initial["pptx_url"] is None
    assert initial["slides"][0]["screenshot_url"] is None
    assert initial["slides"][1]["number"] == 2
    assert initial["screenshots"] == [initial["slides"][1]["screenshot_url"]]
    assert initial["slides"][2]["screenshot_url"] is None
    assert client.get(initial["screenshots"][0]).status_code == 200
    assert client.get(f"{url}/screenshots/2").status_code == 404
    assert client.get(initial["preview_url"]).status_code == 200
    assert client.get(f"{url}/download").status_code == 403
    assert client.post(f"{url}/approve-export").status_code == 400

    project.qa = QAReport()
    web._save(project_id, project)
    assert client.get(f"{url}/download").status_code == 403
    assert client.get(url).json()["resume_phase"] == "rerender"
    assert client.post(f"{url}/approve-export").status_code == 409
    Image.new("RGB", (20, 20)).save(Path(project.render.slides[2].image_path))
    assert client.post(f"{url}/approve-export", json={"acknowledge_unverified": True}).status_code == 200
    download_url = client.get(url).json()["pptx_url"]
    assert download_url == f"{url}/download"
    assert client.get(download_url).status_code == 200
    screenshot.unlink()
    assert client.get(download_url).status_code == 403
    Image.new("RGB", (20, 20)).save(screenshot)
    original_path = project.render.pptx_path

    class PassingReviewer:
        def review(self, deck, receipt):
            return QAReport()

    allow_generation = Event()
    generate_job = web._generate_job

    def wait_then_generate(project_id, options, job_id):
        assert allow_generation.wait(8)
        generate_job(project_id, options, job_id)

    monkeypatch.setattr(web, "_generate_job", wait_then_generate)
    monkeypatch.setattr(web, "RenderQA", PassingReviewer)
    monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
    assert client.post(f"{url}/generate").status_code == 200
    try:
        assert client.get(url).json()["pptx_url"] is None
        assert client.get(download_url).status_code == 409
        assert client.post(f"{url}/approve-export").status_code == 409
    finally:
        allow_generation.set()

    rendered = _wait_for_job(client, url)
    assert rendered["job"]["status"] == "completed", rendered["job"]
    assert rendered["gates"] == {"outline": "approved", "export": "pending"}
    assert rendered["pptx_url"] is None
    assert rendered["preview_url"] is None
    assert web._project(project_id).render.pptx_path != original_path
    assert client.get(download_url).status_code == 403
    assert client.post(f"{url}/approve-export", json={"acknowledge_unverified": True}).status_code == 200
    assert client.get(download_url).status_code == 200
    assert web._project(project_id).require_approval(EXPORT_GATE).decided_by == "web-user"


def test_slide_review_edits_one_page_and_rechecks_export(tmp_path, monkeypatch, client) -> None:
    from paperstage.rendering.qa import RenderQA

    monkeypatch.setattr(web, "PowerPointScreenshotExporter", lambda: None)
    monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))
    project_id = "123456789abd"
    project_dir = tmp_path / project_id
    project = build_demo_project()
    project.approvals = default_gates()
    project = approve_gate(project, OUTLINE_GATE, "tester")
    project = approve_gate(project, EXPORT_GATE, "tester")
    project.render = FixedTemplateRenderer().render(project.require_deck(), project_dir / "out")
    web._save(project_id, project)
    (project_dir / "options.json").write_text('{"offline": true}', encoding="utf-8")

    url = f"/api/projects/{project_id}"
    page_url = f"{url}/slides/S02"
    assert 'id="slideReview"' in client.get("/").text
    assert "loadSlideReview" in client.get("/static/app.js").text
    original = client.get(page_url).json()
    assert original["evidence"][0]["quote"]
    assert original["evidence"][0]["evidence_id"] == "EV-003"
    assert original["questions"][0]["question"]
    assert client.get(f"{url}/download").status_code == 200

    edit = {key: original["slide"][key] for key in ("title", "key_message", "bullets", "speaker_notes")}
    edit["version"] = original["version"]
    assert client.put(page_url, json={**edit, "key_message": "结果提升 999%"}).status_code == 422
    edit["speaker_notes"] = "答辩时说明审核职责和执行流程的关系。"
    assert client.put(page_url, json=edit).status_code == 202
    done = _wait_for_job(client, url)
    assert done["job"]["status"] == "completed", done["job"]
    assert done["gates"]["export"] == "pending"
    assert client.get(f"{url}/download").status_code == 403
    assert client.put(page_url, json=edit).status_code == 409

    revised = client.get(page_url).json()
    assert revised["slide"]["speaker_notes"] == edit["speaker_notes"]
    assert revised["previous"]["speaker_notes"] == original["slide"]["speaker_notes"]
    assert revised["evidence"] == original["evidence"]
    assert revised["questions"] != original["questions"]
    assert [item["question"] for item in revised["previous_questions"]] == [
        item["question"] for item in original["questions"]
    ]
    saved = web._project(project_id)
    assert saved.deck.slides[0] == project.deck.slides[0]
    assert saved.deck.slides[2] == project.deck.slides[2]
    assert saved.render.pptx_path != project.render.pptx_path
    presentation = Presentation(saved.render.pptx_path)
    index = _page_index(saved.render, "S02")
    assert edit["speaker_notes"] in presentation.slides[index].notes_slide.notes_text_frame.text


def test_table_overflow_can_be_repaired_from_slide_review(tmp_path, monkeypatch, client):
    powerpoint = os.getenv("PAPERSTAGE_ACCEPTANCE_POWERPOINT") == "1"

    class TestScreenshots:
        def export(self, pptx_path, output_dir, width, height):
            output_dir.mkdir(parents=True, exist_ok=True)
            paths = [output_dir / f"slide-{index}.png" for index, _ in enumerate(Presentation(pptx_path).slides)]
            for path in paths:
                Image.new("RGB", (320, 180), "white").save(path)
            return paths

    renderer = PowerPointScreenshotExporter if powerpoint else TestScreenshots
    if not powerpoint:
        monkeypatch.setattr(web, "PowerPointScreenshotExporter", renderer)
        monkeypatch.setattr(web, "RenderQA", lambda: RenderQA(require_screenshots=False))
    project_id = "123456789abe"
    project_dir = tmp_path / project_id
    project = build_demo_project()
    project.approvals = default_gates()
    project = approve_gate(project, OUTLINE_GATE, "tester")
    deck = project.require_deck()
    slide = deck.slides[-1]
    slide.layout = SlideLayout.TABLE
    slide.layout_id = None
    long_note = "实验共进行 12 次。\n" + "数据来源一致。\n" * 80
    rows = [["方法", "说明", *[f"指标 {col}" for col in range(7)]], ["A", long_note, *(["90"] * 7)]]
    slide.visual = VisualSpec(kind=VisualKind.TABLE, description="实验表格", table_rows=rows)
    project.render = FixedTemplateRenderer(screenshot_exporter=renderer()).render(deck, project_dir / "out")
    project.qa = RenderQA(require_screenshots=powerpoint).review(deck, project.render)
    assert not project.render.passed
    web._save(project_id, project)
    (project_dir / "options.json").write_text('{"offline": true}', encoding="utf-8")

    url = f"/api/projects/{project_id}"
    page_url = f"{url}/slides/{slide.slide_id}"
    before = client.get(page_url).raise_for_status().json()
    assert len(before["render_pages"]) > 1
    assert before["table_edit_cells"] == [{"row": 2, "column": 2, "text": long_note}]
    overflows = [issue for issue in before["qa_issues"] if issue["table_cells"]]
    assert len(overflows) == 1
    assert overflows[0]["page_number"] == before["render_pages"][0]["number"]
    old_image = before["render_pages"][0]["screenshot_url"]
    assert client.get(old_image).status_code == 200
    assert client.post(f"{url}/approve-export").status_code == 400

    edit = {key: before["slide"][key] for key in ("title", "key_message", "bullets", "speaker_notes")}
    edit["version"] = before["version"]
    cell = {"row": 2, "column": 2}
    assert client.put(page_url, json={**edit, "table_cell_edits": [{**cell, "text": "实验进行了 13 次。"}]}).status_code == 422
    assert client.put(page_url, json={**edit, "table_cell_edits": [{**cell, "column": 99, "text": "错误位置"}]}).status_code == 422
    corrected = "实验已进行 12 次。"
    assert client.put(page_url, json={**edit, "table_cell_edits": [{**cell, "text": corrected}]}).status_code == 202
    done = _wait_for_job(client, url, timeout=40 if powerpoint else 8)
    assert done["job"]["status"] == "completed", done["job"]
    assert done["qa"]["passed"], done["qa"]
    assert client.get(old_image).status_code == 410
    revised = client.get(page_url).raise_for_status().json()
    assert revised["table_edit_cells"] == []
    assert revised["evidence"] == before["evidence"]
    assert client.get(revised["render_pages"][0]["screenshot_url"]).status_code == 200
    saved = web._project(project_id)
    assert saved.require_deck().slides[-1].visual.table_rows[1][1] == corrected
    assert saved.slide_review_history[slide.slide_id].previous.visual.table_rows[1][1] == long_note
    client.post(f"{url}/approve-export", json={"acknowledge_unverified": True}).raise_for_status()
    pptx = Presentation(BytesIO(client.get(f"{url}/download").raise_for_status().content))
    table = next(shape.table for shape in pptx.slides[_page_index(saved.render, slide.slide_id)].shapes if shape.has_table)
    assert table.cell(1, 1).text == corrected


@pytest.mark.parametrize("failed_phase", ["rerender", "preview"])
def test_retry_render_after_failure_preserves_slide_edit(tmp_path, monkeypatch, client, failed_phase):
    from PIL import ImageDraw

    class ScreenshotExporter:
        broken = failed_phase == "rerender"

        def export(self, pptx_path, output_dir, width, height):
            if self.broken:
                raise RuntimeError("模拟 PowerPoint 导出失败")
            output_dir.mkdir(parents=True)
            paths = []
            for index, _ in enumerate(Presentation(pptx_path).slides):
                path = output_dir / f"slide-{index}.png"
                image = Image.new("RGB", (640, 360), "white")
                ImageDraw.Draw(image).rectangle((100, 100, 400, 260), fill="black")
                image.save(path)
                paths.append(path)
            return paths

    monkeypatch.setattr(web, "PowerPointScreenshotExporter", ScreenshotExporter)
    make_contact_sheet = web._make_contact_sheet
    if failed_phase == "preview":
        def fail_preview(project):
            raise OSError("模拟总览图写入失败")

        monkeypatch.setattr(web, "_make_contact_sheet", fail_preview)

    def reject_writing(*args, **kwargs):
        pytest.fail("重试渲染不应重新写稿")

    monkeypatch.setattr(web, "build_slide_writer", reject_writing)
    project_id = "123456789abb"
    project_dir = tmp_path / project_id
    project = build_demo_project()
    project.approvals = default_gates()
    project = approve_gate(project, OUTLINE_GATE, "tester")
    project.stage = ProjectStage.RENDERED
    project.render = FixedTemplateRenderer().render(project.require_deck(), project_dir / "out")
    web._save(project_id, project)
    (project_dir / "options.json").write_text('{"offline": true, "revision_rounds": 2}', encoding="utf-8")
    url = f"/api/projects/{project_id}"
    page_url = f"{url}/slides/S02"
    before = client.get(page_url).raise_for_status().json()
    edit = {field: before["slide"][field] for field in ("title", "key_message", "bullets", "speaker_notes")}
    edit.update(version=before["version"], speaker_notes="保留这段演讲备注。")
    client.put(page_url, json=edit).raise_for_status()
    failed = _wait_for_job(client, url)
    assert failed["job"]["status"] == "failed"
    assert failed["resume_phase"] == failed_phase
    assert client.get(page_url).json()["slide"]["speaker_notes"] == edit["speaker_notes"]
    if failed_phase == "rerender":
        assert client.post(f"{url}/approve-export").status_code == 400
    else:
        def reject_exporter():
            pytest.fail("重试总览图时应当沿用已保存的 PPTX 和截图")

        monkeypatch.setattr(web, "PowerPointScreenshotExporter", reject_exporter)

    ScreenshotExporter.broken = False
    monkeypatch.setattr(web, "_make_contact_sheet", make_contact_sheet)
    client.post(f"{url}/generate").raise_for_status()
    done = _wait_for_job(client, url)
    assert done["job"]["status"] == "completed", done["job"]
    assert done["resume_phase"] is None and done["qa"]["passed"]
    assert client.get(page_url).json()["slide"]["speaker_notes"] == edit["speaker_notes"]
    client.post(f"{url}/approve-export", json={"acknowledge_unverified": True}).raise_for_status()
    deck = Presentation(BytesIO(client.get(f"{url}/download").raise_for_status().content))
    index = _page_index(web._project(project_id).render, "S02")
    assert edit["speaker_notes"] in deck.slides[index].notes_slide.notes_text_frame.text

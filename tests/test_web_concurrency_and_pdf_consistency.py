"""Web 写路径锁/原子更新、PDF 源 PPTX 一致性门禁与事件循环阻塞回归测试。"""

import asyncio
import inspect
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from paperstage.app import web, web_routes
from paperstage.domain.models import (
    IssueSeverity,
    ProjectStage,
    QACategory,
    QAIssue,
    QAReport,
    RenderReceipt,
    SlideReceipt,
)
from paperstage.features.slide_review.claims import deck_sha256
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.approvals import (
    EXPORT_GATE,
    OUTLINE_GATE,
    approve_gate,
    default_gates,
    gate_status,
    reset_gate,
)
from paperstage.workflow.fencing import LeaseLostError, guarded_writes
from paperstage.workflow.store import ProjectStore
from paperstage.domain.models import ApprovalStatus

PROJECT_ID = "abcdef123456"
PDF_BYTES = b"%PDF-1.4\nfake-pdf\n"


class FakePDFExporter:
    def export(self, pptx_path, output_path=None):
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(PDF_BYTES)
        return output


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setattr(web.app.state, "signer", None, raising=False)
    monkeypatch.setattr(web, "PowerPointPDFExporter", lambda: FakePDFExporter())
    with TestClient(web.app) as http:
        yield http


def _seed(project_id: str = PROJECT_ID, *, outline_approved: bool = False) -> Path:
    directory = web.PROJECTS_ROOT / project_id
    directory.mkdir(parents=True, exist_ok=True)
    project = build_demo_project().model_copy(update={"approvals": default_gates()})
    project.stage = ProjectStage.RENDERED
    project.generation_phase = "preview"
    project.qa = QAReport()
    project = reset_gate(project, EXPORT_GATE)
    if outline_approved:
        project = approve_gate(project, OUTLINE_GATE, "tester")
    run_dir = directory / "renders" / ("a" * 24)
    run_dir.mkdir(parents=True, exist_ok=True)
    pptx = run_dir / "deck.pptx"
    pptx.write_bytes(b"pptx-bytes")
    project.render = RenderReceipt(
        renderer="test",
        pptx_path=str(pptx),
        slide_count=1,
        slides=[SlideReceipt(slide_id="S01")],
    )
    ProjectStore(directory / "project.json").save(project)
    (directory / "options.json").write_text('{"offline": true}', encoding="utf-8")
    return directory


def _approve_export_ready(directory: Path) -> None:
    store = ProjectStore(directory / "project.json")

    def apply(project):
        updated = approve_gate(project, OUTLINE_GATE, "tester")
        updated = approve_gate(updated, EXPORT_GATE, "tester")
        return updated.model_copy(update={"stage": ProjectStage.REVIEWED})

    store.update(apply)


class TestPdfSourceConsistency:
    def test_rerender_new_run_with_same_filename_returns_409(self, client):
        directory = _seed()
        _approve_export_ready(directory)
        base = f"/api/projects/{PROJECT_ID}"

        assert client.post(f"{base}/export/pdf").status_code == 200
        assert client.get(f"{base}/export/pdf").status_code == 200
        assert client.get(base).json()["pdf_url"] == f"{base}/export/pdf"

        # 新一轮渲染目录不同，但文件名与字节完全相同：仅靠 source_pptx 文件名无法识别。
        new_run = directory / "renders" / ("b" * 24)
        new_run.mkdir(parents=True)
        new_pptx = new_run / "deck.pptx"
        new_pptx.write_bytes(b"pptx-bytes")
        store = ProjectStore(directory / "project.json")

        def switch_render(project):
            updated = project.model_copy(
                update={"render": project.render.model_copy(update={"pptx_path": str(new_pptx)})}
            )
            return approve_gate(updated, EXPORT_GATE, "tester")

        store.update(switch_render)

        stale = client.get(f"{base}/export/pdf")
        assert stale.status_code == 409
        assert "PPTX 已更新" in stale.json()["detail"]
        assert client.get(base).json()["pdf_url"] is None

        assert client.post(f"{base}/export/pdf").status_code == 200
        fresh = client.get(f"{base}/export/pdf")
        assert fresh.status_code == 200
        assert fresh.content == PDF_BYTES

    def test_in_place_pptx_content_change_returns_409(self, client):
        directory = _seed()
        _approve_export_ready(directory)
        base = f"/api/projects/{PROJECT_ID}"

        assert client.post(f"{base}/export/pdf").status_code == 200
        pptx = Path(web._project(PROJECT_ID).render.pptx_path)
        pptx.write_bytes(b"pptx-bytes-modified-in-place")

        response = client.get(f"{base}/export/pdf")
        assert response.status_code == 409
        assert "PPTX 已更新" in response.json()["detail"]

    @pytest.mark.parametrize("missing_key", ["source_pptx", "source_pptx_relpath", "source_pptx_sha256"])
    def test_legacy_or_incomplete_record_returns_409(self, client, missing_key):
        directory = _seed()
        _approve_export_ready(directory)
        base = f"/api/projects/{PROJECT_ID}"

        assert client.post(f"{base}/export/pdf").status_code == 200
        record_path = directory / "exports" / "pdf-export.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record.pop(missing_key)
        record_path.write_text(json.dumps(record), encoding="utf-8")

        assert client.get(f"{base}/export/pdf").status_code == 409
        assert client.get(base).json()["pdf_url"] is None

    def test_export_gate_reset_still_returns_403_before_409(self, client):
        directory = _seed()
        _approve_export_ready(directory)
        base = f"/api/projects/{PROJECT_ID}"

        assert client.post(f"{base}/export/pdf").status_code == 200
        pptx = Path(web._project(PROJECT_ID).render.pptx_path)
        pptx.write_bytes(b"changed")
        ProjectStore(directory / "project.json").save(
            reset_gate(web._project(PROJECT_ID), EXPORT_GATE)
        )
        assert client.get(f"{base}/export/pdf").status_code == 403


class TestClaimAuditAtomicity:
    def test_concurrent_claim_audit_and_field_updates_have_no_lost_writes(self, tmp_path, monkeypatch):
        monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
        for round_index in range(6):
            pid = f"abcdef1234{round_index:02d}"
            directory = _seed(pid)
            store = ProjectStore(directory / "project.json")

            original_merge = web.merge_claim_audit

            def slow_merge(project, report, _orig=original_merge):
                time.sleep(0.02)
                return _orig(project, report)

            monkeypatch.setattr(web, "merge_claim_audit", slow_merge)
            barrier = threading.Barrier(9)

            def write_issue(index: int):
                barrier.wait(timeout=5)

                def add_issue(project):
                    issue = QAIssue(
                        issue_id=f"QA-{900 + round_index * 8 + index:03d}",
                        category=QACategory.CONSISTENCY,
                        severity=IssueSeverity.WARNING,
                        message=f"concurrent-{round_index}-{index}",
                        origin="vision",
                    )
                    qa = QAReport(issues=[*project.qa.issues, issue])
                    return project.model_copy(update={"qa": qa})

                store.update(add_issue)

            def run_audit():
                barrier.wait(timeout=5)
                return web._run_and_store_claim_audit(pid)

            with ThreadPoolExecutor(max_workers=9) as pool:
                futures = [pool.submit(run_audit)] + [
                    pool.submit(write_issue, i) for i in range(8)
                ]
                audited = futures[0].result(timeout=15)
                for future in futures[1:]:
                    future.result(timeout=15)

            final = store.load()
            expected_ids = {f"QA-{900 + round_index * 8 + i:03d}" for i in range(8)}
            actual_ids = {
                issue.issue_id for issue in final.qa.issues if issue.origin == "vision"
            }
            assert actual_ids == expected_ids
            assert final.claim_audit is not None
            assert final.claim_audit.deck_sha256 == deck_sha256(final.deck)
            assert audited.claim_audit is not None

    def test_concurrent_http_claim_audit_and_approve_outline(self, client):
        directory = _seed()  # outline gate starts PENDING
        url = f"/api/projects/{PROJECT_ID}"
        barrier = threading.Barrier(2)

        def post(path: str):
            barrier.wait(timeout=5)
            return client.post(f"{url}{path}")

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(post, "/claim-audit")
            f2 = pool.submit(post, "/approve-outline")
            r1, r2 = f1.result(timeout=15), f2.result(timeout=15)

        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text
        final = ProjectStore(directory / "project.json").load()
        assert gate_status(final, OUTLINE_GATE) == ApprovalStatus.APPROVED
        assert final.claim_audit is not None
        assert final.claim_audit.deck_sha256 == deck_sha256(final.deck)


class TestRouteLocksAndEventLoop:
    @pytest.mark.parametrize(
        "path",
        ["/approve-outline", "/claim-audit", "/approve-export"],
    )
    def test_state_routes_acquire_project_lock(self, client, path):
        directory = _seed()
        _approve_export_ready(directory)
        url = f"/api/projects/{PROJECT_ID}{path}"
        finished = threading.Event()
        result = {}

        def worker():
            payload = {"acknowledge_unverified": True} if path == "/approve-export" else None
            response = client.post(url, json=payload) if payload is not None else client.post(url)
            result["status"] = response.status_code
            result["body"] = response.text
            finished.set()

        with web._project_lock(PROJECT_ID):
            thread = threading.Thread(target=worker)
            thread.start()
            assert not finished.wait(0.3), f"{path} 未持有 _project_lock 互斥"

        thread.join(timeout=15)
        assert finished.is_set(), f"{path} 释放锁后未完成: {result}"
        assert result["status"] == 200, result

    def test_pure_sync_routes_are_def_not_async(self):
        for name in (
            "approve_outline",
            "approve_export",
            "generate",
            "select_project_template",
            "edit_slide",
            "delete_project",
            "create_comment",
            "login",
            "download",
            "download_pdf",
            "export_pdf",
            "project_status",
        ):
            assert not inspect.iscoroutinefunction(getattr(web_routes, name)), name
        assert inspect.iscoroutinefunction(web_routes.run_claim_audit)
        assert inspect.iscoroutinefunction(web_routes.create_project)
        assert inspect.iscoroutinefunction(web_routes.project_events)

    def test_claim_audit_threadpool_propagates_write_fence_contextvar(self, tmp_path, monkeypatch):
        monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
        directory = _seed()
        store_path = directory / "project.json"
        before_bytes = store_path.read_bytes()

        calls = []

        def failing_guard():
            calls.append(1)
            raise LeaseLostError("测试租约失效")

        with guarded_writes(failing_guard):
            with pytest.raises(LeaseLostError):
                asyncio.run(web_routes.run_claim_audit(PROJECT_ID))

        assert calls, "run_in_threadpool 工作线程未收到 ContextVar 写栅栏"
        assert store_path.read_bytes() == before_bytes

        passed_guard_calls = []
        with guarded_writes(lambda: passed_guard_calls.append(1)):
            result = asyncio.run(web_routes.run_claim_audit(PROJECT_ID))
        assert passed_guard_calls
        assert result["summary"] is not None

import time

from docx import Document
from fastapi.testclient import TestClient

from defense_deck.app import web


def test_web_outline_and_approval(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    client = TestClient(web.app)

    source = tmp_path / "paper.docx"
    document = Document()
    document.core_properties.title = "Web 测试论文"
    document.add_heading("1 研究背景", level=1)
    document.add_paragraph("复杂任务需要多 Agent 协作，单 Agent 容易出现上下文拥挤。")
    document.add_heading("3 方法", level=1)
    document.add_paragraph("本文采用主管、执行、审核三层结构。")
    document.add_heading("5 实验结果", level=1)
    document.add_paragraph("实验结果表明，方法相比基线提升了 18.6%。")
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

    deadline = time.monotonic() + 8
    data = {}
    while time.monotonic() < deadline:
        data = client.get(f"/api/projects/{project_id}").json()
        if data.get("job", {}).get("status") in {"completed", "failed"}:
            break
        time.sleep(0.1)

    assert data["job"]["status"] == "completed"
    assert data["stage"] == "outline_ready"
    assert data["gates"]["outline"] == "pending"
    assert len(data["outline"]) >= 6

    approved = client.post(f"/api/projects/{project_id}/approve-outline")
    assert approved.status_code == 200
    refreshed = client.get(f"/api/projects/{project_id}").json()
    assert refreshed["gates"]["outline"] == "approved"

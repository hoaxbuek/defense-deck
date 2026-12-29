import argparse
import json
import os
from datetime import datetime
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from pptx import Presentation

from paperstage.app import web
from paperstage.domain.models import DeckProject, ProjectStage
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.approvals import OUTLINE_GATE, approve_gate, default_gates


class FakeScreenshotExporter:
    """按 PPTX 实际页数导出非空白截图，让截图回流 QA 能真正跑通。"""

    def export(self, pptx_path, output_dir, width=1280, height=720):
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        paths = []
        for index in range(1, len(Presentation(pptx_path).slides) + 1):
            path = output_dir / f"slide-{index:02d}.png"
            image = Image.new("RGB", (width, height), "white")
            ImageDraw.Draw(image).rectangle(
                [width // 8, height // 8, width * 7 // 8, height * 7 // 8], fill="#1F4E79"
            )
            image.save(path)
            paths.append(path)
        return paths


def main():
    parser = argparse.ArgumentParser(description="压测离线网页成稿队列和原生 PPTX 渲染")
    parser.add_argument("--projects", type=int, default=8)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    if args.projects < 1 or args.workers < 1:
        parser.error("项目数和并发数必须为正整数")

    with TemporaryDirectory() as tmp, patch.object(web, "PROJECTS_ROOT", Path(tmp)), \
            patch.object(web, "PowerPointScreenshotExporter", FakeScreenshotExporter), \
            patch.dict(os.environ, {"PAPERSTAGE_WEB_WORKERS": str(args.workers)}):
        urls = []
        sample = build_demo_project()
        for _ in range(args.projects):
            project_id = uuid4().hex[:12]
            directory = Path(tmp) / project_id
            directory.mkdir()
            project = DeckProject(paper=sample.paper, stage=ProjectStage.OUTLINE_READY,
                                  outline=sample.outline, evidence=sample.evidence, approvals=default_gates())
            web._save(project_id, approve_gate(project, OUTLINE_GATE, "load-test"))
            (directory / "options.json").write_text(
                '{"offline":true,"writer_mode":"specialist","writer_workers":2}', encoding="utf-8",
            )
            urls.append(f"/api/projects/{project_id}")
        with TestClient(web.app) as client:
            for url in urls:
                client.post(f"{url}/generate").raise_for_status()
            pending = set(urls)
            tasks = []
            deadline = monotonic() + 60
            while pending and monotonic() < deadline:
                for url in list(pending):
                    job = client.get(url).raise_for_status().json()["job"]
                    if job["status"] in ("completed", "failed"):
                        tasks.append(job)
                        pending.remove(url)
                if pending:
                    sleep(0.05)
            if pending:
                raise TimeoutError(f"{len(pending)} 个任务未在 60 秒内完成")

    elapsed = (max(datetime.fromisoformat(job["finished_at"]) for job in tasks)
               - min(datetime.fromisoformat(job["queued_at"]) for job in tasks)).total_seconds()
    latencies = sorted(job["metrics"]["elapsed_ms"] for job in tasks)
    failures = [job["error"] for job in tasks if job["status"] == "failed"]
    print(json.dumps({
        "projects": len(tasks), "workers": args.workers, "successes": len(tasks)-len(failures),
        "failures": failures, "wall_seconds": round(elapsed, 3),
        "median_queue_ms": round(median(job["metrics"]["queue_wait_ms"] for job in tasks), 2),
        "p50_execution_ms": round(median(latencies), 2),
        "p95_execution_ms": round(latencies[ceil(len(tasks)*0.95)-1], 2),
    }, ensure_ascii=False, indent=2))
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())

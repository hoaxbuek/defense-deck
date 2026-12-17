"""生成一个带真实截图的本地演示项目，用来手工检查演讲模式。"""

import json
import shutil
from pathlib import Path

from paperstage.domain.models import ProjectStage
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.renderer import FixedTemplateRenderer
from paperstage.workflow.store import ProjectStore

ROOT = Path("var/web-projects")
PROJECT_ID = "abcdef123456"
SOURCE_SHOTS = Path("var/demo-real/out/screenshots")

directory = ROOT / PROJECT_ID
if directory.exists():
    shutil.rmtree(directory)
directory.mkdir(parents=True)

project = build_demo_project()

# 给演示项目补上长度接近真实讲稿的备注，方便检查节奏预估的三种状态。
DEMO_NOTES = {
    "S01": ("复杂任务需要规划、执行和审核等多种能力。" * 30),
    "S02": ("主管负责拆分任务，执行 Agent 只关心自己的子任务，审核 Agent 独立验收。" * 45),
    "S03": ("任务通过率提升 18.6%，但主要实验仍来自离线数据集。" * 64),
}
slides = [
    slide.model_copy(update={"speaker_notes": DEMO_NOTES.get(slide.slide_id, slide.speaker_notes)})
    for slide in project.require_deck().slides
]
project.deck = project.require_deck().model_copy(update={"slides": slides})

out = directory / "out"
out.mkdir(parents=True, exist_ok=True)
receipt = FixedTemplateRenderer().render(project.require_deck(), out)

shots = sorted(SOURCE_SHOTS.glob("slide-*.png"))[: len(receipt.slides)]
targets = []
for index, source in enumerate(shots):
    target = out / "screenshots" / f"slide-{index + 1:02d}.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    targets.append(target)

receipt = receipt.model_copy(
    update={
        "slides": [
            page.model_copy(update={"image_path": str(path)})
            for page, path in zip(receipt.slides, targets)
        ]
    }
)
project.render = receipt
project.stage = ProjectStage.RENDERED
ProjectStore(directory / "project.json").save(project)
(directory / "options.json").write_text(
    json.dumps({"offline": True, "audience": "答辩委员会", "duration_seconds": 900}, ensure_ascii=False),
    encoding="utf-8",
)
print("project:", PROJECT_ID, "| pages:", len(receipt.slides), "| shots:", len(targets))
print("pptx:", receipt.pptx_path)

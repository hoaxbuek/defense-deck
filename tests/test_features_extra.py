from pathlib import Path

from paperstage.features.outline.paper import LocalPaperExtractor
from paperstage.features.slide_review.revision import (
    HeuristicSlideReviser,
    LLMSlideReviser,
    RevisionRequest,
)
from paperstage.fixtures.demo import build_demo_project
from paperstage.llm.chat import ChatClient


def test_extract_docx_exports_figure_image(tmp_path):
    from docx import Document
    from PIL import Image

    image_path = tmp_path / "figure.png"
    Image.new("RGB", (240, 140), "#3355aa").save(image_path)

    document = Document()
    document.add_paragraph("方法部分介绍系统整体结构。")
    document.add_picture(str(image_path))
    document.add_paragraph("图 1 系统架构")
    paper_path = tmp_path / "paper.docx"
    document.save(paper_path)

    assets = tmp_path / "assets"
    index = LocalPaperExtractor().extract(paper_path, asset_dir=assets)

    item = next(item for item in index.items if item.figure_label == "图 1")
    assert item.asset_path
    exported = Path(item.asset_path)
    assert exported.is_file()
    assert exported.stat().st_size > 0


def test_llm_reviser_reports_fallback():
    def fail(system: str, user: str) -> str:
        raise RuntimeError("网关超时")

    reviser = LLMSlideReviser(ChatClient(complete=fail), HeuristicSlideReviser())
    slide = build_demo_project().require_deck().slides[0]
    request = RevisionRequest(slide.slide_id, ["[RENDER] 文案过长"], "QA")

    revised = reviser.revise(slide, request)

    assert revised is not None
    warnings = reviser.take_warnings()
    assert warnings and "回退" in warnings[0]
    assert "网关超时" in warnings[0]
    assert reviser.take_warnings() == []


def test_revision_warnings_appear_in_qa():
    from paperstage.app.web import _with_revision_warnings
    from paperstage.domain.models import QAReport

    qa = _with_revision_warnings(QAReport(), ["S01 的模型修订回退为离线改写"])

    assert qa.passed
    assert qa.issues[0].severity.value == "warning"
    assert "回退" in qa.issues[0].message

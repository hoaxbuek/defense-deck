import json

from PIL import Image

from paperstage.llm.chat import ChatClient
from paperstage.features.writing.slide_agents import VisualSlideAgent
from paperstage.domain.models import (
    DesignTokens,
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    OutlineSlide,
    PaperMeta,
    VisualKind,
)


class FakeImageGenerator:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def generate(self, prompt: str, output_path):
        self.calls.append(prompt)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (320, 180), "#0f766e").save(output_path)
        return output_path


def test_visual_agent_generates_missing_image(tmp_path) -> None:
    paper = PaperMeta(title="测试")
    evidence = EvidenceIndex(
        paper=paper,
        items=[
            EvidenceItem(
                evidence_id="EV-001",
                kind=EvidenceKind.PROBLEM,
                section="问题",
                page=1,
                quote="单 Agent 上下文拥挤。",
            )
        ],
    )
    slide = OutlineSlide(
        slide_id="S01",
        title="问题",
        objective="说明问题",
        key_message="上下文拥挤",
        evidence_ids=["EV-001"],
        duration_seconds=60,
    )

    def complete(system: str, user: str) -> str:
        return json.dumps(
            {
                "visual": {
                    "kind": "diagram",
                    "description": "单 Agent 与多 Agent 的上下文对比",
                    "evidence_id": "EV-001",
                }
            }
        )

    agent = VisualSlideAgent(
        ChatClient(complete=complete),
        image_generator=FakeImageGenerator(),
        generate_images=True,
    )
    result = agent.plan(
        slide,
        evidence,
        DesignTokens(),
        asset_dir=tmp_path,
    )

    assert result.visual is not None
    assert result.visual.asset_path is not None
    assert (tmp_path / "generated" / "S01.png").is_file()


def test_visual_agent_never_generates_images_for_charts(tmp_path) -> None:
    paper = PaperMeta(title="测试")
    evidence = EvidenceIndex(
        paper=paper,
        items=[
            EvidenceItem(
                evidence_id="EV-001",
                kind=EvidenceKind.RESULT,
                section="结果",
                page=1,
                quote="BLEU 28.4，超过基线。",
            )
        ],
    )
    slide = OutlineSlide(
        slide_id="S02",
        title="主实验结果",
        objective="展示结果",
        key_message="BLEU 28.4",
        evidence_ids=["EV-001"],
        duration_seconds=60,
    )

    def complete(system: str, user: str) -> str:
        return json.dumps(
            {
                "visual": {
                    "kind": "chart",
                    "description": "BLEU 对比柱状图",
                    "evidence_id": "EV-001",
                }
            }
        )

    generator = FakeImageGenerator()
    agent = VisualSlideAgent(
        ChatClient(complete=complete),
        image_generator=generator,
        generate_images=True,
    )
    result = agent.plan(slide, evidence, DesignTokens(), asset_dir=tmp_path)

    assert result.visual is not None
    assert result.visual.kind == VisualKind.CHART
    assert result.visual.asset_path is None
    assert generator.calls == []

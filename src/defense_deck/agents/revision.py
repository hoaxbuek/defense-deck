import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..domain.models import (
    DeckSpec,
    QAReport,
    RenderReceipt,
    RevisionRecord,
    SlideSpec,
)
from ..llm.chat import ChatClient


@dataclass(frozen=True)
class RevisionRequest:
    slide_id: str
    messages: list[str]
    trigger: str


@dataclass
class RevisionOutcome:
    deck: DeckSpec
    qa: QAReport
    receipt: RenderReceipt
    revisions: list[RevisionRecord] = field(default_factory=list)
    renders: int = 0


class SlideReviser(Protocol):
    def revise(self, slide: SlideSpec, requirement: RevisionRequest) -> SlideSpec: ...


class HeuristicSlideReviser:
    """离线修订：只做文本收缩和预答辩备注补充，保证回退路径可用。"""

    def revise(self, slide: SlideSpec, requirement: RevisionRequest) -> SlideSpec:
        text_issue = any(
            keyword in message
            for message in requirement.messages
            for keyword in ("溢出", "文字", "槽位", "过长")
        )
        bullets = slide.bullets
        speaker_notes = slide.speaker_notes
        visual = slide.visual
        if text_issue:
            bullets = [self._shorten(bullet, 28) for bullet in bullets[:3]]
            speaker_notes = self._shorten(speaker_notes, 100)
            if visual and visual.description:
                visual = visual.model_copy(
                    update={"description": self._shorten(visual.description, 140)}
                )
        examiner_issue = any("预答辩" in message for message in requirement.messages)
        if examiner_issue and "预答辩准备" not in speaker_notes:
            speaker_notes = (
                f"{speaker_notes} 预答辩准备：{requirement.messages[0][:80]}"
            )[:180]
        return slide.model_copy(
            update={
                "bullets": bullets,
                "speaker_notes": speaker_notes,
                "visual": visual,
            }
        )

    @staticmethod
    def _shorten(text: str, limit: int) -> str:
        text = " ".join(str(text).split())
        if len(text) <= limit:
            return text
        clipped = text[:limit]
        boundary = clipped.rfind(" ")
        if boundary >= int(limit * 0.6):
            clipped = clipped[:boundary]
        return clipped.rstrip(" ,;:") + "…"


class LLMSlideReviser:
    """按 QA/Examiner 反馈重写单页文字，保留原页的视觉和证据引用。"""

    def __init__(self, chat: ChatClient, fallback: SlideReviser | None = None) -> None:
        self.chat = chat
        self.fallback = fallback or HeuristicSlideReviser()

    def revise(self, slide: SlideSpec, requirement: RevisionRequest) -> SlideSpec:
        evidence_note = "\n".join(
            f"- {message}" for message in requirement.messages
        )
        system = (
            "你是答辩 PPT 的单页修订 Agent。只改当前页的文字，不改变页面 ID、"
            "视觉对象和证据范围。根据质检问题或预答辩关注点，删减重复、压缩过长"
            "文案，让页面更适合投影；不要编造论文没有的事实。"
            "2-5 条要点，每条不超过 40 字；speaker_notes 80-150 字。"
            "只输出 JSON：{\"slide\": {\"title\": \"...\", \"key_message\": \"...\", "
            "\"bullets\": [\"...\"], \"speaker_notes\": \"...\"}}。"
        )
        user = json.dumps(
            {
                "slide": {
                    "slide_id": slide.slide_id,
                    "title": slide.title,
                    "key_message": slide.key_message,
                    "bullets": slide.bullets,
                    "speaker_notes": slide.speaker_notes,
                    "evidence_ids": slide.evidence_ids,
                },
                "issues": evidence_note,
            },
            ensure_ascii=False,
        )
        for _ in range(2):
            try:
                data = ChatClient.json_object(self.chat.complete(system, user))
                raw = data.get("slide", data)
                bullets = raw.get("bullets")
                if not isinstance(bullets, list) or not 2 <= len(bullets) <= 5:
                    raise ValueError("修订结果必须有 2-5 条要点")
                clean_bullets = []
                for bullet in bullets:
                    text = str(bullet).strip()
                    if not text:
                        raise ValueError("修订要点不能为空")
                    clean_bullets.append(
                        text[:39] + "…" if len(text) > 40 else text
                    )
                notes = str(raw.get("speaker_notes", "")).strip()
                if not notes:
                    raise ValueError("修订结果缺少 speaker_notes")
                return slide.model_copy(
                    update={
                        "title": str(raw.get("title") or slide.title).strip(),
                        "key_message": str(
                            raw.get("key_message") or slide.key_message
                        ).strip(),
                        "bullets": clean_bullets,
                        "speaker_notes": notes,
                    }
                )
            except Exception:
                continue
        return self.fallback.revise(slide, requirement)


class RevisionLoop:
    def __init__(
        self,
        reviser: SlideReviser,
        renderer,
        reviewer,
        max_rounds: int = 1,
        max_slides: int = 2,
        use_examiner: bool = True,
    ) -> None:
        if max_rounds < 0:
            raise ValueError("max_rounds 不能为负数")
        if max_slides < 1:
            raise ValueError("max_slides 至少为 1")
        self.reviser = reviser
        self.renderer = renderer
        self.reviewer = reviewer
        self.max_rounds = max_rounds
        self.max_slides = max_slides
        self.use_examiner = use_examiner

    def run(
        self,
        deck: DeckSpec,
        output_dir: Path,
        examiner=None,
    ) -> RevisionOutcome:
        current = deck.model_copy(deep=True)
        receipt = self.renderer.render(current, Path(output_dir) / "round-00")
        qa = self.reviewer.review(current, receipt)
        best = RevisionOutcome(current, qa, receipt, renders=1)
        if self.max_rounds == 0:
            return best

        for round_number in range(1, self.max_rounds + 1):
            requests = self._requests(current, qa, examiner)
            if not requests:
                break
            revised = current.model_copy(deep=True)
            by_id = {slide.slide_id: slide for slide in revised.slides}
            applied = []
            for request in requests[: self.max_slides]:
                slide = by_id.get(request.slide_id)
                if slide is None:
                    continue
                try:
                    by_id[request.slide_id] = self.reviser.revise(slide, request)
                    applied.append(request.slide_id)
                except Exception:
                    continue
            if not applied:
                break
            revised.slides = [by_id[slide.slide_id] for slide in revised.slides]
            revised.validate_outline()
            revised.validate_layouts()
            receipt = self.renderer.render(
                revised,
                Path(output_dir) / f"round-{round_number:02d}",
            )
            qa = self.reviewer.review(revised, receipt)
            record = RevisionRecord(
                round=round_number,
                slide_ids=applied,
                trigger=" + ".join(
                    dict.fromkeys(request.trigger for request in requests[: len(applied)])
                ),
                before_blocking=len(best.qa.blocking),
                after_blocking=len(qa.blocking),
                before_overflow=len(getattr(best.receipt, "overflow_slides", [])),
                after_overflow=len(getattr(receipt, "overflow_slides", [])),
                passed=qa.passed,
            )
            best.revisions.append(record)
            best.renders += 1
            if self._better(qa, receipt, best.qa, best.receipt):
                current = revised
                best.deck = revised
                best.qa = qa
                best.receipt = receipt
            else:
                break
            if qa.passed and not self._examiner_requests(examiner):
                break
        return best

    def _requests(self, deck: DeckSpec, qa: QAReport, examiner) -> list[RevisionRequest]:
        grouped: dict[str, list[str]] = {}
        for issue in qa.blocking:
            if issue.slide_id:
                grouped.setdefault(issue.slide_id, []).append(
                    f"[{issue.category.value}] {issue.message}。{issue.suggestion}"
                )
        trigger = "QA"
        if not grouped:
            grouped = self._examiner_requests(examiner)
            trigger = "Examiner"
        return [
            RevisionRequest(slide_id, messages, trigger)
            for slide_id, messages in grouped.items()
            if any(slide.slide_id == slide_id for slide in deck.slides)
        ]

    def _examiner_requests(self, examiner) -> dict[str, list[str]]:
        if not self.use_examiner or examiner is None:
            return {}
        grouped: dict[str, list[str]] = {}
        for question in examiner.questions:
            if getattr(question.difficulty, "value", "") != "hard":
                continue
            for slide_id in question.related_slide_ids:
                grouped.setdefault(slide_id, []).append(
                    f"预答辩关注：{question.question}"
                )
        return grouped

    @staticmethod
    def _better(qa, receipt, best_qa, best_receipt) -> bool:
        score = (len(qa.blocking), len(getattr(receipt, "overflow_slides", [])))
        best = (
            len(best_qa.blocking),
            len(getattr(best_receipt, "overflow_slides", [])),
        )
        return score <= best


def build_slide_reviser(offline: bool = False) -> SlideReviser:
    if offline or not os.getenv("LLM_API_KEY") or not os.getenv("LLM_MODEL"):
        return HeuristicSlideReviser()
    return LLMSlideReviser(ChatClient())

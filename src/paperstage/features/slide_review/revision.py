import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from ...domain.models import (
    DeckSpec,
    EvidenceIndex,
    ExaminerReport,
    QAReport,
    RenderReceipt,
    RevisionRecord,
    SlideSpec,
)
from .checks import numeric_statements, rewrite_number_issues
from ...workflow.metrics import measure_agent
from ...llm.chat import ChatClient
from ...language import (
    bullet_limit, bullet_rule, clip_text, examiner_marker, is_english, notes_rule, preparation_label,
    require_english_prose,
)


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
    examiner: ExaminerReport | None = None
    warnings: list[str] = field(default_factory=list)


class SlideReviser(Protocol):
    def revise(self, slide: SlideSpec, requirement: RevisionRequest) -> SlideSpec: ...


REGENERATE_FOCUSES = ("rewrite", "concise", "evidence", "conclusion")

_FOCUS_MESSAGES = {
    "rewrite": {
        "zh": "请重写这一页的要点和演讲备注，让结论更清楚、更好讲。",
        "en": "Rewrite this slide's bullets and speaker notes so the takeaway is clearer.",
    },
    "concise": {
        "zh": "这一页文字过多，请压缩要点和演讲备注，保留关键数值。",
        "en": "This slide is too wordy; shorten the bullets and notes but keep the key numbers.",
    },
    "evidence": {
        "zh": "请补齐这一页的证据支撑，每条要点都要对得上本页证据。",
        "en": "Strengthen the evidence backing: every bullet must trace to this slide's evidence.",
    },
    "conclusion": {
        "zh": "请把这一页的结论说得更明确，先给结论再给支撑。",
        "en": "Make the takeaway explicit: lead with the conclusion, then the support.",
    },
}


def build_regenerate_request(
    *,
    slide: SlideSpec,
    focus: str = "rewrite",
    instruction: str = "",
    language: str = "zh",
    qa_messages: tuple[str, ...] | list[str] = (),
    questions: tuple[str, ...] | list[str] = (),
) -> RevisionRequest:
    """把「重写这一页」的意图翻译成改写器能用的要求列表。

    用户自己写的要求排在最前，其次是这一页的质检问题和预答辩问题，
    这样离线规则和在线模型都先看到最贴近诉求的那条。
    """
    english = is_english(language)
    key = focus if focus in _FOCUS_MESSAGES else "rewrite"
    messages: list[str] = []
    if instruction.strip():
        messages.append(instruction.strip())
    messages.append(_FOCUS_MESSAGES[key]["en" if english else "zh"])
    messages.extend(message for message in qa_messages if message)
    marker = examiner_marker(language)
    for question in questions:
        if question:
            messages.append(f"{marker}{question}")
    return RevisionRequest(slide_id=slide.slide_id, messages=messages, trigger="regenerate")


class HeuristicSlideReviser:
    """离线修订：只做文本收缩和预答辩备注补充，保证回退路径可用。"""

    def __init__(self, language: str = "zh") -> None:
        self.language = language

    def revise(self, slide: SlideSpec, requirement: RevisionRequest) -> SlideSpec:
        text_issue = any(
            keyword in message
            for message in requirement.messages
            for keyword in ("溢出", "文字", "槽位", "过长")
        )
        bullets = slide.bullets
        speaker_notes = slide.speaker_notes
        visual = slide.visual
        has_result_facts = bool(visual and visual.result_table)
        if text_issue:
            if has_result_facts:
                bullets = bullets[:-1] if len(bullets) > 1 else bullets
            else:
                english = is_english(self.language)
                bullets = [self._shorten(bullet, 85 if english else 28) for bullet in bullets[:3]]
                speaker_notes = self._shorten(speaker_notes, 350 if english else 100)
            if visual and visual.description:
                visual = visual.model_copy(
                    update={"description": self._shorten(visual.description, 140)}
                )
        prefix = preparation_label(self.language).strip()
        examiner_issue = requirement.trigger == "Examiner" or any("预答辩" in message for message in requirement.messages)
        if examiner_issue and prefix not in speaker_notes:
            english = is_english(self.language)
            focus = next((message for message in requirement.messages
                          if message.startswith(examiner_marker(self.language))), None)
            if english:
                question = focus.removeprefix(examiner_marker(self.language)) if focus else "Be ready to explain the supporting evidence."
                preparation = f"\n{prefix} {clip_text(question, 180)}"
            else:
                question = focus.removeprefix(examiner_marker(self.language)) if focus else "准备解释本页证据。"
                preparation = f"\n{prefix}{clip_text(question, 80)}"
            limit = 600 if english else 180
            if has_result_facts or len(speaker_notes) + len(preparation) <= limit:
                speaker_notes = speaker_notes + preparation
            else:
                # Keep the appended note; trim the original text instead of the new line.
                budget = max(0, limit - len(preparation))
                speaker_notes = self._shorten(speaker_notes, budget) + preparation
        return slide.model_copy(
            update={
                "bullets": bullets,
                "speaker_notes": speaker_notes,
                "visual": visual,
            }
        )

    @staticmethod
    def _shorten(text: str, limit: int) -> str:
        if numeric_statements([text]):
            return text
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

    def __init__(self, chat: ChatClient, fallback: SlideReviser | None = None, *, language: str = "zh") -> None:
        self.chat = chat
        self.language = language
        self.fallback = fallback or HeuristicSlideReviser(language)
        self.warnings: list[str] = []

    def take_warnings(self) -> list[str]:
        """Return and clear fallback notices produced since the last call."""
        items, self.warnings = self.warnings, []
        return items

    def revise(self, slide: SlideSpec, requirement: RevisionRequest) -> SlideSpec:
        if slide.visual and slide.visual.result_table:
            return self.fallback.revise(slide, requirement)
        evidence_note = "\n".join(
            f"- {message}" for message in requirement.messages
        )
        system = (
            "你是答辩 PPT 的单页修订 Agent。只改当前页的文字，不改变页面 ID、"
            "视觉对象和证据范围。根据质检问题或预答辩关注点，删减重复、压缩过长"
            "文案，让页面更适合投影；不要编造论文没有的事实。"
            "需要保留的含数值陈述请完整照抄，保持指标、单位、数值以及比较关系。"
            f"{bullet_rule(self.language)}. {notes_rule(self.language)}."
            "只输出 JSON：{\"slide\": {\"title\": \"...\", \"key_message\": \"...\", "
            "\"bullets\": [\"...\"], \"speaker_notes\": \"...\"}}。"
        )
        if is_english(self.language):
            system += " Write all slide text and speaker notes in English, even when QA feedback is in Chinese."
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
        last_error = ""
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
                    clean_bullets.append(clip_text(text, bullet_limit(self.language)))
                notes = str(raw.get("speaker_notes", "")).strip()
                if not notes:
                    raise ValueError("修订结果缺少 speaker_notes")
                title = str(raw.get("title") or slide.title).strip()
                key_message = str(raw.get("key_message") or slide.key_message).strip()
                require_english_prose(self.language, title, key_message, notes, *clean_bullets)
                return slide.model_copy(
                    update={
                        "title": title,
                        "key_message": key_message,
                        "bullets": clean_bullets,
                        "speaker_notes": notes,
                    }
                )
            except Exception as exc:
                last_error = str(exc) or type(exc).__name__
                continue
        reason = f"：{last_error}" if last_error else ""
        self.warnings.append(f"{slide.slide_id} 的模型修订两次未通过校验，已回退离线改写{reason}")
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
        examiner: ExaminerReport | None = None,
        *,
        examine: Callable[[DeckSpec], ExaminerReport] | None = None,
        evidence: EvidenceIndex | None = None,
        initial_render: tuple[RenderReceipt, QAReport] | None = None,
        on_render: Callable[[DeckSpec, RenderReceipt], None] | None = None,
    ) -> RevisionOutcome:
        current = deck.model_copy(deep=True)

        def render(deck_spec: DeckSpec, directory: Path) -> RenderReceipt:
            receipt = self.renderer.render(deck_spec, directory)
            if on_render is not None:
                try:
                    on_render(deck_spec, receipt)
                except Exception:  # noqa: BLE001 - snapshots are best-effort hooks
                    pass
            return receipt

        if initial_render is None:
            receipt = render(current, Path(output_dir) / "round-00")
            qa = self.reviewer.review(current, receipt)
        else:
            receipt, qa = initial_render
        best = RevisionOutcome(current, qa, receipt, renders=1, examiner=examiner)
        if self.max_rounds == 0:
            return best

        attempted_questions: set[tuple[str, str]] = set()
        for round_number in range(1, self.max_rounds + 1):
            requests = [
                request for request in self._requests(current, qa, best.examiner)
                if request.trigger != "Examiner"
                or any((request.slide_id, message) not in attempted_questions for message in request.messages)
            ]
            if not requests:
                break
            revised = current.model_copy(deep=True)
            by_id = {slide.slide_id: slide for slide in revised.slides}
            applied: list[RevisionRequest] = []
            for request in requests[: self.max_slides]:
                slide = by_id.get(request.slide_id)
                if slide is None:
                    continue
                try:
                    candidate = measure_agent("reviser", self.reviser.revise, slide, request)
                except Exception as exc:
                    best.warnings.append(f"{request.slide_id} 修订失败：{exc}")
                    continue
                take_warnings = getattr(self.reviser, "take_warnings", None)
                if take_warnings is not None:
                    best.warnings.extend(take_warnings())
                if request.trigger == "Examiner":
                    attempted_questions.update((request.slide_id, message) for message in request.messages)
                if candidate == slide or (evidence and rewrite_number_issues(slide, candidate, evidence)):
                    continue
                by_id[request.slide_id] = candidate
                applied.append(request)
            if not applied:
                break
            revised.slides = [by_id[slide.slide_id] for slide in revised.slides]
            revised.validate_outline()
            revised.validate_layouts()
            receipt = render(
                revised,
                Path(output_dir) / f"round-{round_number:02d}",
            )
            qa = self.reviewer.review(revised, receipt)
            record = RevisionRecord(
                round=round_number,
                slide_ids=[request.slide_id for request in applied],
                trigger=" + ".join(dict.fromkeys(request.trigger for request in applied)),
                before_blocking=len(best.qa.blocking),
                after_blocking=len(qa.blocking),
                before_overflow=len(getattr(best.receipt, "overflow_slides", [])),
                after_overflow=len(getattr(receipt, "overflow_slides", [])),
                passed=qa.passed,
            )
            best.renders += 1
            if self._better(qa, receipt, best.qa, best.receipt):
                best.revisions.append(record)
                current = revised
                best.deck = revised
                best.qa = qa
                best.receipt = receipt
                if examine:
                    best.examiner = examine(revised)
            else:
                break
            if qa.passed and not self._examiner_requests(best.examiner, current.output_language):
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
            grouped = self._examiner_requests(examiner, deck.output_language)
            trigger = "Examiner"
        return [
            RevisionRequest(slide_id, messages, trigger)
            for slide_id, messages in grouped.items()
            if any(slide.slide_id == slide_id for slide in deck.slides)
        ]

    def _examiner_requests(self, examiner, language: str = "zh") -> dict[str, list[str]]:
        if not self.use_examiner or examiner is None:
            return {}
        grouped: dict[str, list[str]] = {}
        for question in examiner.questions:
            if getattr(question.difficulty, "value", "") != "hard":
                continue
            for slide_id in question.related_slide_ids:
                grouped.setdefault(slide_id, []).append(
                    f"{examiner_marker(language)}{question.question}"
                )
        return grouped

    @staticmethod
    def _better(qa, receipt, best_qa, best_receipt) -> bool:
        score = (len(qa.blocking), len(getattr(receipt, "overflow_slides", [])), len(qa.issues))
        best = (
            len(best_qa.blocking),
            len(getattr(best_receipt, "overflow_slides", [])),
            len(best_qa.issues),
        )
        return score <= best


def build_slide_reviser(offline: bool = False, *, language: str = "zh") -> SlideReviser:
    if offline or not os.getenv("LLM_API_KEY") or not os.getenv("LLM_MODEL"):
        return HeuristicSlideReviser(language)
    return LLMSlideReviser(ChatClient(), language=language)

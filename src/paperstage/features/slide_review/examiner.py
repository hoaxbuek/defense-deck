import json
import os
from typing import Callable


from ...llm.chat import ChatClient
from ...language import clip_text, is_english, require_english_prose
from ...domain.models import (
    DeckSpec,
    DefenseQuestion,
    EvidenceIndex,
    EvidenceKind,
    ExaminerReport,
    QuestionDifficulty,
)

_TOPIC_KEYWORDS = {
    "方法": ("方法", "框架", "设计", "模型", "method", "framework", "design"),
    "结果": ("结果", "实验", "评估", "性能", "results", "evaluation", "performance"),
    "局限": ("局限", "结论", "讨论", "limitations", "conclusion", "discussion"),
    "贡献": ("目标", "贡献", "创新", "goals", "contribution"),
    "复现": ("实验", "方法", "设置", "experiment", "method", "setup"),
}


class HeuristicExaminer:
    def examine(self, deck: DeckSpec, evidence: EvidenceIndex) -> ExaminerReport:
        english = is_english(deck.output_language)
        weak_points = [
            item.summary or item.quote
            for item in evidence.items
            if item.kind == EvidenceKind.LIMITATION
        ][:5]
        for slide in deck.slides:
            if not slide.evidence_ids:
                weak_points.append(f"{slide.title} lacks direct evidence." if english else f"{slide.title} 缺少直接证据")

        specifications = (
            ("方法", "为什么选择这套方法，而不是现有基线？", "考察方法选择依据", QuestionDifficulty.HARD),
            ("结果", "实验结果是否足以支持论文的核心结论？", "考察结果与结论的对应关系", QuestionDifficulty.HARD),
            ("局限", "当前研究有哪些局限，可能如何影响结论？", "考察研究边界", QuestionDifficulty.MEDIUM),
            ("贡献", "相比现有工作，你的主要贡献是什么？", "考察创新点表达", QuestionDifficulty.MEDIUM),
            ("复现", "如果换一个数据集或实验环境，结果是否仍然成立？", "考察泛化能力", QuestionDifficulty.HARD),
        )
        if english:
            specifications = (
                ("方法", "Why did you choose this method over the baseline?", "Justify the method choice.", QuestionDifficulty.HARD),
                ("结果", "Which results support the main conclusion, and how?", "Connect the evidence to the claim.", QuestionDifficulty.HARD),
                ("局限", "What are the main limitations, and how do they affect the conclusion?", "Define the scope of the findings.", QuestionDifficulty.MEDIUM),
                ("贡献", "What is the main contribution compared with prior work?", "Explain the contribution.", QuestionDifficulty.MEDIUM),
                ("复现", "Would you expect similar results on another dataset or environment?", "Discuss generalizability.", QuestionDifficulty.HARD),
            )
        questions: list[DefenseQuestion] = []
        for index, (topic, question, rationale, difficulty) in enumerate(
            specifications,
            start=1,
        ):
            related = self._related_slides(topic, deck)
            evidence_ids = [
                evidence_id
                for slide_id in related
                for slide_id_obj in deck.slides
                if slide_id_obj.slide_id == slide_id
                for evidence_id in slide_id_obj.evidence_ids
            ][:4]
            items = evidence.require(evidence_ids)
            answer_points = [
                clip_text(" ".join((item.summary or item.quote).split()), 180 if english else 120)
                for item in items
            ][:3] or [self._slide_message(related, deck)]
            questions.append(
                DefenseQuestion(
                    question_id=f"Q-{index:02d}",
                    question=question,
                    rationale=rationale,
                    related_slide_ids=related,
                    evidence_ids=evidence_ids,
                    difficulty=difficulty,
                    answer_points=answer_points,
                )
            )
        return ExaminerReport(questions=questions, weak_points=weak_points)

    @staticmethod
    def _related_slides(topic: str, deck: DeckSpec) -> list[str]:
        keywords = _TOPIC_KEYWORDS[topic]
        matched = [
            slide.slide_id
            for slide in deck.slides
            if any(
                keyword in f"{slide.title} {slide.key_message}".casefold()
                for keyword in keywords
            )
        ]
        if matched:
            return matched[:2]
        return [deck.slides[0].slide_id, deck.slides[-1].slide_id]

    @staticmethod
    def _slide_message(slide_ids: list[str], deck: DeckSpec) -> str:
        for slide in deck.slides:
            if slide.slide_id == slide_ids[0]:
                return slide.key_message
        return deck.slides[0].key_message


class OpenAICompatibleExaminer:
    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        complete: Callable[[str, str], str] | None = None,
        max_evidence: int = 80,
        client: ChatClient | None = None,
    ) -> None:
        self.max_evidence = max(1, max_evidence)
        self._client = client or ChatClient(
            model=model,
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            complete=complete,
        )
        self.model = self._client.model
        self.api_key = self._client.api_key
        self.base_url = self._client.base_url
        self.timeout = self._client.timeout
        self._complete = complete

    def examine(self, deck: DeckSpec, evidence: EvidenceIndex) -> ExaminerReport:
        system = (
            "你是论文答辩评委。根据答辩材料和证据，提出 5-8 个有压力但公平的问题，"
            "标出对应页面和证据，并给出回答要点。只能引用给定的 slide_id 和 evidence_id，"
            "不要编造论文内容。只输出 JSON："
            '{"questions": [{"question": "...", "rationale": "...", '
            '"related_slide_ids": ["S01"], "evidence_ids": ["EV-001"], '
            '"difficulty": "easy|medium|hard", "answer_points": ["..."]}], '
            '"weak_points": ["..."]}。'
        )
        if is_english(deck.output_language):
            system += " Write the questions, rationales, answer points and weak points in English."
        user = json.dumps(
            {
                "deck": self._deck_payload(deck),
                "evidence": self._evidence_payload(deck, evidence),
            },
            ensure_ascii=False,
        )
        last_error = ""
        for _ in range(2):
            prompt = user
            if last_error:
                prompt += f"\n上次输出不合格：{last_error}\n请只输出修正后的 JSON。"
            try:
                content = (
                    self._complete(system, prompt)
                    if self._complete
                    else self._chat(system, prompt)
                )
                report = self._parse(content, deck, evidence)
                for question in report.questions:
                    require_english_prose(deck.output_language, question.question, question.rationale, *question.answer_points)
                require_english_prose(deck.output_language, *report.weak_points)
                return report
            except Exception as exc:
                last_error = str(exc)
        raise ValueError(f"Examiner 生成失败：{last_error}")

    def _chat(self, system: str, user: str) -> str:
        return self._client.complete(system, user)

    @staticmethod
    def _deck_payload(deck: DeckSpec) -> dict:
        slides = []
        for slide in deck.slides:
            entry = {
                "slide_id": slide.slide_id,
                "title": slide.title,
                "key_message": slide.key_message,
                "bullets": slide.bullets,
                "speaker_notes": slide.speaker_notes[:400],
                "evidence_ids": slide.evidence_ids,
            }
            if slide.visual is not None:
                entry["visual"] = {
                    "kind": slide.visual.kind.value,
                    "description": slide.visual.description[:240],
                    "evidence_id": slide.visual.evidence_id,
                }
            slides.append(entry)
        return {
            "paper": {
                "title": deck.paper.title,
                "authors": deck.paper.authors[:5],
                "language": deck.paper.language,
            },
            "output_language": deck.output_language,
            "slides": slides,
        }

    def _evidence_payload(self, deck: DeckSpec, evidence: EvidenceIndex) -> list[dict]:
        cited = {
            evidence_id
            for slide in deck.slides
            for evidence_id in (
                *slide.evidence_ids,
                *([slide.visual.evidence_id] if slide.visual and slide.visual.evidence_id else []),
            )
        }
        kind_rank = {
            EvidenceKind.LIMITATION: 0,
            EvidenceKind.RESULT: 1,
            EvidenceKind.METHOD: 2,
            EvidenceKind.CONTRIBUTION: 3,
            EvidenceKind.TABLE: 4,
            EvidenceKind.PROBLEM: 5,
        }
        ordered = sorted(
            evidence.items,
            key=lambda item: (
                0 if item.evidence_id in cited else 1,
                kind_rank.get(item.kind, 9),
                item.page or 0,
                item.evidence_id,
            ),
        )[: self.max_evidence]
        return [
            {
                "evidence_id": item.evidence_id,
                "kind": item.kind.value,
                "text": (item.summary or item.quote)[:360],
                "citation": item.citation,
            }
            for item in ordered
        ]

    @staticmethod
    def _json_object(text: str) -> dict:
        return ChatClient.json_object(text)

    def _parse(
        self,
        content: str,
        deck: DeckSpec,
        evidence: EvidenceIndex,
    ) -> ExaminerReport:
        data = self._json_object(content)
        raw_questions = data.get("questions")
        if not isinstance(raw_questions, list) or not 3 <= len(raw_questions) <= 12:
            raise ValueError("questions 必须是 3-12 个问题的数组")

        slide_ids = {slide.slide_id for slide in deck.slides}
        questions: list[DefenseQuestion] = []
        for index, raw in enumerate(raw_questions, start=1):
            if not isinstance(raw, dict):
                raise ValueError("每个问题必须是对象")
            question = str(raw.get("question", "")).strip()
            if not question:
                raise ValueError("问题不能为空")
            related = raw.get("related_slide_ids", [])
            evidence_ids = raw.get("evidence_ids", [])
            answer_points = raw.get("answer_points", [])
            if not isinstance(related, list) or any(
                not isinstance(slide_id, str) for slide_id in related
            ):
                raise ValueError("related_slide_ids 必须是字符串数组")
            if not set(related).issubset(slide_ids):
                raise ValueError("问题引用了不存在的页面")
            if not isinstance(evidence_ids, list) or any(
                not isinstance(evidence_id, str) for evidence_id in evidence_ids
            ):
                raise ValueError("evidence_ids 必须是字符串数组")
            if not set(evidence_ids).issubset(evidence.ids):
                raise ValueError("问题引用了不存在的证据")
            if not isinstance(answer_points, list):
                raise ValueError("answer_points 必须是数组")
            difficulty = raw.get("difficulty", "medium")
            if difficulty not in {item.value for item in QuestionDifficulty}:
                raise ValueError("difficulty 不合法")
            questions.append(
                DefenseQuestion(
                    question_id=f"Q-{index:02d}",
                    question=question,
                    rationale=str(raw.get("rationale", "")).strip(),
                    related_slide_ids=related,
                    evidence_ids=evidence_ids,
                    difficulty=difficulty,
                    answer_points=[str(point).strip() for point in answer_points],
                )
            )
        weak_points = data.get("weak_points", [])
        if not isinstance(weak_points, list):
            raise ValueError("weak_points 必须是数组")
        return ExaminerReport(
            questions=questions,
            weak_points=[str(point).strip() for point in weak_points],
        )


def build_examiner(offline: bool = False):
    if offline or not os.getenv("LLM_API_KEY") or not os.getenv("LLM_MODEL"):
        return HeuristicExaminer()
    return OpenAICompatibleExaminer()

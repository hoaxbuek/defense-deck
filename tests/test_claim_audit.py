import json

from paperstage.domain.models import (
    DeckSpec,
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    IssueSeverity,
    Outline,
    OutlineSlide,
    PaperMeta,
    QACategory,
    QAIssue,
    QAReport,
    SlideSpec,
)
from paperstage.features.slide_review.claims import (
    audit_deck,
    extract_claims,
    merge_claim_audit,
    unsourced_numbers,
)
from paperstage.fixtures.demo import build_demo_project


def _fixture_deck():
    project = build_demo_project()
    base = project.require_deck()
    slides = [
        base.slides[0].model_copy(update={
            "key_message": "本文方法在 ImageNet 上准确率为 99.9%。",
            "bullets": ["实验证明了跨场景泛化能力。"],
            "speaker_notes": "备注里有一个不应抽取的 777.7%。",
            "evidence_ids": ["EV-001"], "visual": None,
        }),
        base.slides[1].model_copy(update={
            "key_message": "本方法仅在一个数据集上进行过评估。",
            "bullets": ["背景章节介绍了研究动机。"],
            "evidence_ids": ["EV-002"], "visual": None,
        }),
    ]
    deck = base.model_copy(update={"slides": slides})
    from paperstage.domain.models import EvidenceItem, EvidenceKind
    evidence = EvidenceIndex(
        paper=deck.paper,
        items=[
            EvidenceItem(evidence_id="EV-001", kind=EvidenceKind.RESULT, section="实验",
                         quote="本文方法在 ImageNet 数据集上的准确率为 92.1%。",
                         summary="ImageNet 准确率 92.1%。"),
            EvidenceItem(evidence_id="EV-002", kind=EvidenceKind.LIMITATION, section="局限",
                         quote="本工作仅在 ImageNet 一个数据集上评估，尚未验证跨场景泛化能力。",
                         summary="仅在一个数据集评估。"),
        ],
    )
    return deck, evidence


def test_table_percent_header_supplies_percent_unit():
    from paperstage.domain.models import EvidenceItem, EvidenceKind

    item = EvidenceItem(
        evidence_id="EV-001", kind=EvidenceKind.TABLE, section="结果",
        quote="Method | Accuracy (%) | Baseline | 91 | Proposed | 94",
        table_rows=[["Method", "Accuracy (%)"], ["Baseline", "91"], ["Proposed", "94"]],
        table_header_rows=1,
    )
    assert unsourced_numbers("基线与本文方法分别为 91% 和 94%，提升 3 个百分点。", [item]) == []
    assert unsourced_numbers("本文准确率为 99.9%。", [item]) == ["99.9%"]


def test_partial_verdict_blocks_unrevised_claim():
    deck, evidence = _fixture_deck()
    clean_deck = deck.model_copy(update={"slides": [deck.slides[1]]})
    claims = extract_claims(clean_deck)
    model = lambda s, u: json.dumps({"results": [
        {"claim_id": claims[0]["claim_id"], "verdict": "partial", "evidence_ids": ["EV-002"], "reason": "仅部分支持"},
        {"claim_id": claims[1]["claim_id"], "verdict": "supported", "evidence_ids": ["EV-002"], "reason": "支持"},
    ]}, ensure_ascii=False)
    report = audit_deck(clean_deck, evidence, complete=model, offline=False)
    merged = merge_claim_audit(build_demo_project(), report)

    assert report.passed is False
    partial_issue = next(issue for issue in merged.qa.issues if issue.origin == "claim-audit")
    assert partial_issue.severity == IssueSeverity.ERROR


def test_unescaped_reason_quotes_recover_only_structured_fields():
    deck, evidence = _fixture_deck()
    clean_deck = deck.model_copy(update={"slides": [deck.slides[1]]})
    claims = extract_claims(clean_deck)
    malformed = (
        '{"results":['
        '{"claim_id":"' + claims[0]["claim_id"] + '","verdict":"supported",'
        '"evidence_ids":["EV-002"],"reason":"证据明确写"仅在一个数据集"，符合 claim"},'
        '{"claim_id":"' + claims[1]["claim_id"] + '","verdict":"supported",'
        '"evidence_ids":["EV-002"],"reason":"证据支持研究背景表述"}]}'
    )
    report = audit_deck(clean_deck, evidence, complete=lambda s, u: malformed, offline=False, batch_size=6, max_workers=1)

    assert report.complete is True and report.passed is True
    assert [item.verdict for item in report.claims] == ["supported", "supported"]
    assert report.claims[0].evidence_ids == ["EV-002"]
    assert "恢复" in report.claims[0].reason


def test_extract_claims_uses_visible_claims_and_slide_evidence():
    deck, _ = _fixture_deck()
    claims = extract_claims(deck)

    assert len(claims) == 4
    assert all("777.7" not in item["text"] for item in claims)
    assert claims[0]["evidence_ids"] == ["EV-001"]
    assert claims[2]["evidence_ids"] == ["EV-002"]
    assert len({item["claim_id"] for item in claims}) == len(claims)


def test_numeric_mismatch_blocks_before_model_can_override():
    deck, evidence = _fixture_deck()
    seen = []

    def complete(system, user):
        payload = json.JSONDecoder().raw_decode(user.lstrip())[0]
        seen.extend(item["claim_id"] for item in payload["claims"])
        results = []
        for item in payload["claims"]:
            results.append({
                "claim_id": item["claim_id"],
                "verdict": "supported",
                "evidence_ids": item["allowed_evidence_ids"],
                "reason": "直接支持",
            })
        return json.dumps({"results": results}, ensure_ascii=False)

    report = audit_deck(deck, evidence, complete=complete, offline=False)
    target = next(item for item in report.claims if item.text.startswith("本文方法在 ImageNet"))

    assert target.verdict == "contradicted"
    assert target.numeric_unsupported == ["99.9%"]
    assert target.claim_id not in seen
    assert report.passed is False


def test_model_cannot_borrow_other_claims_evidence_and_retries():
    deck, evidence = _fixture_deck()
    calls = []

    def complete(system, user):
        calls.append(user)
        payload = json.JSONDecoder().raw_decode(user.lstrip())[0]
        if len(calls) == 1:
            return json.dumps({"results": [
                {"claim_id": payload["claims"][0]["claim_id"], "verdict": "supported",
                 "evidence_ids": ["EV-002"], "reason": "借错证据"}
            ]}, ensure_ascii=False)
        return json.dumps({"results": [
            {"claim_id": item["claim_id"], "verdict": "supported",
             "evidence_ids": item["allowed_evidence_ids"], "reason": "本组证据支持"}
            for item in payload["claims"]
        ]}, ensure_ascii=False)

    report = audit_deck(deck, evidence, complete=complete, offline=False, batch_size=1, max_workers=1)
    first_claim = next(item for item in report.claims if item.slide_id == "S01" and "99.9" not in item.text)

    assert len(calls) == 4  # 1 numeric pre-check skipped; 1 model batch retried + 2 later batches
    assert first_claim.verdict == "supported"
    assert first_claim.evidence_ids == ["EV-001"]
    assert any(item.verdict == "contradicted" and "99.9" in item.text for item in report.claims)


def test_persistent_invalid_model_output_is_unverified_and_strict_policy_applies():
    deck, evidence = _fixture_deck()
    slides = [deck.slides[0].model_copy(update={"key_message": "方法效果仍需更多实验验证。", "bullets": []}), deck.slides[1]]
    deck = deck.model_copy(update={"slides": slides})

    def bad_model(system, user):
        return json.dumps({"results": [{"claim_id": "unknown", "verdict": "supported", "evidence_ids": ["EV-001"]}]})

    relaxed = audit_deck(deck, evidence, complete=bad_model, offline=False, batch_size=20, max_workers=1)
    strict = audit_deck(deck, evidence, complete=bad_model, offline=False, batch_size=20, max_workers=1, strict=True)

    assert relaxed.complete is False and relaxed.passed is True
    assert any(item.verdict == "unverified" for item in relaxed.claims)
    assert strict.passed is False


def test_offline_audit_and_qa_merge_replaces_only_claim_issues():
    deck, evidence = _fixture_deck()
    project = build_demo_project()
    project.qa = QAReport(issues=[
        QAIssue(issue_id="QA-001", category=QACategory.RENDER, severity=IssueSeverity.ERROR, message="render error"),
        QAIssue(issue_id="QA-800", category=QACategory.EVIDENCE, severity=IssueSeverity.ERROR, message="old claim", origin="claim-audit"),
    ])

    report = audit_deck(deck, evidence, offline=True)
    merged = merge_claim_audit(project, report)

    assert report.complete is False
    assert report.passed is False
    assert any(issue.issue_id == "QA-001" for issue in merged.qa.issues)
    claim_issues = [issue for issue in merged.qa.issues if issue.origin == "claim-audit"]
    assert len(claim_issues) >= 2
    assert all(issue.category == QACategory.EVIDENCE for issue in claim_issues)
    assert all(issue.issue_id != "QA-800" or issue.message != "old claim" for issue in merged.qa.issues)
    assert merged.claim_audit == report

    clean_project = project.model_copy(update={"qa": QAReport()})
    clean_report = audit_deck(deck.model_copy(update={"slides": [
        deck.slides[1], deck.slides[1].model_copy(update={"slide_id": "S03", "key_message": "本方法仍有评估范围限制。", "bullets": []}),
    ]}), evidence, offline=True)
    clean_merged = merge_claim_audit(clean_project, clean_report)
    assert clean_report.passed is True and clean_merged.qa.passed is True


def test_audit_separates_fabricated_numbers_from_missing_citations():
    paper = PaperMeta(title="T")
    evidence = EvidenceIndex(paper=paper, items=[
        EvidenceItem(evidence_id="EV-001", kind=EvidenceKind.METHOD, section="方法",
                     quote="本文提出三层协作结构。"),
        EvidenceItem(evidence_id="EV-002", kind=EvidenceKind.RESULT, section="实验",
                     quote="任务通过率相比基线提升 18.6%。"),
    ])
    outline = Outline(slides=[OutlineSlide(
        slide_id="S01", title="方法", objective="o", key_message="k",
        duration_seconds=60, evidence_ids=["EV-001"],
    )])
    deck = DeckSpec(paper=paper, outline=outline, slides=[SlideSpec(
        slide_id="S01", title="方法", key_message="三层结构带来 18.6% 的提升",
        bullets=["结构清晰"], evidence_ids=["EV-001"],
    )])

    uncited = next(
        item for item in audit_deck(deck, evidence, offline=True).claims
        if item.numeric_uncited or item.numeric_unsupported
    )
    assert uncited.verdict == "partial"
    assert uncited.numeric_uncited == ["18.6%"]
    assert uncited.numeric_unsupported == []
    assert "EV-002" in uncited.reason

    deck.slides[0].key_message = "三层结构带来 42.7% 的提升"
    fabricated = next(
        item for item in audit_deck(deck, evidence, offline=True).claims
        if item.numeric_uncited or item.numeric_unsupported
    )
    assert fabricated.verdict == "contradicted"
    assert fabricated.numeric_unsupported == ["42.7%"]
    assert fabricated.numeric_uncited == []
    assert "编造" in fabricated.reason

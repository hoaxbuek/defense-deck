from paperstage.domain.models import EvidenceItem, EvidenceKind, ResultClaim, SlideSpec, VisualKind, VisualSpec
from paperstage.domain.results import format_result_statement
from paperstage.features.slide_review.result_evidence import result_evidence_links
from paperstage.rendering.charts import NativeChartPlanner


def _result_slide(rows, *, original=True, asset_path=None):
    source = EvidenceItem(
        evidence_id="EV-001", kind=EvidenceKind.TABLE, section="Results", quote="Table 1",
        table_rows=rows if original else None, asset_path=asset_path,
    )
    table = NativeChartPlanner.extract("Results", rows, source.evidence_id, language="en")
    baseline, proposed = table.series[0].cells[:2]
    slide = SlideSpec(
        slide_id="S01", title="Results", evidence_ids=[source.evidence_id],
        key_message=format_result_statement(baseline, proposed, language="en"),
        bullets=[format_result_statement(proposed, language="en")],
        visual=VisualSpec(
            kind=VisualKind.CHART, description="Accuracy comparison", evidence_id=source.evidence_id,
            table_rows=rows, result_table=table,
        ),
    )
    return slide, source, baseline, proposed


def test_legacy_link_requires_unique_method_metric_and_value():
    slide, source, baseline, proposed = _result_slide([
        ["Method", "Accuracy (%)", "Recall (%)"], ["Baseline", "91", "91"], ["Proposed", "94", "94"],
    ])
    links = result_evidence_links(slide, source, language="en")
    assert [link["fact_ids"] for link in links] == [[baseline.fact_id, proposed.fact_id], [proposed.fact_id]]

    changed = slide.model_copy(update={"key_message": slide.key_message.replace("Accuracy", "Recall")})
    assert [link["fact_ids"] for link in result_evidence_links(changed, source, language="en")] == [[proposed.fact_id]]


def test_persisted_comparison_disambiguates_duplicate_original_rows():
    slide, source, baseline, proposed = _result_slide([
        ["Method", "Accuracy (%)"], ["Baseline", "91"], ["Proposed", "94"], ["Proposed", "94"],
    ])
    assert result_evidence_links(slide, source, language="en") == []
    slide.result_claims = (ResultClaim(fact_id=baseline.fact_id, compare_to=proposed.fact_id),)
    link, bullet = result_evidence_links(slide, source, language="en")
    assert link["fact_ids"] == [baseline.fact_id, proposed.fact_id]
    assert bullet["fact_ids"] == [proposed.fact_id]

    slide.key_message = "Accuracy increased by 3 percentage points."
    assert result_evidence_links(slide, source, language="en") == [bullet]


def test_recognized_table_links_require_original_crop_and_consistent_cells():
    rows = [["Method", "Accuracy (%)"], ["Baseline", "91"], ["Proposed", "94"]]
    slide, source, _, _ = _result_slide(rows, original=False, asset_path="table.png")
    assert result_evidence_links(slide, source, language="en")
    assert result_evidence_links(slide, source.model_copy(update={"asset_path": None}), language="en") == []
    updated = source.model_copy(update={"table_rows": [["Method", "Accuracy (%)"], ["Baseline", "91"], ["Proposed", "95"]]})
    assert result_evidence_links(slide, updated, language="en") == []


def test_repeated_sentence_links_every_occurrence():
    slide, source, baseline, proposed = _result_slide([
        ["Method", "Accuracy (%)"], ["Baseline", "91"], ["Proposed", "94"],
    ])
    slide.bullets = [slide.key_message]

    links = result_evidence_links(slide, source, language="en")

    assert [link["text"] for link in links] == [slide.key_message, slide.key_message]
    assert [link["fact_ids"] for link in links] == [
        [baseline.fact_id, proposed.fact_id],
        [baseline.fact_id, proposed.fact_id],
    ]


def test_trailing_punctuation_keeps_link():
    slide, source, baseline, proposed = _result_slide([
        ["Method", "Accuracy (%)"], ["Baseline", "91"], ["Proposed", "94"],
    ])
    slide.bullets = [slide.bullets[0] + "。"]

    links = result_evidence_links(slide, source, language="en")

    assert [link["text"] for link in links] == [slide.key_message, slide.bullets[0]]
    assert links[1]["fact_ids"] == [proposed.fact_id]

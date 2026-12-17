from collections import defaultdict
from itertools import permutations

from ...domain.models import EvidenceItem, ResultFact, SlideSpec
from ...domain.results import format_result_statement


def _normalize(text: str) -> str:
    return " ".join(text.split()).rstrip("。.")


def _matches_table(rows: list[list[str]], fact: ResultFact) -> bool:
    return (
        fact.row <= len(rows)
        and fact.column <= len(rows[fact.row - 1])
        and rows[fact.row - 1][fact.column - 1].strip() == fact.cell_text.strip()
    )


def result_evidence_links(slide: SlideSpec, source: EvidenceItem, *, language: str) -> list[dict]:
    visual = slide.visual
    if not visual or not visual.result_table or visual.evidence_id != source.evidence_id:
        return []
    table = visual.result_table
    if table.evidence_id != source.evidence_id:
        return []

    # Charts created from OCR keep the recognized rows beside the original image.
    rows = source.table_rows or (visual.table_rows if source.asset_path else None)
    if not rows or (source.table_rows and visual.table_rows and source.table_rows != visual.table_rows):
        return []

    key = _normalize(slide.key_message)
    bullets = {_normalize(text) for text in slide.bullets}
    candidates: dict[str, set[tuple[str, ...]]] = defaultdict(set)

    def add(wanted: set[str], first: ResultFact, second: ResultFact | None = None):
        facts = (first, second) if second else (first,)
        sentence = _normalize(format_result_statement(first, second, language=language))
        if sentence in wanted and all(_matches_table(rows, fact) for fact in facts):
            candidates[sentence].add(tuple(fact.fact_id for fact in facts))

    if slide.result_claims:
        for index, claim in enumerate(slide.result_claims):
            try:
                first, second = table.resolve(claim)
            except ValueError:
                continue
            if index == 0:
                add({key}, first, second)
            add(bullets, first)
            if second:
                add(bullets, second)
    else:
        # Older decks stored the full result table but did not retain the selected IDs.
        # Only recover a link if the current wording corresponds to exactly one set of cells.
        comparable = defaultdict(list)
        for series in table.series:
            for fact in series.cells:
                if fact:
                    add(bullets | {key}, fact)
                    comparable[(fact.column, fact.metric, fact.dataset, fact.unit)].append(fact)
        for group in comparable.values():
            for first, second in permutations(group, 2):
                if first.method.casefold() != second.method.casefold():
                    add({key}, first, second)

    links = []
    for text in [slide.key_message, *slide.bullets]:
        all_matches = candidates.get(_normalize(text), set())
        if len(all_matches) == 1:
            fact_ids, = all_matches
            links.append({"text": text, "evidence_id": source.evidence_id, "fact_ids": list(fact_ids)})
    return links

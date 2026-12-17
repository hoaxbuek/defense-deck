import json

from PIL import Image

from paperstage.domain.models import (
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    PaperMeta,
)
from paperstage.features.writing.table_reader import TableReader, transcribe_tables


def test_table_reader_parses_rows(tmp_path) -> None:
    image = tmp_path / "table.png"
    Image.new("RGB", (200, 100), "white").save(image)
    reader = TableReader(
        complete=lambda system, user: json.dumps(
            {"rows": [["Layer", "Complexity"], ["Self-Attention", "O(n2)"]]}
        )
    )

    rows = reader.read(image)

    assert rows == [["Layer", "Complexity"], ["Self-Attention", "O(n2)"]]


def test_transcribe_tables_updates_index(tmp_path) -> None:
    image = tmp_path / "table.png"
    Image.new("RGB", (200, 100), "white").save(image)
    paper = PaperMeta(title="测试")
    index = EvidenceIndex(
        paper=paper,
        items=[
            EvidenceItem(
                evidence_id="EV-001",
                kind=EvidenceKind.TABLE,
                section="表",
                page=1,
                quote="表格",
                asset_path=str(image),
            )
        ],
    )
    reader = TableReader(
        complete=lambda system, user: json.dumps(
            {"rows": [["A", "B"], ["1", "2"]]}
        )
    )

    updated = transcribe_tables(index, reader)

    assert updated.items[0].table_rows == [["A", "B"], ["1", "2"]]

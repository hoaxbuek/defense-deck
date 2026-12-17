import re

from pydantic import BaseModel, ConfigDict, Field

from ...domain.models import EvidenceIndex, EvidenceItem
from ...language import OutputLanguage, detect_paper_language


class OutlineVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str = Field(pattern=r"^[0-9a-f]{64}$")


class OutlineLanguageChange(OutlineVersion):
    language: OutputLanguage
    use_online_model: bool = False


def evidence_in_language(index: EvidenceIndex, language: OutputLanguage) -> list[EvidenceItem]:
    script = re.compile(r"[A-Za-z]" if language == "en" else r"[\u3400-\u9fff]")
    return [
        item for item in index.items
        if script.search(item.quote) and detect_paper_language(item.quote) == language
    ]

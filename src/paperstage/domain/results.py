from ..language import is_english
from .models import ResultFact


def format_result_statement(fact: ResultFact, other: ResultFact | None = None, *, language: str = "zh") -> str:
    if is_english(language):
        scope = f" on {fact.dataset}" if fact.dataset else ""
        if other:
            return f"{fact.metric}{scope}: {fact.method} {fact.display_value}, {other.method} {other.display_value}"
        return f"{fact.method}{scope}: {fact.metric} {fact.display_value}"
    scope = f"在 {fact.dataset} 上" if fact.dataset else ""
    if other:
        return (
            f"{fact.method}与{other.method}{scope}的{fact.metric}"
            f"分别为 {fact.display_value} 和 {other.display_value}"
        )
    return f"{fact.method}{scope}的{fact.metric}为 {fact.display_value}"

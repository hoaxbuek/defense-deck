import os


def model_timeout(default: float = 120.0) -> float:
    raw = os.getenv("LLM_TIMEOUT") or os.getenv("LOL_MODEL_TIMEOUT")
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError("LLM_TIMEOUT 必须是数字") from exc
    if value <= 0:
        raise ValueError("LLM_TIMEOUT 必须大于 0")
    return value

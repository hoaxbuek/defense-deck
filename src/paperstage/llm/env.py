import logging
import os

from dotenv import load_dotenv as _dotenv_load

logger = logging.getLogger(__name__)


def safe_load_dotenv(*args, **kwargs) -> bool:
    """Load .env when readable; ignore permission/OS errors in restricted environments."""
    try:
        return bool(_dotenv_load(*args, **kwargs))
    except OSError as exc:
        logger.debug("跳过无法读取的 .env 文件：%s", exc)
        return False


def model_timeout(default: float = 120.0) -> float:
    raw = os.getenv("LLM_TIMEOUT")
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError("LLM_TIMEOUT 必须是数字") from exc
    if value <= 0:
        raise ValueError("LLM_TIMEOUT 必须大于 0")
    return value

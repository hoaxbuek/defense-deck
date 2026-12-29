import json
import logging
import os
import re
import time
from typing import Callable

import httpx

from .env import model_timeout
from .usage import UsageSnapshot, UsageTracker
from ..workflow.metrics import measure_model

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_DEFAULT_MAX_RETRIES = 2
_DEFAULT_RETRY_BASE_SECONDS = 0.5
_MAX_RETRY_WAIT_SECONDS = 30.0


def _env_non_negative_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _env_positive_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def retry_wait_seconds(attempt: int, response: httpx.Response | None = None) -> float:
    """Compute bounded exponential backoff, honoring numeric Retry-After when present."""
    if response is not None:
        raw_after = (response.headers.get("Retry-After") or "").strip()
        if raw_after:
            try:
                wait = float(raw_after)
                if wait >= 0:
                    return min(wait, _MAX_RETRY_WAIT_SECONDS)
            except ValueError:
                pass
    base = _env_positive_float("LLM_RETRY_BASE_SECONDS", _DEFAULT_RETRY_BASE_SECONDS)
    return min(base * (2**attempt), _MAX_RETRY_WAIT_SECONDS)


def is_retryable_status(status_code: int) -> bool:
    return status_code in _RETRYABLE_STATUS_CODES


def _extract_chat_content(data: object) -> str:
    if not isinstance(data, dict):
        raise ValueError("模型返回体不是 JSON 对象")
    if isinstance(data.get("error"), dict):
        message = data["error"].get("message") or str(data["error"])
        raise ValueError(f"模型接口返回错误：{message}")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("模型返回缺少 choices")
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    raw_content = message.get("content") if isinstance(message, dict) else None
    if isinstance(raw_content, list):
        parts = [
            part.get("text", "")
            for part in raw_content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]
        content = "\n".join(part for part in parts if part.strip())
    elif isinstance(raw_content, str):
        content = raw_content
    else:
        content = ""
    if not content.strip():
        raise ValueError("模型返回了空内容")
    return content.strip()


def request_chat(
    base_url,
    api_key,
    timeout,
    model,
    messages,
    tracker: UsageTracker | None = None,
    *,
    max_retries: int | None = None,
) -> str:
    retries = _env_non_negative_int("LLM_MAX_RETRIES", _DEFAULT_MAX_RETRIES) if max_retries is None else max(0, max_retries)
    with measure_model(model) as usage:
        response: httpx.Response | None = None
        for attempt in range(retries + 1):
            try:
                with httpx.Client(trust_env=False, timeout=timeout) as client:
                    response = client.post(
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {api_key}"},
                        json={"model": model, "messages": messages},
                    )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt >= retries:
                    raise
                wait = retry_wait_seconds(attempt)
                logger.warning("模型请求网络异常（第 %d/%d 次重试，%.2fs 后）：%s", attempt + 1, retries, wait, exc)
                time.sleep(wait)
                continue
            if is_retryable_status(response.status_code) and attempt < retries:
                wait = retry_wait_seconds(attempt, response)
                logger.warning(
                    "模型接口返回 %d（第 %d/%d 次重试，%.2fs 后）",
                    response.status_code, attempt + 1, retries, wait,
                )
                time.sleep(wait)
                continue
            break
        assert response is not None
        response.raise_for_status()
        data = response.json()
        returned = data.get("usage") if isinstance(data, dict) else None
        if isinstance(returned, dict):
            usage.update(returned)
        content = _extract_chat_content(data)
        if tracker is not None:
            tracker.record(
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", 0),
                total_tokens=usage.get("total_tokens"),
            )
        return content


class ChatClient:
    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        complete: Callable[[str, str], str] | None = None,
        vision_model: str | None = None,
        usage: UsageTracker | None = None,
    ) -> None:
        self.model = model or os.getenv("LLM_MODEL", "")
        self.vision_model = (
            vision_model
            or os.getenv("LLM_VISION_MODEL")
            or self.model
        )
        self.api_key = api_key or os.getenv("LLM_API_KEY", "")
        self.base_url = (
            base_url or os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1"
        ).rstrip("/")
        self.timeout = timeout or model_timeout()
        self._complete = complete
        self.usage = usage or UsageTracker()
        if complete is None:
            if not self.model:
                raise ValueError("缺少 LLM_MODEL")
            if not self.api_key:
                raise ValueError("缺少 LLM_API_KEY")

    def complete(self, system: str, user: str) -> str:
        if self._complete:
            self.usage.record()
            return self._complete(system, user)
        return self._request(
            self.model,
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        )

    def complete_vision(self, system: str, prompt: str, data_url: str) -> str:
        if self._complete:
            self.usage.record()
            return self._complete(system, prompt)
        return self._request(
            self.vision_model,
            [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
        )

    def _request(self, model: str, messages: list[dict]) -> str:
        return request_chat(self.base_url, self.api_key, self.timeout, model, messages, self.usage)

    def usage_snapshot(self) -> UsageSnapshot:
        return self.usage.snapshot()

    @staticmethod
    def json_object(text: str) -> dict:
        def parse(value: str) -> dict:
            data = json.loads(value)
            if not isinstance(data, dict):
                raise ValueError("模型返回的 JSON 不是对象")
            return data

        stripped = text.strip()
        try:
            return parse(stripped)
        except (ValueError, TypeError):
            pass
        fenced = re.search(r"```(?:json)?\s*(.+?)```", stripped, re.DOTALL)
        if fenced:
            try:
                return parse(fenced.group(1).strip())
            except (ValueError, TypeError):
                pass
        start = stripped.find("{")
        if start < 0:
            raise ValueError(f"模型没有返回 JSON：{text[:120]}")
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(stripped)):
            char = stripped[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return parse(stripped[start:index + 1])
                    except (ValueError, TypeError):
                        break
        raise ValueError(f"模型没有返回合法 JSON：{text[:120]}")

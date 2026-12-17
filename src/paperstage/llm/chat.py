import json
import os
import re
from typing import Callable

import httpx

from .env import model_timeout
from .usage import UsageSnapshot, UsageTracker
from ..workflow.metrics import measure_model


def request_chat(base_url, api_key, timeout, model, messages, tracker: UsageTracker | None = None) -> str:
    with measure_model(model) as usage:
        with httpx.Client(trust_env=False, timeout=timeout) as client:
            response = client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={"model": model, "messages": messages},
            )
        response.raise_for_status()
        data = response.json()
        returned = data.get("usage")
        if isinstance(returned, dict):
            usage.update(returned)
        content = data["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError("模型返回了空内容")
        if tracker is not None:
            tracker.record(
                prompt_tokens=usage.get("prompt_tokens", 0),
                completion_tokens=usage.get("completion_tokens", 0),
                total_tokens=usage.get("total_tokens"),
            )
        return content.strip()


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
            or os.getenv("LOL_VISION_MODEL")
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

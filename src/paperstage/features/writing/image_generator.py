import base64
import os
from pathlib import Path
from typing import Protocol

import httpx

from ...llm.env import model_timeout
from ...workflow.metrics import measure_model


class ImageGenerator(Protocol):
    def generate(self, prompt: str, output_path: Path) -> Path: ...


class OpenAICompatibleImageGenerator:
    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        size: str = "1536x1024",
    ) -> None:
        self.model = model or os.getenv("IMAGE_MODEL") or os.getenv("LLM_IMAGE_MODEL") or ""
        self.api_key = (
            api_key
            or os.getenv("IMAGE_API_KEY")
            or os.getenv("LLM_API_KEY")
            or ""
        )
        self.base_url = (
            base_url
            or os.getenv("IMAGE_BASE_URL")
            or os.getenv("LLM_BASE_URL")
            or "https://api.openai.com/v1"
        ).rstrip("/")
        self.timeout = timeout or model_timeout()
        self.size = size
        if not self.model:
            raise ValueError("缺少 IMAGE_MODEL")

    def generate(self, prompt: str, output_path: Path) -> Path:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        payload = {
            "model": self.model,
            "prompt": prompt,
            "n": 1,
            "size": self.size,
        }
        with measure_model(self.model) as usage:
            with httpx.Client(trust_env=False, timeout=self.timeout) as client:
                response = client.post(
                    f"{self.base_url}/images/generations",
                    headers=headers,
                    json=payload,
                )
                response.raise_for_status()
                result = response.json()
                if isinstance(result.get("usage"), dict):
                    usage.update(result["usage"])
                data = result["data"][0]
                if data.get("b64_json"):
                    image_bytes = base64.b64decode(data["b64_json"])
                elif data.get("url"):
                    image = client.get(data["url"])
                    image.raise_for_status()
                    image_bytes = image.content
                else:
                    raise ValueError("图片接口没有返回 b64_json 或 url")
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(image_bytes)
        return output_path


def build_image_generator() -> ImageGenerator | None:
    if not (os.getenv("IMAGE_MODEL") or os.getenv("LLM_IMAGE_MODEL")):
        return None
    return OpenAICompatibleImageGenerator()

import base64
import json
import os
from pathlib import Path
from typing import Callable

import httpx

from ..llm.env import model_timeout
from ..domain.models import EvidenceItem, EvidenceIndex, EvidenceKind


class TableReader:
    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        complete: Callable[[str, str], str] | None = None,
    ) -> None:
        self.model = (
            model
            or os.getenv("LLM_VISION_MODEL")
            or os.getenv("LOL_VISION_MODEL")
            or os.getenv("LLM_MODEL")
            or ""
        )
        self.api_key = api_key or os.getenv("LLM_API_KEY", "")
        self.base_url = (
            base_url or os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1"
        ).rstrip("/")
        self.timeout = timeout or model_timeout()
        self._complete = complete
        if complete is None:
            if not self.model:
                raise ValueError("缺少 LLM_VISION_MODEL 或 LLM_MODEL")
            if not self.api_key:
                raise ValueError("缺少 LLM_API_KEY")

    def read(self, image_path: Path) -> list[list[str]]:
        path = Path(image_path)
        if not path.is_file():
            raise FileNotFoundError(f"表格图片不存在：{path}")
        mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        prompt = (
            "把这张论文表格图片转录成可编辑数据。"
            "保留表头、行顺序、数字、单位、引用编号和公式；使用空字符串表示空单元格。"
            "不要总结，不要遗漏行。只输出 JSON："
            '{"rows": [["表头1", "表头2"], ["...", "..."]]}。'
        )
        last_error = ""
        for _ in range(2):
            try:
                if self._complete:
                    content = self._complete(prompt, str(path))
                else:
                    content = self._chat(prompt, f"data:{mime};base64,{encoded}")
                return self._parse(content)
            except Exception as exc:
                last_error = str(exc)
        raise ValueError(f"表格转录失败 {path.name}：{last_error}")

    def _chat(self, prompt: str, data_url: str) -> str:
        headers = {"Authorization": f"Bearer {self.api_key}"}
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": "你是论文表格转录器，只输出严格 JSON。",
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": data_url},
                        },
                    ],
                },
            ],
        }
        with httpx.Client(trust_env=False, timeout=self.timeout) as client:
            response = client.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
            )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError("模型返回了空内容")
        return content.strip()

    @staticmethod
    def _parse(content: str) -> list[list[str]]:
        start, end = content.find("{"), content.rfind("}")
        if start < 0 or end <= start:
            raise ValueError(f"模型没有返回 JSON：{content[:120]}")
        data = json.loads(content[start : end + 1])
        raw_rows = data.get("rows")
        if not isinstance(raw_rows, list):
            raise ValueError("rows 必须是数组")
        rows: list[list[str]] = []
        for raw in raw_rows:
            if not isinstance(raw, list):
                raise ValueError("每一行必须是数组")
            rows.append([str(cell).strip()[:200] for cell in raw])
        if not 2 <= len(rows) <= 40:
            raise ValueError("表格行数必须在 2-40 之间")
        width = max(len(row) for row in rows)
        if not 2 <= width <= 16:
            raise ValueError("表格列数必须在 2-16 之间")
        rows = [row + [""] * (width - len(row)) for row in rows]
        return rows


def transcribe_tables(index: EvidenceIndex, reader: TableReader) -> EvidenceIndex:
    items: list[EvidenceItem] = []
    cache: dict[str, list[list[str]]] = {}
    for item in index.items:
        if (
            item.kind == EvidenceKind.TABLE
            and item.asset_path
            and not item.table_rows
        ):
            rows = cache.get(item.asset_path)
            if rows is None:
                rows = reader.read(Path(item.asset_path))
                cache[item.asset_path] = rows
            item = item.model_copy(update={"table_rows": rows})
        items.append(item)
    return index.model_copy(update={"items": items})

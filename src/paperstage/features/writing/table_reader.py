import base64
import json
import os
from pathlib import Path
from typing import Callable


from ...llm.chat import ChatClient
from ...domain.models import EvidenceItem, EvidenceIndex, EvidenceKind


class TableReader:
    def __init__(
        self,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        complete: Callable[[str, str], str] | None = None,
        client: ChatClient | None = None,
    ) -> None:
        vision_model = model or os.getenv("LLM_VISION_MODEL") or os.getenv("LLM_MODEL") or ""
        if client is not None:
            self._client = client
        elif complete is not None:
            self._client = ChatClient(
                model=vision_model,
                vision_model=vision_model,
                api_key=api_key,
                base_url=base_url,
                timeout=timeout,
                complete=complete,
            )
        else:
            if not vision_model:
                raise ValueError("缺少 LLM_VISION_MODEL 或 LLM_MODEL")
            self._client = ChatClient(
                model=vision_model,
                vision_model=vision_model,
                api_key=api_key,
                base_url=base_url,
                timeout=timeout,
            )
        self.model = self._client.vision_model
        self.api_key = self._client.api_key
        self.base_url = self._client.base_url
        self.timeout = self._client.timeout
        self._complete = complete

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
            attempt_prompt = prompt if not last_error else f"{prompt}\n上次输出不合格：{last_error}\n请只输出修正后的 JSON。"
            try:
                if self._complete:
                    content = self._complete(attempt_prompt, str(path))
                else:
                    content = self._chat(attempt_prompt, f"data:{mime};base64,{encoded}")
                return self._parse(content)
            except Exception as exc:
                last_error = str(exc)
        raise ValueError(f"表格转录失败 {path.name}：{last_error}")

    def _chat(self, prompt: str, data_url: str) -> str:
        return self._client.complete_vision(
            "你是论文表格转录器，只输出严格 JSON。",
            prompt,
            data_url,
        )

    @staticmethod
    def _parse(content: str) -> list[list[str]]:
        data = ChatClient.json_object(content)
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

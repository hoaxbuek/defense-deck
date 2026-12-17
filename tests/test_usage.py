from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from threading import Barrier

import httpx
import pytest

from paperstage.llm.chat import ChatClient
from paperstage.workflow.metrics import JobMetrics, current_metrics, measure_agent


def test_chat_client_counts_calls_for_offline_completer() -> None:
    chat = ChatClient(complete=lambda system, user: '{"ok": true}')

    chat.complete("system", "user")
    chat.complete("system", "user")

    usage = chat.usage_snapshot()
    assert usage.calls == 2
    assert usage.total_tokens == 0


def test_model_usage_is_attributed_to_each_parallel_agent(monkeypatch):
    monkeypatch.setenv("PAPERSTAGE_MODEL_PRICES", '{"model-a":[2,4]}')
    barrier = Barrier(2)

    def reply(request):
        barrier.wait(timeout=4)
        return httpx.Response(200, json={
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            "choices": [{"message": {"content": "ok"}}],
        })

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(reply), **kwargs))
    chat = ChatClient(model="model-a", api_key="test")
    metrics = JobMetrics()
    token = current_metrics.set(metrics)
    try:
        with ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(copy_context().run, measure_agent, role, chat.complete, "system", "user")
                       for role in ("text", "visual")]
            assert [future.result() for future in futures] == ["ok", "ok"]
    finally:
        current_metrics.reset(token)
    summary = metrics.snapshot()
    assert summary["agents"]["text"]["calls"] == summary["agents"]["visual"]["calls"] == 1
    assert [entry["role"] for entry in summary["models"]] == ["text", "visual"]
    for call in summary["models"]:
        assert call["input_tokens"] == 10 and call["output_tokens"] == 5
        assert call["estimated_cost_usd"] == pytest.approx(0.00004)

import json
import math
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from threading import Lock
from time import perf_counter


@dataclass
class _Counters:
    calls: int = 0
    failed_calls: int = 0
    elapsed_ms: float = 0.0
    calls_with_usage: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    priced_calls: int = 0
    estimated_cost_usd: float | None = None


def _price_table():
    try:
        raw = json.loads(os.getenv("PAPERSTAGE_MODEL_PRICES", "{}"))
    except ValueError:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        name: pair for name, pair in raw.items() if isinstance(pair, list) and len(pair) == 2
        and all(type(n) in (int, float) and 0 <= n < 1_000_000 and math.isfinite(n) for n in pair)
    }


class JobMetrics:
    def __init__(self):
        self._started = self._phase_started = perf_counter()
        self._phase = ""
        self._phases = {}
        self._agents = {}
        self._models = {}
        self._prices = _price_table()
        self._lock = Lock()

    def set_phase(self, phase):
        if phase != self._phase:
            now = perf_counter()
            if self._phase:
                self._phases[self._phase] = self._phases.get(self._phase, 0.0) + (now-self._phase_started)*1000
            self._phase = phase
            self._phase_started = now

    def record(self, role, model, elapsed, failed, usage):
        with self._lock:
            counters = (self._models.setdefault((role, model), _Counters()) if model is not None
                        else self._agents.setdefault(role, _Counters()))
            counters.calls += 1
            counters.failed_calls += failed
            counters.elapsed_ms += elapsed
            input_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
            output_tokens = usage.get("completion_tokens", usage.get("output_tokens"))
            if not all(type(n) is int and n >= 0 for n in (input_tokens, output_tokens)):
                return
            counters.calls_with_usage += 1
            counters.input_tokens = (counters.input_tokens or 0) + input_tokens
            counters.output_tokens = (counters.output_tokens or 0) + output_tokens
            if model in self._prices:
                input_price, output_price = self._prices[model]
                counters.priced_calls += 1
                counters.estimated_cost_usd = ((counters.estimated_cost_usd or 0)
                                               + (input_price*input_tokens + output_price*output_tokens)/1_000_000)

    def snapshot(self):
        self.set_phase("")
        with self._lock:
            return {
                "elapsed_ms": round((perf_counter()-self._started)*1000, 2),
                "phase_ms": {name: round(duration, 2) for name, duration in self._phases.items()},
                "agents": {role: asdict(stats) | {"elapsed_ms": round(stats.elapsed_ms, 2)}
                           for role, stats in sorted(self._agents.items())},
                "models": [{"role": role, "model": model, **asdict(stats), "elapsed_ms": round(stats.elapsed_ms, 2)}
                           for (role, model), stats in sorted(self._models.items())],
            }


current_metrics: ContextVar[JobMetrics | None] = ContextVar("paperstage_metrics", default=None)
_current_role: ContextVar[str] = ContextVar("paperstage_agent_role", default="model")


def measure_agent(role, operation, *args, **kwargs):
    metrics = current_metrics.get()
    if metrics is None:
        return operation(*args, **kwargs)
    token = _current_role.set(role)
    started = perf_counter()
    failed = True
    try:
        result = operation(*args, **kwargs)
        failed = False
        return result
    finally:
        _current_role.reset(token)
        metrics.record(role, None, (perf_counter()-started)*1000, failed, {})


@contextmanager
def measure_model(model):
    metrics = current_metrics.get()
    usage = {}
    if metrics is None:
        yield usage
        return
    started = perf_counter()
    failed = True
    try:
        yield usage
        failed = False
    finally:
        metrics.record(_current_role.get(), model, (perf_counter()-started)*1000, failed, usage)

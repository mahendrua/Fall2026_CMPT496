"""
@file token_controls_test.py
@brief Token optimization, phase 1: shared request limiting, the
       daily-quota breaker, per-stage thinking levels and run-log measurement.

No API calls: providers are fakes raising or returning canned answers.
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import llm, llm_controls  # noqa: E402
from backend import token_usage  # noqa: E402


@pytest.fixture(autouse=True)
def clean_controls(monkeypatch):
    monkeypatch.setattr(llm_controls, "dotenv_values", lambda path: {})
    for name in ("CHECKPOINT_MAX_REQUESTS_PER_MINUTE", "CHECKPOINT_THINKING"):
        monkeypatch.delenv(name, raising=False)
    llm_controls.BREAKER.reset()
    llm_controls.LIMITER.reset()
    yield
    llm_controls.BREAKER.reset()
    llm_controls.LIMITER.reset()


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

def test_the_limiter_spaces_a_burst_to_the_per_minute_limit():
    now = [100.0]
    limiter = llm_controls.RequestLimiter(clock=lambda: now[0])

    waits = [limiter.reserve(3) for _ in range(5)]

    assert waits[:3] == [0.0, 0.0, 0.0]
    assert waits[3] == pytest.approx(60.0) and waits[4] == pytest.approx(60.0)
    now[0] += 61                                          # the first three have left the window
    assert limiter.reserve(3) == 0.0                      # only the 4th and 5th are booked (at +60)
    assert limiter.reserve(3) == pytest.approx(59.0)      # a 4th in that window waits for the first to leave


def test_no_limit_means_no_wait():
    limiter = llm_controls.RequestLimiter()
    assert all(limiter.reserve(0) == 0 for _ in range(50))


@pytest.mark.parametrize("provider, env, expected", [
    ("google", None, 10), ("openai", None, 0), ("google", "30", 30), ("anthropic", "5", 5), ("google", "0", 0),
])
def test_requests_per_minute_defaults_and_overrides(monkeypatch, provider, env, expected):
    if env is not None:
        monkeypatch.setenv("CHECKPOINT_MAX_REQUESTS_PER_MINUTE", env)
    assert llm_controls.requests_per_minute(provider) == expected


class Quota429(Exception):
    def __init__(self, text):
        super().__init__(text)
        self.status_code = 429


class FakeBase:
    """Stands in for a LangChain chat model class under _retrying."""
    __name__ = "FakeBase"
    calls = 0
    error = None

    def _generate(self, *args, **kwargs):
        type(self).calls += 1
        if type(self).error:
            raise type(self).error
        return "answer"

    async def _agenerate(self, *args, **kwargs):
        return self._generate()


def retrying(provider="openai"):
    base = type("Base", (FakeBase,), {"calls": 0, "error": None})
    return llm._retrying.__wrapped__(base, llm.PROVIDER_NAMES[provider])


def test_a_daily_quota_error_stops_every_later_request():
    model_class = retrying()
    model_class.error = Quota429("Quota exceeded for metric: requests per day (RPD)")
    model = model_class()

    with pytest.raises(llm.DailyLimitError):
        model._generate()
    assert model_class.calls == 1

    model_class.error = None                       # the provider would answer now...
    with pytest.raises(llm.DailyLimitError):
        model._generate()                          # ...but nothing more is sent this run
    with pytest.raises(llm.DailyLimitError):
        asyncio.run(model._agenerate())
    assert model_class.calls == 1

    llm_controls.reset_run_state()                 # a new run may try again
    assert model._generate() == "answer"


def test_a_per_minute_429_is_still_retried(monkeypatch):
    model_class = retrying()
    attempts = []

    def flaky(self, *a, **k):
        attempts.append(1)
        if len(attempts) == 1:
            raise Quota429("Resource exhausted. Please retry in 0.01s")
        return "answer"

    model_class._generate_base = flaky
    base = model_class.__mro__[1]
    monkeypatch.setattr(base, "_generate", flaky)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    monkeypatch.setattr(llm, "_announce", lambda *a: None)

    assert model_class()._generate() == "answer"
    assert len(attempts) == 2 and llm_controls.BREAKER.tripped_by is None


def test_requests_wait_for_their_slot(monkeypatch):
    monkeypatch.setenv("CHECKPOINT_MAX_REQUESTS_PER_MINUTE", "2")
    slept = []
    monkeypatch.setattr(llm.time, "sleep", slept.append)
    model = retrying("google")()

    for _ in range(3):
        model._generate()

    assert len(slept) == 1 and slept[0] > 50          # the 3rd request waited for the window


# ---------------------------------------------------------------------------
# Thinking levels
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("model, stage, expected", [
    ("gemini-3-flash-preview", "condenser", {"thinking_level": "low"}),
    ("gemini-3-flash-preview", "validator", {}),                 # complex: provider default
    ("gemini-3-flash-preview", "test_generator", {}),
    ("gemini-2.5-flash", "judgement", {"thinking_budget": 512}),
    ("gemini-2.5-pro", "judgement", {}),                          # cannot go that low
])
def test_google_thinking_levels_by_stage(model, stage, expected):
    assert llm_controls.thinking_kwargs("google", model, stage) == expected


def test_other_providers_and_the_off_switch_keep_defaults(monkeypatch):
    assert llm_controls.thinking_kwargs("openai", "gpt-5", "condenser") == {}
    monkeypatch.setenv("CHECKPOINT_THINKING", "provider")
    assert llm_controls.thinking_kwargs("google", "gemini-3-flash-preview", "condenser") == {}


def test_injected_test_models_are_never_changed():
    fake = SimpleNamespace(model="gemini-3-flash-preview")
    assert llm.llm_for_stage(fake, "condenser") is fake


def test_real_google_models_get_a_low_thinking_copy(monkeypatch):
    pytest.importorskip("langchain_google_genai")
    config = llm.LLMConfig("google", "gemini-3-flash-preview", "test-key-not-used")
    base = llm.build_chat_model(config)
    light = llm.llm_for_stage(base, "condenser")

    # The agent's own model, with low thinking sent as a request option.
    assert light.base is base and light.options == {"thinking_level": "low"}
    assert base.thinking_level in (None, "")             # the original is unchanged
    assert llm.llm_for_stage(base, "validator") is base


@pytest.mark.parametrize("name", sorted(llm_controls.OPTIMIZATIONS))
def test_every_optimization_can_be_turned_off(monkeypatch, name):
    assert llm_controls.enabled(name)
    monkeypatch.setenv(f"CHECKPOINT_OPT_{name}", "off")
    assert not llm_controls.enabled(name)


# ---------------------------------------------------------------------------
# Run-log measurement
# ---------------------------------------------------------------------------

def test_run_log_separates_visible_and_thinking_tokens_and_counts_waits(tmp_path):
    run = token_usage.RunLog(tmp_path, "BankingTest", "full_pipeline")
    run.calls = [
        {"stage": "x", "step": "validator", "status": "success", "input_tokens": 3000, "output_tokens": 700,
         "thinking_tokens": 500},
        {"stage": "x", "step": "validator", "status": "failed", "input_tokens": None, "output_tokens": None,
         "thinking_tokens": None},
    ]
    run.add_wait("x", "429", 30)
    run.add_wait("x", "request_spacing", 6)
    run.add_wait("x", "daily_quota_blocked", 0)
    run.add_event("x", "validation_batch", {"items": 4})
    run.add_event("x", "rag_pipeline", {"pipeline": "corrective"})

    totals = run.to_dict()["totals"]

    assert totals["usage_source"] == "provider-reported"
    assert (totals["successful_calls"], totals["failed_calls"]) == (1, 1)
    assert totals["visible_output_tokens"] == 200 and totals["total_tokens"] == 3700   # no double counting
    assert totals["retries"] == 1 and totals["rate_limit_wait_seconds"] == 30
    assert totals["request_spacing_seconds"] == 6 and totals["requests_blocked_by_daily_quota"] == 1
    assert totals["tokens_by_step"]["validator"]["calls"] == 2
    assert totals["optimization_events"]["validation_batch"] == {"count": 1, "items": 4}
    assert run.to_dict()["rag_pipelines"] == ["corrective"]

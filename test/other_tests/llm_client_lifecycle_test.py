"""
@file llm_client_lifecycle_test.py
@brief Regression tests for "Cannot send a request, as the client has been
       closed." on the token-optimization branch.

Root cause: llm_for_stage() built the low-thinking model with model_copy(), a
shallow copy that shared the agent model's google-genai client.
ChatGoogleGenerativeAI.__del__ closes its client, so when the temporary copy
was garbage-collected (right after the directory context analyser's call) it
closed the agent's client, and every later call failed.

The real ChatGoogleGenerativeAI class and its real __del__ are used. Only the
network is faked: each model's client is a FakeGenaiClient that, like the
real SDK, refuses requests once closed. No API calls are made.
"""

import asyncio
import gc
import sys
from pathlib import Path

import pytest

pytest.importorskip("langchain_google_genai")

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from langchain_core.messages import AIMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatResult  # noqa: E402
from langchain_google_genai import ChatGoogleGenerativeAI  # noqa: E402

from agent import llm, llm_controls  # noqa: E402

CLOSED = "Cannot send a request, as the client has been closed."


class FakeAio:
    def __init__(self, owner):
        self.owner = owner

    async def aclose(self):
        self.owner.closed = True


class FakeGenaiClient:
    """What ChatGoogleGenerativeAI.__del__ touches: close() and aio.aclose()."""

    instances = []

    def __init__(self):
        self.closed = False
        self.requests = 0
        self.aio = FakeAio(self)
        FakeGenaiClient.instances.append(self)

    def close(self):
        self.closed = True

    def send(self):
        if self.closed:
            raise RuntimeError(CLOSED)
        self.requests += 1


class Quota429(Exception):
    def __init__(self, text):
        super().__init__(text)
        self.status_code = 429


@pytest.fixture(autouse=True)
def fake_network(monkeypatch):
    """Every Google model gets its own fake client; requests go through it."""
    monkeypatch.setattr(llm_controls, "dotenv_values", lambda path: {})
    for name in ("CHECKPOINT_THINKING", "CHECKPOINT_MAX_REQUESTS_PER_MINUTE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHECKPOINT_MAX_REQUESTS_PER_MINUTE", "0")
    llm_controls.BREAKER.reset()
    FakeGenaiClient.instances = []
    script = {"errors": []}           # exceptions to raise on the next requests

    original_init = ChatGoogleGenerativeAI.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.client = FakeGenaiClient()     # replaces the real SDK client (never used)

    def reply(self):
        if script["errors"]:
            raise script["errors"].pop(0)
        self.client.send()
        return ChatResult(generations=[ChatGeneration(message=AIMessage(
            content=f"ok ({getattr(self, 'thinking_level', None) or 'default'})"))])

    def generate(self, messages, stop=None, run_manager=None, **kwargs):
        return reply(self)

    async def agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        await asyncio.sleep(0)
        return reply(self)

    monkeypatch.setattr(ChatGoogleGenerativeAI, "__init__", init)
    monkeypatch.setattr(ChatGoogleGenerativeAI, "_generate", generate)
    monkeypatch.setattr(ChatGoogleGenerativeAI, "_agenerate", agenerate)
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    monkeypatch.setattr(llm, "_announce", lambda *a: None)
    yield script
    llm_controls.BREAKER.reset()
    gc.collect()


def agent_model(**kwargs):
    return llm.build_chat_model(llm.LLMConfig("google", "gemini-3-flash-preview", "test-key-not-sent"), **kwargs)


def ask(model, text="hi"):
    return model.invoke(text).content


async def aask(model, text="hi"):
    return (await model.ainvoke(text)).content


# ---------------------------------------------------------------------------
# The root cause, and that it is gone
# ---------------------------------------------------------------------------

def test_a_shallow_copy_closes_the_original_client_when_it_is_collected():
    # Documents the root cause with the library's own __del__: this is what
    # the old llm_for_stage did.
    base = agent_model()
    copy = base.model_copy(update={"thinking_level": "low"})
    assert copy.client is base.client
    del copy
    gc.collect()
    with pytest.raises(RuntimeError, match="client has been closed"):
        ask(base)


def test_the_directory_agent_sequence_no_longer_closes_the_agents_client():
    base = agent_model()
    assert ask(llm.llm_for_stage(base, "context_analyser")) == "ok (low)"   # temporary, then dropped
    gc.collect()
    assert ask(base) == "ok (default)"                                          # root summariser
    assert ask(llm.llm_for_stage(base, "judgement")) == "ok (low)"
    gc.collect()
    assert ask(base) == "ok (default)"                                          # business rules extractor


def test_stage_models_have_their_own_client_and_the_same_settings():
    base = agent_model(max_output_tokens=4096, timeout=30)
    light = llm.llm_for_stage(base, "condenser")

    assert light is not base and light.client is not base.client
    assert (light.model, light.max_output_tokens, light.timeout, light.max_retries) == \
        (base.model, base.max_output_tokens, base.timeout, base.max_retries)
    assert light.google_api_key.get_secret_value() == base.google_api_key.get_secret_value()
    assert light.thinking_level == "low" and base.thinking_level in (None, "")
    assert type(light) is type(base)                       # retries and redaction included
    assert llm.llm_for_stage(base, "judgement") is light   # one per base and thinking level
    assert llm.llm_for_stage(base, "validator") is base    # default-thinking stages use base


def test_repeated_requests_on_both_models():
    base = agent_model()
    for _ in range(25):
        assert ask(llm.llm_for_stage(base, "condenser")) == "ok (low)"
        assert ask(base) == "ok (default)"
        gc.collect()
    assert sum(c.requests for c in FakeGenaiClient.instances) == 50


def test_sequential_agents_and_pipeline_runs_in_one_session():
    for run in range(3):                      # three commands, each with new agents
        for _ in range(4):                    # file, directory, rules, unit tests
            base = agent_model()
            assert ask(llm.llm_for_stage(base, "judgement")) == "ok (low)"
            assert ask(base) == "ok (default)"
            del base
            gc.collect()
    # Every client used was open when used; the finished agents' clients are released.
    assert all(c.requests > 0 for c in FakeGenaiClient.instances)


def test_cleanup_releases_the_stage_model_with_its_agent():
    base = agent_model()
    llm.llm_for_stage(base, "condenser")
    key = id(base)
    assert key in llm._STAGE_MODELS
    clients = list(FakeGenaiClient.instances)
    del base
    gc.collect()
    assert key not in llm._STAGE_MODELS                     # no stale entry for a reused id()
    assert all(c.closed for c in clients)                  # both clients closed once nothing uses them


def test_concurrent_and_batched_requests_on_one_event_loop():
    base = agent_model()

    async def run():
        light = llm.llm_for_stage(base, "condenser")
        return await asyncio.gather(*([aask(base) for _ in range(6)] + [aask(light) for _ in range(6)]))

    loop = asyncio.new_event_loop()
    try:
        results = loop.run_until_complete(run())
    finally:
        loop.close()
    assert results.count("ok (default)") == 6 and results.count("ok (low)") == 6


def test_models_are_reused_across_event_loops():
    # Agents run each graph on a fresh event loop and close it afterwards.
    base = agent_model()
    for _ in range(3):
        loop = asyncio.new_event_loop()
        try:
            assert loop.run_until_complete(aask(llm.llm_for_stage(base, "judgement"))) == "ok (low)"
            assert loop.run_until_complete(aask(base)) == "ok (default)"
        finally:
            loop.close()
        gc.collect()


def test_cancellation_then_a_new_run(fake_network):
    base = agent_model()

    async def cancelled():
        task = asyncio.ensure_future(aask(llm.llm_for_stage(base, "condenser")))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancelled())
    gc.collect()
    restarted = agent_model()                 # the backend restarts the pipeline with new agents
    assert ask(llm.llm_for_stage(restarted, "condenser")) == "ok (low)"
    assert ask(restarted) == "ok (default)"


def test_a_temporary_rate_limit_is_retried_on_both_models(fake_network):
    base = agent_model()
    fake_network["errors"] = [Quota429("Resource exhausted, retry in 0.01s")]
    assert ask(llm.llm_for_stage(base, "condenser")) == "ok (low)"
    fake_network["errors"] = [Quota429("Resource exhausted, retry in 0.01s")]
    assert ask(base) == "ok (default)"
    assert llm_controls.BREAKER.tripped_by is None


def test_a_daily_quota_stops_both_models_until_the_next_run(fake_network):
    base = agent_model()
    light = llm.llm_for_stage(base, "condenser")
    fake_network["errors"] = [Quota429("Quota exceeded for metric: generate_content requests per day")]

    with pytest.raises(llm.DailyLimitError):
        ask(light)
    sent = sum(c.requests for c in FakeGenaiClient.instances)
    for model in (base, light):
        with pytest.raises(llm.DailyLimitError):
            ask(model)                                          # nothing more is sent
    assert sum(c.requests for c in FakeGenaiClient.instances) == sent

    llm_controls.reset_run_state()                              # next command
    assert ask(light) == "ok (low)" and ask(base) == "ok (default)"


def test_injected_test_models_and_other_providers_are_untouched():
    class Injected:
        model = "gemini-3-flash-preview"

    injected = Injected()
    assert llm.llm_for_stage(injected, "condenser") is injected


def test_a_stage_model_that_cannot_be_built_falls_back_to_the_agents_model(monkeypatch):
    base = agent_model()
    monkeypatch.setattr(llm, "_build_stage_model", lambda base, extra: (_ for _ in ()).throw(ValueError("x")))
    assert llm.llm_for_stage(base, "condenser") is base
    assert ask(base) == "ok (default)"

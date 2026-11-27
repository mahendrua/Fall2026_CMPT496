"""
@file llm_client_lifecycle_test.py
@brief Regression tests for "Cannot send a request, as the client has been
       closed." and the follow-up hang in "Generating directory summaries..."
       on the token-optimization branch.

Root cause: llm_for_stage() built the low-thinking model with model_copy(), a
shallow copy sharing the agent model's google-genai client.
ChatGoogleGenerativeAI.__del__ closes its client, so when the temporary copy
was garbage-collected (right after the directory context analyser's call) it
closed the agent's client, and every later call failed. The first fix built
a second model with its own client per agent, which then hung on the first
real request in the directory step.

Fix: no copy and no second model. llm_for_stage() returns the agent's own
model wrapped so each of the stage's requests carries the thinking level as
a request option (the Google model reads thinking_level per request): one
model and one client per agent, as on wyatt-ian-integration-fixed.

The real ChatGoogleGenerativeAI class and its real __del__ are used; only the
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
from pydantic import BaseModel  # noqa: E402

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


class Answer(BaseModel):
    value: str


@pytest.fixture(autouse=True)
def fake_network(monkeypatch):
    """Every Google model gets its own fake client; requests go through it."""
    monkeypatch.setattr(llm_controls, "dotenv_values", lambda path: {})
    monkeypatch.delenv("CHECKPOINT_THINKING", raising=False)
    monkeypatch.setenv("CHECKPOINT_MAX_REQUESTS_PER_MINUTE", "0")
    llm_controls.BREAKER.reset()
    FakeGenaiClient.instances = []
    script = {"errors": [], "levels": []}

    original_init = ChatGoogleGenerativeAI.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.client = FakeGenaiClient()     # replaces the real SDK client (never used)

    def reply(self, kwargs):
        if script["errors"]:
            raise script["errors"].pop(0)
        self.client.send()
        # As the real model does (_build_thinking_config): a request option
        # wins over the model's own setting.
        level = kwargs.get("thinking_level", getattr(self, "thinking_level", None)) or "default"
        script["levels"].append(level)
        if kwargs.get("response_json_schema"):
            text = Answer(value=level).model_dump_json()
        else:
            text = f"ok ({level})"
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=text))])

    def generate(self, messages, stop=None, run_manager=None, **kwargs):
        return reply(self, kwargs)

    async def agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        await asyncio.sleep(0)
        return reply(self, kwargs)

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


def structured(model, stage=None):
    chain = (llm.llm_for_stage(model, stage) if stage else model).with_structured_output(Answer)
    return chain.invoke("hi").value


# ---------------------------------------------------------------------------
# The root cause, and that it is gone
# ---------------------------------------------------------------------------

def test_a_shallow_copy_closes_the_original_client_when_it_is_collected():
    # Documents the root cause with the library's own __del__: this is what
    # the first token-optimization version of llm_for_stage did.
    base = agent_model()
    copy = base.model_copy(update={"thinking_level": "low"})
    assert copy.client is base.client
    del copy
    gc.collect()
    with pytest.raises(RuntimeError, match="client has been closed"):
        ask(base)


def test_the_directory_agent_sequence_works_with_one_client():
    base = agent_model()
    assert structured(base, "context_analyser") == "low"        # temporary stage object, then dropped
    gc.collect()
    assert structured(base) == "default"                        # root summariser
    assert structured(base, "judgement") == "low"
    gc.collect()
    assert structured(base) == "default"                        # business rules extractor
    assert len(FakeGenaiClient.instances) == 1                 # never a second client


def test_a_stage_uses_the_agents_own_model_and_client():
    base = agent_model(max_output_tokens=4096, timeout=30)
    light = llm.llm_for_stage(base, "condenser")

    assert light.base is base and light.client is base.client
    assert light.options == {"thinking_level": "low"}
    assert base.thinking_level in (None, "")                    # the agent's model is unchanged
    assert ask(light) == "ok (low)" and ask(base) == "ok (default)"
    assert llm.llm_for_stage(base, "validator") is base         # default-thinking stages use base
    assert len(FakeGenaiClient.instances) == 1


def test_repeated_requests_on_one_client():
    base = agent_model()
    for _ in range(25):
        assert structured(base, "condenser") == "low"
        assert structured(base) == "default"
        gc.collect()
    assert [c.requests for c in FakeGenaiClient.instances] == [50]


def test_sequential_agents_and_pipeline_runs_in_one_session():
    for run in range(3):                      # three commands, each with new agents
        for _ in range(4):                    # file, directory, rules, unit tests
            base = agent_model()
            assert structured(base, "judgement") == "low"
            assert structured(base) == "default"
            del base
            gc.collect()
    assert len(FakeGenaiClient.instances) == 12               # one per agent
    assert all(c.requests == 2 and c.closed for c in FakeGenaiClient.instances)   # used, then released


def test_dropping_a_stage_closes_nothing_and_the_agent_cleans_up_as_before():
    base = agent_model()
    light = llm.llm_for_stage(base, "condenser")
    assert ask(light) == "ok (low)"
    client = FakeGenaiClient.instances[0]
    del light
    gc.collect()
    assert not client.closed
    assert ask(base) == "ok (default)"
    del base
    gc.collect()
    assert client.closed


def test_concurrent_and_batched_requests_keep_their_own_thinking_level(fake_network):
    base = agent_model()

    async def run():
        return await asyncio.gather(*(
            [aask(llm.llm_for_stage(base, "judgement")) for _ in range(6)] + [aask(base) for _ in range(6)]
        ))

    loop = asyncio.new_event_loop()
    try:
        results = loop.run_until_complete(run())
    finally:
        loop.close()
    assert results.count("ok (low)") == 6 and results.count("ok (default)") == 6
    assert llm._REQUEST_OPTIONS.get() == {}                     # nothing left set afterwards
    assert ask(base) == "ok (default)"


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
    assert len(FakeGenaiClient.instances) == 1


def test_cancellation_then_a_new_run():
    base = agent_model()

    async def cancelled():
        task = asyncio.ensure_future(aask(llm.llm_for_stage(base, "condenser")))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert llm._REQUEST_OPTIONS.get() == {}

    asyncio.run(cancelled())
    gc.collect()
    restarted = agent_model()                 # the backend restarts the pipeline with new agents
    assert structured(restarted, "condenser") == "low"
    assert structured(restarted) == "default"


def test_a_temporary_rate_limit_is_retried_with_the_same_thinking_level(fake_network):
    base = agent_model()
    fake_network["errors"] = [Quota429("Resource exhausted, retry in 0.01s")]
    assert structured(base, "condenser") == "low"
    fake_network["errors"] = [Quota429("Resource exhausted, retry in 0.01s")]
    assert structured(base) == "default"
    assert llm_controls.BREAKER.tripped_by is None


def test_a_daily_quota_stops_every_request_until_the_next_run(fake_network):
    base = agent_model()
    fake_network["errors"] = [Quota429("Quota exceeded for metric: generate_content requests per day")]

    with pytest.raises(llm.DailyLimitError):
        ask(llm.llm_for_stage(base, "condenser"))
    sent = FakeGenaiClient.instances[0].requests
    for model in (base, llm.llm_for_stage(base, "judgement")):
        with pytest.raises(llm.DailyLimitError):
            ask(model)                                          # nothing more is sent
    assert FakeGenaiClient.instances[0].requests == sent

    llm_controls.reset_run_state()                              # next command
    assert ask(llm.llm_for_stage(base, "condenser")) == "ok (low)" and ask(base) == "ok (default)"


def test_injected_test_models_are_untouched():
    class Injected:
        model = "gemini-3-flash-preview"

    injected = Injected()
    assert llm.llm_for_stage(injected, "condenser") is injected


def test_thinking_off_switch_uses_the_agents_model_directly(monkeypatch):
    monkeypatch.setenv("CHECKPOINT_THINKING", "provider")
    base = agent_model()
    assert llm.llm_for_stage(base, "condenser") is base
    assert structured(base) == "default"

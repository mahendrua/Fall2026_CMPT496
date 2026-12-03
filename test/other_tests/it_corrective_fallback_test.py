"""
@file it_corrective_fallback_test.py
@brief Regression tests for the Corrective RAG fallbacks in the integration
       test agent (audit items C1 and C2).

C1: a failed grading request built CorrectorOutput with positional arguments,
    which Pydantic rejects, so one failed AI call crashed the whole step.
C2: a failed web-search step logged `rule.id`, a name that does not exist in
    web_searcher_node, so the error handler itself crashed.

No AI or network: the model and the search tool are fakes.
"""

import asyncio
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import IT_agent  # noqa: E402
from agent.structured_output.IT_output import (  # noqa: E402
    CorrectorOutput,
    WebQueries,
    WorkflowGroup,
)
from agent.structured_output.UT_output import ValidatedRule  # noqa: E402
from backend.log_redaction import install_log_redaction  # noqa: E402

SECRET = "sk-live-9f8A7b6C5d4E3f2G1h0J"

CODEBASE_CONTEXT = {
    "code_context": ["CODE"],
    "summary_context": ["SUMMARY"],
    "lsp_context": ["LSP"],
}


class FakeLLM:
    """
    Answers by schema: `grade` for CorrectorOutput, `queries` for WebQueries.
    Either may be an exception, which is raised instead of answered.
    """

    def __init__(self, grade=None, queries=None):
        self.grade = grade
        self.queries = queries

    def with_structured_output(self, schema, *args, **kwargs):
        if schema is CorrectorOutput:
            return _Answer(self.grade)
        if schema is WebQueries:
            return _Answer(self.queries)
        return _Answer(None)


class _Answer:
    def __init__(self, answer):
        self.answer = answer

    def _reply(self):
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    def invoke(self, messages):
        return self._reply()

    async def ainvoke(self, messages):
        return self._reply()


class Search:
    def __init__(self, error=None):
        self.error = error
        self.queries = []

    def invoke(self, query):
        self.queries.append(query)
        if self.error:
            raise self.error
        return [{"link": "https://example.test/docs", "title": "Docs", "snippet": "framework docs"}]


def workflow(name="Checkout"):
    rule = ValidatedRule.model_validate(dict(
        id=1,
        rule="Orders of 100.00 or more get 10% off.",
        source_directory=".",
        source_file_paths=["pricing.py"],
        explanation={"evidence": {"pricing.py": ["if subtotal >= 100"]}, "reasoning": "r"},
    ))
    return WorkflowGroup(workflow_name=name, workflow_description="Place an order.", rules=[rule])


@pytest.fixture
def agent_for(monkeypatch):
    """Builds an ITAgent around a fake model, with its own event loop."""
    monkeypatch.setattr(IT_agent, "WEB_QUERY_DELAY", 0)
    made = []

    def build(llm, search=None):
        agent = IT_agent.ITAgent(model=llm)
        agent._loop = asyncio.new_event_loop()
        agent._web_search = search
        made.append(agent)
        return agent

    yield build
    for agent in made:
        agent._loop.close()


@pytest.fixture
def redacted_logs(caplog):
    """The backend's log redaction, as main.py installs it, for one test."""
    previous = logging.getLogRecordFactory()
    install_log_redaction()
    caplog.set_level(logging.INFO, logger="agent.IT_agent")
    yield caplog
    logging.setLogRecordFactory(previous)


def grading_state(context=CODEBASE_CONTEXT):
    return {"workflow_groups": [workflow()], "workflow_contexts": {"Checkout": dict(context)}}


def search_state(decision="ambiguous", context=CODEBASE_CONTEXT):
    return {
        "workflow_groups": [workflow()],
        "workflow_contexts": {"Checkout": dict(context)},
        "corrective_decisions": {"Checkout": CorrectorOutput(decision=decision, reasoning="missing API docs")},
    }


# ---------------------------------------------------------------------------
# Grading (C1)
# ---------------------------------------------------------------------------

def test_grading_success_keeps_the_models_decision(agent_for):
    grade = CorrectorOutput(decision="correct", reasoning="the code under test is present")
    agent = agent_for(FakeLLM(grade=grade))

    decisions = agent.corrective_node(grading_state())["corrective_decisions"]

    assert decisions == {"Checkout": grade}
    assert IT_agent.route_after_correction({"corrective_decisions": decisions}) == "test_generator"


def test_grading_failure_falls_back_to_ambiguous_instead_of_crashing(agent_for):
    agent = agent_for(FakeLLM(grade=RuntimeError("429 rate limited")))

    decisions = agent.corrective_node(grading_state())["corrective_decisions"]

    fallback = decisions["Checkout"]
    assert isinstance(fallback, CorrectorOutput)
    assert fallback.decision == "ambiguous"
    assert fallback.reasoning == "Error: No reasoning"
    # Ambiguous context is topped up from the web, keeping the codebase context.
    assert IT_agent.route_after_correction({"corrective_decisions": decisions}) == "web_searcher"


# ---------------------------------------------------------------------------
# Web search (C2)
# ---------------------------------------------------------------------------

def test_web_search_success_adds_web_context_and_keeps_codebase_context(agent_for):
    search = Search()
    agent = agent_for(FakeLLM(queries=SimpleNamespace(queries=["python decimal quantize"])), search)

    out = agent.web_searcher_node(search_state())["workflow_contexts"]["Checkout"]

    assert search.queries == ["python decimal quantize"]
    assert {k: out[k] for k in CODEBASE_CONTEXT} == CODEBASE_CONTEXT
    assert out["web_context"] and "framework docs" in out["web_context"][0]


def test_query_writing_failure_falls_back_to_codebase_context(agent_for, redacted_logs):
    search = Search()
    agent = agent_for(FakeLLM(queries=RuntimeError("model unavailable")), search)

    out = agent.web_searcher_node(search_state())["workflow_contexts"]["Checkout"]

    assert out == CODEBASE_CONTEXT
    assert search.queries == []
    assert "Web context failed for workflow Checkout" in redacted_logs.text


def test_search_tool_failure_falls_back_to_codebase_context(agent_for):
    search = Search(error=ConnectionError("network unreachable"))
    agent = agent_for(FakeLLM(queries=SimpleNamespace(queries=["xunit theory inline data"])), search)

    out = agent.web_searcher_node(search_state())["workflow_contexts"]["Checkout"]

    assert search.queries == ["xunit theory inline data"]
    assert out == CODEBASE_CONTEXT


def test_missing_web_search_packages_fall_back_to_codebase_context(agent_for, monkeypatch, redacted_logs):
    # A None entry in sys.modules makes the import raise ImportError, as it
    # does when langchain-community or ddgs is not installed.
    monkeypatch.setitem(sys.modules, "langchain_community", None)
    monkeypatch.setitem(sys.modules, "langchain_community.tools", None)
    monkeypatch.setitem(sys.modules, "langchain_community.utilities", None)
    agent = agent_for(FakeLLM(queries=SimpleNamespace(queries=["pytest fixtures"])), search=None)

    out = agent.web_searcher_node(search_state())["workflow_contexts"]["Checkout"]

    assert out == CODEBASE_CONTEXT
    # Found once, before any search queries are written (Step 5, H7).
    assert "web search is unavailable" in redacted_logs.text


def test_workflows_graded_correct_are_not_searched_and_keep_their_context(agent_for):
    search = Search()
    agent = agent_for(FakeLLM(queries=RuntimeError("must not be asked")), search)

    out = agent.web_searcher_node(search_state(decision="correct"))["workflow_contexts"]["Checkout"]

    assert out == CODEBASE_CONTEXT
    assert search.queries == []


# ---------------------------------------------------------------------------
# No secrets in fallback output or logs
# ---------------------------------------------------------------------------

def test_failures_that_quote_a_secret_do_not_leak_it(agent_for, redacted_logs):
    leaky = RuntimeError(f'request failed: api_key = "{SECRET}"')

    grader = agent_for(FakeLLM(grade=leaky))
    decisions = grader.corrective_node(grading_state())["corrective_decisions"]

    searcher = agent_for(FakeLLM(queries=leaky), Search())
    contexts = searcher.web_searcher_node(search_state())["workflow_contexts"]

    assert SECRET not in decisions["Checkout"].reasoning
    assert SECRET not in str(contexts)
    assert redacted_logs.records, "the failures should be logged"
    assert SECRET not in redacted_logs.text

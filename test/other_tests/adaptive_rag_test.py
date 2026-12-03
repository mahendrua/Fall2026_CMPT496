"""
@file adaptive_rag_test.py
@brief Regression tests for Adaptive RAG (pre-merge audit item H2).

Before: both test agents classified one fixed C#/xUnit prompt template (the
integration one with unfilled placeholders such as `workflow.workflow_name`)
instead of the real rules, made one decision for the whole run, skipped all
retrieval when that decision was "simple", and described "complex" as needing
a web search that never happened.

After: every pipeline retrieves first; Adaptive then classifies each rule or
workflow from its own text, the target language and what was retrieved, and
retrieves more only for the items that need it.

No AI, vector database or network: the model and collections are fakes.
"""

import asyncio
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import IT_agent, UT_agent, adaptive_rag  # noqa: E402
from agent.structured_output.IT_output import WorkflowGroup  # noqa: E402
from agent.structured_output.UT_output import (  # noqa: E402
    AdaptiveDecision,
    AdaptiveDecisions,
    CorrectorOutput,
    MultiRetrievalOutput,
    ValidatedRule,
)

SIMPLE_RULE = "A discount cannot be negative."
COMPLEX_RULE = (
    "A refund is permitted only when the order was delivered within 30 days, "
    "the payment cleared, and the product is not marked final sale."
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeCollection:
    """Records every query; returns n distinct chunks for each query text."""

    def __init__(self, kind):
        self.kind = kind
        self.queries = []

    def count(self):
        return 100

    def query(self, query_texts, n_results):
        text = query_texts[0]
        self.queries.append((text, n_results))
        tag = "".join(ch for ch in text if ch.isalnum())[:24]
        docs = [f"{self.kind} {tag} #{i}" for i in range(n_results)]
        if self.kind == "code":
            metas = [{"file": f"src/{tag}_{i % 3}.py", "container": "Orders", "name": f"check_{i}"} for i in range(n_results)]
        else:
            metas = [{"path": f"src/{tag}_{i % 3}.py", "type": "file", "name": tag} for i in range(n_results)]
        return {"documents": [docs], "metadatas": [metas]}


class FakeLLM:
    """
    Answers structured-output calls by schema and records every prompt.

    classify(prompt) -> AdaptiveDecisions (or raises); plan(prompt) ->
    MultiRetrievalOutput; grade -> CorrectorOutput.
    """

    def __init__(self, classify=None, plan=None, grade=None):
        self.handlers = {
            AdaptiveDecisions: classify,
            MultiRetrievalOutput: plan or (lambda prompt: MultiRetrievalOutput(
                sufficient=False, missing="payment status", queries=["payment cleared status"])),
            CorrectorOutput: grade,
        }
        self.calls = {schema: [] for schema in self.handlers}

    def with_structured_output(self, schema, *args, **kwargs):
        llm = self

        class Bound:
            def invoke(self, messages):
                return llm._answer(schema, messages)

            async def ainvoke(self, messages):
                return llm._answer(schema, messages)

        return Bound()

    def _answer(self, schema, messages):
        # By name: IT_output and UT_output each define their own
        # MultiRetrievalOutput and CorrectorOutput classes.
        schema = next((known for known in self.handlers if known.__name__ == schema.__name__), schema)
        prompt = "\n".join(str(content) for _role, content in messages)
        self.calls.setdefault(schema, []).append(prompt)
        handler = self.handlers.get(schema)
        if handler is None:
            raise AssertionError(f"unexpected AI call for {schema.__name__}")
        return handler(prompt)


def by_keyword(prompt):
    """A stand-in classifier: refunds are complex, discounts simple."""
    decisions = []
    for block in prompt.split("[ID: ")[1:]:
        item_id, body = block.split("]", 1)
        if "refund" in body.lower():
            decision = "complex"
        elif "moderate" in body.lower():
            decision = "moderate"
        else:
            decision = "simple"
        decisions.append(AdaptiveDecision(id=item_id, decision=decision, reasoning="keyword"))
    return AdaptiveDecisions(decisions=decisions)


def always(decision):
    return lambda prompt: AdaptiveDecisions(decisions=[
        AdaptiveDecision(id=block.split("]", 1)[0], decision=decision, reasoning="fixed")
        for block in prompt.split("[ID: ")[1:]
    ])


def failing(prompt):
    raise RuntimeError("model unavailable")


class NoWebSearch:
    def invoke(self, query):
        raise AssertionError("Adaptive RAG must not search the web")


def rule(rule_id, text, path="src/orders.py"):
    return ValidatedRule.model_validate(dict(
        id=rule_id,
        rule=text,
        source_directory="src",
        source_file_paths=[path],
        explanation={"evidence": {path: ["..."]}, "reasoning": "r"},
    ))


# ---------------------------------------------------------------------------
# Running the unit test agent's real graph up to test generation
# ---------------------------------------------------------------------------

@pytest.fixture
def ut_run(monkeypatch):
    """
    Runs UTAgent's compiled graph with fake collections. Test generation,
    writing and running are replaced by recorders, so the run stops at what
    the generator would have been given.
    """
    seen = {}

    def fake_generator(self, state):
        seen["rule_contexts"] = state.get("rule_contexts", {})
        seen["decisions"] = state.get("adaptive_decisions", {})
        return {"unit_tests": []}

    monkeypatch.setattr(UT_agent.UTAgent, "test_generator_node", fake_generator)
    monkeypatch.setattr(UT_agent.UTAgent, "writer_node", lambda self, state: {})
    monkeypatch.setattr(UT_agent.UTAgent, "runner_node", lambda self, state: {})

    def run(pipeline, rules, llm, lsp=None):
        if lsp is not None:
            monkeypatch.setattr(UT_agent, "retrieve_lsp_context", lambda context, paths: list(lsp))
        agent = UT_agent.UTAgent(model=llm)
        agent._web_search = NoWebSearch()
        agent._loop = asyncio.new_event_loop()
        code, summary = FakeCollection("code"), FakeCollection("summary")
        try:
            agent.build_graph(pipeline).invoke({
                "target_language": "python",
                "validated_rules": rules,
                "unit_tests": [],
                "rule_contexts": {},
                "test_imports": set(),
                "rag_pipeline": pipeline,
                "adaptive_decisions": {},
                "corrective_decisions": {},
                "codebase_k": UT_agent.DEFAULT_CODEBASE_K,
                "file_summary_k": UT_agent.DEFAULT_FILE_SUMMARY_K,
                "code_collection": code,
                "summary_collection": summary,
                "codebase_name": "shop",
                "codebase_path": "shop",
                "output_directory": "out",
                "lsp_context": None,
            })
        finally:
            agent._loop.close()
        seen["code_queries"] = code.queries
        return seen

    return run


def queries_for(run, text):
    return [n for query, n in run["code_queries"] if text in query]


# ---------------------------------------------------------------------------
# 1-4. Classification uses each real rule, the language, and no fixed example
# ---------------------------------------------------------------------------

def test_different_rules_get_different_decisions(ut_run):
    llm = FakeLLM(classify=by_keyword)

    run = ut_run("adaptive", [rule(1, SIMPLE_RULE), rule(2, COMPLEX_RULE)], llm)

    assert {k: d.decision for k, d in run["decisions"].items()} == {"1": "simple", "2": "complex"}


def test_classification_prompt_contains_the_real_rules_and_language(ut_run):
    llm = FakeLLM(classify=by_keyword)

    ut_run("adaptive", [rule(1, SIMPLE_RULE, "src/discounts.py"), rule(2, COMPLEX_RULE)], llm)

    (prompt,) = llm.calls[AdaptiveDecisions]
    assert SIMPLE_RULE in prompt and COMPLEX_RULE in prompt
    assert "[ID: 1]" in prompt and "[ID: 2]" in prompt
    assert "src/discounts.py" in prompt
    assert "written in python" in prompt
    # What retrieval found is part of the decision.
    assert "code chunk(s)" in prompt and "Orders.check_0" in prompt


@pytest.mark.parametrize("language", ["python", "javascript", "java", "kotlin", "c", "cpp"])
def test_no_fixed_csharp_example_controls_classification(language):
    prompt = adaptive_rag.classification_prompt(
        "unit", language, [adaptive_rag.AdaptiveItem(id="1", description=f"Business rule: {SIMPLE_RULE}")]
    )

    assert f"written in {language}" in prompt
    for phrase in ("[Fact]", "[Theory]", "xUnit", "C#", "using **import**", "web search"):
        assert phrase not in prompt


def test_integration_classification_uses_the_real_workflow_without_placeholders():
    llm = FakeLLM(classify=by_keyword)
    agent = IT_agent.ITAgent(model=llm)
    workflow = WorkflowGroup(
        workflow_name="Refund an order",
        workflow_description="Customer asks for money back on a delivered order.",
        rules=[rule(2, COMPLEX_RULE, "src/refunds.py")],
    )

    out = agent.adaptor_node({
        "workflow_groups": [workflow],
        "workflow_contexts": {"Refund an order": {"code_context": [], "summary_context": []}},
        "target_language": "java",
    })

    (prompt,) = llm.calls[AdaptiveDecisions]
    assert "Refund an order" in prompt
    assert "Customer asks for money back" in prompt
    assert COMPLEX_RULE in prompt and "src/refunds.py" in prompt
    assert "integration test" in prompt and "written in java" in prompt
    for placeholder in ("workflow.workflow_name", "workflow_rules_text", "code_text", "summary_text"):
        assert placeholder not in prompt
    assert out["adaptive_decisions"]["Refund an order"].decision == "complex"


# ---------------------------------------------------------------------------
# 5-6. Every route retrieves; deeper routes retrieve more
# ---------------------------------------------------------------------------

def test_simple_rules_still_retrieve_their_code(ut_run):
    llm = FakeLLM(classify=always("simple"))

    run = ut_run("adaptive", [rule(1, SIMPLE_RULE)], llm)

    assert queries_for(run, SIMPLE_RULE) == [UT_agent.DEFAULT_CODEBASE_K]
    assert run["rule_contexts"]["1"]["code_context"]
    assert llm.calls[MultiRetrievalOutput] == []


def test_moderate_rules_get_a_deeper_search_without_more_ai_calls(ut_run):
    llm = FakeLLM(classify=always("moderate"))

    run = ut_run("adaptive", [rule(1, SIMPLE_RULE)], llm)

    assert queries_for(run, SIMPLE_RULE) == [UT_agent.DEFAULT_CODEBASE_K, UT_agent.MAX_CODEBASE_K]
    assert len(run["rule_contexts"]["1"]["code_context"]) == UT_agent.MAX_CODEBASE_K
    assert llm.calls[MultiRetrievalOutput] == []


def test_only_complex_rules_get_planned_follow_up_searches(ut_run):
    llm = FakeLLM(classify=by_keyword)

    run = ut_run("adaptive", [rule(1, SIMPLE_RULE), rule(2, COMPLEX_RULE)], llm)

    assert queries_for(run, SIMPLE_RULE) == [UT_agent.DEFAULT_CODEBASE_K]
    assert queries_for(run, COMPLEX_RULE) == [UT_agent.DEFAULT_CODEBASE_K, UT_agent.MAX_CODEBASE_K]
    assert queries_for(run, "payment cleared status") == [UT_agent.FOLLOWUP_CODE_K]
    # One planning call, for the complex rule only.
    (plan_prompt,) = llm.calls[MultiRetrievalOutput]
    assert COMPLEX_RULE in plan_prompt
    complex_context = run["rule_contexts"]["2"]["code_context"]
    simple_context = run["rule_contexts"]["1"]["code_context"]
    assert len(complex_context) > len(simple_context)


def test_integration_moderate_searches_each_rule_and_complex_also_plans():
    llm = FakeLLM()
    agent = IT_agent.ITAgent(model=llm)
    code, summary = FakeCollection("code"), FakeCollection("summary")
    workflows = [
        WorkflowGroup(workflow_name="Discounts", workflow_description="d", rules=[rule(1, SIMPLE_RULE)]),
        WorkflowGroup(workflow_name="Refunds", workflow_description="r",
                      rules=[rule(2, COMPLEX_RULE), rule(3, "Refunds need a reason.")]),
        WorkflowGroup(workflow_name="Checkout", workflow_description="c", rules=[rule(4, "Carts need an item.")]),
    ]
    state = {
        "workflow_groups": workflows,
        "workflow_contexts": {w.workflow_name: {"code_context": [], "summary_context": [], "lsp_context": ["LSP"]}
                              for w in workflows},
        "adaptive_decisions": {
            "Discounts": AdaptiveDecision(id="Discounts", decision="simple", reasoning="r"),
            "Refunds": AdaptiveDecision(id="Refunds", decision="complex", reasoning="r"),
            "Checkout": AdaptiveDecision(id="Checkout", decision="moderate", reasoning="r"),
        },
        "code_collection": code,
        "summary_collection": summary,
    }

    out = agent.multi_step_retriever_node(state)["workflow_contexts"]

    queried = [text for text, _ in code.queries]
    assert not any(SIMPLE_RULE in q for q in queried)                      # simple: nothing more
    assert any("Carts need an item." in q for q in queried)                # moderate: per-rule search
    assert any(COMPLEX_RULE in q for q in queried) and any("Refunds need a reason." in q for q in queried)
    assert "payment cleared status" in queried                             # complex: planned follow-up
    assert len(llm.calls[MultiRetrievalOutput]) == 1                       # complex only
    for name in ("Refunds", "Checkout"):
        assert out[name]["code_context"] and out[name]["lsp_context"] == ["LSP"]


# ---------------------------------------------------------------------------
# 7. Classification failure falls back safely
# ---------------------------------------------------------------------------

def test_failed_classification_uses_the_moderate_route_and_still_retrieves(ut_run):
    llm = FakeLLM(classify=failing)

    run = ut_run("adaptive", [rule(1, SIMPLE_RULE), rule(2, COMPLEX_RULE)], llm)

    assert {d.decision for d in run["decisions"].values()} == {adaptive_rag.FALLBACK_DECISION}
    for text in (SIMPLE_RULE, COMPLEX_RULE):
        assert queries_for(run, text) == [UT_agent.DEFAULT_CODEBASE_K, UT_agent.MAX_CODEBASE_K]
    assert llm.calls[MultiRetrievalOutput] == []
    assert all(ctx["code_context"] for ctx in run["rule_contexts"].values())


def test_items_missing_from_the_answer_fall_back_and_unknown_ids_are_ignored():
    items = [adaptive_rag.AdaptiveItem(id=str(i), description=f"rule {i}") for i in (1, 2, 3)]

    def partial(prompt):
        return AdaptiveDecisions(decisions=[
            AdaptiveDecision(id="1", decision="simple", reasoning="r"),
            AdaptiveDecision(id="1", decision="complex", reasoning="duplicate is ignored"),
            AdaptiveDecision(id="99", decision="complex", reasoning="unknown id is ignored"),
            AdaptiveDecision(id="3", decision="complex", reasoning="r"),
        ])

    decisions = adaptive_rag.classify(FakeLLM(classify=partial), "unit", "python", items)

    assert list(decisions) == ["1", "2", "3"]
    assert [decisions[k].decision for k in ("1", "2", "3")] == ["simple", adaptive_rag.FALLBACK_DECISION, "complex"]


# ---------------------------------------------------------------------------
# 8. LSP context is kept through deeper retrieval
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("decision", ["simple", "moderate", "complex"])
def test_lsp_context_survives_every_adaptive_route(ut_run, decision):
    llm = FakeLLM(classify=always(decision))

    run = ut_run("adaptive", [rule(1, COMPLEX_RULE)], llm, lsp=["[LSP SOURCE FILE] orders.py"])

    assert run["rule_contexts"]["1"]["lsp_context"] == ["[LSP SOURCE FILE] orders.py"]


# ---------------------------------------------------------------------------
# 9-10. Simple and Corrective are unchanged; no extra AI or web calls
# ---------------------------------------------------------------------------

def test_simple_pipeline_makes_no_classification_or_planning_calls(ut_run):
    llm = FakeLLM()  # any classification call would raise

    run = ut_run("simple", [rule(1, SIMPLE_RULE), rule(2, COMPLEX_RULE)], llm)

    assert llm.calls[AdaptiveDecisions] == [] and llm.calls[MultiRetrievalOutput] == []
    assert queries_for(run, SIMPLE_RULE) == [UT_agent.DEFAULT_CODEBASE_K]
    assert queries_for(run, COMPLEX_RULE) == [UT_agent.DEFAULT_CODEBASE_K]


def test_corrective_pipeline_is_unchanged_and_never_classifies(ut_run):
    llm = FakeLLM(grade=lambda prompt: CorrectorOutput(decision="correct", reasoning="enough"))

    run = ut_run("corrective", [rule(1, SIMPLE_RULE)], llm)

    assert len(llm.calls[CorrectorOutput]) == 1
    assert llm.calls[AdaptiveDecisions] == [] and llm.calls[MultiRetrievalOutput] == []
    assert queries_for(run, SIMPLE_RULE) == [UT_agent.DEFAULT_CODEBASE_K]


def test_adaptive_makes_one_classification_call_for_many_rules(ut_run):
    llm = FakeLLM(classify=always("simple"))
    rules = [rule(i, f"Rule number {i} must hold.") for i in range(1, 8)]

    ut_run("adaptive", rules, llm)

    assert len(llm.calls[AdaptiveDecisions]) == 1
    assert llm.calls[MultiRetrievalOutput] == []


def test_very_long_rule_lists_are_classified_in_batches():
    llm = FakeLLM(classify=always("simple"))
    items = [adaptive_rag.AdaptiveItem(id=str(i), description=f"rule {i}")
             for i in range(adaptive_rag.MAX_ITEMS_PER_CALL + 5)]

    decisions = adaptive_rag.classify(llm, "unit", "python", items)

    assert len(llm.calls[AdaptiveDecisions]) == 2
    assert len(decisions) == len(items)


def test_routes_by_pipeline():
    decisions = {"1": AdaptiveDecision(id="1", decision="simple", reasoning="r")}
    for module in (UT_agent, IT_agent):
        assert module.route_after_retrieval({"rag_pipeline": "simple"}) == "test_generator"
        assert module.route_after_retrieval({"rag_pipeline": "corrective"}) == "corrector"
        assert module.route_after_retrieval({"rag_pipeline": "adaptive"}) == "adaptor"
        assert module.route_after_adaptor({"adaptive_decisions": decisions}) == "test_generator"
        decisions_more = {**decisions, "2": AdaptiveDecision(id="2", decision="moderate", reasoning="r")}
        assert module.route_after_adaptor({"adaptive_decisions": decisions_more}) == "multi_step_retriever"


def test_context_digest_summarises_what_was_retrieved():
    assert adaptive_rag.context_digest({}) == "Nothing was retrieved."

    digest = adaptive_rag.context_digest({
        "code_context": ["[CODE CHUNK]\nFile: src/a.py\nContainer: Orders\nName: refund\nContent:\nx"],
        "summary_context": ["[SUMMARY NODE]\nPath: src/a.py\nContent:\ny"],
        "lsp_context": ["LSP"],
    })
    assert "1 code chunk(s) from 1 file(s), 1 summary(ies)" in digest
    assert "src/a.py (Orders.refund)" in digest and "summary of src/a.py" in digest
    assert "LSP symbol context is available." in digest

"""
@file token_phase2_batch_validation_test.py
@brief Token optimization, phase 2: batched business-rule validation with a
       per-rule fallback. Fake LLMs only.
"""

import asyncio
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import BR_agent, llm_controls  # noqa: E402
from agent.structured_output.BR_output import (  # noqa: E402
    BatchValidatorOutput, BatchValidatorResult, CondensedRule, Explanation, ValidatorOutput,
)


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    monkeypatch.setattr(llm_controls, "dotenv_values", lambda path: {})
    monkeypatch.delenv("CHECKPOINT_OPT_BATCH_VALIDATION", raising=False)


def rule(i, files=("bank_account.py",), text=None):
    return CondensedRule(id=i, rule=text or f"Rule {i} must hold.", source_directory=".",
                         source_file_paths=list(files), provenance=[])


def ctx(*chunks):
    return {"code_context": list(chunks), "summary_context": ["summary of bank_account.py"], "lsp_context": []}


VALID = dict(decision="valid", explanation=Explanation(evidence={"bank_account.py": ["if x:"]}, reasoning="r"))


class BatchLLM:
    """Answers batch prompts with `answer(rule_ids)` and records each prompt."""

    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    async def ainvoke(self, messages):
        prompt = messages[-1][1]
        self.prompts.append(prompt)
        ids = [int(x) for x in re.findall(r"- Rule ID: (\d+)", prompt)]
        result = self.answer(ids)
        if isinstance(result, Exception):
            raise result
        return result


class SingleLLM:
    def __init__(self):
        self.rules = []

    async def ainvoke(self, messages):
        prompt = messages[-1][1]
        self.rules.append(int(re.search(r"Rule ID: (\d+)", prompt).group(1)))
        return ValidatorOutput(decision="discard", discard_reason="single call")


def run(batch_llm, single_llm, rules, contexts, final=False):
    return asyncio.run(BR_agent._validate_rule_batch(batch_llm, single_llm, rules, contexts, final))


# ---------------------------------------------------------------------------
# Planning batches
# ---------------------------------------------------------------------------

def test_rules_with_the_same_source_files_are_batched():
    rules = [rule(1), rule(2), rule(3, files=("transactions.py",)), rule(4), rule(5, files=())]
    contexts = {str(r.id): ctx("def deposit(): ...") for r in rules}

    batches = BR_agent.plan_validation_batches(rules, contexts)

    assert [[r.id for r in b] for b in batches] == [[1, 2, 4], [3], [5]]


def test_batches_are_split_when_shared_context_would_grow_too_much():
    rules = [rule(1), rule(2), rule(3)]
    contexts = {"1": ctx("a" * 5000), "2": ctx("b" * 5000), "3": ctx("c" * 5000)}   # nothing shared

    batches = BR_agent.plan_validation_batches(rules, contexts)

    assert all(len(b) == 1 for b in batches)        # merging would double each rule's context


def test_batches_are_capped_in_size():
    rules = [rule(i) for i in range(1, 15)]
    contexts = {str(r.id): ctx("shared chunk") for r in rules}
    sizes = [len(b) for b in BR_agent.plan_validation_batches(rules, contexts)]
    assert max(sizes) <= BR_agent.MAX_RULES_PER_BATCH and sum(sizes) == 14


def test_batching_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("CHECKPOINT_OPT_BATCH_VALIDATION", "off")
    rules = [rule(1), rule(2)]
    assert BR_agent.plan_validation_batches(rules, {}) == [[rules[0]], [rules[1]]]


# ---------------------------------------------------------------------------
# One call, independent decisions, fallback
# ---------------------------------------------------------------------------

def test_one_call_returns_an_independent_decision_per_rule():
    rules = [rule(1), rule(2)]
    batch = BatchLLM(lambda ids: BatchValidatorOutput(results=[
        BatchValidatorResult(rule_id=1, **VALID),
        BatchValidatorResult(rule_id=2, decision="discard", discard_reason="not enforced"),
    ]))
    single = SingleLLM()

    results = run(batch, single, rules, {"1": ctx("x"), "2": ctx("x")})

    assert [(r.id, out.decision) for r, out, err in results] == [(1, "valid"), (2, "discard")]
    assert results[0][1].explanation.evidence == {"bank_account.py": ["if x:"]}
    assert single.rules == [] and len(batch.prompts) == 1
    prompt = batch.prompts[0]
    assert prompt.count("RETRIEVED CODE CONTEXT") == 1 and prompt.count("WHAT IS A BUSINESS RULE") == 1
    assert "Judge EACH rule independently" in prompt


@pytest.mark.parametrize("answer, fallback", [
    (lambda ids: RuntimeError("malformed JSON"), [1, 2]),
    (lambda ids: BatchValidatorOutput(results=[BatchValidatorResult(rule_id=1, **VALID)]), [2]),     # partial
    (lambda ids: BatchValidatorOutput(results=[BatchValidatorResult(rule_id=1, **VALID),
                                               BatchValidatorResult(rule_id=1, **VALID),
                                               BatchValidatorResult(rule_id=2, **VALID)]), [1]),    # duplicated ID
    (lambda ids: BatchValidatorOutput(results=[BatchValidatorResult(rule_id=9, **VALID),
                                               BatchValidatorResult(rule_id=2, **VALID)]), [1]),    # unknown ID
    (lambda ids: ValidatorOutput(decision="valid"), [1, 2]),                                         # wrong shape
])
def test_unattributable_results_fall_back_to_one_call_per_rule(answer, fallback):
    single = SingleLLM()

    results = run(BatchLLM(answer), single, [rule(1), rule(2)], {"1": ctx("x"), "2": ctx("x")})

    assert sorted(single.rules) == fallback
    assert [r.id for r, _, _ in results] == [1, 2]                 # every rule answered once, in order
    assert all(out is not None for _, out, _ in results)


def test_need_more_context_is_not_accepted_on_the_final_pass():
    single = SingleLLM()
    batch = BatchLLM(lambda ids: BatchValidatorOutput(results=[
        BatchValidatorResult(rule_id=1, decision="need_more_context"),
        BatchValidatorResult(rule_id=2, **VALID)]))

    run(batch, single, [rule(1), rule(2)], {"1": ctx("x"), "2": ctx("x")}, final=True)

    assert single.rules == [1]
    assert '"need_more_context" is NOT available' in batch.prompts[0]


def test_each_rules_context_is_shared_without_repeats():
    batch = BatchLLM(lambda ids: BatchValidatorOutput(results=[BatchValidatorResult(rule_id=i, **VALID) for i in ids]))
    run(batch, SingleLLM(), [rule(1), rule(2)], {"1": ctx("def deposit():", "def withdraw():"),
                                                 "2": ctx("def withdraw():", "def get_balance():")})
    prompt = batch.prompts[0]
    assert prompt.count("def withdraw():") == 1
    assert "def deposit():" in prompt and "def get_balance():" in prompt


def test_validator_node_batches_and_keeps_every_rule(monkeypatch):
    calls = {"batch": 0, "single": 0}

    class LLM:
        def with_structured_output(self, schema):
            return self.Batch() if schema is BatchValidatorOutput else self.Single()

        class Batch:
            async def ainvoke(self, messages):
                calls["batch"] += 1
                ids = [int(x) for x in re.findall(r"- Rule ID: (\d+)", messages[-1][1])]
                return BatchValidatorOutput(results=[BatchValidatorResult(rule_id=i, **VALID) for i in ids])

        class Single:
            async def ainvoke(self, messages):
                calls["single"] += 1
                return ValidatorOutput(**VALID)

    agent = object.__new__(BR_agent.BRAgent)
    agent.llm = LLM()
    agent._loop = asyncio.new_event_loop()
    rules = [rule(1), rule(2), rule(3), rule(4, files=("transactions.py",))]
    state = {"current_rules": rules, "rule_contexts": {str(r.id): ctx("shared") for r in rules},
             "codebase_k": BR_agent.DEFAULT_CODEBASE_K, "validated_rules": [], "discarded_rules": []}
    try:
        out = agent.validator_node(state)
    finally:
        agent._loop.close()

    assert calls == {"batch": 1, "single": 1}                    # 4 rules, 2 requests
    assert sorted(r.id for r in out["validated_rules"]) == [1, 2, 3, 4]
    assert all(r.explanation.evidence for r in out["validated_rules"])

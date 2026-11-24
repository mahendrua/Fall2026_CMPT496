"""
@file token_phase1_rules_test.py
@brief Token optimization, phase 1: near-duplicate reporting, condenser
       thinking level and trimmed explanations in downstream prompts.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import llm_controls, prompt_context  # noqa: E402
from agent.BR_input_loader import deduplicate_rule_candidates, near_duplicate_pairs, rule_identity  # noqa: E402
from agent.structured_output.BR_output import RuleCandidate  # noqa: E402
from agent.structured_output.UT_output import ValidatedRule  # noqa: E402


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    monkeypatch.setattr(llm_controls, "dotenv_values", lambda path: {})
    for name in llm_controls.OPTIMIZATIONS:
        monkeypatch.delenv(f"CHECKPOINT_OPT_{name}", raising=False)


def cand(rule, files=("bank_account.py",), origin="file"):
    return RuleCandidate(rule=rule, source_directory=".", source_file_paths=list(files), origin=origin)


def test_exact_duplicates_merge_and_keep_every_source():
    out = deduplicate_rule_candidates([
        cand("Deposit amounts must be greater than zero."),
        cand("Deposit  amounts must be greater than zero.", files=(), origin="directory_observed"),
    ])
    assert len(out) == 1
    assert [p.origin for p in out[0].provenance] == ["file", "directory_observed"]


@pytest.mark.parametrize("a, b", [
    ("Accounts with a balance of 1000 or more are exempt from monthly fees.",
     "Accounts with a balance of 500 or more are exempt from monthly fees."),           # threshold
    ("Withdrawals must be greater than zero.", "Deposits must be greater than zero."),   # subject
    ("A withdrawal cannot exceed the balance.", "A withdrawal cannot exceed the balance plus overdraft."),
])
def test_rules_with_different_conditions_are_never_merged_or_paired(a, b):
    out = deduplicate_rule_candidates([cand(a), cand(b)])
    assert [c.rule for c in out] == [a, b]
    if "1000" in a:
        assert near_duplicate_pairs(out) == []          # different numbers: not even reported


def test_near_duplicates_are_only_reported():
    rules = [cand("The standard monthly fee is 10 unless otherwise specified."),
             cand("The standard monthly fee is 10, unless otherwise specified")]
    out = deduplicate_rule_candidates(rules)
    assert len(out) == 2                                  # kept separate
    assert near_duplicate_pairs(out) == [(0, 1)]
    assert rule_identity("Inference: Rule A.") == "rule a"


def test_condenser_uses_the_low_thinking_model(monkeypatch):
    from agent import BR_agent

    seen = []
    monkeypatch.setattr(BR_agent, "llm_for_stage", lambda base, stage: seen.append(stage) or base)

    class LLM:
        def with_structured_output(self, schema):
            return self

        async def ainvoke(self, messages):
            raise RuntimeError("no call needed")

    agent = object.__new__(BR_agent.BRAgent)
    agent.llm = LLM()
    import asyncio
    agent._loop = asyncio.new_event_loop()
    try:
        out = agent.condenser_node({"input_rules": [cand("A."), cand("B.")]})
    finally:
        agent._loop.close()

    assert seen == ["condenser"]
    assert [r.rule for r in out["current_rules"]] == ["A.", "B."]      # failure keeps rules uncondensed


def rule():
    return ValidatedRule.model_validate(dict(
        id=4, rule="A withdrawal amount cannot exceed the current account balance.", source_directory=".",
        source_file_paths=["bank_account.py"],
        explanation={"evidence": {"bank_account.py": ["if amount > self.balance:", 'raise ValueError("Insufficient funds")']},
                     "reasoning": "The withdraw method checks the amount against the balance and raises an error " * 4},
    ))


def test_grouping_gets_every_evidence_line_but_not_the_reasoning():
    text = prompt_context.grouping_explanation(rule().explanation)
    assert text == 'bank_account.py: if amount > self.balance: | raise ValueError("Insufficient funds")'
    assert "withdraw method checks" not in text


def test_generation_keeps_the_evidence(monkeypatch):
    text = prompt_context.generation_explanation(rule().explanation)
    assert "if amount > self.balance:" in text and "Insufficient funds" in text
    monkeypatch.setenv("CHECKPOINT_OPT_TRIM_EXPLANATIONS", "off")
    assert "withdraw method checks" in prompt_context.generation_explanation(rule().explanation)


def test_trimmed_explanation_is_shorter_for_bankingtest_rules():
    import json
    path = REPO / "agent" / "BR_agent_output" / "BankingTest" / "validated_rules.json"
    if not path.exists():
        pytest.skip("BankingTest output not present")
    rules = [ValidatedRule.model_validate(r) for r in json.loads(path.read_text(encoding="utf-8"))]
    before = sum(len(str(r.explanation)) for r in rules)
    after = sum(len(prompt_context.grouping_explanation(r.explanation)) for r in rules)
    assert after < before * 0.6
    for r in rules:                                     # every evidence file is still named
        for name in r.explanation.evidence:
            assert name in prompt_context.grouping_explanation(r.explanation)


def test_grouping_prompt_uses_the_evidence_format():
    text = (REPO / "agent" / "IT_agent.py").read_text(encoding="utf-8")
    assert "{grouping_explanation(rule.explanation)}" in text
    assert "{generation_explanation(rule.explanation)}" in text


def test_duplicate_chunks_are_sent_once():
    assert prompt_context.dedupe_chunks(["a  b", "c", "a b", "c"]) == ["a  b", "c"]

"""
@file token_phase3_unit_test_batch_test.py
@brief Token optimization, phase 3: batched unit-test generation with
       per-rule attribution and fallback, and the lean output schema.
"""

import asyncio
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import UT_agent, llm_controls  # noqa: E402
from agent.structured_output.UT_output import (  # noqa: E402
    BatchGeneratedUnitTest, BatchUnitTests, GeneratedUnitTest, UnitTest, ValidatedRule,
)


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    monkeypatch.setattr(llm_controls, "dotenv_values", lambda path: {})
    for name in ("BATCH_UNIT_TESTS", "LEAN_TEST_OUTPUT"):
        monkeypatch.delenv(f"CHECKPOINT_OPT_{name}", raising=False)


def rule(i, files=("bank_account.py",)):
    return ValidatedRule.model_validate(dict(
        id=i, rule=f"Rule {i}.", source_directory=".", source_file_paths=list(files),
        explanation={"evidence": {files[0] if files else "x.py": [f"check_{i}()"]}, "reasoning": "r"}))


class LLM:
    """Answers single and batch prompts; `batch_answer(ids)` decides the batch reply."""

    def __init__(self, batch_answer=None):
        self.batch_answer = batch_answer or (lambda ids: BatchUnitTests(tests=[
            BatchGeneratedUnitTest(rule_id=i, imports=["import pytest"], unit_test=f"def test_rule_{i}():\n    assert True")
            for i in ids]))
        self.schemas, self.batch_prompts, self.single_ids = [], [], []

    def with_structured_output(self, schema):
        self.schemas.append(schema)
        llm = self

        class Bound:
            async def ainvoke(self, messages):
                prompt = messages[-1][1]
                if schema is BatchUnitTests:
                    llm.batch_prompts.append(prompt)
                    reply = llm.batch_answer([int(x) for x in re.findall(r"- ID: (\d+)", prompt)])
                    if isinstance(reply, Exception):
                        raise reply
                    return reply
                rid = int(re.search(r"- ID: (\d+)", prompt).group(1))
                llm.single_ids.append(rid)
                return GeneratedUnitTest(imports=["import pytest"], unit_test=f"def test_single_{rid}():\n    assert True")
        return Bound()


def generate(llm, rules, contexts=None, language="javascript"):
    agent = object.__new__(UT_agent.UTAgent)
    agent.llm = llm
    agent._loop = asyncio.new_event_loop()
    agent.llm_call_time = 0.0
    contexts = contexts or {str(r.id): {"code_context": ["export function f() {}"], "summary_context": ["s"]} for r in rules}
    try:
        return agent.test_generator_node({"validated_rules": rules, "rule_contexts": contexts,
                                          "target_language": language, "codebase_path": None})
    finally:
        agent._loop.close()


def test_rules_from_the_same_files_share_one_request_and_keep_their_own_test():
    llm = LLM()
    rules = [rule(1), rule(2), rule(3, files=("transactions.py",))]

    out = generate(llm, rules)

    assert len(llm.batch_prompts) == 1 and llm.single_ids == [3]
    tests = {t.id: t for t in out["unit_tests"]}
    assert sorted(tests) == [1, 2, 3]
    assert "test_rule_1" in tests[1].unit_test and "test_rule_2" in tests[2].unit_test
    assert tests[1].rule == "Rule 1." and tests[1].source_file_paths == ["bank_account.py"]   # from the rule, not the model
    prompt = llm.batch_prompts[0]
    assert prompt.count("#### RETRIEVED SOURCE CODE CONTEXT") == 1
    assert "check_1()" in prompt and "check_2()" in prompt
    assert "Return `tests` with exactly one entry per business rule ID" in prompt


@pytest.mark.parametrize("answer, fallback", [
    (lambda ids: RuntimeError("malformed"), [1, 2]),
    (lambda ids: BatchUnitTests(tests=[BatchGeneratedUnitTest(rule_id=1, unit_test="def test_a(): pass")]), [2]),
    (lambda ids: BatchUnitTests(tests=[BatchGeneratedUnitTest(rule_id=1, unit_test="t"),
                                       BatchGeneratedUnitTest(rule_id=1, unit_test="t"),
                                       BatchGeneratedUnitTest(rule_id=2, unit_test="t")]), [1]),
    (lambda ids: BatchUnitTests(tests=[BatchGeneratedUnitTest(rule_id=1, unit_test="   "),
                                       BatchGeneratedUnitTest(rule_id=2, unit_test="t")]), [1]),
])
def test_unattributable_batch_results_fall_back_to_single_generation(answer, fallback):
    llm = LLM(answer)

    out = generate(llm, [rule(1), rule(2)])

    assert sorted(llm.single_ids) == fallback
    assert sorted(t.id for t in out["unit_tests"]) == [1, 2]


def test_batching_can_be_turned_off(monkeypatch):
    monkeypatch.setenv("CHECKPOINT_OPT_BATCH_UNIT_TESTS", "off")
    llm = LLM()
    generate(llm, [rule(1), rule(2)])
    assert llm.batch_prompts == [] and sorted(llm.single_ids) == [1, 2]


def test_lean_output_schema_and_its_switch(monkeypatch):
    llm = LLM()
    generate(llm, [rule(1)])
    assert GeneratedUnitTest in llm.schemas and UnitTest not in llm.schemas
    monkeypatch.setenv("CHECKPOINT_OPT_LEAN_TEST_OUTPUT", "off")
    llm = LLM()
    generate(llm, [rule(1)])
    assert UnitTest in llm.schemas


def test_lean_schema_does_not_ask_for_known_fields():
    assert set(GeneratedUnitTest.model_fields) == {"imports", "unit_test"}
    assert {"id", "rule", "source_directory", "source_file_paths"} <= set(UnitTest.model_fields)


def test_python_script_and_function_modes_are_never_mixed_in_one_batch(monkeypatch):
    modes = {1: "function", 2: "script"}
    monkeypatch.setattr(UT_agent, "trusted_python_test_mode", lambda files, root: "script" if files == ["s.py"] else "function")
    llm = LLM()
    generate(llm, [rule(1, files=("f.py",)), rule(2, files=("s.py",))], language="python")
    assert llm.batch_prompts == [] and sorted(llm.single_ids) == [1, 2]


def test_integration_tests_use_the_lean_schema_too():
    from agent.structured_output.IT_output import GeneratedIntegrationTest, IntegrationTest

    assert set(GeneratedIntegrationTest.model_fields) == {"imports", "integration_test"}
    assert {"workflow_name", "workflow_description", "rule_ids", "source_file_paths"} <= set(IntegrationTest.model_fields)
    text = (REPO / "agent" / "IT_agent.py").read_text(encoding="utf-8")
    assert 'GeneratedIntegrationTest if llm_controls.enabled("LEAN_TEST_OUTPUT") else IntegrationTest' in text
    # The workflow's own fields come from the workflow, and imports are still cleaned.
    built = IntegrationTest(workflow_name="W", workflow_description="d", rule_ids=[1], source_file_paths=["a.py"],
                            imports=["using System;", " "], integration_test="t")
    assert built.imports == ["System"]

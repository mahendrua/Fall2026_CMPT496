"""
@file token_phase3_parser_structure_test.py
@brief Token optimization, phase 3: PlantUML drawn from the summary's
       structured fields instead of written by the model.
"""

import asyncio
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import file_summary_agent, llm_controls  # noqa: E402
from agent.structured_output.file_summary_output import (  # noqa: E402
    FileSummaryDraft, FileSummaryOutput, TypeSummaryDraft, summary_from_draft,
)
from agent.uml_from_summary import relationship_plantuml, type_plantuml  # noqa: E402


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    monkeypatch.setattr(llm_controls, "dotenv_values", lambda path: {})
    monkeypatch.delenv("CHECKPOINT_OPT_PARSER_STRUCTURE", raising=False)


ACCOUNT = {
    "name": "BankAccount", "kind": "class", "description": "An account.",
    "properties": [{"name": "balance", "type": "float", "description": "b", "visibility": "public", "is_static": False},
                   {"name": "count", "type": "int", "description": "c", "visibility": "private", "is_static": True}],
    "methods": [
        {"name": "__init__", "description": "d", "visibility": None, "return_type": None, "is_static": False,
         "is_constructor": True, "parameters": [{"name": "balance", "type": None, "direction": "in", "default": "0"}]},
        {"name": "withdraw", "description": "w", "visibility": "Public", "return_type": "None", "is_static": False,
         "is_constructor": False, "parameters": [{"name": "amount", "type": "float", "direction": "in", "default": None}]},
    ],
}


def test_a_type_is_drawn_with_the_prompts_notation():
    text = type_plantuml(ACCOUNT)
    assert text.splitlines() == [
        "class BankAccount {",
        "  +balance : float",
        "  {static} -count : int",
        "  __init__(in balance = 0)",                 # no visibility given: no symbol invented; constructor: no return
        "  +withdraw(in amount : float) : None",
        "}",
    ]


def test_enums_interfaces_and_other_kinds():
    assert type_plantuml({"name": "Color", "kind": "enum", "enum_values": ["RED", "GREEN"]}).splitlines() == \
        ["enum Color {", "  RED", "  GREEN", "}"]
    assert type_plantuml({"name": "Repo", "kind": "interface"}).startswith("interface Repo {")
    assert type_plantuml({"name": "Point", "kind": "record"}).startswith("class Point <<record>> {")


def test_the_relationship_diagram_declares_every_type_and_uses_uml_arrows():
    types = [{"name": "Account", "kind": "class"}, {"name": "Saving", "kind": "class"},
             {"name": "Ledger", "kind": "class"}, {"name": "Auditable", "kind": "interface"}]
    rels = [{"source": "Saving", "target": "Account", "relationship_type": "inheritance"},
            {"source": "Account", "target": "Auditable", "relationship_type": "inheritance"},
            {"source": "Account", "target": "Ledger", "relationship_type": "composition"},
            {"source": "Ledger", "target": "Account", "relationship_type": "dependency"}]
    lines = relationship_plantuml(types, rels).splitlines()
    assert lines[0] == "@startuml" and lines[-1] == "@enduml"
    assert {"class Account", "class Saving", "class Ledger", "interface Auditable"} <= set(lines)
    assert "Saving --|> Account" in lines and "Account ..|> Auditable" in lines
    assert "Account *-- Ledger" in lines and "Ledger ..> Account" in lines


def test_the_model_is_not_asked_for_plantuml():
    assert "plantuml" not in TypeSummaryDraft.model_fields
    assert "relationship_plantuml" not in FileSummaryDraft.model_fields
    assert FileSummaryDraft.__name__ == "FileSummaryOutput"          # same tool name for the provider


class FakeLLM:
    def __init__(self, answer):
        self.answer, self.messages = answer, None

    async def ainvoke(self, messages):
        self.messages = messages
        return self.answer


def summarize(tmp_path, answer, draw_uml, source):
    path = tmp_path / "bank_account.py"
    path.write_text(source, encoding="utf-8")
    llm = FakeLLM(answer)
    _, out, err = asyncio.run(file_summary_agent._summarize_one(llm, str(path), draw_uml=draw_uml))
    assert err is None, err
    return out, "\n".join(str(c) for _, c in llm.messages)


SOURCE = (
    "class BankAccount:\n"
    "    def __init__(self, balance=0):\n        self.balance = balance\n"
    "    def withdraw(self, amount):\n        pass\n"
)


def test_diagrams_follow_grounding_so_invented_methods_are_never_drawn(tmp_path):
    invented = dict(ACCOUNT, methods=ACCOUNT["methods"] + [
        {"name": "refund", "description": "r", "visibility": None, "return_type": None, "is_static": False,
         "is_constructor": False, "parameters": []}])
    draft = FileSummaryDraft.model_validate({"summary": "s", "types": [invented]})

    out, prompt = summarize(tmp_path, draft, True, SOURCE)

    assert isinstance(out, FileSummaryOutput)
    assert [m.name for m in out.types[0].methods] == ["__init__", "withdraw"]       # grounding dropped refund
    assert "refund" not in out.types[0].plantuml and "withdraw" in out.types[0].plantuml
    assert out.relationship_plantuml.startswith("@startuml") and "class BankAccount" in out.relationship_plantuml
    assert "Do not write PlantUML" in prompt and "### PlantUML rules" not in prompt


def test_with_the_switch_off_the_model_writes_the_diagrams_as_before(tmp_path, monkeypatch):
    full = FileSummaryOutput.model_validate({"summary": "s", "types": [dict(ACCOUNT, plantuml="class BankAccount {\n}")],
                                             "relationship_plantuml": "@startuml\n@enduml"})
    out, prompt = summarize(tmp_path, full, False, SOURCE)

    assert out.types[0].plantuml == "class BankAccount {\n}"
    assert "### PlantUML rules" in prompt and "Do not write PlantUML" not in prompt


def test_the_agent_picks_the_schema_from_the_switch(monkeypatch):
    seen = []

    class LLM:
        def with_structured_output(self, schema):
            seen.append(schema)
            return self

    monkeypatch.setattr(file_summary_agent.FileSummaryAgent, "build_graph", lambda self: None)
    file_summary_agent.FileSummaryAgent(llm=LLM())
    monkeypatch.setenv("CHECKPOINT_OPT_PARSER_STRUCTURE", "off")
    file_summary_agent.FileSummaryAgent(llm=LLM())
    assert seen == [FileSummaryDraft, FileSummaryOutput]


def test_a_draft_becomes_a_complete_summary():
    draft = FileSummaryDraft.model_validate({"summary": "s", "types": [ACCOUNT], "plantuml": "ignored"})
    full = summary_from_draft(draft)
    assert isinstance(full, FileSummaryOutput) and full.types[0].plantuml == "" and full.relationship_plantuml == ""

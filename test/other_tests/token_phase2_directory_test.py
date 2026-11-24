"""
@file token_phase2_directory_test.py
@brief Token optimization, phase 2: directory summary length scaling,
       skipping a context analysis that cannot change anything, and the
       stages that get low thinking.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import directory_agent, llm_controls  # noqa: E402


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    monkeypatch.setattr(llm_controls, "dotenv_values", lambda path: {})
    for name in list(llm_controls.OPTIMIZATIONS) + ["THINKING"]:
        monkeypatch.delenv(f"CHECKPOINT_OPT_{name}", raising=False)
    monkeypatch.delenv("CHECKPOINT_THINKING", raising=False)


def project(tmp_path, files):
    for i in range(files):
        (tmp_path / f"m{i}.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("docs", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "ignored.js").write_text("", encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("files, expect", [(2, "one or two concise paragraphs"), (12, "two or three dense"),
                                            (40, "multiple dense paragraphs")])
def test_root_summary_length_scales_with_project_size(tmp_path, files, expect):
    text = directory_agent.root_summary_length_guidance(project(tmp_path, files))
    assert expect in text
    assert "Responsibilities" in text


def test_small_projects_still_answer_every_question(tmp_path):
    text = directory_agent.root_summary_length_guidance(project(tmp_path, 2))
    assert "five questions" in text and "concrete" in text


def test_scaling_can_be_turned_off(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECKPOINT_OPT_DIRECTORY_SCALING", "off")
    assert directory_agent.root_summary_length_guidance(project(tmp_path, 2)) == directory_agent._ORIGINAL_ROOT_LENGTH


def test_ignored_folders_are_not_counted(tmp_path):
    assert directory_agent.count_source_files(project(tmp_path, 3)) == 4    # 3 .py + README.md (indexed)


def collections(code, summaries):
    return {"code_collection": SimpleNamespace(count=lambda: code),
            "summary_collection": SimpleNamespace(count=lambda: summaries)}


@pytest.mark.parametrize("k, code, summaries, skip", [
    (10, 7, 9, True),       # everything indexed is already in context
    (10, 7, 11, False),     # one more summary could still be retrieved
    (10, 12, 3, False),
])
def test_context_analysis_is_skipped_only_when_retrieval_is_exhaustive(k, code, summaries, skip):
    state = {"codebase_k": k, "file_summary_k": k, **collections(code, summaries)}
    assert directory_agent.retrieval_is_exhaustive(state) is skip


def test_the_context_analyser_makes_no_call_when_nothing_more_can_be_retrieved():
    agent = object.__new__(directory_agent.DirectoryAgent)
    agent.llm = SimpleNamespace(with_structured_output=lambda schema: pytest.fail("no LLM call expected"))
    state = {"current_directory": "/p", "directory_path": "/p", "code_context": ["c"], "summary_context": ["s"],
             "codebase_k": 10, "file_summary_k": 10, **collections(3, 4)}

    out = agent.context_analyser_node(state)

    assert out["sufficient_code_context"] and out["sufficient_summary_context"]
    assert (out["codebase_k"], out["file_summary_k"]) == (10, 10)


def test_the_context_analyser_still_runs_when_more_could_be_retrieved(monkeypatch):
    calls = []

    class LLM:
        def with_structured_output(self, schema):
            return self

        def invoke(self, messages):
            calls.append(messages)
            return SimpleNamespace(sufficient_code_context=True, sufficient_summary_context=True,
                                   recommended_codebase_k_increase=0, recommended_file_summary_k_increase=0)

    agent = object.__new__(directory_agent.DirectoryAgent)
    agent.llm = LLM()
    state = {"current_directory": "/p", "directory_path": "/p", "code_context": ["c"], "summary_context": ["s"],
             "codebase_k": 10, "file_summary_k": 10, **collections(30, 30)}

    agent.context_analyser_node(state)
    assert len(calls) == 1


@pytest.mark.parametrize("stage, low", [
    ("condenser", True), ("context_analyser", True), ("judgement", True), ("workflow_grouper", True),
    ("adaptive_classification", True), ("corrective_grading", True), ("web_queries", True),
    ("validator", False), ("test_generator", False), ("summarizer", False), ("root_summarizer", False),
    ("business_rules_extractor", False), ("repair", False),
])
def test_only_simple_stages_get_low_thinking(stage, low):
    assert bool(llm_controls.thinking_kwargs("google", "gemini-3-flash-preview", stage)) is low


@pytest.mark.parametrize("path, stage", [
    ("agent/directory_agent.py", '"context_analyser"'), ("agent/directory_agent.py", '"judgement"'),
    ("agent/IT_agent.py", '"workflow_grouper"'), ("agent/adaptive_rag.py", '"adaptive_classification"'),
    ("agent/UT_agent.py", '"corrective_grading"'), ("agent/IT_agent.py", '"corrective_grading"'),
    ("agent/UT_agent.py", '"web_queries"'), ("agent/BR_agent.py", '"condenser"'),
])
def test_simple_stages_ask_for_their_thinking_level(path, stage):
    assert f"llm_for_stage(" in (REPO / path).read_text(encoding="utf-8")
    assert stage in (REPO / path).read_text(encoding="utf-8")

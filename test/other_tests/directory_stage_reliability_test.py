"""
@file directory_stage_reliability_test.py
@brief The directory-summary stage completes, or stops with a clear error,
       and never hangs (the "Generating directory summaries..." report on
       token-optimization).

Everything real except the network and the vector store: the real
DirectoryAgent graph, the real ChatGoogleGenerativeAI with Checkpoint's
retry/redaction classes and per-stage thinking, and google-genai's
Models.generate_content replaced by a scripted fake. Chroma is an in-memory
fake. No API calls.
"""

import asyncio
import gc
import json
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("langchain_google_genai")
httpx = pytest.importorskip("httpx")

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from google.genai import models, types  # noqa: E402

from agent import directory_agent, llm, llm_controls  # noqa: E402

ANSWERS = {
    "ContextAnalysisOutput": {"sufficient_code_context": True, "sufficient_summary_context": True,
                              "recommended_codebase_k_increase": 0, "recommended_file_summary_k_increase": 0},
    "DirectoryOutput": {"directory_name": "d", "directory_path": ".", "purpose": "Handles accounts.",
                        "responsibilities": ["Accounts"]},
    "JudgementOutput": {"summary_acceptable": True, "feedback": None},
    "BusinessRulesOutput": {"observed_rules": ["Deposits must be positive."], "inferred_rules": []},
}


class Quota429(Exception):
    def __init__(self, text):
        super().__init__(text)
        self.status_code = 429


def response(text):
    return types.GenerateContentResponse(
        candidates=[types.Candidate(content=types.Content(role="model", parts=[types.Part(text=text)]),
                                    finish_reason="STOP")],
        usage_metadata=types.GenerateContentResponseUsageMetadata(prompt_token_count=10, candidates_token_count=5,
                                                                  total_token_count=15))


@pytest.fixture
def network(monkeypatch):
    """google-genai's request, scripted: answers by schema; `script` overrides per call."""
    state = {"calls": [], "script": []}

    def generate_content(self, *, model, contents, config=None):
        schema = getattr(config, "response_json_schema", None) or {}
        title = schema.get("title") if isinstance(schema, dict) else None
        level = getattr(getattr(config, "thinking_config", None), "thinking_level", None)
        timeout = getattr(getattr(config, "http_options", None), "timeout", None)
        state["calls"].append({"schema": title, "thinking": str(level), "timeout_ms": timeout})
        if state["script"]:
            action = state["script"].pop(0)
            if isinstance(action, BaseException):
                raise action
            if action is not None:
                return response(action)
        return response(json.dumps(ANSWERS[title]))

    monkeypatch.setattr(models.Models, "generate_content", generate_content)
    monkeypatch.setattr(llm_controls, "dotenv_values", lambda path: {})
    for name in ("CHECKPOINT_THINKING", "CHECKPOINT_REQUEST_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CHECKPOINT_MAX_REQUESTS_PER_MINUTE", "0")
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    monkeypatch.setattr(llm, "_announce", lambda *a: None)
    llm_controls.reset_run_state()
    # The agent's model, built as make_llm() builds it, without reading .env.
    monkeypatch.setattr(directory_agent, "make_llm", lambda *a, **k: llm.build_chat_model(
        llm.LLMConfig("google", "gemini-3-flash-preview", "test-key-not-sent")))
    yield state
    llm_controls.reset_run_state()


class FakeCollection:
    def __init__(self, items):
        self.items = items              # list of (document, metadata)

    def count(self):
        return len(self.items)

    def query(self, query_texts, n_results):
        chosen = self.items[:n_results]
        return {"documents": [[d for d, _ in chosen]], "metadatas": [[m for _, m in chosen]]}

    def get(self, include=None):
        return {"documents": [d for d, _ in self.items], "metadatas": [m for _, m in self.items]}


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Builds a project and the vector store DirectoryAgent.run() opens for it."""

    def make(files):
        root = tmp_path / "Bank"
        for rel, text in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        code = [(text, {"file": rel, "name": Path(rel).stem}) for rel, text in files.items()]
        summaries = [(f"Summary of {rel}", {"path": str(root / rel)}) for rel in files]
        collections = {"Bank_code_db": FakeCollection(code), "Bank_summary_db": FakeCollection(summaries)}

        class Client:
            def __init__(self, path):
                pass

            def get_collection(self, name, embedding_function=None):
                return collections[name]

        monkeypatch.setattr(directory_agent.chromadb, "PersistentClient", Client)
        monkeypatch.setattr(directory_agent, "SentenceTransformerEmbeddingFunction", lambda **k: None)
        (tmp_path / "work").mkdir(exist_ok=True)
        monkeypatch.chdir(tmp_path / "work")      # outputs land here, never in the repository
        return root

    return make


TWO_FILES = {"bank_account.py": "class BankAccount:\n    pass\n", "transactions.py": "def transfer(a, b):\n    pass\n"}
MULTI = {
    "app.py": "import bank\n",
    "bank/account.py": "class Account:\n    pass\n",
    "bank/rules/limits.py": "LIMIT = 100\n",
    "reports/monthly.py": "def report():\n    pass\n",
}


def run_agent(root, tmp_path):
    # The writer saves under ./agent/directory_agent_output relative to the
    # working directory (its output_dir argument does not reach the graph
    # state), so each test runs from its own temporary folder.
    started = time.monotonic()
    directory_agent.DirectoryAgent().run(str(root))
    return tmp_path / "work" / "agent" / "directory_agent_output", time.monotonic() - started


# ---------------------------------------------------------------------------
# Completes, for one directory and several
# ---------------------------------------------------------------------------

def test_a_small_project_completes_with_low_thinking_only_where_intended(network, project, tmp_path):
    out, seconds = run_agent(project(TWO_FILES), tmp_path)

    assert seconds < 30
    root = json.loads((out / "Bank" / "root_output" / "Bank.json").read_text(encoding="utf-8"))
    assert root["purpose"] == "Handles accounts."
    by_schema = {c["schema"]: c["thinking"] for c in network["calls"]}
    assert by_schema.get("JudgementOutput") == "ThinkingLevel.LOW"
    assert by_schema["DirectoryOutput"] == "None" and by_schema["BusinessRulesOutput"] == "None"
    # Every request carries a timeout, so none can wait forever.
    assert all(c["timeout_ms"] == 300_000 for c in network["calls"])


def test_several_directories_each_get_a_summary(network, project, tmp_path):
    out, _ = run_agent(project(MULTI), tmp_path)

    written = sorted(p.relative_to(out / "Bank").as_posix() for p in (out / "Bank").rglob("*.json")
                     if "business_rules" not in p.parts)
    assert written == ["bank.json", "bank_rules.json", "reports.json", "root_output/Bank.json"]
    assert sum(c["schema"] == "DirectoryOutput" for c in network["calls"]) == 4


def test_the_context_analysis_skip_and_scaling_still_apply(network, project, tmp_path):
    run_agent(project(TWO_FILES), tmp_path)
    # 2 code chunks and 2 summaries, both under k=10: nothing more can be
    # retrieved, so the analyser makes no request.
    assert "ContextAnalysisOutput" not in [c["schema"] for c in network["calls"]]


# ---------------------------------------------------------------------------
# Provider problems: retried, or a clear error; never a hang or a fake summary
# ---------------------------------------------------------------------------

def test_a_temporary_rate_limit_is_waited_out_and_the_stage_completes(network, project, tmp_path):
    network["script"] = [Quota429("Resource exhausted, retry in 0.01s"), None,
                         Quota429("Resource exhausted, retry in 0.01s")]
    out, _ = run_agent(project(TWO_FILES), tmp_path)
    assert (out / "Bank" / "root_output" / "Bank.json").exists()


def test_a_request_that_times_out_twice_stops_the_stage_with_a_clear_error(network, project, tmp_path):
    network["script"] = [httpx.ReadTimeout("timed out"), httpx.ReadTimeout("timed out")]

    with pytest.raises(llm.RequestTimeoutError, match=r"did not answer within 300 seconds \(2 attempts\)"):
        run_agent(project(TWO_FILES), tmp_path)

    assert len(network["calls"]) == 2                                   # one retry, then stop
    assert not (tmp_path / "work" / "agent" / "directory_agent_output" / "Bank" / "root_output" / "Bank.json").exists()   # no fake summary


def test_one_timeout_is_retried(network, project, tmp_path):
    network["script"] = [httpx.ReadTimeout("timed out")]
    out, _ = run_agent(project(TWO_FILES), tmp_path)
    root = json.loads((out / "Bank" / "root_output" / "Bank.json").read_text(encoding="utf-8"))
    assert root["purpose"] == "Handles accounts."


def test_the_timeout_can_be_configured(network, project, tmp_path, monkeypatch):
    monkeypatch.setenv("CHECKPOINT_REQUEST_TIMEOUT_SECONDS", "45")
    run_agent(project(TWO_FILES), tmp_path)
    assert {c["timeout_ms"] for c in network["calls"]} == {45_000}


def test_a_daily_quota_stops_the_stage_instead_of_saving_an_error_summary(network, project, tmp_path):
    network["script"] = [Quota429("Quota exceeded for metric: generate_content requests per day")]

    with pytest.raises(llm.DailyLimitError):
        run_agent(project(TWO_FILES), tmp_path)

    assert len(network["calls"]) == 1
    assert not (tmp_path / "work" / "agent" / "directory_agent_output" / "Bank" / "root_output" / "Bank.json").exists()


@pytest.mark.parametrize("bad", ["not json at all", "", "{\"purpose\": 3}"])
def test_malformed_or_empty_answers_do_not_hang(network, project, tmp_path, bad):
    # The summariser's first answer is unusable; the graph records it,
    # the judgement and refinement steps run, and the stage finishes.
    network["script"] = [bad]
    out, seconds = run_agent(project(TWO_FILES), tmp_path)
    assert seconds < 30
    assert (out / "Bank" / "root_output" / "Bank.json").exists()


# ---------------------------------------------------------------------------
# Cancellation, restart, and what the command reports
# ---------------------------------------------------------------------------

def test_cancellation_propagates_and_the_next_run_completes(network, project, tmp_path):
    root = project(TWO_FILES)
    network["script"] = [KeyboardInterrupt()]
    with pytest.raises(KeyboardInterrupt):
        run_agent(root, tmp_path)
    gc.collect()

    out, _ = run_agent(root, tmp_path)                 # a new run in the same session
    assert (out / "Bank" / "root_output" / "Bank.json").exists()


def command(monkeypatch, tmp_path, agent_run):
    from backend import commands as commands_module

    class Agent:
        def run(self, codebase, lsp_context=None):
            return agent_run(codebase)

    monkeypatch.setattr(commands_module, "DirectoryAgent", Agent)
    monkeypatch.setattr(commands_module, "load_lsp_context", lambda codebase: None)
    commands = commands_module.Commands()
    commands.app_dir = tmp_path                      # keep run logs out of the repository
    return commands


def test_the_command_reports_success_to_the_frontend(monkeypatch, tmp_path, capsys):
    commands = command(monkeypatch, tmp_path, lambda codebase: {"ok": True})

    result = commands.generate_directory_summaries(str(tmp_path / "Bank"))

    assert result["success"] is True
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert any(line.get("stage") == "Generating directory summaries..." for line in lines)


@pytest.mark.parametrize("error, text", [
    (llm.RequestTimeoutError("Google did not answer within 300 seconds (2 attempts), so the step stopped."),
     "did not answer within 300 seconds"),
    (llm.DailyLimitError("This Google API key has hit its daily limit"), "daily limit"),
])
def test_the_command_reports_a_provider_failure_to_the_frontend(monkeypatch, tmp_path, error, text):
    def fail(codebase):
        raise error

    commands = command(monkeypatch, tmp_path, fail)

    result = commands.generate_directory_summaries(str(tmp_path / "Bank"))

    assert result["success"] is False and text in result["error"]

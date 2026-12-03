"""
@file lsp_safety_test.py
@brief Regression tests for the LSP safety controls (pre-merge audit item C3).

The "Create LSP Context" step and the full pipeline reached LSPManager
directly, past lsp/symbols.py's guards: it ran whether or not CHECKPOINT_LSP
was on, never turned off lsp-client's automatic installation of language
servers, let lsp-client log past the backend's redaction, and had no overall
time limit.

No language servers, lsp-client, AI or network: managers, clients and
lsp-client itself are fakes.
"""

import asyncio
import logging
import os
import sys
import time
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import backend.commands as commands_module  # noqa: E402
import lsp.collector as collector  # noqa: E402
import lsp.manager as manager_module  # noqa: E402
import lsp.symbols as symbols  # noqa: E402
from backend.log_redaction import install_log_redaction  # noqa: E402
from lsp.context import CodebaseContext, FileContext  # noqa: E402
from lsp.context_storage import ContextStorageError, save_codebase_context  # noqa: E402
from lsp.manager import LSPManager  # noqa: E402

SECRET = "sk-live-9f8A7b6C5d4E3f2G1h0J"


# ---------------------------------------------------------------------------
# Fixtures and fakes
# ---------------------------------------------------------------------------

@pytest.fixture
def lsp_off(monkeypatch):
    """No CHECKPOINT_LSP in the environment or in .env: the default."""
    monkeypatch.delenv(symbols.SETTING, raising=False)
    monkeypatch.setattr(symbols, "dotenv_values", lambda path: {})


@pytest.fixture
def lsp_on(monkeypatch):
    monkeypatch.setattr(symbols, "dotenv_values", lambda path: {})
    monkeypatch.setenv(symbols.SETTING, "on")


@pytest.fixture
def codebase(tmp_path):
    root = tmp_path / "shop"
    root.mkdir()
    (root / "Basket.cs").write_text("public class Basket {}\n", encoding="utf-8")
    (root / "Order.cs").write_text("public class Order {}\n", encoding="utf-8")
    return root


@pytest.fixture
def commands(tmp_path, monkeypatch):
    """Commands with its run log and LSP storage kept under tmp_path."""
    app = tmp_path / "app"
    app.mkdir()
    out = tmp_path / "lsp_out"

    monkeypatch.setattr(
        commands_module,
        "save_codebase_context",
        lambda context: save_codebase_context(context, output_dir=out),
    )
    from lsp.context_storage import load_codebase_context

    monkeypatch.setattr(
        commands_module,
        "load_codebase_context",
        lambda codebase: load_codebase_context(codebase, output_dir=out),
    )

    cmds = commands_module.Commands()
    cmds.app_dir = app
    return cmds


@pytest.fixture
def redacted_logs(caplog):
    """The backend's log redaction, as main.py installs it, for one test."""
    previous = logging.getLogRecordFactory()
    install_log_redaction()
    caplog.set_level(logging.INFO)
    yield caplog
    logging.setLogRecordFactory(previous)


class FakeManager:
    """
    Stands in for LSPManager. `answer(path)` gives each file's context, may
    raise, or may be a coroutine function that never finishes.
    """

    instances = []

    def __init__(self, codebase_path, answer=None, **kwargs):
        self.codebase_path = Path(codebase_path)
        self.answer = answer or (lambda path: FileContext(file_path=path, language="csharp"))
        self.failed = {}
        self.entered = False
        self.exited = False
        FakeManager.instances.append(self)

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, *exc):
        # LSPManager stops every server here.
        self.exited = True

    async def get_file_context(self, path):
        result = self.answer(Path(path))
        if asyncio.iscoroutine(result):
            result = await result
        return result


def manager_with(answer):
    FakeManager.instances = []
    return lambda codebase_path, **kwargs: FakeManager(codebase_path, answer, **kwargs)


def must_not_run(*args, **kwargs):
    raise AssertionError("LSP must not run while it is off")


# ---------------------------------------------------------------------------
# 1. Off by default
# ---------------------------------------------------------------------------

def test_collection_is_off_by_default(lsp_off, codebase):
    context = collector.collect_codebase_context_sync(codebase, manager_factory=must_not_run)

    assert context.files == {}
    assert context.warnings == ["LSP collection is disabled."]


def test_button_with_lsp_off_says_how_to_turn_it_on_and_runs_nothing(lsp_off, codebase, commands, monkeypatch):
    monkeypatch.setattr(commands_module, "collect_codebase_context_sync", must_not_run)
    monkeypatch.setattr(commands_module, "save_codebase_context", must_not_run)

    response = commands.generate_lsp_context(str(codebase))

    assert response["success"] is True
    result = response["result"]
    assert result["skipped"] is True and result["lsp_enabled"] is False
    assert "CHECKPOINT_LSP=on" in result["message"]
    assert result["warning"] == result["message"]
    # Clicking the button never turns LSP on.
    assert symbols.lsp_enabled() is False


def test_full_pipeline_skips_lsp_quietly_when_it_is_off(lsp_off, codebase, commands, monkeypatch):
    monkeypatch.setattr(commands_module, "collect_codebase_context_sync", must_not_run)

    response = commands.generate_lsp_context(str(codebase), individualStep=False)

    assert commands._require_success(response) is response
    assert response["result"]["skipped"] is True
    # LSP off is the normal case, not something to warn about on every run.
    assert "warning" not in response["result"]


def test_agents_get_no_lsp_context_when_off_even_if_some_was_saved(lsp_off, codebase, commands):
    save_codebase_context(CodebaseContext(codebase_path=codebase), output_dir=Path(commands.app_dir).parent / "lsp_out")

    assert commands_module.load_lsp_context(str(codebase)) is None


# ---------------------------------------------------------------------------
# 2. On: collection works, and its context reaches the agents
# ---------------------------------------------------------------------------

def test_collection_runs_when_explicitly_enabled(lsp_on, codebase):
    context = collector.collect_codebase_context_sync(codebase, manager_factory=manager_with(None))

    assert sorted(context.files) == ["Basket.cs", "Order.cs"]
    assert context.warnings == []
    assert FakeManager.instances[0].exited


def test_button_with_lsp_on_saves_context_that_agent_steps_load(lsp_on, codebase, commands, monkeypatch):
    real_collect = collector.collect_codebase_context_sync
    monkeypatch.setattr(
        commands_module,
        "collect_codebase_context_sync",
        lambda path, **kwargs: real_collect(path, manager_factory=manager_with(None), **kwargs),
    )

    response = commands.generate_lsp_context(str(codebase))

    result = response["result"]
    assert response["success"] is True
    assert result["files_collected"] == 2 and result["skipped"] is False
    assert result["message"] == "Collected LSP context for 2 file(s)."
    assert "warning" not in result
    assert Path(result["context_file"]).is_file()

    loaded = commands_module.load_lsp_context(str(codebase))
    assert sorted(loaded.files) == ["Basket.cs", "Order.cs"]


# ---------------------------------------------------------------------------
# 3. No automatic installation, no container fallback
# ---------------------------------------------------------------------------

def test_auto_installation_is_forced_off_before_lsp_client_is_imported(monkeypatch):
    monkeypatch.setenv(manager_module.AUTO_INSTALL_SETTING, "false")  # even when set otherwise
    monkeypatch.delitem(sys.modules, "lsp_client", raising=False)

    seen = {}
    real_import = __import__

    def watching_import(name, *args, **kwargs):
        if name == "lsp_client":
            seen["at_import"] = os.environ.get(manager_module.AUTO_INSTALL_SETTING)
            raise ImportError("No module named 'lsp_client'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", watching_import)

    with pytest.raises(ImportError):
        manager_module.prepare_lsp_client()

    assert seen["at_import"] == "true"


def test_real_clients_load_only_through_the_safety_preparation(monkeypatch):
    calls = []

    def prepare():
        calls.append("prepared")
        raise ImportError("No module named 'lsp_client'")

    monkeypatch.setattr(manager_module, "prepare_lsp_client", prepare)

    with pytest.raises(ImportError):
        manager_module.load_client_classes()

    assert calls == ["prepared"]


def test_symbols_path_uses_the_same_preparation(monkeypatch):
    calls = []
    monkeypatch.setattr(symbols, "prepare_lsp_client", lambda: calls.append("prepared"))

    assert symbols._real_manager_factory() is LSPManager
    assert calls == ["prepared"]


def test_missing_server_is_never_started_so_lsp_client_cannot_install_or_containerize_it(monkeypatch, tmp_path):
    made = []

    class ClangdClient:
        SERVER_PROGRAM = "clangd"

        def __init__(self, workspace):
            made.append(workspace)  # lsp-client would pick a server here

    monkeypatch.setattr(manager_module.shutil, "which", lambda program: None)
    manager = LSPManager(tmp_path, client_classes={"c": ClangdClient})

    assert asyncio.run(manager.start_client("c")) is None
    assert made == []
    assert manager.failed == {"c": "its language server (clangd) is not installed or not on PATH"}


def test_every_real_client_names_the_server_it_needs():
    pytest.importorskip("lsp_client")
    classes = manager_module.load_client_classes()

    for language, client_class in classes.items():
        assert getattr(client_class, "SERVER_PROGRAM", None), language


def test_missing_lsp_client_package_is_a_warning_not_a_crash(lsp_on, codebase, monkeypatch):
    def not_installed():
        raise ImportError("No module named 'lsp_client'")

    monkeypatch.setattr(manager_module, "load_client_classes", not_installed)

    context = collector.collect_codebase_context_sync(codebase)

    assert context.files == {}
    assert context.warnings and all(manager_module.LSP_CLIENT_MISSING in w for w in context.warnings)


# ---------------------------------------------------------------------------
# 4. Missing language server: a warning, never a failed step
# ---------------------------------------------------------------------------

def test_missing_language_server_gives_warnings_and_the_pipeline_carries_on(lsp_on, codebase, commands, monkeypatch):
    class CSharpClient:
        SERVER_PROGRAM = "csharp-ls"

    monkeypatch.setattr(manager_module.shutil, "which", lambda program: None)
    real_manager = manager_module.LSPManager
    real_collect = collector.collect_codebase_context_sync
    monkeypatch.setattr(
        commands_module,
        "collect_codebase_context_sync",
        lambda path, **kwargs: real_collect(
            path,
            manager_factory=lambda root, **kw: real_manager(root, client_classes={"csharp": CSharpClient}, **kw),
            **kwargs,
        ),
    )

    for individual in (True, False):
        response = commands.generate_lsp_context(str(codebase), individualStep=individual)

        assert commands._require_success(response) is response
        result = response["result"]
        assert result["files_collected"] == 0
        assert result["message"] == "No LSP context was collected."
        assert "csharp-ls" in result["warning"] and "not installed or not on PATH" in result["warning"]


def test_unsaveable_context_fails_the_button_but_not_the_pipeline(lsp_on, codebase, commands, monkeypatch):
    monkeypatch.setattr(
        commands_module, "collect_codebase_context_sync",
        lambda path, **kwargs: CodebaseContext(codebase_path=Path(path)),
    )

    def cannot_save(context):
        raise ContextStorageError("Failed to save LSP context: disk full")

    monkeypatch.setattr(commands_module, "save_codebase_context", cannot_save)

    button = commands.generate_lsp_context(str(codebase))
    assert button["success"] is False
    assert "disk full" in button["error"]

    pipeline = commands.generate_lsp_context(str(codebase), individualStep=False)
    assert commands._require_success(pipeline) is pipeline
    assert "continued without it" in pipeline["result"]["warning"]


# ---------------------------------------------------------------------------
# 5. One time limit for the whole collection
# ---------------------------------------------------------------------------

def test_collection_stops_at_its_time_limit_keeps_finished_files_and_stops_servers(lsp_on, codebase):
    async def hang():
        await asyncio.sleep(3600)

    def answer(path):
        if path.name == "Basket.cs":
            return FileContext(file_path=path, language="csharp")
        return hang()

    started = time.perf_counter()
    context = collector.collect_codebase_context_sync(
        codebase, manager_factory=manager_with(answer), total_timeout=0.2
    )
    elapsed = time.perf_counter() - started

    assert elapsed < 5
    assert list(context.files) == ["Basket.cs"]
    assert any("took longer than 0.2 s" in w for w in context.warnings)
    manager = FakeManager.instances[0]
    assert manager.entered and manager.exited  # servers were asked to stop


def test_slow_server_start_counts_against_the_time_limit(lsp_on, codebase):
    class SlowStart(FakeManager):
        async def __aenter__(self):
            await asyncio.sleep(3600)

    context = collector.collect_codebase_context_sync(
        codebase, manager_factory=lambda root, **kw: SlowStart(root), total_timeout=0.2
    )

    assert context.files == {}
    assert any("took longer than 0.2 s" in w for w in context.warnings)


# ---------------------------------------------------------------------------
# 6. Logs stay clean
# ---------------------------------------------------------------------------

def test_lsp_client_logger_is_silenced(monkeypatch):
    disabled = []
    loguru = types.ModuleType("loguru")
    loguru.logger = types.SimpleNamespace(disable=disabled.append)
    monkeypatch.setitem(sys.modules, "lsp_client", types.ModuleType("lsp_client"))
    monkeypatch.setitem(sys.modules, "loguru", loguru)

    manager_module.prepare_lsp_client()

    assert disabled == ["lsp_client"]


def test_server_errors_quoting_a_secret_are_logged_redacted(lsp_on, codebase, redacted_logs):
    def leak(path):
        raise RuntimeError(f'server crashed reading api_key = "{SECRET}"')

    context = collector.collect_codebase_context_sync(codebase, manager_factory=manager_with(leak))

    assert context.files == {}
    assert redacted_logs.records, "the failures should be logged"
    assert SECRET not in redacted_logs.text


def test_saved_warnings_are_cleaned_of_secrets(lsp_on, codebase, commands, monkeypatch):
    def leaky_collect(path, **kwargs):
        context = CodebaseContext(codebase_path=Path(path))
        context.warnings.append(f'Basket.cs: api_key = "{SECRET}"')
        return context

    monkeypatch.setattr(commands_module, "collect_codebase_context_sync", leaky_collect)

    response = commands.generate_lsp_context(str(codebase))

    saved = Path(response["result"]["context_file"]).read_text(encoding="utf-8")
    assert SECRET not in saved

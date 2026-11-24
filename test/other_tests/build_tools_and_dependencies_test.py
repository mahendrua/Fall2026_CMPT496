"""
@file build_tools_and_dependencies_test.py
@brief Regression tests for pre-merge audit items H5 and H7.

H5: the Java and Kotlin harnesses ran the project's `gradlew` or `mvnw`
    whenever it existed. Those are Unix shell scripts, which Windows cannot
    run, so builds failed there with "[WinError 193] %1 is not a valid Win32
    application" instead of using gradlew.bat or mvnw.cmd.
H7: optional packages (langchain-community and ddgs for Corrective web
    search, lsp-client for LSP, Vitest for JavaScript tests) are declared but
    may not be installed. When they were missing, Corrective RAG still paid
    for search queries and failed once per query without telling the user.

No Java, Kotlin, Gradle, Maven, Node, AI or network: platforms, PATH,
subprocess and the model are faked.
"""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import IT_agent, UT_agent  # noqa: E402
from agent import build_tools  # noqa: E402
from agent import java_test_harness as java  # noqa: E402
from agent import javascript_test_harness as javascript  # noqa: E402
from agent import kotlin_test_harness as kotlin  # noqa: E402
from agent.build_tools import BuildToolNotFound, find_build_command  # noqa: E402

NOT_ON_PATH = lambda command: None  # noqa: E731
EXECUTABLE = lambda path: True  # noqa: E731


def project(tmp_path, *files, name="shop"):
    root = tmp_path / name
    root.mkdir(parents=True)
    for file in files:
        (root / file).write_text("", encoding="utf-8")
    return root


@pytest.fixture
def no_processes(monkeypatch):
    """Nothing may be started: no build, download or install."""

    def refuse(*args, **kwargs):
        raise AssertionError(f"unexpected process: {args[0] if args else kwargs}")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)


# ---------------------------------------------------------------------------
# 1-3. Choosing the wrapper for the platform
# ---------------------------------------------------------------------------

def test_windows_uses_gradlew_bat_not_the_unix_script(tmp_path, no_processes):
    root = project(tmp_path, "build.gradle", "gradlew", "gradlew.bat")

    command = find_build_command(root, "gradlew", windows=True, which=NOT_ON_PATH)

    assert command == str(root / "gradlew.bat")


@pytest.mark.parametrize("wrapper", ["mvnw.cmd", "mvnw.bat"])
def test_windows_uses_the_maven_windows_wrapper(tmp_path, wrapper, no_processes):
    root = project(tmp_path, "pom.xml", "mvnw", wrapper)

    assert find_build_command(root, "mvnw", windows=True, which=NOT_ON_PATH) == str(root / wrapper)


def test_windows_prefers_mvnw_cmd_over_mvnw_bat(tmp_path):
    root = project(tmp_path, "pom.xml", "mvnw.bat", "mvnw.cmd")

    assert find_build_command(root, "mvnw", windows=True, which=NOT_ON_PATH) == str(root / "mvnw.cmd")


@pytest.mark.parametrize("wrapper, files", [
    ("gradlew", ("build.gradle", "gradlew", "gradlew.bat")),
    ("mvnw", ("pom.xml", "mvnw", "mvnw.cmd")),
])
def test_linux_and_macos_use_the_unix_wrapper(tmp_path, wrapper, files, no_processes):
    root = project(tmp_path, *files)

    command = find_build_command(root, wrapper, windows=False, which=NOT_ON_PATH, is_executable=EXECUTABLE)

    assert command == str(root / wrapper)


def test_unix_never_runs_a_windows_wrapper(tmp_path):
    root = project(tmp_path, "build.gradle", "gradlew.bat")

    assert find_build_command(root, "gradlew", windows=False, which=lambda c: "/usr/bin/gradle") == "/usr/bin/gradle"


def test_without_a_wrapper_the_build_tool_on_path_is_used(tmp_path):
    root = project(tmp_path, "build.gradle")

    command = find_build_command(root, "gradlew", windows=True, which=lambda c: rf"C:\Gradle\bin\{c}.bat")

    assert command == r"C:\Gradle\bin\gradle.bat"


def test_unix_only_wrapper_on_windows_falls_back_to_gradle_on_path(tmp_path):
    root = project(tmp_path, "build.gradle", "gradlew")

    assert find_build_command(root, "gradlew", windows=True, which=lambda c: "gradle.bat") == "gradle.bat"


# ---------------------------------------------------------------------------
# 4. Paths with spaces stay one argument; no shell
# ---------------------------------------------------------------------------

def test_paths_with_spaces_are_passed_as_single_arguments_without_a_shell(tmp_path, monkeypatch):
    root = project(tmp_path, "build.gradle", "gradlew.bat", name="My Projects/Shop App")
    workspace = tmp_path / "Checkpoint Output" / "workspace"
    generated = tmp_path / "Checkpoint Output" / "generated tests"
    workspace.mkdir(parents=True)
    generated.mkdir(parents=True)
    (workspace / "checkpoint.init.gradle").write_text("", encoding="utf-8")
    (generated / "UT_Adds.java").write_text("", encoding="utf-8")

    command = find_build_command(root, "gradlew", windows=True, which=NOT_ON_PATH)
    seen = {}

    def fake_run(args, **kwargs):
        seen["args"], seen["kwargs"] = args, kwargs
        return subprocess.CompletedProcess(args, 0, "", "")

    # Builds run through the shared runner (agent/harness_common.py, M10).
    monkeypatch.setattr(java, "run_owned_tool", fake_run)
    java._run_gradle_task(
        java.JavaProject(root, "gradle", command, root / "build.gradle"),
        workspace, generated, "UT", "test", timeout=5,
    )

    args = seen["args"]
    assert isinstance(args, list)
    assert args[0] == str(root / "gradlew.bat")
    assert str(root) in args and str(workspace / "checkpoint.init.gradle") in args
    assert not seen["kwargs"].get("shell")
    assert seen["kwargs"]["cwd"] == root


# ---------------------------------------------------------------------------
# 5. Missing or unusable wrappers give actionable errors
# ---------------------------------------------------------------------------

def test_unix_only_wrapper_on_windows_without_gradle_explains_the_fix(tmp_path, no_processes):
    root = project(tmp_path, "build.gradle", "gradlew")

    with pytest.raises(BuildToolNotFound) as error:
        find_build_command(root, "gradlew", windows=True, which=NOT_ON_PATH)

    message = str(error.value)
    assert "Windows" in message and "cannot run" in message
    assert "gradlew.bat" in message and "gradle wrapper" in message and "`gradle` is on PATH" in message
    assert "does not download" in message


def test_non_executable_unix_wrapper_explains_chmod(tmp_path):
    root = project(tmp_path, "pom.xml", "mvnw")

    with pytest.raises(BuildToolNotFound, match=r"chmod \+x mvnw"):
        find_build_command(root, "mvnw", windows=False, which=NOT_ON_PATH, is_executable=lambda p: False)


@pytest.mark.parametrize("windows, expected", [(True, "gradlew.bat"), (False, "gradlew")])
def test_no_wrapper_and_no_tool_names_both(tmp_path, windows, expected):
    root = project(tmp_path, "build.gradle")

    with pytest.raises(BuildToolNotFound) as error:
        find_build_command(root, "gradlew", windows=windows, which=NOT_ON_PATH)

    assert f"neither its wrapper ({expected})" in str(error.value)


@pytest.mark.parametrize("harness, detect, error_type, build_file", [
    (java, java.detect_java_project, java.JavaProjectError, "build.gradle"),
    (kotlin, kotlin.detect_kotlin_project, kotlin.KotlinProjectError, "build.gradle.kts"),
])
def test_harnesses_report_the_unix_only_wrapper_on_windows(tmp_path, monkeypatch, harness, detect, error_type, build_file):
    root = project(tmp_path, build_file, "gradlew")
    monkeypatch.setattr(build_tools, "is_windows", lambda: True)
    monkeypatch.setattr(build_tools.shutil, "which", NOT_ON_PATH)

    with pytest.raises(error_type, match="Windows cannot run"):
        detect(root)


@pytest.mark.parametrize("harness, detect, build_file", [
    (java, java.detect_java_project, "pom.xml"),
    (kotlin, kotlin.detect_kotlin_project, "pom.xml"),
])
def test_harnesses_pick_mvnw_cmd_on_windows(tmp_path, monkeypatch, harness, detect, build_file):
    root = project(tmp_path, build_file, "mvnw", "mvnw.cmd")
    monkeypatch.setattr(build_tools, "is_windows", lambda: True)

    assert detect(root).build_command == str(root / "mvnw.cmd")


def test_a_wrapper_that_cannot_start_is_an_actionable_project_error(tmp_path, monkeypatch):
    root = project(tmp_path, "build.gradle", "gradlew")
    workspace, generated = tmp_path / "ws", tmp_path / "gen"
    workspace.mkdir()
    generated.mkdir()
    (workspace / "checkpoint.init.gradle").write_text("", encoding="utf-8")
    (generated / "UT_Adds.kt").write_text("", encoding="utf-8")
    (generated / "UT_Adds.java").write_text("", encoding="utf-8")

    def win32_error(args, **kwargs):
        raise OSError(193, "%1 is not a valid Win32 application")

    monkeypatch.setattr(subprocess, "run", win32_error)

    with pytest.raises(java.JavaProjectError, match="Could not start Gradle"):
        java._run_gradle_task(java.JavaProject(root, "gradle", str(root / "gradlew"), root / "build.gradle"),
                              workspace, generated, "UT", "test", timeout=5)
    with pytest.raises(kotlin.KotlinProjectError, match="Could not start Gradle"):
        kotlin._run_gradle_task(kotlin.KotlinProject(root, "gradle", str(root / "gradlew"), root / "build.gradle"),
                                workspace, generated, "UT", "test", timeout=5)


# ---------------------------------------------------------------------------
# 6. Corrective RAG without its web search packages
# ---------------------------------------------------------------------------

class QueryLLM:
    """Counts query-writing calls; there must be none when search is unavailable."""

    def __init__(self):
        self.calls = 0

    def with_structured_output(self, schema, *args, **kwargs):
        return self

    def invoke(self, messages):
        self.calls += 1
        return SimpleNamespace(queries=["pytest raises"])


class Search:
    def invoke(self, query):
        return [{"link": "https://example.test/docs", "title": "Docs", "snippet": "pytest docs"}]


@pytest.fixture
def without_web_search_packages(monkeypatch):
    for name in ("langchain_community", "langchain_community.tools", "langchain_community.utilities", "ddgs"):
        monkeypatch.setitem(sys.modules, name, None)


@pytest.fixture
def progress_lines(monkeypatch):
    lines = []
    for module in (UT_agent, IT_agent):
        monkeypatch.setattr(module, "progress", lambda message, *a, **k: lines.append(message))
    return lines


def corrective_states():
    from agent.structured_output.IT_output import CorrectorOutput as ITGrade, WorkflowGroup
    from agent.structured_output.UT_output import CorrectorOutput as UTGrade, ValidatedRule

    rule = ValidatedRule.model_validate(dict(
        id=1, rule="Orders of 100 or more get 10% off.", source_directory=".",
        source_file_paths=["pricing.py"], explanation={"evidence": {}, "reasoning": "r"},
    ))
    context = {"code_context": ["CODE"], "summary_context": ["SUMMARY"], "lsp_context": ["LSP"]}
    unit = {
        "validated_rules": [rule],
        "rule_contexts": {"1": dict(context)},
        "corrective_decisions": {"1": UTGrade(decision="ambiguous", reasoning="docs")},
    }
    integration = {
        "workflow_groups": [WorkflowGroup(workflow_name="Checkout", workflow_description="d", rules=[rule])],
        "workflow_contexts": {"Checkout": dict(context)},
        "corrective_decisions": {"Checkout": ITGrade(decision="ambiguous", reasoning="docs")},
    }
    return context, unit, integration


def test_missing_web_search_packages_warn_once_and_pay_for_no_queries(
        without_web_search_packages, progress_lines, no_processes):
    context, unit_state, integration_state = corrective_states()

    unit_llm, integration_llm = QueryLLM(), QueryLLM()
    unit = UT_agent.UTAgent(model=unit_llm).web_searcher_node(unit_state)["rule_contexts"]["1"]
    integration = IT_agent.ITAgent(model=integration_llm).web_searcher_node(integration_state)["workflow_contexts"]["Checkout"]

    assert unit == context and integration == context
    assert unit_llm.calls == 0 and integration_llm.calls == 0
    warnings = [line for line in progress_lines if "web search is unavailable" in line]
    assert len(warnings) == 2
    assert all("langchain-community is not installed" in w and "pip install -r requirements.txt" in w for w in warnings)
    # Never claims success.
    assert not any("added results" in line for line in progress_lines)


def test_available_web_search_reports_what_it_added(progress_lines, monkeypatch):
    monkeypatch.setattr(UT_agent, "WEB_QUERY_DELAY", 0)
    _, unit_state, _ = corrective_states()
    agent = UT_agent.UTAgent(model=QueryLLM())
    agent._web_search = Search()

    out = agent.web_searcher_node(unit_state)["rule_contexts"]["1"]

    assert out["web_context"]
    assert "Web search added results for 1 of 1 rule(s); the rest kept their codebase context only." in progress_lines


# ---------------------------------------------------------------------------
# 7. Missing optional packages never break unrelated workflows
# ---------------------------------------------------------------------------

def test_backend_and_agents_import_without_any_optional_package():
    code = (
        "import sys\n"
        "for name in ('lsp_client', 'loguru', 'langchain_community', 'ddgs'):\n"
        "    sys.modules[name] = None\n"
        "import backend.commands, agent.UT_agent, agent.IT_agent, agent.UTV_agent\n"
        "print('ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=300,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().endswith("ok")


def test_lsp_without_lsp_client_is_a_warning_and_installs_nothing(tmp_path, monkeypatch, no_processes):
    import lsp.symbols as symbols
    from lsp.collector import collect_codebase_context_sync
    from lsp.manager import LSP_CLIENT_MISSING

    monkeypatch.setitem(sys.modules, "lsp_client", None)
    monkeypatch.setattr(symbols, "dotenv_values", lambda path: {})
    monkeypatch.setenv(symbols.SETTING, "on")
    (tmp_path / "Basket.cs").write_text("class Basket {}", encoding="utf-8")

    context = collect_codebase_context_sync(tmp_path)

    assert context.files == {}
    assert context.warnings and all(LSP_CLIENT_MISSING in w for w in context.warnings)


def test_lsp_stays_off_by_default(monkeypatch, tmp_path):
    import lsp.symbols as symbols
    from lsp.collector import collect_codebase_context_sync

    monkeypatch.delenv(symbols.SETTING, raising=False)
    monkeypatch.setattr(symbols, "dotenv_values", lambda path: {})

    assert collect_codebase_context_sync(tmp_path).warnings == ["LSP collection is disabled."]


def test_missing_vitest_says_to_run_npm_install(tmp_path, monkeypatch, no_processes):
    (tmp_path / "agent").mkdir()
    monkeypatch.setattr(javascript, "__file__", str(tmp_path / "agent" / "javascript_test_harness.py"))
    monkeypatch.setattr(javascript.shutil, "which", lambda name: "node")

    with pytest.raises(RuntimeError, match="run `npm install` in the Checkpoint folder"):
        javascript._checkpoint_vitest_paths()


def test_missing_node_is_explained(monkeypatch):
    monkeypatch.setattr(javascript.shutil, "which", NOT_ON_PATH)

    with pytest.raises(RuntimeError, match="need Node.js installed and on PATH"):
        javascript._checkpoint_vitest_paths()


# ---------------------------------------------------------------------------
# 8. Declarations
# ---------------------------------------------------------------------------

def declared_requirements():
    raw = (REPO / "requirements.txt").read_bytes()
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8")
    pins = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            name, _, version = line.partition("==")
            pins[name.strip().lower().replace("_", "-")] = version.strip()
    return pins


@pytest.mark.parametrize("package, version", [
    ("langchain-community", "0.4.1"),   # Corrective RAG web search
    ("ddgs", "9.16.1"),                 # the DuckDuckGo client it uses
    ("lsp-client", "0.3.9"),            # LSP (off unless CHECKPOINT_LSP=on)
])
def test_optional_python_packages_are_declared_and_pinned(package, version):
    assert declared_requirements().get(package) == version


def test_langchain_core_pin_is_the_1x_line_langchain_community_0_4_needs():
    assert declared_requirements()["langchain-core"].startswith("1.")


def test_vitest_is_a_declared_and_locked_runtime_dependency():
    # H7: the packaged app runs generated JavaScript tests, so Vitest is a
    # runtime dependency (electron-builder leaves devDependencies out).
    manifest = json.loads((REPO / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((REPO / "package-lock.json").read_text(encoding="utf-8"))

    assert "vitest" in manifest["dependencies"]
    assert "vitest" not in manifest.get("devDependencies", {})
    locked = lock["packages"]["node_modules/vitest"]
    assert "dev" not in locked and locked["version"] and locked["integrity"]
    assert lock["packages"][""]["dependencies"]["vitest"] == manifest["dependencies"]["vitest"]
    # The app's own test command is unchanged: node --test, not Vitest.
    assert manifest["scripts"]["test"].startswith("node --test")

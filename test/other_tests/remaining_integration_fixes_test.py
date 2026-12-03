"""
@file remaining_integration_fixes_test.py
@brief Regression tests for the remaining pre-merge audit items fixed after
       Step 10: M2 (LSP prompts), M6 (index-only languages), M9 (JavaScript
       repair in the unit-test step), M11 (UML visibility), M13 (JavaScript
       grounding's safety rules), and the low-severity items: paths in LSP
       symbol detail, BR progress text, run-report label, token estimate,
       workflow-name collisions, missing LSP context.

No AI, network, language servers or Node: everything is a fake or works on
temporary sample files.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent.testing_language import detect_test_language  # noqa: E402


# ---------------------------------------------------------------------------
# M6: languages that are indexed but get no tests (Go and Rust; TypeScript
# has had tests through Vitest since the final round)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("paths, names", [
    (["cmd/main.go"], "Go"),
    (["src/lib.rs"], "Rust"),
    (["cmd/main.go", "lib/util.rs"], "Go, Rust"),
])
def test_index_only_sources_get_a_clear_answer(paths, names):
    with pytest.raises(ValueError) as error:
        detect_test_language([paths])

    message = str(error.value)
    assert f"indexes {names} code" in message
    assert "cannot generate tests for it yet" in message
    assert "JavaScript and TypeScript (Vitest)" in message and "C# (xUnit)" in message


def test_a_project_with_only_index_only_sources_says_so(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.go").write_text("package main\n", encoding="utf-8")

    with pytest.raises(ValueError, match="indexes Go code"):
        detect_test_language([[]], codebase_path=str(tmp_path))


def test_supported_sources_still_win_over_index_only_ones():
    assert detect_test_language([["src/a.go", "src/b.js"]]) == "javascript"
    assert detect_test_language([["main.go"], ["app.py"]]) == "python"


def test_readme_no_longer_claims_csharp_only():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert "only C# is supported" not in readme
    assert "Go and Rust are indexed only" in readme


# ---------------------------------------------------------------------------
# M9: the unit-test step repairs JavaScript tests like the other languages
# ---------------------------------------------------------------------------

def test_unit_test_step_passes_a_javascript_fixer(monkeypatch, tmp_path):
    from agent import UT_agent

    seen = {}
    agent = object.__new__(UT_agent.UTAgent)
    agent.llm = SimpleNamespace(with_structured_output=lambda schema: "structured-llm")
    agent._loop = "the-agent-loop"

    case = SimpleNamespace(source=SimpleNamespace(id=7))
    monkeypatch.setattr(UT_agent, "make_javascript_cases", lambda *a, **k: ([case], []))
    monkeypatch.setattr(UT_agent, "write_javascript_results", lambda *a, **k: None)

    def fake_check(*args, **kwargs):
        seen.update(kwargs)
        return SimpleNamespace(passed=1, message=lambda: "1 passed")

    monkeypatch.setattr(UT_agent, "check_javascript_tests", fake_check)

    agent.runner_node({
        "codebase_path": str(tmp_path), "codebase_name": "shop", "output_directory": str(tmp_path / "out"),
        "target_language": "javascript", "unit_tests": [],
        "rule_contexts": {"7": {"code_context": ["export const add = (a, b) => a + b;"]}},
    })

    assert callable(seen.get("fix")), "the unit-test step must pass a repair function"
    assert seen.get("loop") == "the-agent-loop"


# ---------------------------------------------------------------------------
# M2: prompts describe only what the LSP context holds (symbols)
# ---------------------------------------------------------------------------

def test_prompts_do_not_promise_definitions_or_references():
    offenders = []
    for path in sorted((REPO / "agent").glob("*.py")):
        text = " ".join(path.read_text(encoding="utf-8").split())
        for phrase in ("definitions, references", "definitions, and references", "definition, or reference",
                       "Use definitions and references"):
            if phrase in text:
                offenders.append(f"{path.name}: {phrase}")
    assert offenders == []


# ---------------------------------------------------------------------------
# M11: UML visibility symbols for every language's spelling
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("raw, symbol", [
    ("public", "+"), ("Public", "+"), ("pub", "+"), ("export", "+"),
    ("private", "-"), ("fileprivate", "-"),
    ("protected", "#"), ("protected internal", "#"), ("private protected", "#"),
    ("internal", "~"), ("pub(crate)", "~"), ("pub(super)", "~"), ("package-private", "~"),
    (None, ""), ("", ""), ("weird", ""),
])
def test_uml_member_symbols(raw, symbol):
    from backend.run_report_diagram import _uml_member

    assert _uml_member({"visibility": raw}, "total()") == f"{symbol}total()"


def test_uml_keeps_public_members_first_whatever_the_spelling():
    from backend.run_report_diagram import MEMBERS_PER_CLASS, member_lines

    methods = [{"name": f"helper{i}", "visibility": "PRIVATE"} for i in range(MEMBERS_PER_CLASS + 5)]
    methods.append({"name": "checkout", "visibility": "Public"})
    lines = member_lines({"kind": "class", "properties": [], "methods": methods})

    # The box is cut short; the public member survives the cut.
    assert "+checkout()" in lines
    assert sum(line.startswith("-helper") for line in lines) < MEMBERS_PER_CLASS + 5


# ---------------------------------------------------------------------------
# M13: JavaScript grounding never drops what it cannot classify
# ---------------------------------------------------------------------------

def summary(types=(), functions=()):
    return SimpleNamespace(
        types=[SimpleNamespace(name=name, methods=[SimpleNamespace(name=m) for m in methods])
               for name, methods in types],
        functions=[SimpleNamespace(name=name) for name in functions],
    )


def test_constructor_functions_and_prototype_methods_are_kept():
    from agent.file_summary_grounding import validate_file_summary_against_source

    source = "function Account(owner) { this.owner = owner; }\nAccount.prototype.deposit = function (n) {};\n"
    result = validate_file_summary_against_source(
        summary(types=[("Account", ["deposit"])], functions=["Account"]), "account.js", source)

    assert [t.name for t in result.types] == ["Account"]
    assert [m.name for m in result.types[0].methods] == ["deposit"]
    assert [f.name for f in result.functions] == ["Account"]


def test_commonjs_and_object_modules_are_kept():
    from agent.file_summary_grounding import validate_file_summary_against_source

    source = (
        "const helpers = { format(x) { return x; } };\n"
        "module.exports = { total(items) { return 0; }, helpers };\n"
        "exports.tax = (n) => n * 0.05;\n"
    )
    result = validate_file_summary_against_source(
        summary(types=[("helpers", ["format"])], functions=["total", "tax", "invented"]), "cart.js", source)

    assert [t.name for t in result.types] == ["helpers"]
    assert [f.name for f in result.functions] == ["total", "tax"]          # only the invented one goes


def test_class_methods_attached_later_are_kept_for_javascript():
    from agent.file_summary_grounding import validate_file_summary_against_source

    source = "class Cart { add() {} }\nCart.prototype.clear = function () {};\n"
    result = validate_file_summary_against_source(
        summary(types=[("Cart", ["add", "clear", "refund"])]), "cart.mjs", source)

    assert [m.name for m in result.types[0].methods] == ["add", "clear"]


def test_python_grounding_is_unchanged_by_the_javascript_rules():
    from agent.file_summary_grounding import validate_file_summary_against_source

    source = "class Cart:\n    def add(self):\n        pass\n\nCart.clear = lambda self: None\n"
    result = validate_file_summary_against_source(
        summary(types=[("Cart", ["add", "clear"]), ("Ghost", [])], functions=["checkout"]), "cart.py", source)

    # As before M13: only directly declared methods count for Python summaries.
    assert [t.name for t in result.types] == ["Cart"]
    assert [m.name for m in result.types[0].methods] == ["add"]
    assert result.functions == []


def test_javascript_with_syntax_errors_is_left_alone():
    from agent.file_summary_grounding import validate_file_summary_against_source

    original = summary(types=[("Ghost", [])], functions=["ghost"])
    assert validate_file_summary_against_source(original, "broken.js", "class {") is original
    assert [t.name for t in original.types] == ["Ghost"]


# ---------------------------------------------------------------------------
# LSP symbol detail never carries absolute paths
# ---------------------------------------------------------------------------

def test_symbol_detail_paths_are_made_relative_or_hidden():
    from lsp.formatter import format_file_context

    root = r"C:\Users\someone\shop"
    symbol = SimpleNamespace(kind="Method", name="total", children=[],
                             detail=r"def total(items) from C:\Users\someone\shop\src\cart.py")
    other = SimpleNamespace(kind="Module", name="lib", children=[], detail="/home/someone/other/lib.py")
    context = SimpleNamespace(language="python", symbols=[symbol, other], definitions=[], references=[])

    text = format_file_context(context, root=root)

    assert "someone" not in text
    assert "from src/cart.py" in text
    assert "<outside project>/lib.py" in text


def test_detail_without_paths_is_unchanged():
    from lsp.paths import scrub_paths

    for text in ("int add(int a, int b)", "List<String> items", "a / b", "https://example.com/a/b"):
        assert scrub_paths(text, "/home/me/shop") == text


# ---------------------------------------------------------------------------
# Progress text, run report, token estimate, workflow names, missing LSP
# ---------------------------------------------------------------------------

def test_br_progress_no_longer_uses_the_rule_id_as_a_position():
    text = (REPO / "agent" / "BR_agent.py").read_text(encoding="utf-8")
    assert "Validating rule {rule.id}/{total}" not in text
    assert "short(rule.rule)" in text


def test_run_report_labels_the_lsp_step():
    text = (REPO / "backend" / "run_report_html.py").read_text(encoding="utf-8")
    assert 'generate_lsp_context: "Collect code-navigation (LSP) context"' in text


def stage(result, name):
    return next(s for s in result["stages"] if s["stage"] == name)


@pytest.fixture
def small_project(tmp_path):
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    (root / "src" / "cart.py").write_text("def total(items):\n    return sum(items)\n", encoding="utf-8")
    return root


def test_token_estimate_adds_lsp_context_to_the_upper_bound(small_project, tmp_path):
    from backend.token_estimate import estimate_pipeline

    off = estimate_pipeline(str(small_project), app_dir=tmp_path, lsp_on=False)
    on = estimate_pipeline(str(small_project), app_dir=tmp_path, lsp_on=True)

    before = stage(off, "generate_file_summaries")
    after = stage(on, "generate_file_summaries")
    assert after["input_tokens"] == before["input_tokens"]                 # lower bound unchanged
    assert after["input_tokens_max"] > before["input_tokens"]
    assert "LSP context" in after["note"]
    assert on["total_input_high"] > off["total_input_high"]


def test_token_estimate_counts_adaptive_and_corrective_calls(small_project, tmp_path, monkeypatch):
    from backend import token_estimate

    monkeypatch.setattr(token_estimate, "count_existing_rules", lambda app_dir, name: (30, 3))
    runs = {p: token_estimate.estimate_pipeline(str(small_project), app_dir=tmp_path, rag_pipeline=p, lsp_on=False)
            for p in ("simple", "adaptive", "corrective")}

    simple = stage(runs["simple"], "generate_unit_tests")
    adaptive = stage(runs["adaptive"], "generate_unit_tests")
    corrective = stage(runs["corrective"], "generate_unit_tests")
    assert adaptive["calls"] > simple["calls"] and corrective["calls"] > simple["calls"]
    assert corrective["calls_max"] == simple["calls_max"] * 3                # grade + web queries per rule
    assert runs["corrective"]["total_input_high"] > runs["simple"]["total_input_high"]
    assert "corrective retrieval call" in corrective["note"]


def test_unknown_pipeline_names_fall_back_to_simple(small_project, tmp_path):
    from backend.token_estimate import estimate_pipeline

    result = estimate_pipeline(str(small_project), app_dir=tmp_path, rag_pipeline="nonsense", lsp_on=False)
    assert result["success"]


def test_duplicate_workflow_names_are_made_unique():
    from agent.IT_agent import unique_workflow_name

    used = set()
    names = [unique_workflow_name(n, used) for n in ("Checkout", "checkout", "Checkout", "  ", None, "Refunds")]

    assert names == ["Checkout", "checkout (2)", "Checkout (3)", "Workflow", "Workflow (2)", "Refunds"]
    assert len({n.lower() for n in names}) == len(names)


def test_missing_lsp_context_is_reported_when_lsp_is_on(monkeypatch, tmp_path):
    from backend import commands

    said = []
    monkeypatch.setattr(commands, "lsp_enabled", lambda: True)
    monkeypatch.setattr(commands, "load_codebase_context", lambda codebase: None)
    monkeypatch.setattr(commands, "progress", lambda message, *a, **k: said.append(message))

    assert commands.load_lsp_context(str(tmp_path)) is None
    assert said == [commands.LSP_MISSING_MESSAGE]


def test_missing_lsp_context_is_silent_when_lsp_is_off(monkeypatch, tmp_path):
    from backend import commands

    said = []
    monkeypatch.setattr(commands, "lsp_enabled", lambda: False)
    monkeypatch.setattr(commands, "progress", lambda message, *a, **k: said.append(message))

    assert commands.load_lsp_context(str(tmp_path)) is None
    assert said == []

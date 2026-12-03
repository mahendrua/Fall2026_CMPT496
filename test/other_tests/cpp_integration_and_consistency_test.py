"""
@file cpp_integration_and_consistency_test.py
@brief Regression tests for Step 7: C++ integration-test generation, the
       related indexing fixes, and the LSP prompt budget.

Before:
- integration_test_generation_instructions("cpp") raised "Unsupported
  integration-test language: cpp", so every C++ workflow failed at generation.
- A .h header containing C++ (a class, a namespace) was parsed as C, failed
  with syntax errors and was skipped entirely.
- JavaScript functions assigned to variables (`const f = () => ...`) were
  not indexed.
- C++ out-of-class definitions (`int shop::Order::price()`) were filed under
  "Global".
- The LSP budget did not count the closing note or the blank lines between
  items, so a section could run past it (8,110 characters for an 8,000 budget).

No AI, compiler, CMake, GoogleTest or network: the model is a fake, PATH is
faked, and nothing is run.
"""

import asyncio
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import tree_sitter_language_pack as tslp  # noqa: E402
from tree_sitter import Parser  # noqa: E402

from agent import IT_agent  # noqa: E402
from agent import cpp_test_harness as cpp  # noqa: E402
from agent.structured_output.UT_output import ValidatedRule  # noqa: E402
from agent.testing_language import (  # noqa: E402
    detect_unit_test_language,
    integration_test_generation_instructions,
    unit_test_generation_instructions,
)
from lsp import formatter  # noqa: E402
from utils.tree_parse import LANGUAGE_DICT, CodeBundle, get_chunks, parse_dir  # noqa: E402

CPP_INTEGRATION_TEST = (
    "TEST(CheckoutWorkflowIntegration, PaidOrderIsShipped) {\n"
    "    shop::Cart cart;\n"
    "    cart.add(shop::Item{\"book\", 1200});\n"
    "    shop::Order order = shop::checkout(cart);\n"
    "    EXPECT_EQ(order.total(), 1200);\n"
    "    EXPECT_TRUE(order.isPaid());\n"
    "}\n"
)
CPP_IMPORTS = ['#include "shop/cart.hpp"', '#include "shop/checkout.hpp"']


@pytest.fixture
def no_processes(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("no process may be started")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)


# ---------------------------------------------------------------------------
# Part A: C++ integration tests
# ---------------------------------------------------------------------------

def test_cpp_has_integration_test_instructions():
    text = integration_test_generation_instructions("cpp")

    assert "C++ / GOOGLE TEST INTEGRATION TEST REQUIREMENTS" in text
    assert "TEST(IntegrationSuiteName, TestName)" in text
    assert "Do not generate a main function" in text
    assert "same test executable" in text            # names must not clash
    assert "from start to finish" in text
    # Other frameworks appear only as prohibitions.
    assert "Do not use Python, C#, Java, JavaScript, pytest, xUnit, or Unity syntax." in text
    assert "Use TEST_ASSERT" not in text and "[Fact]" not in text


def test_cpp_unit_and_integration_instructions_stay_distinct():
    unit = unit_test_generation_instructions("cpp")
    integration = integration_test_generation_instructions("cpp")

    assert unit != integration
    assert "C++ / GOOGLE TEST REQUIREMENTS" in unit and "INTEGRATION" not in unit
    assert "Exercise an actual application workflow" in integration


def test_cpp_integration_prompt_is_built_with_the_cpp_rules():
    llm = SimpleNamespace(messages=None)

    async def ainvoke(messages):
        llm.messages = messages
        return SimpleNamespace(imports=[], integration_test="TEST(A, B) { EXPECT_TRUE(true); }")

    llm.ainvoke = ainvoke
    rule = ValidatedRule.model_validate(dict(
        id=1, rule="An order is shipped only once it is paid.", source_directory="src",
        source_file_paths=["src/checkout.cpp"], explanation={"evidence": {}, "reasoning": "r"},
    ))
    workflow = SimpleNamespace(workflow_name="Checkout", workflow_description="Pay, then ship.", rules=[rule])

    _, output, error = asyncio.run(IT_agent._generate_single_test(
        llm, workflow, workflow.rules, ["CODE"], ["SUMMARY"], target_language="cpp"))

    assert error is None and output is not None
    prompt = "\n".join(str(content) for _role, content in llm.messages)
    assert "C++ / GOOGLE TEST INTEGRATION TEST REQUIREMENTS" in prompt
    assert "An order is shipped only once it is paid." in prompt


@pytest.mark.parametrize("language", ["python", "csharp", "javascript", "java", "kotlin", "c"])
def test_other_integration_languages_are_unchanged(language):
    text = integration_test_generation_instructions(language)

    assert "GOOGLE TEST" not in text
    assert "INTEGRATION" in text.upper()


def test_generated_cpp_integration_test_is_detected_as_cpp():
    test = SimpleNamespace(unit_test=CPP_INTEGRATION_TEST, imports=CPP_IMPORTS, source_file_paths=["src/checkout.cpp"])

    assert detect_unit_test_language([test]) == "cpp"


def test_generated_cpp_integration_test_passes_the_harness_checks():
    items = [(1, SimpleNamespace(integration_test=CPP_INTEGRATION_TEST, imports=CPP_IMPORTS))]

    cases, rejected = cpp.make_cases(
        "IT", items, body_of=lambda t: t.integration_test, imports_of=lambda t: t.imports)

    assert rejected == [] and [case.name for case in cases] == ["IT_1"]
    rendered = cpp.render_test(cases[0])
    assert "#include <gtest/gtest.h>" in rendered and '#include "shop/cart.hpp"' in rendered
    assert "TEST(CheckoutWorkflowIntegration, PaidOrderIsShipped)" in rendered


def test_cpp_integration_tests_reach_the_harness_and_report_a_missing_toolchain(tmp_path, monkeypatch, no_processes):
    codebase = tmp_path / "shop"
    (codebase / "src").mkdir(parents=True)
    (codebase / "src" / "checkout.cpp").write_text("int checkout() { return 0; }\n", encoding="utf-8")
    monkeypatch.setattr(cpp.shutil, "which", lambda name: None)  # no cmake, clang++ or g++

    cases, rejected = cpp.make_cases(
        "IT", [(1, SimpleNamespace(integration_test=CPP_INTEGRATION_TEST, imports=CPP_IMPORTS))],
        body_of=lambda t: t.integration_test, imports_of=lambda t: t.imports)
    run = cpp.check_tests("Integration", "IT", cases, rejected, str(codebase), "shop", tmp_path / "out")

    assert run.kind == "Integration" and run.generated == 1
    assert "C++ compiler is required" in run.project_error
    assert run.needs_attention()  # never reported as a success


def test_cpp_unit_tests_still_pass_the_harness_checks():
    unit = "TEST(Calc, Adds) {\n    EXPECT_EQ(3, add(1, 2));\n}\n"
    cases, rejected = cpp.make_cases(
        "UT", [(7, SimpleNamespace(unit_test=unit, imports=['#include "calc.hpp"']))],
        body_of=lambda t: t.unit_test, imports_of=lambda t: t.imports)

    assert rejected == [] and cases[0].name == "UT_7"


# ---------------------------------------------------------------------------
# Part B: indexing consistency
# ---------------------------------------------------------------------------

def chunks_of(path: Path):
    (bundle,) = [b for b in parse_dir(str(path.parent)) if b.path == path]
    return bundle.language, [(c["name"], c["container"]) for c in get_chunks(bundle)]


def test_cpp_header_named_h_is_parsed_as_cpp(tmp_path, no_processes):
    header = tmp_path / "basket.h"
    header.write_text(
        "namespace shop {\nclass Basket {\n public:\n  int count() const { return 0; }\n};\n}\n",
        encoding="utf-8",
    )

    assert chunks_of(header) == ("cpp", [("count", "Basket")])


def test_c_header_is_still_parsed_as_c(tmp_path):
    header = tmp_path / "legacy.h"
    header.write_text("int legacy(void) { return 0; }\nchar *name(void) { return 0; }\n", encoding="utf-8")

    assert chunks_of(header) == ("c", [("legacy", "Global"), ("name", "Global")])


def test_header_that_is_neither_valid_c_nor_cpp_is_still_skipped(tmp_path):
    header = tmp_path / "broken.h"
    header.write_text("int broken( { \n", encoding="utf-8")

    language, found = chunks_of(header)
    assert language == "c" and found == []


def js_chunks(source):
    config = LANGUAGE_DICT[".js"]
    tree = Parser(tslp.get_language(config["name"])).parse(source.encode())
    bundle = CodeBundle(path=Path("app.js"), content=source.encode(), tree=tree, language="javascript")
    return [(c["name"], c["container"]) for c in get_chunks(bundle)]


def test_javascript_functions_in_variables_are_indexed():
    source = (
        "const total = (items) => items.length;\n"
        "export const tax = function (price) { return price * 0.05; };\n"
        "var legacy = function () { return 1; };\n"
        "function outer() { const inner = () => 1; return inner(); }\n"
        "const RATE = 5;\n"
    )

    # Top-level functions only: `inner` is already part of outer's chunk.
    assert js_chunks(source) == [("total", "Global"), ("tax", "Global"), ("legacy", "Global"), ("outer", "Global")]


def test_existing_javascript_indexing_is_unchanged():
    source = (
        "function f() {}\n"
        "class C { m() {} }\n"
        "const config = { retries: 3, timeout: 10 };\n"
    )

    assert js_chunks(source) == [("f", "Global"), ("m", "C"), ("Global_Properties", "Global")]


def cpp_chunks(source):
    config = LANGUAGE_DICT[".cpp"]
    tree = Parser(tslp.get_language(config["name"])).parse(source.encode())
    bundle = CodeBundle(path=Path("order.cpp"), content=source.encode(), tree=tree, language="cpp")
    return [(c["name"], c["container"]) for c in get_chunks(bundle)]


def test_cpp_out_of_class_definitions_take_their_class_from_the_qualifier():
    source = (
        "namespace shop { class Order { int price(); ~Order(); }; }\n"
        "int shop::Order::price() { return 2; }\n"
        "shop::Order::~Order() {}\n"
        "int Cart::size() { return 0; }\n"
        "int helper() { return 1; }\n"
    )

    assert cpp_chunks(source) == [
        ("price", "shop::Order"), ("~Order", "shop::Order"), ("size", "Cart"), ("helper", "Global"),
    ]


# ---------------------------------------------------------------------------
# Part C: the LSP budget is strict
# ---------------------------------------------------------------------------

def sections(n, size):
    return [(f"f{i:03}.cs", f"FILE: f{i:03}.cs\n" + "x" * size) for i in range(n)]


def compact_for(items):
    return {key: f"FILE: {key} — ClassA, ClassB" for key, _ in items}


@pytest.mark.parametrize("budget", [500, 1_000, 3_000, 6_000, 8_000])
@pytest.mark.parametrize("n, size", [(3, 100), (40, 300), (200, 900), (1, 20_000)])
def test_joined_output_never_exceeds_the_budget(budget, n, size):
    items = sections(n, size)

    out = formatter.fit_sections(items, budget, compact=compact_for(items))

    assert len(formatter.SEPARATOR.join(out)) <= budget


def test_everything_is_kept_when_it_fits_exactly():
    items = sections(3, 100)
    exact = len(formatter.SEPARATOR.join(text for _, text in items))

    assert formatter.fit_sections(items, exact) == [text for _, text in items]


def test_one_section_over_budget_is_shortened_not_dropped():
    items = sections(1, 20_000)

    out = formatter.fit_sections(items, 1_000)

    assert len(out) == 1 and out[0].startswith("FILE: f000.cs") and out[0].endswith("... (truncated)")
    assert len(out[0]) <= 1_000


def test_truncation_keeps_priority_order_and_counts_the_rest():
    items = sections(50, 400)

    out = formatter.fit_sections(items, 3_000, compact=compact_for(items))

    assert out[0].startswith("FILE: f000.cs")
    assert out[-1] == formatter.omitted_note(50 - (len(out) - 1))
    keys = [line.split()[1] for line in out[:-1]]
    assert keys == sorted(keys)  # same order as given


def test_directory_section_for_the_step_6_sample_is_within_budget():
    from lsp.context import FileContext
    from lsp.models import DocumentSymbol, Position, Range

    zero = Range(start=Position(line=0, character=0), end=Position(line=0, character=1))

    def symbol(name, kind="method", children=()):
        return DocumentSymbol(name=name, kind=kind, range=zero, selection_range=zero,
                              detail=f"void {name}(int x)", children=list(children))

    def file_context(path):
        return FileContext(file_path=Path(path), language="csharp", symbols=[
            symbol(f"Class{c}", "class", [symbol(f"Method{c}_{m}") for m in range(12)]) for c in range(2)])

    files = {f"Root{i}.cs": file_context(f"Root{i}.cs") for i in range(3)}
    files.update({f"sub/deeper/File{i:03}.cs": file_context(f"sub/deeper/File{i:03}.cs") for i in range(60)})
    files.update({f"sub/Near{i}.cs": file_context(f"sub/Near{i}.cs") for i in range(3)})

    text = formatter.format_directory_context(files, ".")

    # Step 6 measured 8,110 characters for an 8,000 budget on this kind of sample.
    assert len(text) <= formatter.DIRECTORY_LSP_BUDGET
    # Every file is still represented, in full or listed by name.
    for path in files:
        assert f"FILE: {path}" in text or "more file(s) not shown" in text

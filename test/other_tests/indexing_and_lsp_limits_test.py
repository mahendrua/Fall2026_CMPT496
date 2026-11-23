"""
@file indexing_and_lsp_limits_test.py
@brief Regression tests for pre-merge audit items H4 and H6.

H4: C++ (.cpp/.cc/.hpp) and Kotlin (.kt/.kts) files never reached the code
    database (no tree-sitter entry), Kotlin files were not summarised, C
    functions returning a pointer and TypeScript functions assigned to
    variables were silently dropped.
H6: LSP context reached prompts unbounded: a root directory summary carried
    every file's full symbol tree, and rule retrieval every related file's.

Only the tree-sitter grammars already installed are used. No AI, language
server or network.
"""

import logging
import random
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import tree_sitter_language_pack as tslp  # noqa: E402
from tree_sitter import Parser  # noqa: E402

from agent.crawl_config import is_source_file  # noqa: E402
from lsp import formatter  # noqa: E402
from lsp.context import CodebaseContext, FileContext  # noqa: E402
from lsp.models import Definition, DocumentSymbol, Location, Position, Range  # noqa: E402
from lsp.retriever import retrieve_lsp_context  # noqa: E402
from utils.tree_parse import LANGUAGE_DICT, CodeBundle, get_chunks, parse_dir  # noqa: E402


@pytest.fixture
def no_processes(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("no process may be started")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)


def chunks(ext, source):
    config = LANGUAGE_DICT[ext]
    tree = Parser(tslp.get_language(config["name"])).parse(source.encode())
    bundle = CodeBundle(path=Path("sample" + ext), content=source.encode(), tree=tree, language=config["name"])
    return [(c["name"], c["container"]) for c in get_chunks(bundle)]


# ---------------------------------------------------------------------------
# H4: discovery and routing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["calc.cpp", "calc.cc", "calc.hpp", "Order.kt", "tools.kts"])
def test_cpp_and_kotlin_files_are_accepted(name):
    assert is_source_file(name)


@pytest.mark.parametrize("name", ["build.gradle.kts", "settings.gradle.kts", "notes.txt", "photo.png"])
def test_build_scripts_and_unrelated_files_are_not(name):
    assert not is_source_file(name)


@pytest.mark.parametrize("name", ["A.cs", "a.py", "a.js", "A.java", "a.c", "a.h", "a.ts", "a.tsx", "README.md"])
def test_existing_types_are_still_accepted(name):
    assert is_source_file(name)


def test_files_are_routed_to_the_right_parser(tmp_path, no_processes):
    files = {
        "src/calc.cpp": "int add(int a, int b) { return a + b; }\n",
        "src/calc.cc": "int sub(int a, int b) { return a - b; }\n",
        "include/calc.hpp": "inline int mul(int a, int b) { return a * b; }\n",
        "include/legacy.h": "int legacy(void) { return 0; }\n",
        "app/Order.kt": "class Order {\n  fun total(): Int { return 1 }\n}\n",
        "scripts/tools.kts": "fun greet(name: String) = println(name)\n",
        "build.gradle.kts": "plugins { kotlin(\"jvm\") }\n",
        "settings.gradle.kts": "rootProject.name = \"shop\"\n",
        "notes.txt": "not code\n",
    }
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")

    routed = {b.path.relative_to(tmp_path).as_posix(): b.language for b in parse_dir(str(tmp_path))}

    assert routed == {
        "src/calc.cpp": "cpp",
        "src/calc.cc": "cpp",
        "include/calc.hpp": "cpp",
        "include/legacy.h": "c",
        "app/Order.kt": "kotlin",
        "scripts/tools.kts": "kotlin",
    }


# ---------------------------------------------------------------------------
# H4: what each language now indexes
# ---------------------------------------------------------------------------

def test_c_functions_returning_pointers_are_indexed():
    source = (
        "int add(int a, int b) { return a + b; }\n"
        "char *dup(const char *s) { return 0; }\n"
        "static int **grid(void) { return 0; }\n"
    )

    assert [name for name, _ in chunks(".c", source)] == ["add", "dup", "grid"]
    assert [name for name, _ in chunks(".h", source)] == ["add", "dup", "grid"]


@pytest.mark.parametrize("ext", [".ts", ".tsx"])
def test_typescript_functions_assigned_to_variables_are_indexed(ext):
    source = (
        "export function total(xs: number[]) { return 0; }\n"
        "export const discount = (price: number): number => price * 0.9;\n"
        "const tax = function (price: number) { return price * 0.05; };\n"
        "const RATE = 5;\n"
        "class Cart { add() {} }\n"
    )

    assert chunks(ext, source) == [
        ("total", "Global"), ("discount", "Global"), ("tax", "Global"), ("add", "Cart"),
    ]


def test_cpp_functions_methods_and_containers_are_indexed():
    source = (
        "#include <string>\n"
        "namespace shop {\n"
        "class Order {\n public:\n  int total() const { return 1; }\n  ~Order() {}\n};\n"
        "int Order::price() { return 2; }\n"
        "char* name() { return 0; }\n"
        "const std::string& label() { static std::string s; return s; }\n"
        "struct Point { int norm() { return 0; } };\n"
        "}\n"
    )

    assert chunks(".cpp", source) == [
        # Out-of-class definitions take their class from the qualifier (Step 7).
        ("total", "Order"), ("~Order", "Order"), ("price", "Order"),
        ("name", "Global"), ("label", "Global"), ("norm", "Point"),
    ]


def test_kotlin_functions_and_containers_are_indexed():
    source = (
        "package shop\n"
        "class Order(val total: Int) {\n  fun refund(days: Int): Boolean { return days <= 30 }\n}\n"
        "fun topLevel(): Int = 1\n"
        "object Util {\n  fun helper() {}\n}\n"
    )

    assert chunks(".kt", source) == [("refund", "Order"), ("topLevel", "Global"), ("helper", "Util")]


@pytest.mark.parametrize("ext, source, expected", [
    (".py", "def a():\n    return 1\nclass B:\n    def m(self):\n        pass\n", [("a", "Global"), ("m", "B")]),
    (".js", "function f() {}\nclass C { m() {} }\n", [("f", "Global"), ("m", "C")]),
    (".java", "package p; class A { int f() { return 1; } A() {} }", [("f", "A"), ("A", "A")]),
    (".cs", "namespace N { class A { public int F() { return 1; } public int P { get; set; } } }",
     [("F", "A"), ("A_Properties", "A")]),
    (".go", "package m\nfunc F() int { return 1 }\ntype T struct{}\nfunc (t *T) M() {}", [("F", "Global"), ("M", "T")]),
    (".rs", "fn a() {}\nimpl S { fn b(&self) {} }", [("a", "Global"), ("b", "S")]),
])
def test_existing_languages_index_exactly_as_before(ext, source, expected):
    assert chunks(ext, source) == expected


# ---------------------------------------------------------------------------
# H6: LSP context is bounded
# ---------------------------------------------------------------------------

ZERO = Range(start=Position(line=0, character=0), end=Position(line=0, character=1))


def symbol(name, kind="method", children=(), detail=None):
    return DocumentSymbol(name=name, kind=kind, range=ZERO, selection_range=ZERO,
                          detail=detail, children=list(children))


def file_context(path, n_classes=1, methods_per_class=3, language="csharp"):
    classes = [
        symbol(f"Class{c}", "class", [symbol(f"Method{c}_{m}", detail=f"void Method{c}_{m}(int x)")
                                     for m in range(methods_per_class)])
        for c in range(n_classes)
    ]
    return FileContext(file_path=Path(path), language=language, symbols=classes)


def test_one_file_with_many_symbols_is_capped_and_says_so():
    text = formatter.format_file_context(file_context("Big.cs", n_classes=20, methods_per_class=25))

    symbol_lines = [line for line in text.splitlines() if line.lstrip().startswith("- ")]
    assert len(symbol_lines) <= formatter.MAX_SYMBOLS_PER_FILE
    assert "more symbol(s) not shown" in text or text.endswith("... (truncated)")
    assert len(text) <= formatter.MAX_FILE_CHARS + len("\n... (truncated)")
    # The first class and its first members are kept.
    assert "- class: Class0" in text and "Method0_0" in text


def test_nesting_is_capped():
    deep = symbol("L0", "namespace", [symbol("L1", "class", [symbol("L2", "method", [symbol("L3", "variable")])])])

    text = formatter.format_file_context(FileContext(file_path=Path("a.cs"), language="csharp", symbols=[deep]))

    assert "L2" in text and "L3" not in text
    assert "1 more symbol(s) not shown" in text


def directory_files(n_root=3, n_sub=60, methods=12):
    files = {f"Root{i}.cs": file_context(f"Root{i}.cs", 2, methods) for i in range(n_root)}
    files.update({f"sub/deeper/File{i:03}.cs": file_context(f"sub/deeper/File{i:03}.cs", 2, methods)
                  for i in range(n_sub)})
    files.update({f"sub/Near{i}.cs": file_context(f"sub/Near{i}.cs", 2, methods) for i in range(3)})
    return files


def test_root_directory_context_fits_its_budget_and_lists_what_it_cannot_show():
    text = formatter.format_directory_context(directory_files(), ".")

    assert len(text) <= formatter.DIRECTORY_LSP_BUDGET
    # The directory's own files come first, in full.
    assert text.startswith("FILE: Root0.cs\nLanguage: csharp")
    # Some files are listed by name only, the rest counted: nothing vanishes silently.
    assert "FILE: sub/Near0.cs — Class0, Class1" in text or "— Class0, Class1" in text
    assert "more file(s) not shown (prompt size limit)" in text


def test_directory_context_is_deterministic_whatever_the_dictionary_order():
    files = directory_files()
    shuffled = list(files.items())
    random.Random(4).shuffle(shuffled)

    assert formatter.format_directory_context(files, ".") == formatter.format_directory_context(dict(shuffled), ".")


def test_directory_context_prefers_the_directorys_own_files_then_shallow_ones():
    text = formatter.format_directory_context(directory_files(), "sub")

    assert "Root0.cs" not in text                       # outside the directory
    assert text.index("FILE: sub/Near0.cs") < text.index("FILE: sub/deeper/File000.cs")


def test_small_directories_are_not_truncated(caplog):
    caplog.set_level(logging.INFO, logger="lsp.formatter")
    files = {"a.cs": file_context("a.cs"), "b.cs": file_context("b.cs")}

    text = formatter.format_directory_context(files, ".")

    assert "not shown" not in text and "Method0_2" in text
    assert "truncated" not in caplog.text


def test_retrieval_keeps_the_rules_own_file_first_within_budget(tmp_path):
    root = tmp_path
    source = file_context(root / "Pricing.cs", 2, 5)
    source.definitions = [
        Definition(location=Location(file_path=str(root / f"Related{i:02}.cs"), range=ZERO)) for i in range(10)
    ]
    context = CodebaseContext(codebase_path=root)
    context.files["Pricing.cs"] = source
    for i in range(10):
        context.files[f"Related{i:02}.cs"] = file_context(root / f"Related{i:02}.cs", 4, 20)

    items = retrieve_lsp_context(context, ["Pricing.cs"], max_chars=3_000)

    assert items[0].startswith("[LSP SOURCE FILE]") and "Class1" in items[0]
    assert len("\n\n".join(items)) <= 3_000
    assert any(line.startswith("[LSP RELATED FILE]") and " — " in line for line in items)  # listed by name
    assert items == retrieve_lsp_context(context, ["Pricing.cs"], max_chars=3_000)    # deterministic


def test_truncation_is_logged_as_counts_without_symbol_names(caplog):
    caplog.set_level(logging.INFO, logger="lsp.formatter")
    files = {f"f{i:03}.cs": FileContext(
        file_path=Path(f"f{i:03}.cs"), language="csharp",
        symbols=[symbol("ApiKeyHolder_sk_live_SECRET", "class", [symbol(f"m{j}") for j in range(30)])],
    ) for i in range(80)}

    formatter.format_directory_context(files, ".")

    assert "Directory LSP context for . truncated" in caplog.text
    assert "ApiKeyHolder_sk_live_SECRET" not in caplog.text


# ---------------------------------------------------------------------------
# H6: empty and malformed context
# ---------------------------------------------------------------------------

def test_empty_context_is_handled():
    assert formatter.format_directory_context({}, ".") == "No LSP context available for this directory."
    assert formatter.format_file_context(None) == ""
    assert retrieve_lsp_context(None, ["a.cs"]) == []
    assert retrieve_lsp_context(CodebaseContext(codebase_path=Path(".")), []) == []


def test_malformed_symbols_do_not_break_the_prompt():
    odd = SimpleNamespace(name=None, kind=None, detail="  spaced\n detail ", children=None)
    broken = FileContext(file_path=Path("x.cs"), language=None, symbols=[odd, SimpleNamespace()])

    text = formatter.format_file_context(broken)

    assert text.startswith("Language: unknown")
    assert "- ?: ? — spaced detail" in text


def test_a_context_that_cannot_be_read_is_skipped(caplog):
    class Exploding:
        language = "csharp"

        @property
        def symbols(self):
            raise RuntimeError("corrupt")

    assert formatter.format_file_context(Exploding()) == ""
    assert "Skipped unreadable LSP context" in caplog.text


def test_retrieval_ignores_bad_paths_and_bad_locations(tmp_path):
    context = CodebaseContext(codebase_path=tmp_path)
    good = file_context(tmp_path / "A.cs")
    good.definitions = [SimpleNamespace(location=None), SimpleNamespace()]
    context.files["A.cs"] = good

    items = retrieve_lsp_context(context, [None, "A.cs", 42])

    assert len(items) == 1 and items[0].startswith("[LSP SOURCE FILE]")


# ---------------------------------------------------------------------------
# Step 2's default-off LSP is unchanged
# ---------------------------------------------------------------------------

def test_lsp_is_still_off_by_default(monkeypatch, tmp_path):
    import backend.commands as commands_module
    import lsp.symbols as symbols
    from lsp.collector import collect_codebase_context_sync

    monkeypatch.delenv(symbols.SETTING, raising=False)
    monkeypatch.setattr(symbols, "dotenv_values", lambda path: {})

    assert collect_codebase_context_sync(tmp_path).warnings == ["LSP collection is disabled."]
    assert commands_module.load_lsp_context(str(tmp_path)) is None

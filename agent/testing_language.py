"""
Language-selection helpers for generated test workflows.
"""

import os
import re
from pathlib import Path

from agent.crawl_config import prune

# Markers that say which language a generated test is written in.
#
# strong: syntax only this language's tests use. They decide the language,
#     and strong markers from two languages in one test are a conflict.
# weak: syntax this language shares with others, such as JUnit 5's @Test
#     (Java and Kotlin), `using X` (C# and C++'s `using namespace`) and bare
#     it(...)/test(...)/expect(...) calls, which any language can contain as
#     ordinary function calls. They only count when no strong marker is
#     present, so shared syntax alone never causes a conflict.
# raw: strong markers checked against the text as written. Comments and
#     string literals are removed before the other markers are checked, and
#     these contain a string literal or start with `#`.
LANGUAGE_CONFIG = {
    "python": {
        "suffixes": {".py"},
        "framework": "pytest",
        "strong_markers": (
            re.compile(r"\b(?:async\s+)?def\s+test_\w+"),
            re.compile(r"\b(?:import\s+pytest\b|from\s+pytest\b)"),
        ),
        "weak_markers": (),
        "raw_markers": (),
    },
    "csharp": {
        "suffixes": {".cs"},
        "framework": "xunit",
        "strong_markers": (
            re.compile(r"\[\s*(?:Fact|Theory)\s*\]"),
        ),
        "weak_markers": (
            re.compile(r"\busing\s+[\w.]+"),
        ),
        "raw_markers": (),
    },
    "javascript": {
        "suffixes": {".js", ".jsx", ".mjs", ".cjs"},
        "framework": "vitest",
        "strong_markers": (
            re.compile(r"(?<![.\w])(?:vi|vitest)\.\w+"),
        ),
        "weak_markers": (
            # Not after a dot: validator.test(5) is a method call, not Vitest.
            re.compile(r"(?<![.\w])(?:describe|it|test|expect)\s*(?:\.\w+)?\s*\("),
        ),
        "raw_markers": (
            re.compile(
                r"\bfrom\s*['\"]vitest['\"]"
                r"|\brequire\s*\(\s*['\"]vitest['\"]\s*\)"
            ),
        ),
    },
    # TypeScript runs on the same Vitest harness as JavaScript (Vitest
    # compiles .ts itself). Its tests look like JavaScript tests, so it has
    # no markers of its own: the source paths decide (see _js_family).
    "typescript": {
        "suffixes": {".ts", ".tsx", ".mts", ".cts"},
        "framework": "vitest",
        "strong_markers": (),
        "weak_markers": (),
        "raw_markers": (),
    },
    "java": {
        "suffixes": {".java"},
        "framework": "junit5",
        "strong_markers": (
            # A JUnit test method: @Test, then a Java `void name(` signature.
            # Kotlin functions are declared with `fun`, never `void`.
            re.compile(r"@\s*Test\b(?:\s*@\s*\w+(?:\([^)]*\))?)*\s*(?:(?:public|protected|private|static|final)\s+)*void\s+\w+\s*\("),
            # Java import statements end with a semicolon; Kotlin's do not.
            re.compile(r"\bimport\s+(?:static\s+)?org\.junit\.jupiter[\w.*]*\s*;"),
        ),
        "weak_markers": (
            re.compile(r"@\s*Test\b"),
            re.compile(r"\bimport\s+org\.junit\.jupiter\b"),
        ),
        "raw_markers": (),
    },
    "c": {
        "suffixes": {".c"},
        "framework": "unity",
        "strong_markers": (
            re.compile(r"\bvoid\s+test_\w+\s*\(\s*void\s*\)"),
            re.compile(r"\bTEST_ASSERT_[A-Z0-9_]+\s*\("),
        ),
        "weak_markers": (),
        "raw_markers": (
            re.compile(r'^\s*#\s*include\s*[<"]unity\.h[>"]', re.MULTILINE),
        ),
    },
    "cpp": {
        "suffixes": {
            ".C", ".cpp", ".cc", ".cxx", ".cp", ".c++",
            ".hpp", ".hh", ".hxx", ".h++", ".H",
        },
        "framework": "googletest",
        "strong_markers": (
            re.compile(r"\b(?:TEST|TEST_F|TEST_P)\s*\("),
        ),
        "weak_markers": (),
        "raw_markers": (
            re.compile(r'^\s*#\s*include\s*[<"]gtest/gtest\.h[>"]', re.MULTILINE),
        ),
    },

    "kotlin": {
        "suffixes": {".kt"},
        "framework": "junit5",
        "strong_markers": (
            # Kotlin declares functions with `fun`, including backticked names.
            re.compile(r"\bfun\s+(?:\w+|`[^`\n]+`)\s*\("),
        ),
        "weak_markers": (
            re.compile(r"@\s*Test\b"),
        ),
        "raw_markers": (
            re.compile(r"\bimport\s+kotlin(?:\.test)?\."),
        ),
    },
}

# Keep suffix matching case-sensitive for .C, which commonly identifies C++.
_LANGUAGE_SUFFIXES = {
    suffix: language
    for language, config in LANGUAGE_CONFIG.items()
    for suffix in config["suffixes"]
}

_AMBIGUOUS_SUFFIXES = {".h"}

# Languages Checkpoint indexes (summaries, business rules, retrieval) but
# cannot generate or run tests for. Named explicitly so a rule from one of
# them gets a clear answer instead of "no source files".
INDEX_ONLY_LANGUAGES = {
    ".go": "Go",
    ".rs": "Rust",
}

TEST_GENERATION_LANGUAGES = (
    "Python (pytest), JavaScript and TypeScript (Vitest), Java and Kotlin (JUnit 5), "
    "C (Unity), C++ (GoogleTest) and C# (xUnit)"
)


def _js_family(languages: set[str]) -> set[str]:
    """JavaScript next to TypeScript is one TypeScript project: Vitest runs both."""
    if languages == {"javascript", "typescript"}:
        return {"typescript"}
    return languages


def _index_only_error(names: set[str]) -> ValueError:
    return ValueError(
        f"Checkpoint indexes {', '.join(sorted(names))} code for summaries and business rules, "
        "but cannot generate tests for it yet. Test generation supports "
        f"{TEST_GENERATION_LANGUAGES}."
    )


def _source_suffix(path: str | Path) -> str:
    """Return a source suffix while preserving the significant .C distinction."""
    suffix = Path(path).suffix

    if suffix == ".C":
        return ".C"

    return suffix.lower()
# Bounded suffix inspection only. Academic labs are small; exceeding this
# without a unique language is treated as undecidable rather than guessed.
PROJECT_LANGUAGE_SCAN_LIMIT = 2000
_EXTRA_IGNORED_DIRS = frozenset({"venv"})


def detect_test_language(
    source_file_groups: list[list[str]],
    codebase_path: str | None = None,
) -> str:
    """
    Determine the single supported language represented by selected rules.

    Each item in source_file_groups is one rule's source_file_paths list.
    Explicit source-file extensions take priority. Ambiguous C/C++ headers
    are resolved using selected translation units or project include
    relationships. A project-level scan is used only when selected paths
    provide no language evidence.
    """
    suffixes = {
        _source_suffix(source_path)
        for source_files in source_file_groups
        for source_path in source_files
        if (
            _source_suffix(source_path) in _LANGUAGE_SUFFIXES
            or _source_suffix(source_path) in _AMBIGUOUS_SUFFIXES
        )
    }

    languages = _js_family({
        _LANGUAGE_SUFFIXES[suffix]
        for suffix in suffixes
        if suffix in _LANGUAGE_SUFFIXES
    })

    if len(languages) > 1:
        raise ValueError(
            "Unit-test generation currently supports one language at a time. "
            f"Found source types: {', '.join(sorted(suffixes))}."
        )

    # A translation unit provides stronger evidence than an ambiguous header.
    if languages:
        return next(iter(languages))

    ambiguous_headers = [
        source_path
        for source_files in source_file_groups
        for source_path in source_files
        if _source_suffix(source_path) in _AMBIGUOUS_SUFFIXES
    ]

    if ambiguous_headers:
        if not codebase_path:
            raise ValueError(
                "Cannot determine whether the selected .h files belong to "
                "C or C++. Provide the project directory or select an "
                "unambiguous source file."
            )

        return _resolve_header_language(ambiguous_headers, codebase_path)

    index_only = {
        INDEX_ONLY_LANGUAGES[_source_suffix(source_path)]
        for source_files in source_file_groups
        for source_path in source_files
        if _source_suffix(source_path) in INDEX_ONLY_LANGUAGES
    }
    if index_only:
        raise _index_only_error(index_only)

    if codebase_path:
        return _project_source_language(codebase_path)

    raise ValueError(
        "Cannot determine a test language because the selected rules "
        "do not identify source files."
    )



def _is_inside_project(path: Path, project_root: Path) -> bool:
    try:
        path.resolve().relative_to(project_root)
    except (ValueError, OSError):
        return False
    return True


def _resolve_header_language(
    headers: list[str],
    codebase_path: str,
) -> str:
    """
    Resolve .h headers using their relationships with C/C++ translation units.

    A header included by only C translation units is treated as C. A header
    included by only C++ translation units is treated as C++. Conflicting
    or missing evidence is rejected rather than guessed.
    """
    root = Path(codebase_path)

    if not root.exists() or not root.is_dir():
        raise ValueError(
            "Cannot resolve ambiguous headers because the project directory "
            f"is missing or invalid: {codebase_path}"
        )

    project_root = root.resolve()
    selected_headers = []

    for header in headers:
        candidate = Path(header)

        if not candidate.is_absolute():
            candidate = project_root / candidate

        try:
            resolved = candidate.resolve()
            resolved.relative_to(project_root)
        except (ValueError, OSError):
            continue

        selected_headers.append(resolved)

    if not selected_headers:
        raise ValueError(
            "Cannot resolve the selected .h files because none could be "
            "resolved inside the project directory."
        )

    header_names = {
        header.name
        for header in selected_headers
    }

    include_pattern = re.compile(
        r'^\s*#\s*include\s*["<]([^">]+)[">]',
        re.MULTILINE,
    )

    found_languages = set()
    visited = 0

    for dirpath, dirs, filenames in os.walk(
        project_root,
        followlinks=False,
    ):
        prune(dirpath, dirs)

        dirs[:] = [
            name
            for name in dirs
            if name not in _EXTRA_IGNORED_DIRS
            and not (Path(dirpath) / name).is_symlink()
        ]

        visited += 1

        if visited > PROJECT_LANGUAGE_SCAN_LIMIT:
            raise ValueError(
                "Cannot resolve ambiguous headers because the project scan "
                "exceeded its file budget."
            )

        for filename in filenames:
            source_path = Path(dirpath) / filename
            suffix = _source_suffix(filename)
            language = _LANGUAGE_SUFFIXES.get(suffix)

            if language not in {"c", "cpp"}:
                continue

            visited += 1

            if visited > PROJECT_LANGUAGE_SCAN_LIMIT:
                raise ValueError(
                    "Cannot resolve ambiguous headers because the project "
                    "scan exceeded its file budget."
                )

            if source_path.is_symlink() and not _is_inside_project(
                source_path,
                project_root,
            ):
                continue

            try:
                source_text = source_path.read_text(
                    encoding="utf-8",
                    errors="ignore",
                )
            except OSError:
                continue

            for include in include_pattern.findall(source_text):
                include_path = Path(include)

                possible_paths = [
                    (source_path.parent / include_path).resolve(),
                    (project_root / include_path).resolve(),
                ]

                matches_selected_header = any(
                    possible_path in selected_headers
                    for possible_path in possible_paths
                )

                # A basename match is useful when include directories are
                # supplied by the build system rather than relative to the
                # translation unit. Only use it when the name is unique
                # among the selected headers.
                if (
                    not matches_selected_header
                    and include_path.name in header_names
                ):
                    matching_headers = [
                        header
                        for header in selected_headers
                        if header.name == include_path.name
                    ]

                    matches_selected_header = len(matching_headers) == 1

                if matches_selected_header:
                    found_languages.add(language)

    if len(found_languages) == 1:
        return next(iter(found_languages))

    if len(found_languages) > 1:
        raise ValueError(
            "Cannot determine the language of the selected .h files because "
            "they are included by both C and C++ source files."
        )

    # If no include relationship was found, a project containing only one
    # C-family language provides weaker fallback evidence.
    project_languages = _project_source_languages(codebase_path)
    c_family_languages = project_languages.intersection({"c", "cpp"})

    if len(c_family_languages) == 1:
        return next(iter(c_family_languages))

    if len(c_family_languages) > 1:
        raise ValueError(
            "Cannot determine whether the selected .h files belong to C or "
            "C++ because the project contains both languages and no "
            "unambiguous include relationship was found."
        )

    raise ValueError(
        "Cannot determine whether the selected .h files belong to C or C++. "
        "No matching C or C++ translation units were found."
    )

def _project_source_languages(codebase_path: str, index_only: set[str] | None = None) -> set[str]:
    """
    Collect supported source languages present in a project.

    Does not read file contents. Uses crawl_config.prune so ignored and
    Checkpoint-generated folders are skipped. Directory symlinks are not
    followed, and source-file symlinks outside the project are ignored.
    """
    root = Path(codebase_path)

    if not root.exists() or not root.is_dir():
        raise ValueError(
            "Cannot determine a test language because the project directory "
            f"is missing or invalid: {codebase_path}"
        )

    project_root = root.resolve()
    found = set()
    visited = 0

    for dirpath, dirs, filenames in os.walk(
        project_root,
        followlinks=False,
    ):
        prune(dirpath, dirs)

        dirs[:] = [
            name
            for name in dirs
            if name not in _EXTRA_IGNORED_DIRS
            and not (Path(dirpath) / name).is_symlink()
        ]

        visited += 1

        if visited > PROJECT_LANGUAGE_SCAN_LIMIT:
            raise ValueError(
                "Cannot determine a test language because the project scan "
                "exceeded its file budget before a unique language was proven."
            )

        for name in filenames:
            visited += 1

            if visited > PROJECT_LANGUAGE_SCAN_LIMIT:
                raise ValueError(
                    "Cannot determine a test language because the project "
                    "scan exceeded its file budget before a unique language "
                    "was proven."
                )

            suffix = _source_suffix(name)
            language = _LANGUAGE_SUFFIXES.get(suffix)

            if language is None:
                if index_only is not None and suffix in INDEX_ONLY_LANGUAGES:
                    index_only.add(INDEX_ONLY_LANGUAGES[suffix])
                continue

            candidate = Path(dirpath) / name

            if (
                candidate.is_symlink()
                and not _is_inside_project(candidate, project_root)
            ):
                continue

            found.add(language)

    return found


def _project_source_language(codebase_path: str) -> str:
    """
    Infer the single supported language present in a project.

    Mixed-language projects are rejected when selected source paths do not
    provide enough evidence to identify the intended language.
    """
    index_only = set()
    found = _js_family(_project_source_languages(codebase_path, index_only))

    if len(found) == 1:
        return next(iter(found))

    if len(found) > 1:
        detected = ", ".join(sorted(found))
        raise ValueError(
            "Cannot determine a test language because the project contains "
            f"multiple source languages: {detected}"
        )

    if index_only:
        raise _index_only_error(index_only)

    supported = ", ".join(sorted(LANGUAGE_CONFIG))

    raise ValueError(
        "Cannot determine a test language because the project contains no "
        f"supported source files. Supported languages: {supported}"
    )

_PYTHON_TEST_DEF = re.compile(r"\b(?:async\s+)?def\s+test_\w*")
_PYTHON_PYTEST_IMPORT = re.compile(r"\b(?:import\s+pytest\b|from\s+pytest\b)")
_CSHARP_XUNIT_ATTR = re.compile(r"\[\s*(?:Fact|Theory)\s*\]")
_CSHARP_USING = re.compile(r"\busing\s+[\w.]+")

_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_SLASH = re.compile(r"//[^\n]*")
_HASH_COMMENT = re.compile(r"#[^\n]*")
_TRIPLE_STRING = re.compile(r'("""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\')')
_VERBATIM_STRING = re.compile(r'@"(?:""|[^"])*"')
_DOUBLE_STRING = re.compile(r'"(?:\\.|[^"\\])*"')
_SINGLE_STRING = re.compile(r"'(?:\\.|[^'\\])*'")


def _without_comments_and_strings(text: str) -> str:
    """Drop comments and ordinary string literals before looking for language markers."""
    text = _BLOCK_COMMENT.sub(" ", text)
    text = _LINE_COMMENT_SLASH.sub(" ", text)
    text = _TRIPLE_STRING.sub(" ", text)
    text = _VERBATIM_STRING.sub(" ", text)
    text = _DOUBLE_STRING.sub(" ", text)
    text = _SINGLE_STRING.sub(" ", text)
    text = _HASH_COMMENT.sub(" ", text)
    return text


def _test_source_text(test) -> str:
    imports = getattr(test, "imports", None) or []
    body = getattr(test, "unit_test", None) or ""
    return "\n".join([*imports, body])


def _path_language_from_tests(tests) -> str | None:
    source_file_groups = [
        list(getattr(test, "source_file_paths", None) or [])
        for test in tests
    ]
    try:
        return detect_test_language(source_file_groups)
    except ValueError as error:
        if "do not identify source files" in str(error):
            return None
        raise


def _body_signals(text: str) -> tuple[set[str], set[str]]:
    """
    The languages a test's markers point to: (strong, weak).

    See LANGUAGE_CONFIG for what makes a marker strong or weak.
    """
    visible = _without_comments_and_strings(text)
    strong = set()
    weak = set()

    for language, config in LANGUAGE_CONFIG.items():
        if any(pattern.search(visible) for pattern in config["strong_markers"]) or any(
            pattern.search(text) for pattern in config["raw_markers"]
        ):
            strong.add(language)
        elif any(pattern.search(visible) for pattern in config["weak_markers"]):
            weak.add(language)

    return strong, weak


def _test_body_language(test) -> str | None:
    """
    The language one generated test is written in, or None when its body
    does not say.

    Strong markers decide; strong markers from two languages are a conflict.
    Without any, weak markers decide only when they all point to one
    language: @Test alone could be Java or Kotlin, so it decides nothing and
    the source paths are used instead.
    """
    strong, weak = _body_signals(_test_source_text(test))

    if len(strong) > 1:
        detected = ", ".join(sorted(strong))
        raise ValueError(
            "Cannot determine a test language because a generated test "
            f"contains conflicting language markers: {detected}."
        )

    if strong:
        return next(iter(strong))

    if len(weak) == 1:
        return next(iter(weak))

    return None


def _body_language_from_tests(tests) -> str | None:
    detected_languages = set()

    for test in tests:
        language = _test_body_language(test)

        if language:
            detected_languages.add(language)

    if len(detected_languages) > 1:
        detected = ", ".join(sorted(detected_languages))
        raise ValueError(
            "Cannot determine a test language because the generated tests "
            f"mix multiple languages: {detected}."
        )

    if detected_languages:
        return next(iter(detected_languages))

    return None

def detect_unit_test_language(tests) -> str:
    """
    Determine the harness language for already generated unit tests.

    Combines source-file suffixes with language-specific test-framework
    evidence. Contradictory or missing evidence is rejected.
    """
    if not tests:
        raise ValueError(
            "Cannot determine a test language because no unit tests were provided."
        )

    path_language = _path_language_from_tests(tests)
    body_language = _body_language_from_tests(tests)

    # A TypeScript project's tests carry Vitest's (JavaScript) markers.
    if path_language == "typescript" and body_language == "javascript":
        body_language = "typescript"

    if path_language and body_language and path_language != body_language:
        raise ValueError(
            "Cannot determine a test language because the source files and "
            "generated tests disagree."
        )

    if path_language:
        return path_language
    if body_language:
        return body_language

    supported = ", ".join(sorted(LANGUAGE_CONFIG))

    raise ValueError(
        "Cannot determine a test language because the generated tests "
        f"do not identify a supported language: {supported}."
    )


def _typescript_variant(javascript_rules: str) -> str:
    """The JavaScript/Vitest rules, rewritten for TypeScript sources."""
    text = javascript_rules.replace("JAVASCRIPT / VITEST", "TYPESCRIPT / VITEST")
    text = text.replace("Use valid JavaScript syntax. Do not use TypeScript-only syntax.",
                        "Use valid TypeScript. Type annotations are allowed; the test is run by Vitest, "
                        "which strips types without type-checking.")
    text = text.replace("Use valid JavaScript syntax, not TypeScript-only syntax.",
                        "Use valid TypeScript; the test is run by Vitest, which strips types.")
    text = text.replace("`src/calculator.js`, use\n  `import { add } from \"../src/calculator.js\";`",
                        "`src/calculator.ts`, use\n  `import { add } from \"../src/calculator.ts\";`")
    text = text.replace("JavaScript import", "TypeScript import")
    return text + (
        "- Import types with `import type { ... }` when only a type is needed.\n"
        "- Do not rely on tsconfig path aliases; use relative paths to the source files.\n"
    )


def unit_test_generation_instructions(target_language: str, test_mode: str = "function") -> str:
    """Return language-specific instructions for test generation."""

    if target_language == "python" and test_mode == "script":
        return """
PYTHON / PYTEST SCRIPT REQUIREMENTS:
- Generate exactly one complete, undecorated, synchronous top-level pytest
  function named `test_*`. Put it only in `unit_test`.
- Do not wrap it in a class. Do not use async def.
- The `imports` array may contain only: import subprocess, import sys,
  import os, from pathlib import Path. No other imports.
- Do not import student modules, packages, or files from the lab.
  Pytest collection must not execute student code.
- Resolve the script with Path(os.environ["CHECKPOINT_CODEBASE_PATH"]) and a
  codebase-relative path from the supplied source files. Do not hard-code
  machine-specific absolute paths.
- Inside the test function only, run the script with subprocess.run using
  sys.executable and an argv list. Never use shell=True.
- Pass deterministic stdin via input=, capture stdout and stderr, and set
  timeout=5. cwd may be a temporary directory or the script's parent folder
  for sibling data files; that is not a security sandbox.
- Assert on returncode and on stdout/stderr text that the business rule and
  source actually support. Do not invent numeric or printed results.
- If the rule does not specify observable output, assert only that the
  process exits 0.
- Do not use C# syntax, xUnit, or pytest plugins.
"""

    if target_language == "python":
        return """
PYTHON / PYTEST REQUIREMENTS:
- Generate exactly one complete, top-level pytest function named `test_*`.
- Return that complete function only in `unit_test`.
- Do not wrap it in a class.
- Use ordinary Python `assert` statements.
- Put every required Python import in the `imports` array, one complete
  import statement per entry.
- Import only real functions or classes shown in the supplied source context.
- Do not use C# syntax, xUnit attributes, `using` statements, or `dotnet`.
- Do not require external pytest plugins.
"""

    if target_language == "csharp":
        return """
C# / XUNIT REQUIREMENTS:
- Return exactly one xUnit test method in `unit_test`, with a single `[Fact]`
  or `[Theory]` attribute. Do not write a class, nested classes, or
  additional test methods.
- Put every required C# `using` directive in the `imports` array.
- Use only xUnit assertions and public APIs shown in the supplied source.
- The test lives in a separate test project, so it can only use public
  types and members. Anything internal or private will not compile, even if
  it appears in the context.
- Only xUnit is installed in the test project. Do not use Moq,
  FluentAssertions, Xunit.SkippableFact, or other test packages, even if the
  codebase's own tests do.
"""

    if target_language == "typescript":
        return _typescript_variant(unit_test_generation_instructions("javascript", test_mode))

    if target_language == "javascript":
        return """
JAVASCRIPT / VITEST REQUIREMENTS:
- Generate exactly one complete Vitest test block in `unit_test`.
- Use `it(...)` or `test(...)` to define the test.
- Use `expect(...)` for assertions.
- Put every required JavaScript import statement in the `imports` array,
  one complete import statement per entry.
- Import Vitest functions explicitly:
  `import { describe, it, expect } from "vitest";`
- Import only real functions, classes, and modules shown in the supplied
  source context. Do not invent exports, paths, or APIs.
- Source files are located relative to the codebase root.
- Generated test files will be placed in a temporary directory directly
  inside the codebase root.
- When importing a source file, use a relative path beginning with `../`
  followed by its codebase-relative path.
  For example, if the source file is `src/calculator.js`, use
  `import { add } from "../src/calculator.js";`.
- Do not use machine-specific absolute paths.
- Use valid JavaScript syntax. Do not use TypeScript-only syntax.
- Use asynchronous tests only when the source behavior requires them.
- Do not use Jest-specific APIs or assume Jest is installed.
- Do not modify package configuration or install dependencies.
- Do not use C# syntax, xUnit attributes, Python syntax, or pytest.
"""

    if target_language == "java":
        return """
JAVA / JUNIT 5 REQUIREMENTS:

- Generate exactly one complete JUnit 5 test method.
- Return the test method only in the unit_test field.
- Do not generate a surrounding class declaration.
- Use the @Test annotation.
- Use JUnit 5 assertions such as assertEquals, assertTrue,
  assertFalse, assertNull, and assertThrows.
- Put every required Java import statement in the imports array.
- Each imports entry must be a complete Java import statement,
  including its semicolon.
- Import only real classes, methods, and packages supported by
  the supplied source context.
- Preserve the source code's actual package and class names.
- Use package-private access when the generated test belongs
  to the same package as the source class.
- Do not invent constructors, methods, classes, or APIs.
- Do not use JUnit 4, TestNG, Mockito, or additional test dependencies.
- Do not generate a main method or standalone Java application.
- Do not use Python, C#, or JavaScript test syntax.
"""

    if target_language == "cpp":
        return """\
C++ / GOOGLE TEST REQUIREMENTS:

- Generate exactly one complete GoogleTest test case in the unit_test field.
- Use TEST(SuiteName, TestName) to define the test.
- Do not generate a main function or a surrounding test executable.
- Use GoogleTest assertions such as EXPECT_EQ, ASSERT_EQ, EXPECT_TRUE,
  ASSERT_TRUE, EXPECT_FALSE, ASSERT_FALSE, EXPECT_THROW, and ASSERT_THROW.
- Put every required C++ include directive in the imports array.
- Each imports entry must be a complete #include directive.
- Include <gtest/gtest.h> when required by the generated test.
- Import only real project headers and use only public APIs supported
  by the supplied source context.
- Preserve the actual namespaces, class names, constructors, and method names.
- Do not invent functions, classes, constructors, or APIs.
- Do not modify the project's CMake configuration or introduce dependencies.
- Do not use Catch2, doctest, CUnit, or other testing frameworks.
- Do not generate a standalone application or a main function.
- Use valid C++ syntax and the project's supported C++ standard.
- Do not use Python, C#, Java, JavaScript, pytest, or xUnit syntax.
"""
    if target_language == "c":
        return """\
C / UNITY REQUIREMENTS:

- Generate exactly one complete C test function in the unit_test field.
- Use the signature: void test_<descriptive_name>(void).
- Do not generate a main function.
- Do not generate UNITY_BEGIN(), UNITY_END(), or RUN_TEST() calls.
  The test harness provides the test runner.
- Use Unity assertions such as TEST_ASSERT_EQUAL_INT,
  TEST_ASSERT_EQUAL_STRING, TEST_ASSERT_TRUE, TEST_ASSERT_FALSE,
  TEST_ASSERT_NULL, TEST_ASSERT_NOT_NULL, and TEST_ASSERT_EQUAL.
- Put every required C include directive in the imports array.
- Each imports entry must be a complete #include directive.
- Include <unity.h> when required by the generated test.
- Include only real project headers and use only functions,
  structures, enums, and public APIs supported by the supplied source.
- Preserve the actual function names, structure names, and field names.
- Do not invent functions, structures, fields, or APIs.
- Do not modify the project's build configuration or introduce
  additional testing frameworks.
- Use valid C syntax and the project's supported C standard.
- Do not use C++, GoogleTest, Catch2, doctest, C#, Java,
  JavaScript, Python, pytest, or xUnit syntax.
"""

    if target_language == "kotlin":
        return """\
KOTLIN / JUNIT 5 REQUIREMENTS:

- Generate exactly one complete Kotlin JUnit 5 test function.
- Return the test function only in the unit_test field.
- Do not generate a surrounding class declaration.
- Annotate the function with @Test.
- Use Kotlin function syntax: fun testName() { ... }.
- Use JUnit 5 assertions such as assertEquals, assertTrue,
  assertFalse, assertNull, assertNotNull, and assertThrows.
- Put every required Kotlin import statement in the imports array.
- Each imports entry must be a complete Kotlin import statement.
- Import the JUnit 5 Test annotation and assertion methods when required.
- Import only real classes, methods, and packages supported by
  the supplied source context.
- Preserve the source code's actual package, class, and function names.
- Use Kotlin syntax, including val and var where appropriate.
- Do not invent constructors, functions, classes, or APIs.
- Do not use Java test syntax, JUnit 4, TestNG, Mockito,
  or additional test frameworks.
- Do not generate a main function or standalone Kotlin application.
"""


    raise ValueError(f"Unsupported unit-test language: {target_language}")





def integration_test_generation_instructions(target_language: str, test_mode: str = "function") -> str:
    """
    Return language-specific instructions for integration-test generation.

    test_mode matters for Python only: a lab whose files are not safe to
    import is tested in script mode (see agent/python_test_harness.py), and
    the harness rejects any script-mode test that imports student code, so
    the workflow has to be driven through a subprocess, as unit tests are.
    """

    if target_language == "python" and test_mode == "script":
        return """
PYTHON / PYTEST SCRIPT INTEGRATION TEST REQUIREMENTS:
- Generate exactly one complete, undecorated, synchronous top-level pytest
  function named `test_*`. Put it only in `integration_test`.
- Do not wrap it in a class. Do not use async def.
- The `imports` array may contain only: import subprocess, import sys,
  import os, from pathlib import Path. No other imports.
- Do not import student modules, packages, or files from the lab at the top
  of the test. Pytest collection must not execute student code.
- Resolve the lab with Path(os.environ["CHECKPOINT_CODEBASE_PATH"]) and the
  codebase-relative paths of the supplied source files. Do not hard-code
  machine-specific absolute paths.
- Exercise the whole workflow across the components inside the subprocess:
  run sys.executable with an argv list (for example ["-c", driver] where the
  driver program imports the lab's modules and prints the observable results),
  with cwd set to the lab folder. Never use shell=True.
- Pass deterministic stdin via input=, capture stdout and stderr, and set
  timeout=5.
- Assert on returncode and on stdout/stderr text that the business rules and
  source actually support. Do not invent numeric or printed results.
- Do not use C# syntax, xUnit, JavaScript syntax, Vitest, or pytest plugins.
"""

    if target_language == "python":
        return """
PYTHON / PYTEST INTEGRATION TEST REQUIREMENTS:

- Generate exactly one complete, top-level pytest test function.
- Name the function using the test_* naming convention.
- Return the complete test function in the integration_test field.
- Use ordinary Python assert statements.
- Put every required Python import in the imports array.
- Each imports entry must be a complete Python import statement.
- Import only real modules, functions, and classes supported by the
  supplied source context.
- Test interactions between multiple application components where possible.
- Exercise the actual workflow rather than testing an isolated function.
- Use temporary data or isolated test data where appropriate.
- Do not invent APIs, classes, methods, or module paths.
- Do not use unittest unless the existing project architecture requires it.
- Do not use C# syntax, xUnit, JavaScript syntax, or Vitest.
"""

    if target_language == "csharp":
        return """
C# / XUNIT INTEGRATION TEST REQUIREMENTS:

- Generate exactly one complete xUnit integration test method.
- Include the appropriate [Fact] or [Theory] attribute.
- Return the complete test method in the integration_test field.
- Put every required C# using directive in the imports array.
- Each imports entry must be a complete using directive, including its
  semicolon.
- Use only xUnit assertions and public APIs supported by the supplied
  source context.
- Test interactions between multiple application components where possible.
- Exercise the actual workflow rather than testing an isolated method.
- Use the application's existing dependency injection and service
  architecture when supported by the retrieved context.
- Do not invent classes, constructors, methods, or namespaces.
- Do not use Moq, FluentAssertions, or other additional test packages.
"""

    if target_language == "typescript":
        return _typescript_variant(integration_test_generation_instructions("javascript", test_mode))

    if target_language == "javascript":
        return """
JAVASCRIPT / VITEST INTEGRATION TEST REQUIREMENTS:

- Generate exactly one complete Vitest test block.
- Use it(...) or test(...) to define the integration test.
- Use expect(...) for assertions.
- Return the complete test block in the integration_test field.
- Put every required JavaScript import statement in the imports array.
- Each imports entry must be a complete JavaScript import statement.
- Import Vitest functions explicitly when required:
  import { describe, it, expect } from "vitest";
- Import only real modules, functions, and classes supported by the
  supplied source context.
- Use valid JavaScript syntax, not TypeScript-only syntax.
- Test interactions between multiple application components where possible.
- Exercise the actual workflow rather than testing an isolated function.
- Do not invent exports, module paths, or APIs.
- Do not use Jest-specific APIs or assume Jest is installed.
- Do not modify package configuration or install dependencies.
- Do not use C# syntax, xUnit, Python syntax, or pytest.
"""


    if target_language == "java":
        return """
JAVA / JUNIT 5 INTEGRATION TEST REQUIREMENTS:

- Generate exactly one complete JUnit 5 integration test method.
- Return the test method only in the integration_test field.
- Do not generate a surrounding class declaration.
- Include the appropriate @Test annotation.
- Use JUnit 5 assertions.
- Put every required Java import statement in the imports array.
- Each imports entry must be a complete Java import statement,
  including its semicolon.
- Import only real classes, methods, and packages supported by
  the supplied source context.
- Test interactions between multiple application components.
- Exercise an actual application workflow rather than an isolated method.
- Preserve the source code's actual package and class names.
- Use existing constructors, dependencies, and application
  architecture supported by the retrieved context.
- Do not invent APIs, classes, constructors, or methods.
- Do not use JUnit 4, TestNG, Mockito, or additional test dependencies.
- Do not use Python, C#, or JavaScript test syntax.
"""


    if target_language == "c":
        return """\
C / UNITY INTEGRATION TEST REQUIREMENTS:

- Generate exactly one complete C integration-test function.
- Use the signature: void test_<descriptive_name>(void).
- Return only the function implementation in integration_test.
- Do not generate a main function.
- Do not generate UNITY_BEGIN(), UNITY_END(), or RUN_TEST() calls.
  The test harness provides the test runner.
- Use Unity assertions for all test verification, such as
  TEST_ASSERT_EQUAL_INT, TEST_ASSERT_EQUAL_STRING,
  TEST_ASSERT_TRUE, TEST_ASSERT_FALSE, TEST_ASSERT_NULL,
  TEST_ASSERT_NOT_NULL, and TEST_ASSERT_EQUAL.
- Put every required C include directive in the imports array.
- Each imports entry must be a complete #include directive.
- Include <unity.h> when required.
- Import only real project headers and use only functions,
  structures, enums, and APIs supported by the supplied source context.
- Test interactions between multiple application components where possible.
- Exercise an actual application workflow rather than an isolated function.
- Use existing initialization and cleanup functions when supported
  by the retrieved source context.
- Do not invent functions, structures, fields, or APIs.
- Do not introduce additional testing frameworks or dependencies.
- Use valid C syntax and the project's supported C standard.
- Do not use C++, GoogleTest, Catch2, doctest, C#, Java,
  JavaScript, Python, pytest, or xUnit syntax.
"""

    if target_language == "cpp":
        return """\
C++ / GOOGLE TEST INTEGRATION TEST REQUIREMENTS:

- Generate exactly one complete GoogleTest integration test in the
  integration_test field.
- Use TEST(IntegrationSuiteName, TestName) to define it. Name the suite
  after the workflow (for example CheckoutWorkflowIntegration) so it does
  not clash with other generated tests: every generated test is compiled
  into the same test executable.
- Prefer TEST. Use TEST_F only when the workflow needs shared setup; then
  define the fixture class in integration_test, before the test, and give it
  a name unique to this workflow.
- Do not generate a main function, a test runner, or
  testing::InitGoogleTest. The test harness links GoogleTest's main.
- Use GoogleTest assertions such as EXPECT_EQ, ASSERT_EQ, EXPECT_TRUE,
  ASSERT_TRUE, EXPECT_FALSE, EXPECT_THROW, and ASSERT_NO_THROW.
- Put every required C++ include directive in the imports array.
- Each imports entry must be a complete #include directive.
- Include only real project headers and use only public classes,
  constructors, functions, and methods supported by the supplied source.
- Preserve the actual namespaces, class names, constructors, and method names.
- Test interactions between multiple application components where possible.
- Exercise an actual application workflow from start to finish rather
  than a single isolated function.
- Use the application's real objects and existing initialization code
  supported by the retrieved source context.
- Do not invent functions, classes, constructors, or APIs.
- Do not modify the project's CMake configuration or introduce dependencies.
- Do not use Catch2, doctest, CUnit, or other testing frameworks.
- Use valid C++ syntax and the project's supported C++ standard.
- Do not use Python, C#, Java, JavaScript, pytest, xUnit, or Unity syntax.
"""

    if target_language == "kotlin":
        return """\
KOTLIN / JUNIT 5 INTEGRATION TEST REQUIREMENTS:

- Generate exactly one complete Kotlin JUnit 5 integration-test function.
- Return the test function only in the integration_test field.
- Do not generate a surrounding class declaration.
- Annotate the function with @Test.
- Use Kotlin function syntax: fun testName() { ... }.
- Use JUnit 5 assertions for all test verification.
- Put every required Kotlin import statement in the imports array.
- Each imports entry must be a complete Kotlin import statement.
- Import only real classes, methods, and packages supported by
  the supplied source context.
- Test interactions between multiple application components.
- Exercise an actual application workflow rather than an isolated method.
- Preserve the source code's actual package, class, and function names.
- Use existing constructors, dependencies, and application architecture
  supported by the retrieved context.
- Use Kotlin syntax and the project's actual APIs.
- Do not invent APIs, classes, constructors, or functions.
- Do not use JUnit 4, TestNG, Mockito, or additional test frameworks.
- Do not generate a main function or standalone Kotlin application.
"""
    raise ValueError(
        f"Unsupported integration-test language: {target_language}"
    )

"""
@file language_markers_and_prompts_test.py
@brief Regression tests for pre-merge audit items H1 and H3.

H1: Kotlin's markers included JUnit 5's @Test, which every Java JUnit test
    also has, so every Java unit test was rejected as "java, kotlin" and Java
    unit-test validation could never run. Bare it(...)/test(...)/expect(...)
    calls and C++'s `using namespace` were also read as other languages.
H3: the unit-test prompt shared by every language required "exactly one
    method with a single [Fact] or [Theory] attribute" and described a C#
    "separate test project", contradicting pytest, Vitest, JUnit, Unity and
    GoogleTest instructions.

No AI: the model is a fake that records the prompt it was sent.
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import IT_agent, UT_agent  # noqa: E402
from agent.structured_output.UT_output import ValidatedRule  # noqa: E402
from agent.testing_language import detect_unit_test_language  # noqa: E402


def make_test(unit_test, imports=(), source_file_paths=()):
    return SimpleNamespace(
        unit_test=unit_test,
        imports=list(imports),
        source_file_paths=list(source_file_paths),
    )


JAVA_IMPORTS = [
    "import org.junit.jupiter.api.Test;",
    "import static org.junit.jupiter.api.Assertions.*;",
]
JAVA_TEST = "@Test\nvoid addsTwoNumbers() {\n    assertEquals(3, Calculator.add(1, 2));\n}\n"

KOTLIN_IMPORTS = [
    "import org.junit.jupiter.api.Test",
    "import org.junit.jupiter.api.Assertions.assertEquals",
]
KOTLIN_TEST = "@Test\nfun addsTwoNumbers() {\n    assertEquals(3, Calculator.add(1, 2))\n}\n"


# ---------------------------------------------------------------------------
# H1: Java and Kotlin
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("paths", [[], ["src/main/java/Calculator.java"]])
def test_plain_java_junit_test_is_java(paths):
    test = make_test(JAVA_TEST, JAVA_IMPORTS, paths)

    assert detect_unit_test_language([test]) == "java"


@pytest.mark.parametrize(
    "body",
    [
        # Modifiers and extra annotations between @Test and the method.
        '@Test\n@DisplayName("adds")\npublic void adds() {\n    assertEquals(2, 1 + 1);\n}\n',
        "@Test\npublic static final void adds() {}\n",
        # A method named test() on the code under test is not Vitest.
        "@Test\nvoid acceptsSmallValues() {\n    assertTrue(validator.test(5));\n}\n",
    ],
)
def test_java_variants_are_java(body):
    assert detect_unit_test_language([make_test(body, JAVA_IMPORTS)]) == "java"


@pytest.mark.parametrize("paths", [[], ["src/main/kotlin/Calculator.kt"]])
def test_plain_kotlin_junit_test_is_kotlin(paths):
    test = make_test(KOTLIN_TEST, KOTLIN_IMPORTS, paths)

    assert detect_unit_test_language([test]) == "kotlin"


def test_kotlin_backticked_function_name_is_kotlin():
    body = "@Test\nfun `adds two numbers`() {\n    assertEquals(3, add(1, 2))\n}\n"

    assert detect_unit_test_language([make_test(body, KOTLIN_IMPORTS)]) == "kotlin"


def test_kotlin_test_import_is_kotlin():
    test = make_test("@Test\nfun adds() { assertEquals(2, 1 + 1) }", ["import kotlin.test.assertEquals"])

    assert detect_unit_test_language([test]) == "kotlin"


@pytest.mark.parametrize(
    "path, language",
    [("src/Calculator.java", "java"), ("src/Calculator.kt", "kotlin")],
)
def test_test_annotation_alone_is_decided_by_the_source_path(path, language):
    # @Test with nothing else is valid in both languages: it is not a conflict.
    test = make_test("@Test\nassertEquals(3, add(1, 2))\n", source_file_paths=[path])

    assert detect_unit_test_language([test]) == language


def test_test_annotation_alone_without_a_path_is_still_undecidable():
    test = make_test("@Test\nassertEquals(3, add(1, 2))\n")

    with pytest.raises(ValueError, match="do not identify a supported language"):
        detect_unit_test_language([test])


@pytest.mark.parametrize(
    "body, imports, path",
    [
        (JAVA_TEST, JAVA_IMPORTS, "src/Calculator.kt"),
        (KOTLIN_TEST, KOTLIN_IMPORTS, "src/Calculator.java"),
    ],
)
def test_a_test_in_the_wrong_jvm_language_is_still_rejected(body, imports, path):
    test = make_test(body, imports, [path])

    with pytest.raises(ValueError, match="disagree"):
        detect_unit_test_language([test])


# ---------------------------------------------------------------------------
# H1: genuine conflicts are still rejected
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "body, imports, languages",
    [
        (JAVA_TEST + KOTLIN_TEST, [], "java, kotlin"),
        ("[Fact]\npublic void Adds() {}\ndef test_adds():\n    assert True\n", [], "csharp, python"),
        ("TEST(Calc, Adds) { EXPECT_EQ(2, 1 + 1); }\nvoid test_adds(void) { TEST_ASSERT_TRUE(1); }\n", [], "c, cpp"),
        ("def test_adds():\n    assert True\n", ['import { it } from "vitest";'], "javascript, python"),
    ],
)
def test_one_test_mixing_languages_is_rejected(body, imports, languages):
    with pytest.raises(ValueError, match=f"conflicting language markers: {languages}"):
        detect_unit_test_language([make_test(body, imports)])


def test_tests_in_different_jvm_languages_are_rejected():
    tests = [make_test(JAVA_TEST, JAVA_IMPORTS), make_test(KOTLIN_TEST, KOTLIN_IMPORTS)]

    with pytest.raises(ValueError, match="mix multiple languages: java, kotlin"):
        detect_unit_test_language(tests)


# ---------------------------------------------------------------------------
# H1: shared syntax no longer causes false conflicts; other languages kept
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "language, body, imports",
    [
        ("python", "def test_total():\n    assert total([1, 2]) == 3\n", ["import pytest"]),
        # expect() here is the code under test's own helper, not Vitest.
        ("python", "def test_expectation():\n    assert expect(3) == 3\n", []),
        ("csharp", "[Fact]\npublic void Adds()\n{\n    Assert.Equal(2, 1 + 1);\n}\n", ["using Xunit;"]),
        ("javascript", 'it("adds", () => {\n  expect(add(1, 2)).toBe(3);\n});\n',
         ['import { it, expect } from "vitest";']),
        ("c", "void test_adds(void) {\n    TEST_ASSERT_EQUAL_INT(3, add(1, 2));\n}\n", ['#include "unity.h"']),
        ("cpp", "TEST(Calc, Adds) {\n    EXPECT_EQ(3, add(1, 2));\n}\n", ["#include <gtest/gtest.h>"]),
        # C++'s `using namespace` is not a C# using directive.
        ("cpp", "TEST(Calc, Adds) {\n    EXPECT_EQ(3, add(1, 2));\n}\n",
         ["#include <gtest/gtest.h>", "using namespace std;"]),
    ],
)
def test_each_supported_language_is_still_detected(language, body, imports):
    assert detect_unit_test_language([make_test(body, imports)]) == language


def test_bare_vitest_calls_with_a_js_path_are_javascript():
    test = make_test('it("adds", () => { expect(add(1, 2)).toBe(3); });', source_file_paths=["src/calc.js"])

    assert detect_unit_test_language([test]) == "javascript"


# ---------------------------------------------------------------------------
# H3: the shared prompts carry no C#-only rules; C# keeps its own
# ---------------------------------------------------------------------------

CSHARP_ONLY = (
    "[Fact]",
    "[Theory]",
    "separate test project",
    "Only xUnit is installed",
    "Xunit.SkippableFact",
)


class FakeLLM:
    def __init__(self, answer):
        self.answer = answer
        self.messages = None

    async def ainvoke(self, messages):
        self.messages = messages
        return self.answer


def rule():
    return ValidatedRule.model_validate(dict(
        id=1,
        rule="Orders of 100.00 or more get 10% off.",
        source_directory=".",
        source_file_paths=["pricing.py"],
        explanation={"evidence": {"pricing.py": ["if subtotal >= 100"]}, "reasoning": "r"},
    ))


def unit_prompt(language):
    llm = FakeLLM(SimpleNamespace(imports=[], unit_test="test"))
    _, _, error = asyncio.run(UT_agent._generate_single_test(llm, rule(), ["CODE"], ["SUMMARY"], language))
    assert error is None
    return "\n".join(str(content) for _role, content in llm.messages)


def integration_prompt(language):
    llm = FakeLLM(SimpleNamespace(imports=[], integration_test="test"))
    workflow = SimpleNamespace(workflow_name="Checkout", workflow_description="Price an order", rules=[rule()])
    _, _, error = asyncio.run(IT_agent._generate_single_test(
        llm, workflow, workflow.rules, ["CODE"], ["SUMMARY"], target_language=language))
    assert error is None
    return "\n".join(str(content) for _role, content in llm.messages)


# C++ has no integration-test instructions yet (integration-test generation
# raises "Unsupported integration-test language: cpp"), so it has no
# integration prompt to check. That gap is tracked separately.
NON_CSHARP_PROMPTS = [
    pytest.param(prompt_for, language, id=f"{kind}-{language}")
    for kind, prompt_for, languages in (
        ("unit", unit_prompt, ["python", "javascript", "java", "kotlin", "c", "cpp"]),
        ("integration", integration_prompt, ["python", "javascript", "java", "kotlin", "c"]),
    )
    for language in languages
]


@pytest.mark.parametrize("prompt_for, language", NON_CSHARP_PROMPTS)
def test_non_csharp_prompts_have_no_csharp_xunit_rules(prompt_for, language):
    text = prompt_for(language)

    for phrase in CSHARP_ONLY:
        assert phrase not in text, f"{language} prompt contains C#-only text: {phrase}"


@pytest.mark.parametrize(
    "language, expected",
    [
        ("java", ["JAVA / JUNIT 5 REQUIREMENTS", "Use the @Test annotation."]),
        ("kotlin", ["KOTLIN / JUNIT 5 REQUIREMENTS", "fun testName()"]),
        ("python", ["PYTHON / PYTEST REQUIREMENTS"]),
        ("javascript", ["JAVASCRIPT / VITEST REQUIREMENTS"]),
        ("c", ["C / UNITY REQUIREMENTS"]),
        ("cpp", ["C++ / GOOGLE TEST REQUIREMENTS"]),
    ],
)
def test_unit_prompts_use_each_languages_own_framework(language, expected):
    text = unit_prompt(language)

    for phrase in expected:
        assert phrase in text
    assert "in the form the FRAMEWORK-SPECIFIC RULES above require" in text


def test_csharp_unit_prompt_keeps_its_xunit_rules():
    text = unit_prompt("csharp")

    assert "C# / XUNIT REQUIREMENTS" in text
    assert "single `[Fact]`\n  or `[Theory]` attribute" in text
    assert "separate test project" in text
    assert "Only xUnit is installed" in text
    assert "Xunit.SkippableFact" in text


def test_csharp_integration_prompt_keeps_its_xunit_rules():
    text = integration_prompt("csharp")

    assert "C# / XUNIT INTEGRATION TEST REQUIREMENTS" in text
    assert "[Fact] or [Theory]" in text

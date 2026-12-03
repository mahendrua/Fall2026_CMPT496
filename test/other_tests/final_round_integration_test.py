"""
@file final_round_integration_test.py
@brief Regression tests for the final integration round: offline-first
       Gradle/Maven policy (M8), the shared harness runner (M10), TypeScript
       support through Vitest (M6), JavaScript/TypeScript directory
       grounding, and packaged-app Vitest resolution (H7).

No network, build tools, Node or AI. Real subprocesses are started only in
the two tests marked REAL, and they are short-lived Python processes.
"""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import build_tools  # noqa: E402
from agent import dependency_cache  # noqa: E402
from agent import javascript_test_harness as js  # noqa: E402


@pytest.fixture
def downloads(monkeypatch):
    """Set CHECKPOINT_DOWNLOADS for the test; .env is ignored."""
    monkeypatch.setattr(dependency_cache, "dotenv_values", lambda path: {})

    def set_(on):
        if on:
            monkeypatch.setenv(dependency_cache.DOWNLOAD_SETTING, "on")
        else:
            monkeypatch.delenv(dependency_cache.DOWNLOAD_SETTING, raising=False)
    return set_


# ---------------------------------------------------------------------------
# M8: Gradle and Maven run offline unless downloads are allowed
# ---------------------------------------------------------------------------

def gradle_project(tmp_path, url="https\\://services.gradle.org/distributions/gradle-8.10-bin.zip"):
    root = tmp_path / "shop"
    (root / "gradle" / "wrapper").mkdir(parents=True)
    (root / "gradle" / "wrapper" / "gradle-wrapper.properties").write_text(f"distributionUrl={url}\n", encoding="utf-8")
    (root / "gradlew.bat").write_text("", encoding="utf-8")
    return root


def test_offline_flags_by_default_and_none_when_downloads_are_allowed(tmp_path, downloads, monkeypatch):
    monkeypatch.setenv("GRADLE_USER_HOME", str(tmp_path / "gh"))
    downloads(False)
    assert build_tools.offline_build_args("/usr/bin/gradle", tmp_path, "gradle") == ["--offline"]
    assert build_tools.offline_build_args("mvn", tmp_path, "maven") == ["-o"]
    downloads(True)
    assert build_tools.offline_build_args("/usr/bin/gradle", tmp_path, "gradle") == []


def test_a_wrapper_that_would_download_its_distribution_is_refused(tmp_path, downloads, monkeypatch):
    monkeypatch.setenv("GRADLE_USER_HOME", str(tmp_path / "gh"))
    downloads(False)
    root = gradle_project(tmp_path)

    with pytest.raises(build_tools.BuildToolNotFound) as error:
        build_tools.offline_build_args(str(root / "gradlew.bat"), root, "gradle")

    message = str(error.value)
    assert "https://services.gradle.org/distributions/gradle-8.10-bin.zip" in message
    assert "CHECKPOINT_DOWNLOADS=on" in message and "--version" in message


def test_a_wrapper_whose_distribution_is_cached_runs_offline(tmp_path, downloads, monkeypatch):
    home = tmp_path / "gh"
    dist = home / "wrapper" / "dists" / "gradle-8.10-bin" / "abc123"
    (dist / "gradle-8.10").mkdir(parents=True)
    (dist / "gradle-8.10-bin.zip.ok").write_text("", encoding="utf-8")
    monkeypatch.setenv("GRADLE_USER_HOME", str(home))
    downloads(False)
    root = gradle_project(tmp_path)

    assert build_tools.offline_build_args(str(root / "gradlew.bat"), root, "gradle") == ["--offline"]


def test_a_half_unpacked_gradle_distribution_is_not_trusted(tmp_path, downloads, monkeypatch):
    home = tmp_path / "gh"
    (home / "wrapper" / "dists" / "gradle-8.10-bin" / "abc123" / "partial").mkdir(parents=True)
    monkeypatch.setenv("GRADLE_USER_HOME", str(home))
    downloads(False)
    root = gradle_project(tmp_path)

    with pytest.raises(build_tools.BuildToolNotFound):
        build_tools.offline_build_args(str(root / "gradlew.bat"), root, "gradle")


def test_maven_wrapper_distribution_check(tmp_path, downloads, monkeypatch):
    root = tmp_path / "shop"
    (root / ".mvn" / "wrapper").mkdir(parents=True)
    (root / ".mvn" / "wrapper" / "maven-wrapper.properties").write_text(
        "distributionUrl=https://repo.maven.apache.org/maven2/org/apache/maven/apache-maven/3.9.6/apache-maven-3.9.6-bin.zip\n",
        encoding="utf-8")
    monkeypatch.setenv("MAVEN_USER_HOME", str(tmp_path / "m2"))
    downloads(False)
    with pytest.raises(build_tools.BuildToolNotFound, match="Maven wrapper would download Maven"):
        build_tools.offline_build_args(str(root / "mvnw.cmd"), root, "maven")
    (tmp_path / "m2" / "wrapper" / "dists" / "apache-maven-3.9.6-bin" / "h" / "apache-maven-3.9.6").mkdir(parents=True)
    assert build_tools.offline_build_args(str(root / "mvnw.cmd"), root, "maven") == ["-o"]


def test_build_commands_carry_the_offline_flag_and_never_touch_build_files(tmp_path, downloads, monkeypatch):
    from agent import java_test_harness as java

    downloads(False)
    root = tmp_path / "shop"
    root.mkdir()
    (root / "build.gradle").write_text("plugins { id 'java' }\n", encoding="utf-8")
    before = (root / "build.gradle").read_bytes()
    workspace, generated = tmp_path / "ws", tmp_path / "gen"
    workspace.mkdir()
    generated.mkdir()
    (workspace / "checkpoint.init.gradle").write_text("", encoding="utf-8")
    (generated / "UT_Adds.java").write_text("", encoding="utf-8")
    seen = {}
    monkeypatch.setattr(java, "run_owned_tool", lambda args, **kw: seen.setdefault("args", args)
                        or subprocess.CompletedProcess(args, 0, "", ""))

    java._run_gradle_task(java.JavaProject(root, "gradle", "gradle", root / "build.gradle"),
                          workspace, generated, "UT", "test", timeout=5)

    assert seen["args"][:2] == ["gradle", "--offline"]
    assert (root / "build.gradle").read_bytes() == before


@pytest.mark.parametrize("output, hinted", [
    ("Could not resolve all files for configuration ':testRuntimeClasspath'.\nNo cached version of org.junit:junit-bom:5.11.4 available for offline mode.", True),
    ("[ERROR] Failed to execute goal on project shop: Could not resolve dependencies ... in offline mode", True),
    ("error: cannot find symbol Calculator", False),
])
def test_offline_build_failures_say_what_to_do(output, hinted):
    from agent import java_test_harness as java

    message = java._with_offline_hint("Build failed.", SimpleNamespace(stdout=output, stderr=""))
    assert (build_tools.OFFLINE_FAILURE_HINT in message) is hinted


# ---------------------------------------------------------------------------
# M10: the shared runner keeps subprocess.run's contract
# ---------------------------------------------------------------------------

def test_REAL_shared_runner_returns_a_completed_process():
    from agent.harness_common import run_owned_tool

    result = run_owned_tool([sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"],
                            timeout=30)
    assert (result.returncode, result.stdout.strip(), result.stderr.strip()) == (3, "out", "err")


def test_REAL_shared_runner_raises_timeout_expired_with_partial_output():
    from agent.harness_common import run_owned_tool

    with pytest.raises(subprocess.TimeoutExpired) as error:
        run_owned_tool([sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30)"], timeout=1)
    assert "started" in (error.value.output or "")


def test_shared_runner_refuses_other_subprocess_modes():
    from agent.harness_common import run_owned_tool

    with pytest.raises(ValueError):
        run_owned_tool(["x"], timeout=1, check=True)


@pytest.mark.parametrize("module", ["c_test_harness", "cpp_test_harness", "java_test_harness",
                                    "kotlin_test_harness", "python_test_harness"])
def test_harness_builds_and_test_runs_use_the_shared_runner(module):
    import ast

    tree = ast.parse((REPO / "agent" / f"{module}.py").read_text(encoding="utf-8"))
    runners = {"compile_cmake_tests", "execute_cmake_tests", "compile_plain_tests", "execute_plain_tests",
               "configure_cmake_project", "_run_maven_goal", "_run_gradle_task", "_run_plain_gradle", "run_tests"}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name in runners:
            calls = {ast.unparse(n.func) for n in ast.walk(fn) if isinstance(n, ast.Call)}
            assert "subprocess.run" not in calls and "subprocess.Popen" not in calls, (module, fn.name)


def test_python_harness_timeout_is_still_a_project_error(tmp_path, monkeypatch):
    from agent import python_test_harness as py

    def timeout(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(py, "run_owned_tool", timeout)
    (tmp_path / "tests").mkdir()

    result = py.run_tests(str(tmp_path / "tests"), str(tmp_path), str(tmp_path / "results"), timeout=1)

    assert "exceeded the 1-second timeout" in result.project_error


# ---------------------------------------------------------------------------
# M6: TypeScript through Vitest
# ---------------------------------------------------------------------------

def test_typescript_sources_are_a_test_language():
    from agent.testing_language import detect_test_language, detect_unit_test_language

    assert detect_test_language([["src/cart.ts"]]) == "typescript"
    assert detect_test_language([["src/a.tsx"], ["src/b.js"]]) == "typescript"
    test = SimpleNamespace(unit_test='it("adds", () => { expect(add(1, 2)).toBe(3); });',
                           imports=['import { it, expect } from "vitest";'], source_file_paths=["src/calc.ts"])
    assert detect_unit_test_language([test]) == "typescript"


def test_typescript_prompts_are_typescript_specific():
    from agent.testing_language import integration_test_generation_instructions, unit_test_generation_instructions

    unit = unit_test_generation_instructions("typescript")
    assert "TYPESCRIPT / VITEST REQUIREMENTS" in unit and "../src/calculator.ts" in unit
    assert "Do not use TypeScript-only syntax" not in unit and "import type" in unit
    assert "TYPESCRIPT / VITEST INTEGRATION" in integration_test_generation_instructions("typescript")
    assert "JAVASCRIPT / VITEST REQUIREMENTS" in unit_test_generation_instructions("javascript")   # unchanged


def test_typescript_tests_are_written_and_mapped_as_test_ts(tmp_path, monkeypatch):
    project = tmp_path / "shop"
    (project / "src").mkdir(parents=True)
    (project / "src" / "calc.ts").write_text("export const add = (a: number, b: number) => a + b;\n", encoding="utf-8")
    item = SimpleNamespace(unit_test='it("adds", () => { expect(add(1, 2)).toBe(3); });',
                           imports=['import { it, expect } from "vitest";', 'import { add } from "../src/calc.ts";'])
    cases, rejected = js.make_cases("UT", [(1, item)], body_of=lambda t: t.unit_test, imports_of=lambda t: t.imports,
                                    extension=js.test_extension_for("typescript"))
    assert not rejected
    seen = {}
    monkeypatch.setattr(js, "_checkpoint_vitest_paths", lambda: ("node", Path("vitest.mjs")))

    def fake_run(command, **kwargs):
        seen["files"] = [p for p in command if str(p).endswith(".test.ts")]
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(js.process_tree, "run", fake_run)
    monkeypatch.setattr(js, "_parse_vitest_report", lambda path: {
        "passed": 1, "failed": 0, "skipped": 0, "failed_tests": [], "repairable_failures": []})

    run = js.check_tests("Unit", "UT", cases, [], str(project), "shop", tmp_path / "out")

    assert run.passed == 1 and [Path(f).name for f in seen["files"]] == ["UT_1.test.ts"]
    assert js._case_name_from_report_path("x/UT_1.test.ts") == "UT_1"
    assert not list(project.glob(js.GENERATED_DIR_PREFIX + "*"))          # cleaned up


def test_typescript_is_routed_to_the_vitest_harness():
    for agent in ("UT_agent", "IT_agent", "UTV_agent"):
        text = (REPO / "agent" / f"{agent}.py").read_text(encoding="utf-8")
        assert '("javascript", "typescript")' in text, agent


def test_go_and_rust_are_still_reported_as_index_only():
    from agent.testing_language import detect_test_language

    with pytest.raises(ValueError, match="indexes Go code"):
        detect_test_language([["main.go"]])


# ---------------------------------------------------------------------------
# Grounding: TypeScript files and JavaScript/TypeScript directories
# ---------------------------------------------------------------------------

def summary(types=(), functions=()):
    return SimpleNamespace(
        types=[SimpleNamespace(name=n, methods=[SimpleNamespace(name=m) for m in ms]) for n, ms in types],
        functions=[SimpleNamespace(name=n) for n in functions],
    )


def test_typescript_file_grounding_keeps_interfaces_and_drops_inventions():
    from agent.file_summary_grounding import validate_file_summary_against_source

    source = (
        "export interface Repo { save(x: number): void }\n"
        "export type Id = string;\n"
        "export abstract class Base { abstract run(): void }\n"
        "export class Cart extends Base { add(n: number): void {} run(): void {} }\n"
        "export function total(items: number[]): number { return 0; }\n"
    )
    result = validate_file_summary_against_source(
        summary(types=[("Repo", ["save"]), ("Id", []), ("Base", ["run"]), ("Cart", ["add", "refund"]), ("Ghost", [])],
                functions=["total", "invented"]), "cart.ts", source)

    assert [t.name for t in result.types] == ["Repo", "Id", "Base", "Cart"]
    cart = next(t for t in result.types if t.name == "Cart")
    assert [m.name for m in cart.methods] == ["add", "refund"]   # Cart extends Base: open, nothing dropped
    assert [f.name for f in result.functions] == ["total"]


def test_tsx_files_are_grounded_with_the_tsx_grammar():
    from agent.file_summary_grounding import validate_file_summary_against_source

    source = "export function Button(props: { label: string }) { return <button>{props.label}</button>; }\n"
    result = validate_file_summary_against_source(summary(functions=["Button", "Ghost"]), "Button.tsx", source)
    assert [f.name for f in result.functions] == ["Button"]


def business_rules(*rules):
    return SimpleNamespace(directory_name="shop", observed_rules=list(rules), inferred_rules=[])


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_directory_grounding_checks_methods_across_javascript_and_typescript_files(tmp_path):
    from agent.file_summary_grounding import filter_directory_business_rules_against_source

    write(tmp_path, "cart.ts", "export class Cart { add(n: number) {} }\n")
    write(tmp_path, "checkout.js", "import { Cart } from './cart';\nexport function pay(c) { return c.add(1); }\n")
    write(tmp_path, "README.md", "docs")
    write(tmp_path, "style.css", "a {}")

    out = filter_directory_business_rules_against_source(
        business_rules("Cart.add() rejects negative amounts.", "Cart.refund() needs a receipt.",
                       "Payment.charge() retries twice."),                  # Payment: not declared here, kept
        str(tmp_path), str(tmp_path))

    assert out.observed_rules == ["Cart.add() rejects negative amounts.", "Payment.charge() retries twice."]


def test_directory_grounding_keeps_rules_when_members_are_added_dynamically(tmp_path):
    from agent.file_summary_grounding import filter_directory_business_rules_against_source

    write(tmp_path, "cart.js", "export class Cart { add() {} }\n")
    write(tmp_path, "mixins.js", "import { Cart } from './cart.js';\nObject.assign(Cart.prototype, { refund() {} });\n")

    out = filter_directory_business_rules_against_source(
        business_rules("Cart.refund() needs a receipt."), str(tmp_path), str(tmp_path))
    assert out.observed_rules == ["Cart.refund() needs a receipt."]


@pytest.mark.parametrize("files", [
    {"cart.js": "export class Cart { add() {} }\n", "util.py": "def f():\n    pass\n"},     # mixed families
    {"cart.js": "export class Cart { add() {} }\n", "broken.ts": "class {"},                 # syntax error
    {"cart.js": "export class Cart { add() {} }\n", "page.html": "<script>Cart.prototype.refund=1</script>"},
])
def test_directory_grounding_leaves_uncertain_scopes_unchanged(tmp_path, files):
    from agent.file_summary_grounding import filter_directory_business_rules_against_source

    for name, text in files.items():
        write(tmp_path, name, text)
    out = filter_directory_business_rules_against_source(
        business_rules("Cart.refund() needs a receipt."), str(tmp_path), str(tmp_path))
    assert out.observed_rules == ["Cart.refund() needs a receipt."]


def test_python_directory_grounding_is_unchanged(tmp_path):
    from agent.file_summary_grounding import filter_directory_business_rules_against_source

    write(tmp_path, "cart.py", "class Cart:\n    def add(self):\n        pass\n")
    out = filter_directory_business_rules_against_source(
        business_rules("Cart.add() works.", "Cart.refund() works."), str(tmp_path), str(tmp_path))
    assert out.observed_rules == ["Cart.add() works."]
    write(tmp_path, "style.css", "a {}")      # Python keeps its original rule: any other code file = mixed
    out = filter_directory_business_rules_against_source(
        business_rules("Cart.refund() works."), str(tmp_path), str(tmp_path))
    assert out.observed_rules == ["Cart.refund() works."]


# ---------------------------------------------------------------------------
# H7: packaged app finds Node and Vitest
# ---------------------------------------------------------------------------

def test_packaged_app_runtime_is_used_when_given(tmp_path, monkeypatch):
    electron = tmp_path / "Checkpoint.exe"
    electron.write_bytes(b"")
    vitest = tmp_path / "resources" / "app.asar.unpacked" / "node_modules" / "vitest" / "vitest.mjs"
    vitest.parent.mkdir(parents=True)
    vitest.write_text("", encoding="utf-8")
    monkeypatch.setenv("CHECKPOINT_NODE", str(electron))
    monkeypatch.setenv("CHECKPOINT_VITEST", str(vitest))
    monkeypatch.setenv("CHECKPOINT_NODE_IS_ELECTRON", "1")
    monkeypatch.setattr(js.shutil, "which", lambda name: pytest.fail("PATH must not be used"))

    assert js._checkpoint_vitest_paths() == (str(electron), vitest)
    assert js._node_environment()["ELECTRON_RUN_AS_NODE"] == "1"


@pytest.mark.parametrize("missing, message", [("node", "CHECKPOINT_NODE"), ("vitest", "reinstall Checkpoint")])
def test_packaged_app_missing_runtime_is_a_clear_error(tmp_path, monkeypatch, missing, message):
    electron = tmp_path / "Checkpoint.exe"
    vitest = tmp_path / "vitest.mjs"
    if missing != "node":
        electron.write_bytes(b"")
    if missing != "vitest":
        vitest.write_text("", encoding="utf-8")
    monkeypatch.setenv("CHECKPOINT_NODE", str(electron))
    monkeypatch.setenv("CHECKPOINT_VITEST", str(vitest))

    with pytest.raises(RuntimeError, match=message):
        js._checkpoint_vitest_paths()


def test_development_mode_is_unchanged(monkeypatch):
    for name in ("CHECKPOINT_NODE", "CHECKPOINT_VITEST", "CHECKPOINT_NODE_IS_ELECTRON"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(js.shutil, "which", lambda name: "/usr/bin/node" if name == "node" else None)
    try:
        node, vitest = js._checkpoint_vitest_paths()
    except RuntimeError as error:
        assert "npm install" in str(error)          # Vitest not installed in this checkout
    else:
        assert node == "/usr/bin/node" and vitest == REPO / "node_modules" / "vitest" / "vitest.mjs"
    assert js._node_environment() is None


def test_javascript_testing_never_runs_a_package_manager():
    text = (REPO / "agent" / "javascript_test_harness.py").read_text(encoding="utf-8")
    for tool in ('"npm"', '"npx"', "'npm'", "'npx'", '"pnpm"', '"yarn"'):
        assert tool not in text


def test_packaging_config_ships_and_unpacks_vitest():
    manifest = json.loads((REPO / "package.json").read_text(encoding="utf-8"))
    lock = json.loads((REPO / "package-lock.json").read_text(encoding="utf-8"))
    packages = lock["packages"]

    assert "vitest" in manifest["dependencies"]
    assert "node_modules/**/*" in manifest["build"]["asarUnpack"]
    # Everything Vitest needs at run time is a production package in the lockfile.
    def resolve(base, name):
        while True:
            key = f"{base}/node_modules/{name}" if base else f"node_modules/{name}"
            if key in packages:
                return key
            if not base:
                return None
            cut = base.rfind("/node_modules/")
            base = base[:cut] if cut >= 0 else ""

    stack, seen = ["node_modules/vitest"], set()
    while stack:
        key = stack.pop()
        if not key or key in seen:
            continue
        seen.add(key)
        entry = packages[key]
        assert not entry.get("dev"), key
        assert entry.get("integrity") or entry.get("link") or "resolved" not in entry, key
        stack += [resolve(key, n) for n in [*entry.get("dependencies", {}), *entry.get("optionalDependencies", {})]]
    assert len(seen) > 20

"""
@file js_cleanup_and_grounding_discovery_test.py
@brief Regression tests for pre-merge audit items M7 and M12.

M7: generated JavaScript tests are written to a folder inside the user's
    project (they import its sources as "../<path>"). That folder was not
    tagged as generated, so a run that was killed left it behind to be
    crawled as project code; a cleanup failure (a file still locked on
    Windows) replaced the run's results with an error; and names that differ
    only in replaced characters (UT_1.a, UT_1_a) wrote to the same file.
M12: 27 grounding tests sat in agent/test_grounding.py, which the normal
    test run never collects, against an interface that no longer existed.

No Node, Vitest, AI or network: Vitest is faked at the subprocess boundary,
and nothing the generated tests contain is ever executed.
"""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import javascript_test_harness as js  # noqa: E402
from agent.crawl_config import GENERATED_MARKER, prune  # noqa: E402

TEST_BODY = 'it("adds", () => {\n  expect(add(1, 2)).toBe(3);\n});'
IMPORTS = ['import { it, expect } from "vitest";', 'import { add } from "../src/calc.js";']


@pytest.fixture
def project(tmp_path):
    """A user project with files Checkpoint must never touch."""
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src" / "calc.js").write_text("export const add = (a, b) => a + b;\n", encoding="utf-8")
    (root / "tests" / "existing.test.js").write_text("// the user's own test\n", encoding="utf-8")
    # A folder of the user's that merely shares the prefix: no marker.
    mine = root / (js.GENERATED_DIR_PREFIX + "mine")
    mine.mkdir()
    (mine / "notes.test.js").write_text("// keep me\n", encoding="utf-8")
    return root


def snapshot(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def cases_for(*names):
    items = [(name, SimpleNamespace(unit_test=TEST_BODY, imports=IMPORTS)) for name in names]
    cases, rejected = js.make_cases("UT", items, body_of=lambda t: t.unit_test, imports_of=lambda t: t.imports)
    assert not rejected
    return cases


PASSING = {"passed": 1, "failed": 0, "skipped": 0, "failed_tests": [], "repairable_failures": []}


@pytest.fixture
def fake_vitest(monkeypatch):
    """
    Replaces Node and Vitest. `behaviour(command)` runs instead of the
    subprocess and may return, raise, or record what exists at that moment.
    """
    seen = {}
    monkeypatch.setattr(js, "_checkpoint_vitest_paths", lambda: ("node", Path("vitest.mjs")))
    monkeypatch.setattr(js, "CLEANUP_RETRY_SECONDS", 0)

    def install(behaviour, parsed=PASSING):
        def fake_run(command, **kwargs):
            seen["command"] = command
            seen["files_during_run"] = [Path(p) for p in command if str(p).endswith(".test.js")]
            seen["existed_during_run"] = [Path(p).is_file() for p in seen["files_during_run"]]
            return behaviour(command)

        # Vitest now runs through process_tree (Step 10), which also stops
        # its worker processes.
        monkeypatch.setattr(js.process_tree, "run", fake_run)
        monkeypatch.setattr(js, "_parse_vitest_report", lambda path: dict(parsed))
        return seen

    return install


def ok(command):
    return subprocess.CompletedProcess(command, 0, "", "")


def run_tests(project, tmp_path, cases):
    return js.check_tests("Unit", "UT", cases, [], str(project), "shop", tmp_path / "results")


def generated_dirs(root):
    return [d for d in root.glob(js.GENERATED_DIR_PREFIX + "*") if (d / GENERATED_MARKER).exists()]


# ---------------------------------------------------------------------------
# M7: cleanup on every path; user files untouched
# ---------------------------------------------------------------------------

def test_success_cleans_up_and_keeps_results(project, tmp_path, fake_vitest):
    before = snapshot(project)
    seen = fake_vitest(ok)

    run = run_tests(project, tmp_path, cases_for(1, 2))

    assert run.passed == 1 and not run.project_error and run.cleanup_warnings == []
    # The tests existed in a fresh, marked folder inside the project while Vitest ran...
    assert all(seen["existed_during_run"]) and len(seen["files_during_run"]) == 2
    folder = seen["files_during_run"][0].parent
    assert folder.parent == project and folder.name.startswith(js.GENERATED_DIR_PREFIX)
    # ...and afterwards the project is exactly as it was.
    assert not folder.exists()
    assert snapshot(project) == before


def test_vitest_failure_cleans_up_and_reports_the_error(project, tmp_path, fake_vitest):
    before = snapshot(project)

    def broken_report(path):
        raise RuntimeError("Vitest did not produce its expected JSON report.")

    fake_vitest(lambda command: subprocess.CompletedProcess(command, 1, "", "SyntaxError in config"))
    js._parse_vitest_report = broken_report

    run = run_tests(project, tmp_path, cases_for(1))

    assert "did not produce its expected JSON report" in run.project_error
    assert "SyntaxError in config" in run.project_error
    assert snapshot(project) == before


def test_timeout_cleans_up(project, tmp_path, fake_vitest):
    before = snapshot(project)

    def hang(command):
        raise js.process_tree.ProcessTimeout(js.TEST_TIMEOUT_SECONDS, "", "")

    fake_vitest(hang)

    run = run_tests(project, tmp_path, cases_for(1))

    assert "timeout" in run.project_error
    assert snapshot(project) == before


def test_cancellation_cleans_up_and_still_propagates(project, tmp_path, fake_vitest):
    before = snapshot(project)

    def cancelled(command):
        raise KeyboardInterrupt

    fake_vitest(cancelled)

    with pytest.raises(KeyboardInterrupt):
        run_tests(project, tmp_path, cases_for(1))

    assert snapshot(project) == before


def test_a_locked_file_is_a_warning_and_the_results_survive(project, tmp_path, fake_vitest, monkeypatch):
    seen = fake_vitest(ok)
    real_remove = js._remove_file
    monkeypatch.setattr(
        js, "_remove_file",
        lambda path: "Could not remove generated test file x: PermissionError."
        if path.name.endswith(".test.js") else real_remove(path),
    )

    run = run_tests(project, tmp_path, cases_for(1))

    assert run.passed == 1 and not run.project_error          # results kept
    assert any("PermissionError" in w for w in run.cleanup_warnings)
    assert any("Left the generated test folder" in w for w in run.cleanup_warnings)
    assert run.summary()["cleanup_warnings"] == run.cleanup_warnings
    # Only Checkpoint's own files were touched; the user's are all still there.
    assert (project / "tests" / "existing.test.js").read_text(encoding="utf-8") == "// the user's own test\n"
    assert (project / (js.GENERATED_DIR_PREFIX + "mine") / "notes.test.js").exists()
    # A folder left behind is skipped by the crawlers.
    left = seen["files_during_run"][0].parent
    dirs = [left.name, "src"]
    prune(str(project), dirs)
    assert dirs == ["src"]


def test_lock_retries_succeed_when_the_lock_is_released(tmp_path, monkeypatch):
    monkeypatch.setattr(js, "CLEANUP_RETRY_SECONDS", 0)
    target = tmp_path / "UT_1.test.js"
    target.write_text("x", encoding="utf-8")
    attempts = []
    real_unlink = Path.unlink

    def flaky_unlink(self, missing_ok=False):
        attempts.append(self.name)
        if len(attempts) < 3:
            raise PermissionError("locked")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)

    assert js._remove_file(target) is None
    assert len(attempts) == 3 and not target.exists()


def test_a_file_another_process_added_to_the_folder_is_left_alone(project, tmp_path, fake_vitest):
    def adds_a_file(command):
        folder = Path(command[-1]).parent
        (folder / "coverage.json").write_text("{}", encoding="utf-8")
        return ok(command)

    seen = fake_vitest(adds_a_file)

    run = run_tests(project, tmp_path, cases_for(1))

    folder = seen["files_during_run"][0].parent
    assert (folder / "coverage.json").exists()                         # not ours: kept
    assert not any(folder.glob("*.test.js"))                           # ours: removed
    assert any("did not create" in w for w in run.cleanup_warnings)


# ---------------------------------------------------------------------------
# M7: names, leftovers from earlier runs, existing behaviour
# ---------------------------------------------------------------------------

def test_names_that_sanitise_alike_get_different_files():
    assert js._safe_test_filename("UT_1") == "UT_1.test.js"                 # unchanged when safe
    first, second = js._safe_test_filename("UT_1.a"), js._safe_test_filename("UT_1_a")
    assert first != second and first.endswith(".test.js")


def test_colliding_names_are_both_written_and_run(project, tmp_path, fake_vitest):
    seen = fake_vitest(ok)
    cases = cases_for("1.a", "1_a")

    run_tests(project, tmp_path, cases)

    assert len(set(seen["files_during_run"])) == 2 and all(seen["existed_during_run"])


def killed_run_leftover(project, monkeypatch, name="UT_9"):
    """
    The folder a run leaves when it is killed before cleanup: made by
    GeneratedTestDirectory itself, so it has the real marker and manifest.
    Its owner is reported as no longer running.
    """
    workspace = js.GeneratedTestDirectory(project).__enter__()
    workspace.write(cases_for(name.removeprefix("UT_"))[0])
    monkeypatch.setattr(js.process_tree, "pid_alive", lambda pid: False)
    monkeypatch.setattr(js.os, "getpid", lambda: 4_000_001)   # a later run in a new process
    return workspace.path


def test_folders_left_by_a_killed_run_are_removed_next_time(project, tmp_path, fake_vitest, monkeypatch):
    leftover = killed_run_leftover(project, monkeypatch)
    fake_vitest(ok)

    run = run_tests(project, tmp_path, cases_for(1))

    assert not leftover.exists()
    assert run.removed_stale == [leftover.name]
    assert (project / (js.GENERATED_DIR_PREFIX + "mine") / "notes.test.js").exists()   # no marker: untouched


def test_a_marked_leftover_holding_other_files_is_kept_with_a_warning(project, tmp_path, fake_vitest, monkeypatch):
    leftover = killed_run_leftover(project, monkeypatch)
    (leftover / "important.txt").write_text("not ours\n", encoding="utf-8")
    fake_vitest(ok)

    run = run_tests(project, tmp_path, cases_for(1))

    assert (leftover / "important.txt").read_text(encoding="utf-8") == "not ours\n"
    assert not (leftover / "UT_9.test.js").exists()                   # recorded and unchanged: ours
    assert (leftover / GENERATED_MARKER).exists()                      # still skipped by the crawlers
    assert any("did not create" in w for w in run.cleanup_warnings)


def test_vitest_is_still_run_the_same_way(project, tmp_path, fake_vitest):
    seen = fake_vitest(ok)

    run = run_tests(project, tmp_path, cases_for(1))

    command = seen["command"]
    assert command[:3] == ["node", str(Path("vitest.mjs")), "run"]
    assert command[command.index("--root") + 1] == str(project)
    assert "--reporter=json" in command
    test_file = seen["files_during_run"][0]
    assert test_file.name == "UT_1.test.js" and test_file.parent.parent == project
    contents_seen = seen["existed_during_run"]
    assert contents_seen == [True]
    assert run.summary()["passed"] == 1 and run.summary()["harness"] == "vitest"


def test_no_tests_means_no_folder(project, tmp_path):
    before = snapshot(project)

    run = run_tests(project, tmp_path, [])

    assert run.generated == 0 and snapshot(project) == before


# ---------------------------------------------------------------------------
# M12: grounding tests run in the normal suite
# ---------------------------------------------------------------------------

def test_no_test_modules_hide_in_the_production_package():
    # A file pytest would treat as a test module (named test_*.py or
    # *_test.py, defining tests or importing pytest). agent/test_harness.py
    # matches the name but is production code (the C# harness).
    def is_test_module(path):
        if not (path.name.startswith("test_") or path.name.endswith("_test.py")):
            return False
        text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        return "\ndef test_" in text or "import pytest" in text

    hidden = sorted(p.relative_to(REPO).as_posix() for p in (REPO / "agent").rglob("*.py") if is_test_module(p))
    assert hidden == [], "tests inside agent/ are never collected by the normal test run"


def test_grounding_tests_are_collected_by_the_normal_run():
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         "test/other_tests/test_grounding_cases.py"],
        cwd=REPO, capture_output=True, text=True, timeout=300,
    )

    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    # 27: all of Ian's original tests, now that JavaScript grounding is back (M13).
    assert "27 tests collected" in result.stdout


def test_grounding_rejects_a_fabricated_method_and_keeps_real_ones():
    from agent.file_summary_grounding import validate_file_summary_against_source

    source = "class Cart:\n    def add(self, item):\n        pass\n"
    summary = SimpleNamespace(
        types=[SimpleNamespace(name="Cart", methods=[SimpleNamespace(name="add"), SimpleNamespace(name="refund")])],
        functions=[SimpleNamespace(name="checkout")],
    )

    result = validate_file_summary_against_source(summary, "cart.py", source)

    assert [m.name for m in result.types[0].methods] == ["add"]
    assert result.functions == []


def test_grounding_drops_a_rule_citing_a_method_that_does_not_exist():
    from agent.file_summary_grounding import filter_business_rules_against_source

    source = "class Cart:\n    def add(self, item):\n        pass\n"
    # The filter checks explicit calls, written Class.method(), as the
    # file-summary prompt asks rules to cite them.
    rules = [
        SimpleNamespace(rule="Cart.add() rejects negative quantities."),
        SimpleNamespace(rule="Cart.refund() is only allowed within 30 days."),
    ]
    summary = SimpleNamespace(business_rules=rules)

    result = filter_business_rules_against_source(summary, "cart.py", source)

    assert [r.rule for r in result.business_rules] == ["Cart.add() rejects negative quantities."]


def test_grounding_leaves_ungrounded_languages_unchanged():
    # Python, JavaScript and TypeScript are grounded; Go, Rust and the rest
    # pass through as the model wrote them.
    from agent.file_summary_grounding import validate_file_summary_against_source

    for path, source in (("cart.go", "type Cart struct{}"), ("cart.rs", "pub struct Cart;")):
        summary = SimpleNamespace(types=[SimpleNamespace(name="Invented", methods=[])], functions=[])
        assert validate_file_summary_against_source(summary, path, source) is summary
        assert [t.name for t in summary.types] == ["Invented"]

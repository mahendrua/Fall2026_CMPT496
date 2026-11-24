"""
@file dependency_and_process_safety_test.py
@brief Regression tests for Step 10: audit item M8 (test dependency
       downloads), Vitest process cleanup and generated-folder safety.

M8: the C harness fetched Unity and the plain-Java harness fetched the JUnit
    console launcher with curl, automatically and silently, with no checksum.
Processes: subprocess.run(timeout=...) killed only Vitest itself. Its worker
    processes kept running and kept its output pipes open, so the run could
    wait on them indefinitely.
Folders: the stale-folder sweep removed any .test.js files from a folder that
    had the right name and marker, whoever wrote them.

No network, no downloads, no Node or Vitest. curl and downloads are fakes.
The process tests start only short-lived Python `sleep` processes of their
own, never a server, and only those are ever stopped.
"""

import ctypes
import dataclasses
import json
import os
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from agent import dependency_cache as deps  # noqa: E402
from agent import javascript_test_harness as js  # noqa: E402
from agent import process_tree  # noqa: E402
from agent.crawl_config import GENERATED_MARKER  # noqa: E402

WINDOWS = sys.platform == "win32"


# ---------------------------------------------------------------------------
# M8: dependency downloads
# ---------------------------------------------------------------------------

@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """No CHECKPOINT_* settings from the real environment or .env."""
    for name in (deps.DOWNLOAD_SETTING, "CHECKPOINT_UNITY_DIR", "CHECKPOINT_JUNIT_CONSOLE_JAR"):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    return env


def dependency(tmp_path, pinned=None, files=("a.c", "a.h")):
    return deps.Dependency(
        name="Fakelib 1.0",
        urls={name: f"https://example.invalid/fakelib/{name}" for name in files},
        cache_dir=tmp_path / "cache" / "fakelib-1.0",
        local_setting="CHECKPOINT_FAKELIB",
        pinned_sha256=pinned or {},
    )


class FakeFetch:
    """Stands in for curl; records every URL and writes fixed content."""

    def __init__(self, content=b"real content\n"):
        self.urls = []
        self.content = content

    def __call__(self, url, destination, timeout):
        self.urls.append(url)
        destination.write_bytes(self.content)


def sha(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def test_missing_dependency_is_a_clear_error_and_nothing_is_downloaded(tmp_path, isolated):
    dep = dependency(tmp_path, pinned={"a.c": sha(b"x"), "a.h": sha(b"x")})
    fetch = FakeFetch()

    with pytest.raises(deps.DependencyError) as error:
        deps.ensure(dep, env_path=isolated, notify=lambda m: None, fetch=fetch)

    message = str(error.value)
    assert fetch.urls == []                                   # no silent download
    assert "does not download test dependencies unless you allow it" in message
    assert str(dep.cache_dir) in message                     # where to put the files
    assert "CHECKPOINT_FAKELIB" in message                   # or point at a copy
    assert f"{deps.DOWNLOAD_SETTING}=on" in message          # or allow the (pinned) download
    assert "example.invalid" in message                      # from where
    assert not dep.cache_dir.exists()


def test_without_a_pinned_hash_downloads_stay_disabled_even_when_allowed(tmp_path, isolated):
    # A first download's hash is not proof of anything, so no pinned value
    # means no download at all.
    isolated.write_text(f"{deps.DOWNLOAD_SETTING}=on\n", encoding="utf-8")
    for pinned in ({}, {"a.c": sha(b"x")}):                   # none, or only some files pinned
        dep = dependency(tmp_path, pinned=pinned)
        fetch = FakeFetch()

        with pytest.raises(deps.DependencyError) as error:
            deps.ensure(dep, env_path=isolated, notify=lambda m: None, fetch=fetch)

        assert fetch.urls == []
        assert "automatic download of Fakelib 1.0 is disabled" in str(error.value)
        assert "no reviewed SHA-256" in str(error.value)
        assert str(dep.cache_dir) in str(error.value) and "CHECKPOINT_FAKELIB" in str(error.value)


def test_unpinned_dependencies_never_suggest_turning_downloads_on(tmp_path, isolated):
    with pytest.raises(deps.DependencyError) as error:
        deps.ensure(dependency(tmp_path), env_path=isolated, notify=lambda m: None, fetch=FakeFetch())
    assert deps.DOWNLOAD_SETTING not in str(error.value)


def test_a_checksum_mismatch_is_rejected_and_nothing_is_saved(tmp_path, isolated, monkeypatch):
    monkeypatch.setenv(deps.DOWNLOAD_SETTING, "on")
    reviewed = sha(b"the reviewed release\n")
    dep = dependency(tmp_path, pinned={"a.c": reviewed, "a.h": reviewed})

    with pytest.raises(deps.DependencyError, match="does not match its pinned SHA-256"):
        deps.ensure(dep, env_path=isolated, notify=lambda m: None, fetch=FakeFetch(b"tampered\n"))

    assert not any(dep.cache_dir.iterdir())                  # cache untouched
    assert not list(dep.cache_dir.parent.glob(".download-*"))  # staging removed
    assert not list(dep.cache_dir.parent.glob("*.lock"))       # lock released


def test_a_matching_pinned_download_is_announced_verified_and_cached(tmp_path, isolated, monkeypatch):
    monkeypatch.setenv(deps.DOWNLOAD_SETTING, "on")
    content = b"the reviewed release\n"
    dep = dependency(tmp_path, pinned={"a.c": sha(content), "a.h": sha(content).upper()})
    said, fetch = [], FakeFetch(content)

    resolved = deps.resolve(dep, env_path=isolated, notify=said.append, fetch=fetch)

    assert resolved.source == "download" and resolved.verified
    assert sorted(fetch.urls) == sorted(dep.urls.values())
    assert any("Downloading Fakelib 1.0 file a.c from https://example.invalid" in m for m in said)
    assert any("verified against its pinned SHA-256" in m for m in said)
    assert all(path.read_bytes() == content for path in resolved.files.values())


def test_an_existing_cache_still_works_offline_and_is_marked_unverified(tmp_path, isolated):
    dep = dependency(tmp_path)
    dep.cache_dir.mkdir(parents=True)
    for name in dep.urls:
        (dep.cache_dir / name).write_text("cached\n", encoding="utf-8")   # cached by an earlier version
    fetch, said = FakeFetch(), []

    resolved = deps.resolve(dep, env_path=isolated, notify=said.append, fetch=fetch)

    assert fetch.urls == [] and set(resolved.files) == set(dep.urls)
    assert resolved.source == "cache" and resolved.verified is False
    assert any("unverified" in m for m in said)


def test_a_cached_file_that_does_not_match_the_pinned_hash_is_refused(tmp_path, isolated, monkeypatch):
    monkeypatch.setenv(deps.DOWNLOAD_SETTING, "on")
    dep = dependency(tmp_path, pinned={"a.c": sha(b"good\n"), "a.h": sha(b"good\n")})
    dep.cache_dir.mkdir(parents=True)
    (dep.cache_dir / "a.c").write_bytes(b"modified later\n")
    (dep.cache_dir / "a.h").write_bytes(b"good\n")
    fetch = FakeFetch(b"good\n")

    with pytest.raises(deps.DependencyError, match="does not match its pinned SHA-256"):
        deps.ensure(dep, env_path=isolated, notify=lambda m: None, fetch=fetch)

    assert fetch.urls == []                                  # not silently replaced
    assert (dep.cache_dir / "a.c").read_bytes() == b"modified later\n"


def test_a_run_waits_for_another_runs_lock_and_reuses_its_files(tmp_path, isolated, monkeypatch):
    monkeypatch.setenv(deps.DOWNLOAD_SETTING, "on")
    content = b"release\n"
    dep = dependency(tmp_path, pinned={"a.c": sha(content), "a.h": sha(content)})
    dep.cache_dir.mkdir(parents=True)
    lock = dep.cache_dir.parent / f".{dep.cache_dir.name}.lock"
    lock.write_text("1", encoding="utf-8")                      # another run holds it

    with pytest.raises(deps.DependencyError, match="Another Checkpoint run"):
        with deps._CacheLock(lock, wait=0.3):
            pass
    assert lock.exists()                                         # not ours to remove

    os.utime(lock, (time.time() - deps.STALE_LOCK_SECONDS - 5,) * 2)   # its run was killed
    fetch = FakeFetch(content)
    deps.ensure(dep, env_path=isolated, notify=lambda m: None, fetch=fetch)
    assert len(fetch.urls) == 2 and not lock.exists()


@pytest.mark.parametrize("name, url", [("../evil.c", "https://x.invalid/a"), ("a.c", "http://x.invalid/a")])
def test_dependency_definitions_reject_paths_and_plain_http(tmp_path, name, url):
    with pytest.raises(ValueError):
        deps.Dependency(name="Bad", urls={name: url}, cache_dir=tmp_path, local_setting="X")


def test_the_shipped_dependencies_have_no_invented_hashes():
    # Pinned values must come from a reviewed release; none have been added.
    for dep in (deps.UNITY, deps.JUNIT_CONSOLE):
        assert dep.pinned_sha256 == {} and not dep.fully_pinned


def test_a_users_own_copy_is_preferred(tmp_path, isolated, monkeypatch):
    mine = tmp_path / "my-fakelib"
    mine.mkdir()
    for name in ("a.c", "a.h"):
        (mine / name).write_text("mine\n", encoding="utf-8")
    monkeypatch.setenv("CHECKPOINT_FAKELIB", str(mine))
    monkeypatch.setenv(deps.DOWNLOAD_SETTING, "on")
    fetch = FakeFetch()

    files = deps.ensure(dependency(tmp_path), env_path=isolated, notify=lambda m: None, fetch=fetch)

    assert fetch.urls == [] and files == {"a.c": mine / "a.c", "a.h": mine / "a.h"}


def test_a_users_copy_that_is_incomplete_says_what_is_missing(tmp_path, isolated, monkeypatch):
    mine = tmp_path / "my-fakelib"
    mine.mkdir()
    (mine / "a.c").write_text("mine\n", encoding="utf-8")
    monkeypatch.setenv("CHECKPOINT_FAKELIB", str(mine))

    with pytest.raises(deps.DependencyError, match=r"a\.h is not there"):
        deps.ensure(dependency(tmp_path), env_path=isolated, notify=lambda m: None, fetch=FakeFetch())


def test_a_single_file_dependency_accepts_a_file_path(tmp_path, isolated, monkeypatch):
    jar = tmp_path / "launcher.jar"
    jar.write_bytes(b"PK")
    monkeypatch.setenv("CHECKPOINT_FAKELIB", str(jar))

    files = deps.ensure(dependency(tmp_path, files=("x.jar",)), env_path=isolated, notify=lambda m: None)

    assert files == {"x.jar": jar}


def test_curl_is_https_only_and_its_absence_is_explained(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(deps.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(deps.subprocess, "run", lambda command, **kw: commands.append(command)
                        or subprocess.CompletedProcess(command, 0, "", ""))

    deps._curl_download("https://example.invalid/x", tmp_path / "x", 5)

    assert commands[0][commands[0].index("--proto") + 1] == "=https"
    monkeypatch.setattr(deps.shutil, "which", lambda name: None)
    with pytest.raises(deps.DependencyError, match="curl is needed"):
        deps._curl_download("https://example.invalid/x", tmp_path / "x", 5)


@pytest.mark.parametrize("harness, getter, attr, error_name", [
    ("agent.c_test_harness", "get_unity", "UNITY", "CProjectError"),
    ("agent.java_test_harness", "get_junit_console", "JUNIT_CONSOLE", "JavaProjectError"),
])
def test_the_harnesses_no_longer_download_by_default(tmp_path, isolated, monkeypatch, harness, getter, attr, error_name):
    import importlib
    module = importlib.import_module(harness)
    real = getattr(deps, attr)
    monkeypatch.setattr(deps, attr, dataclasses.replace(real, cache_dir=tmp_path / "cache" / real.cache_dir.name))
    monkeypatch.setattr(deps, "dotenv_values", lambda path: {})
    monkeypatch.setattr(deps, "_curl_download", lambda *a: pytest.fail("downloaded without permission"))

    with pytest.raises(getattr(module, error_name), match="does not download test dependencies"):
        getattr(module, getter)()


def test_the_harnesses_use_an_existing_cache(tmp_path, isolated, monkeypatch):
    from agent import c_test_harness, java_test_harness
    for attr in ("UNITY", "JUNIT_CONSOLE"):
        real = getattr(deps, attr)
        fake = dataclasses.replace(real, cache_dir=tmp_path / attr / real.cache_dir.name)
        fake.cache_dir.mkdir(parents=True)
        for name in fake.urls:
            (fake.cache_dir / name).write_text("cached\n", encoding="utf-8")
        monkeypatch.setattr(deps, attr, fake)
    monkeypatch.setattr(deps, "dotenv_values", lambda path: {})

    assert c_test_harness.get_unity() == deps.UNITY.cache_dir
    assert java_test_harness.get_junit_console() == deps.JUNIT_CONSOLE.cache_dir / deps.JUNIT_CONSOLE_JAR


def test_no_other_module_downloads_with_curl():
    # Every download goes through dependency_cache, which asks first.
    offenders = []
    for path in sorted((REPO / "agent").glob("*.py")):
        if path.name == "dependency_cache.py":
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"""which\(\s*["']curl["']|urlopen\(|urlretrieve\(""", text):
            offenders.append(path.name)
    assert offenders == []


# ---------------------------------------------------------------------------
# Vitest process trees
# ---------------------------------------------------------------------------

def alive(pid: int) -> bool:
    return process_tree.pid_alive(pid)


def wait_until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def tool_with_worker(pid_file: Path, tool_keeps_running: bool):
    """A stand-in for Vitest: starts a worker that sleeps (and shares its pipes)."""
    script = textwrap.dedent(f"""
        import subprocess, sys, time
        worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open({str(pid_file)!r}, "w").write(str(worker.pid))
        print("tool started", flush=True)
        {"time.sleep(60)" if tool_keeps_running else ""}
    """)
    return [sys.executable, "-c", script]


@pytest.fixture
def own_workers():
    """PIDs of worker processes a test started; any still running are stopped afterwards."""
    started = []
    yield started
    for pid in started:
        if alive(pid):
            if WINDOWS:
                subprocess.run([os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe"),
                                "/PID", str(pid), "/F"], capture_output=True, check=False)
            else:
                os.kill(pid, 9)


def test_timeout_stops_the_tool_and_its_workers_and_keeps_the_output(tmp_path, own_workers):
    pid_file = tmp_path / "worker.pid"
    started = time.monotonic()

    with pytest.raises(process_tree.ProcessTimeout) as timeout:
        process_tree.run(tool_with_worker(pid_file, tool_keeps_running=True), timeout=2)

    own_workers.append(int(pid_file.read_text()))
    assert time.monotonic() - started < 15                    # before: waited for the worker
    assert "tool started" in timeout.value.stdout             # diagnostics kept
    assert wait_until(lambda: not alive(own_workers[0]))


def test_a_tool_that_exits_cannot_leave_workers_behind_or_hang_the_run(tmp_path, own_workers):
    pid_file = tmp_path / "worker.pid"
    started = time.monotonic()

    result = process_tree.run(tool_with_worker(pid_file, tool_keeps_running=False), timeout=30)

    own_workers.append(int(pid_file.read_text()))
    assert result.returncode == 0 and "tool started" in result.stdout
    assert time.monotonic() - started < 15                    # before: blocked until the worker ended
    assert wait_until(lambda: not alive(own_workers[0]))


def test_an_unrelated_process_is_never_stopped(tmp_path, own_workers):
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    own_workers.append(bystander.pid)
    try:
        with pytest.raises(process_tree.ProcessTimeout):
            process_tree.run(tool_with_worker(tmp_path / "w.pid", tool_keeps_running=True), timeout=1)
        own_workers.append(int((tmp_path / "w.pid").read_text()))

        assert bystander.poll() is None                       # still running
    finally:
        bystander.kill()
        bystander.wait()


class FakePopen:
    def __init__(self, communicate):
        self._communicate = communicate
        self.pid = 4242
        self.returncode = None
        self.killed = False
        self.stdout = self.stderr = None

    def communicate(self, timeout=None):
        return self._communicate(self, timeout)

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True


def install_fake(monkeypatch, communicate):
    stops, closes = [], []

    class FakeOwned:
        def __init__(self, command, **kwargs):
            self.process = FakePopen(communicate)

        def stop_tree(self):
            stops.append(self.process.pid)
            self.process.returncode = -9

        def close(self):
            closes.append(True)

    monkeypatch.setattr(process_tree, "OwnedProcess", FakeOwned)
    return stops, closes


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit, RuntimeError])
def test_cancellation_stops_the_tree_and_still_propagates(monkeypatch, interruption):
    def communicate(process, timeout):
        if process.returncode is None:
            raise interruption()
        return "", ""

    stops, closes = install_fake(monkeypatch, communicate)

    with pytest.raises(interruption):
        process_tree.run(["vitest"], timeout=60)

    assert stops == [4242] and closes == [True]


def test_windows_without_a_job_uses_taskkill_only_while_the_root_runs(monkeypatch):
    calls = []
    monkeypatch.setattr(process_tree, "IS_WINDOWS", True)
    monkeypatch.setattr(process_tree, "_taskkill", lambda pid: calls.append(pid))
    owned = object.__new__(process_tree.OwnedProcess)
    owned.job = None
    owned.process = FakePopen(lambda p, t: ("", ""))

    owned.stop_tree()                       # running: its PID is still its own
    owned.process.returncode = 0
    owned.stop_tree()                       # exited: the PID may belong to someone else now

    assert calls == [4242]


def test_unix_signals_only_the_runs_own_process_group(monkeypatch):
    sent = []
    alive_checks = iter([True, True, False])
    monkeypatch.setattr(process_tree, "IS_WINDOWS", False)
    monkeypatch.setattr(process_tree, "GRACE_SECONDS", 0)
    monkeypatch.setattr(process_tree.os, "killpg", lambda pgid, sig: sent.append((pgid, sig)), raising=False)
    monkeypatch.setattr(process_tree, "_group_alive", lambda pgid: next(alive_checks, False))
    owned = object.__new__(process_tree.OwnedProcess)
    owned.job = None
    owned.process = FakePopen(lambda p, t: ("", ""))

    owned.stop_tree()

    assert [pgid for pgid, _ in sent] == [4242, 4242]          # the run's group, nothing else
    assert sent[0][1] == process_tree.signal.SIGTERM
    assert sent[1][1] == getattr(process_tree.signal, "SIGKILL", 9)


def test_new_processes_get_their_own_group_or_job(monkeypatch):
    seen = {}

    def fake_popen(command, **kwargs):
        seen.update(kwargs)
        return FakePopen(lambda p, t: ("", ""))

    monkeypatch.setattr(process_tree.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(process_tree, "IS_WINDOWS", False)
    process_tree.OwnedProcess(["vitest"])
    assert seen.get("start_new_session") is True and seen["stdin"] == subprocess.DEVNULL


def test_js_timeout_message_keeps_vitest_output(tmp_path, monkeypatch):
    monkeypatch.setattr(js.process_tree, "run", lambda command, **kw: (_ for _ in ()).throw(
        process_tree.ProcessTimeout(300, "RUN  v3\n✓ UT_1", "worker still busy")))
    workspace = SimpleNamespace(write=lambda case: tmp_path / "UT_1.test.js")

    with pytest.raises(RuntimeError) as error:
        js._execute_vitest("node", Path("vitest.mjs"), tmp_path, workspace, [object()], tmp_path / "r.json")

    message = str(error.value)
    assert "timeout" in message and "processes were stopped" in message
    assert "worker still busy" in message and "UT_1" in message


def test_pid_alive_reads_without_signalling():
    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    assert process_tree.pid_alive(os.getpid()) is True
    assert process_tree.pid_alive(finished.pid) is False
    assert process_tree.pid_alive(0) is False


# ---------------------------------------------------------------------------
# Generated-folder safety
# ---------------------------------------------------------------------------

TEST_BODY = 'it("adds", () => {\n  expect(add(1, 2)).toBe(3);\n});'
IMPORTS = ['import { it, expect } from "vitest";', 'import { add } from "../src/calc.js";']


def case(name="1"):
    cases, _ = js.make_cases("UT", [(name, SimpleNamespace(unit_test=TEST_BODY, imports=IMPORTS))],
                             body_of=lambda t: t.unit_test, imports_of=lambda t: t.imports)
    return cases[0]


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    (root / "src" / "calc.js").write_text("export const add = (a, b) => a + b;\n", encoding="utf-8")
    return root


ENDED_RUN_PID = 4_000_002


@pytest.fixture
def dead_owner(monkeypatch):
    """The process of the run that left a folder behind has ended."""
    monkeypatch.setattr(js.process_tree, "pid_alive", lambda pid: False)


def leftover(project, *names):
    """A folder exactly as a run killed before cleanup leaves it."""
    workspace = js.GeneratedTestDirectory(project).__enter__()
    for name in names or ("1",):
        workspace.write(case(name))
    manifest_path = workspace.path / js.GENERATED_MANIFEST
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["owner_pid"] = ENDED_RUN_PID                 # that run's process, not this one
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return workspace.path


def forge(project, name, files, manifest=None):
    folder = project / (js.GENERATED_DIR_PREFIX + name)
    folder.mkdir()
    (folder / GENERATED_MARKER).write_text("Generated by Checkpoint.\n", encoding="utf-8")
    for file_name, text in files.items():
        (folder / file_name).write_text(text, encoding="utf-8")
    if manifest is not None:
        (folder / js.GENERATED_MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")
    return folder


def test_a_name_and_marker_alone_do_not_authorise_deletion(project, dead_owner):
    folder = forge(project, "forged", {"UT_1.test.js": "// someone's test\n"})

    removed, warnings = js.remove_stale_generated_directories(project)

    assert removed == [] and (folder / "UT_1.test.js").exists()
    assert any("no readable record" in w for w in warnings)


def test_only_recorded_unchanged_files_are_removed(project, dead_owner):
    folder = leftover(project, "1", "2")
    (folder / "UT_2.test.js").write_text("// edited by the user\n", encoding="utf-8")
    (folder / "notes.md").write_text("mine\n", encoding="utf-8")
    (folder / "sub").mkdir()

    removed, warnings = js.remove_stale_generated_directories(project)

    assert removed == []
    assert not (folder / "UT_1.test.js").exists()                         # ours, unchanged
    assert (folder / "UT_2.test.js").read_text(encoding="utf-8") == "// edited by the user\n"
    assert (folder / "notes.md").exists() and (folder / "sub").is_dir()   # unknown: kept
    assert (folder / GENERATED_MARKER).exists()                           # still skipped by crawlers
    assert any("changed after Checkpoint wrote them" in w for w in warnings)


def test_a_manifest_cannot_point_outside_its_folder(project, dead_owner):
    target = project / "src" / "calc.js"
    digest = js._sha256(target)
    forge(project, "traversal", {}, manifest={"owner_pid": 1, "files": {
        "../src/calc.js": digest, str(target): digest, "..": digest, GENERATED_MARKER: "x"}})

    js.remove_stale_generated_directories(project)

    assert target.read_text(encoding="utf-8") == "export const add = (a, b) => a + b;\n"


def test_a_folder_still_in_use_by_another_run_is_left_alone(project, monkeypatch):
    folder = leftover(project)
    monkeypatch.setattr(js.process_tree, "pid_alive", lambda pid: pid == ENDED_RUN_PID)   # still running

    removed, warnings = js.remove_stale_generated_directories(project)

    assert removed == [] and warnings == [] and any(folder.glob("*.test.js"))


def make_link_to_folder(link: Path, target: Path):
    try:
        if WINDOWS:
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            os.symlink(target, link, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"cannot create a folder link here: {error}")


def test_a_linked_folder_outside_the_project_is_never_entered(project, tmp_path, dead_owner):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    victim = outside / "UT_1.test.js"
    victim.write_text("// outside the project\n", encoding="utf-8")
    (outside / GENERATED_MARKER).write_text("x\n", encoding="utf-8")
    (outside / js.GENERATED_MANIFEST).write_text(
        json.dumps({"owner_pid": 1, "files": {"UT_1.test.js": js._sha256(victim)}}), encoding="utf-8")
    make_link_to_folder(project / (js.GENERATED_DIR_PREFIX + "link"), outside)

    removed, _ = js.remove_stale_generated_directories(project)

    assert removed == [] and victim.exists()


def test_a_file_link_inside_the_folder_is_not_followed(project, tmp_path, dead_owner):
    folder = leftover(project)
    real = folder / "UT_1.test.js"
    user_file = project / "src" / "calc.js"
    digest = js._sha256(user_file)
    real.unlink()
    try:
        os.symlink(user_file, real)
    except OSError as error:
        pytest.skip(f"cannot create a file symlink here: {error}")
    manifest = json.loads((folder / js.GENERATED_MANIFEST).read_text(encoding="utf-8"))
    manifest["files"]["UT_1.test.js"] = digest
    (folder / js.GENERATED_MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")

    js.remove_stale_generated_directories(project)

    assert user_file.read_text(encoding="utf-8") == "export const add = (a, b) => a + b;\n"
    assert real.is_symlink()                                              # kept, not followed


def test_a_folder_swapped_for_a_link_during_the_run_is_not_cleaned(project, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    with js.GeneratedTestDirectory(project) as workspace:
        written = workspace.write(case())
        victim = outside / written.name
        victim.write_bytes(written.read_bytes())                          # same name, same content
        moved = project / "moved-away"
        workspace.path.rename(moved)
        make_link_to_folder(workspace.path, outside)

    assert victim.exists()
    assert any("was replaced during the run" in w for w in workspace.warnings)


def test_cleanup_problems_stay_warnings_and_remove_nothing_else(project, monkeypatch):
    before = sorted(p.relative_to(project) for p in project.rglob("*"))
    monkeypatch.setattr(js, "_remove_file", lambda path: f"Could not remove {path.name}: PermissionError.")

    with js.GeneratedTestDirectory(project) as workspace:
        workspace.write(case())

    assert any("PermissionError" in w for w in workspace.warnings)
    assert (project / "src" / "calc.js").exists()
    after = sorted(p.relative_to(project) for p in project.rglob("*") if workspace.path not in p.parents and p != workspace.path)
    assert after == before


def test_a_normal_run_leaves_no_trace(project):
    before = sorted(p.relative_to(project) for p in project.rglob("*"))

    with js.GeneratedTestDirectory(project) as workspace:
        workspace.write(case("1"))
        workspace.write(case("2"))
        manifest = json.loads((workspace.path / js.GENERATED_MANIFEST).read_text(encoding="utf-8"))
        assert set(manifest["files"]) == {"UT_1.test.js", "UT_2.test.js"}
        assert manifest["owner_pid"] == os.getpid()

    assert workspace.warnings == []
    assert sorted(p.relative_to(project) for p in project.rglob("*")) == before

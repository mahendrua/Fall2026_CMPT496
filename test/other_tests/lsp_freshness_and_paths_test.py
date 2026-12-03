"""
@file lsp_freshness_and_paths_test.py
@brief Regression tests for pre-merge audit items M3 and M4.

M3: saved LSP context was reused forever. An agent step loaded whatever was
    saved, even after the project's source files had changed.
M4: LSP context put absolute paths in AI prompts ("File: C:\\Users\\<name>\\
    ...\\Pricing.cs" for every rule's source file, and file:// URIs for
    definitions and references), naming the user's account and folders.

Temporary projects and synthetic LSP data only. No language server, AI or
network.
"""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

import backend.commands as commands_module  # noqa: E402
import lsp.symbols as symbols  # noqa: E402
from agent import UT_agent  # noqa: E402
from agent.structured_output.UT_output import ValidatedRule  # noqa: E402
from lsp import formatter  # noqa: E402
from lsp.collector import collect_codebase_context_sync  # noqa: E402
from lsp.context import CodebaseContext, FileContext  # noqa: E402
from lsp.context_storage import (  # noqa: E402
    ContextStorageError,
    StaleContextError,
    get_context_storage_dir,
    load_codebase_context,
    save_codebase_context,
)
from lsp.freshness import compare, source_fingerprint  # noqa: E402
from lsp.models import Definition, DocumentSymbol, Location, Position, Range  # noqa: E402
from lsp.paths import OUTSIDE, prompt_path  # noqa: E402
from lsp.retriever import retrieve_lsp_context  # noqa: E402

BS = "\\"
ZERO = Range(start=Position(line=0, character=0), end=Position(line=0, character=1))


def win(path):
    return path.replace("/", BS)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "node_modules" / "lib").mkdir(parents=True)
    (root / "src" / "Cart.cs").write_text("public class Cart { }\n", encoding="utf-8")
    (root / "src" / "Order.cs").write_text("public class Order { }\n", encoding="utf-8")
    (root / "README.md").write_text("docs\n", encoding="utf-8")
    (root / "node_modules" / "lib" / "vendor.js").write_text("var v = 1;\n", encoding="utf-8")
    return root


@pytest.fixture
def no_servers(monkeypatch):
    """Checking freshness must never start a server or any process."""
    import lsp.manager as manager

    def refuse(*args, **kwargs):
        raise AssertionError("no language server or process may be started")

    monkeypatch.setattr(manager.LSPManager, "__init__", refuse)
    monkeypatch.setattr(manager, "load_client_classes", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)


def save(project, out):
    context = CodebaseContext(codebase_path=project.resolve())
    context.source_fingerprint = source_fingerprint(project)
    return save_codebase_context(context, output_dir=out)


def bump_mtime(path, seconds=5):
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + seconds * 1_000_000_000))


# ---------------------------------------------------------------------------
# M3: freshness
# ---------------------------------------------------------------------------

def test_unchanged_project_loads(project, tmp_path, no_servers):
    save(project, tmp_path / "out")

    assert load_codebase_context(project, output_dir=tmp_path / "out") is not None


def test_modified_file_makes_context_stale(project, tmp_path, no_servers):
    save(project, tmp_path / "out")
    (project / "src" / "Cart.cs").write_text("public class Cart { public int N; }\n", encoding="utf-8")

    with pytest.raises(StaleContextError, match=r"\(1 modified\)"):
        load_codebase_context(project, output_dir=tmp_path / "out")


def test_same_size_edit_is_caught_by_the_content_hash(project, tmp_path, no_servers):
    save(project, tmp_path / "out")
    cart = project / "src" / "Cart.cs"
    cart.write_text("public class Kart { }\n", encoding="utf-8")     # same length
    bump_mtime(cart)

    with pytest.raises(StaleContextError, match="1 modified"):
        load_codebase_context(project, output_dir=tmp_path / "out")


def test_touch_or_checkout_without_content_change_stays_fresh(project, tmp_path, no_servers):
    save(project, tmp_path / "out")
    bump_mtime(project / "src" / "Cart.cs")

    assert load_codebase_context(project, output_dir=tmp_path / "out") is not None


def test_added_file_makes_context_stale(project, tmp_path):
    save(project, tmp_path / "out")
    (project / "src" / "Refund.cs").write_text("class Refund { }\n", encoding="utf-8")

    with pytest.raises(StaleContextError, match=r"\(1 added\)"):
        load_codebase_context(project, output_dir=tmp_path / "out")


def test_deleted_file_makes_context_stale(project, tmp_path):
    save(project, tmp_path / "out")
    (project / "src" / "Order.cs").unlink()

    with pytest.raises(StaleContextError, match=r"\(1 deleted\)"):
        load_codebase_context(project, output_dir=tmp_path / "out")


def test_renamed_file_makes_context_stale(project, tmp_path):
    save(project, tmp_path / "out")
    (project / "src" / "Order.cs").rename(project / "src" / "PurchaseOrder.cs")

    with pytest.raises(StaleContextError, match=r"\(1 added, 1 deleted\)"):
        load_codebase_context(project, output_dir=tmp_path / "out")


def test_files_lsp_does_not_cover_do_not_make_context_stale(project, tmp_path):
    save(project, tmp_path / "out")
    (project / "README.md").write_text("new docs\n", encoding="utf-8")
    (project / "node_modules" / "lib" / "vendor.js").write_text("var v = 2;\n", encoding="utf-8")

    assert load_codebase_context(project, output_dir=tmp_path / "out") is not None


def test_another_project_cannot_reuse_saved_context(project, tmp_path):
    out = tmp_path / "out"
    save(project, out)
    other = tmp_path / "other"
    other.mkdir()
    (other / "Cart.cs").write_text("public class Cart { }\n", encoding="utf-8")

    # Stored per project: the other project has none of its own.
    assert load_codebase_context(other, output_dir=out) is None

    # Even when the files are copied into its storage folder.
    import shutil
    target = get_context_storage_dir(other, out)
    shutil.copytree(get_context_storage_dir(project, out), target)
    with pytest.raises(ContextStorageError, match="different codebase"):
        load_codebase_context(other, output_dir=out)


def test_context_saved_before_change_tracking_is_not_used(project, tmp_path):
    import json

    saved = save(project, tmp_path / "out")
    metadata_file = saved.parent / "metadata.json"
    metadata = json.loads(metadata_file.read_text(encoding="utf-8"))
    metadata["schema_version"] = 1
    del metadata["source_fingerprint"]
    metadata_file.write_text(json.dumps(metadata), encoding="utf-8")

    with pytest.raises(ContextStorageError, match="older version of Checkpoint.*Create LSP Context again"):
        load_codebase_context(project, output_dir=tmp_path / "out")


def test_unreadable_fingerprint_is_rejected():
    with pytest.raises(ValueError):
        compare({"version": 99}, ".")


def test_a_file_changed_during_collection_leaves_the_context_stale(project, tmp_path, monkeypatch):
    monkeypatch.setattr(symbols, "dotenv_values", lambda path: {})
    monkeypatch.setenv(symbols.SETTING, "on")

    class ChangingManager:
        failed = {}

        def __init__(self, root, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def get_file_context(self, path):
            path.write_text(path.read_text(encoding="utf-8") + "// edited\n", encoding="utf-8")
            return FileContext(file_path=path, language="csharp")

    context = collect_codebase_context_sync(project, manager_factory=ChangingManager)
    save_codebase_context(context, output_dir=tmp_path / "out")

    with pytest.raises(StaleContextError, match="2 modified"):
        load_codebase_context(project, output_dir=tmp_path / "out")


# ---------------------------------------------------------------------------
# M3: what agent steps do with it
# ---------------------------------------------------------------------------

@pytest.fixture
def step_loader(monkeypatch, tmp_path):
    """commands.load_lsp_context with storage under tmp_path, recording progress."""
    out = tmp_path / "out"
    lines = []
    monkeypatch.setattr(commands_module, "load_codebase_context",
                        lambda codebase: load_codebase_context(codebase, output_dir=out))
    monkeypatch.setattr(commands_module, "progress", lambda message, *a, **k: lines.append(message))
    monkeypatch.setattr(symbols, "dotenv_values", lambda path: {})
    return out, lines


def test_stale_context_is_skipped_with_a_useful_warning(project, step_loader, monkeypatch, no_servers):
    out, lines = step_loader
    monkeypatch.setenv(symbols.SETTING, "on")
    save(project, out)
    (project / "src" / "Cart.cs").write_text("public class Cart { int n; }\n", encoding="utf-8")

    assert commands_module.load_lsp_context(str(project)) is None
    (warning,) = lines
    assert "out of date" in warning and "1 modified" in warning
    assert "Run Create LSP Context again" in warning and "continues without LSP context" in warning


def test_fresh_context_reaches_agent_steps(project, step_loader, monkeypatch, no_servers):
    out, lines = step_loader
    monkeypatch.setenv(symbols.SETTING, "on")
    save(project, out)

    assert commands_module.load_lsp_context(str(project)) is not None
    assert lines == []


def test_disabled_lsp_never_loads_or_checks_saved_context(project, step_loader, monkeypatch, no_servers):
    out, _ = step_loader
    monkeypatch.delenv(symbols.SETTING, raising=False)
    save(project, out)
    monkeypatch.setattr(commands_module, "load_codebase_context",
                        lambda codebase: (_ for _ in ()).throw(AssertionError("must not load")))

    assert commands_module.load_lsp_context(str(project)) is None


# ---------------------------------------------------------------------------
# M4: paths in prompts
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path, root, expected", [
    (win("C:/Users/aryan/proj/src/Cart.cs"), win("C:/Users/aryan/proj"), "src/Cart.cs"),
    (win("c:/users/ARYAN/Proj/src/Cart.cs"), win("C:/Users/aryan/proj"), "src/Cart.cs"),     # case
    ("file:///C:/Users/aryan/proj/src/Cart.cs", win("C:/Users/aryan/proj"), "src/Cart.cs"),  # LSP URI
    ("file:///c%3A/Users/aryan/proj/src/My%20Cart.cs", win("C:/Users/aryan/proj"), "src/My Cart.cs"),
    (win("src/orders/Cart.cs"), win("C:/Users/aryan/proj"), "src/orders/Cart.cs"),
    (BS * 2 + win("server/share/proj/a.cs"), BS * 2 + win("server/share/proj"), "a.cs"),       # UNC
])
def test_windows_paths_become_project_relative(path, root, expected):
    assert prompt_path(path, root) == expected


@pytest.mark.parametrize("path, root, expected", [
    ("/home/aryan/proj/src/Cart.py", "/home/aryan/proj", "src/Cart.py"),
    ("file:///home/aryan/proj/src/Cart.py", "/home/aryan/proj", "src/Cart.py"),
    ("src/./orders/../Cart.py", "/home/aryan/proj", "src/Cart.py"),
    ("/home/aryan/proj", "/home/aryan/proj", "."),
])
def test_unix_paths_become_project_relative(path, root, expected):
    assert prompt_path(path, root) == expected


@pytest.mark.parametrize("path, root", [
    (win("C:/Users/aryan/other/Lib.cs"), win("C:/Users/aryan/proj")),
    (win("D:/proj/src/Lib.cs"), win("C:/proj")),                          # another drive
    ("/home/aryan/proj/../secret/Lib.cs", "/home/aryan/proj"),             # climbs out
    ("/home/aryan/projX/Lib.cs", "/home/aryan/proj"),                      # name prefix only
    ("../../etc/Lib.cs", "/home/aryan/proj"),                              # relative escape
    ("/home/aryan/proj/Lib.cs", win("C:/Users/aryan/proj")),               # POSIX vs Windows
])
def test_paths_outside_the_project_show_only_the_file_name(path, root):
    shown = prompt_path(path, root)

    assert shown == f"{OUTSIDE}/Lib.cs"
    assert "aryan" not in shown


def test_without_a_project_root_only_the_file_name_is_shown():
    assert prompt_path(win("C:/Users/aryan/proj/src/Cart.cs")) == ".../Cart.cs"


def test_symlinks_are_resolved_before_deciding(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    outside = tmp_path / "private" / "Secret.cs"
    outside.parent.mkdir()
    outside.write_text("class Secret {}\n", encoding="utf-8")
    link = root / "Linked.cs"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")

    assert prompt_path(link, root) == f"{OUTSIDE}/Secret.cs"


def symbol(name, kind="class", children=()):
    return DocumentSymbol(name=name, kind=kind, range=ZERO, selection_range=ZERO, children=list(children))


@pytest.fixture
def private_project(tmp_path):
    """A project under a folder named after a user, with LSP context in it."""
    root = (tmp_path / "Users" / "privateuser" / "shop").resolve()
    (root / "src").mkdir(parents=True)
    context = CodebaseContext(codebase_path=root)

    pricing = FileContext(file_path=root / "src" / "Pricing.cs", language="csharp",
                          symbols=[symbol("Pricing", children=[symbol("Discount", "method")])])
    pricing.definitions = [
        Definition(location=Location(file_path=(root / "src" / "Tax.cs").as_uri(), range=ZERO)),
        Definition(location=Location(file_path=(tmp_path / "Users" / "privateuser" / "lib" / "Ext.cs").as_uri(),
                                     range=ZERO)),
    ]
    context.files[str(Path("src") / "Pricing.cs")] = pricing
    context.files[str(Path("src") / "Tax.cs")] = FileContext(
        file_path=root / "src" / "Tax.cs", language="csharp", symbols=[symbol("Tax")])
    return root, context


def test_retrieved_lsp_context_has_no_local_folders(private_project):
    root, context = private_project

    text = "\n\n".join(retrieve_lsp_context(context, ["src/Pricing.cs"]))

    assert "File: src/Pricing.cs" in text
    assert "- src/Tax.cs: line 1" in text and f"- {OUTSIDE}/Ext.cs: line 1" in text
    assert "privateuser" not in text and "file:" not in text
    # The file:// definition still finds the related file.
    assert "[LSP RELATED FILE]\nFile: src/Tax.cs" in text


def test_directory_and_file_summary_context_have_no_local_folders(private_project):
    root, context = private_project

    directory = formatter.format_directory_context(context.files, ".", root=root)
    one_file = formatter.format_file_context(context.files[str(Path("src") / "Pricing.cs")], root=root)

    for text in (directory, one_file):
        assert "privateuser" not in text and "file:" not in text
    assert "FILE: src/Pricing.cs" in directory


def test_unit_test_prompt_has_no_local_folders(private_project):
    root, context = private_project
    sent = {}

    class FakeLLM:
        async def ainvoke(self, messages):
            sent["prompt"] = "\n".join(str(content) for _role, content in messages)
            return SimpleNamespace(imports=[], unit_test="test")

    rule = ValidatedRule.model_validate(dict(
        id=1, rule="Discounts never exceed the order total.", source_directory="src",
        source_file_paths=["src/Pricing.cs"], explanation={"evidence": {}, "reasoning": "r"},
    ))
    lsp_items = retrieve_lsp_context(context, rule.source_file_paths)

    asyncio.run(UT_agent._generate_single_test(
        FakeLLM(), rule, ["CODE"], ["SUMMARY"], "csharp", lsp_context=lsp_items))

    assert "File: src/Pricing.cs" in sent["prompt"]
    assert "privateuser" not in sent["prompt"] and str(root) not in sent["prompt"]


def test_budgets_and_priority_still_hold_with_relative_paths(private_project):
    root, context = private_project
    for i in range(30):
        key = str(Path("src") / f"Big{i:02}.cs")
        context.files[key] = FileContext(file_path=root / key, language="csharp",
                                         symbols=[symbol(f"Big{i}", children=[symbol(f"M{j}", "method")
                                                                              for j in range(40)])])
    context.files[str(Path("src") / "Pricing.cs")].definitions = [
        Definition(location=Location(file_path=(root / "src" / f"Big{i:02}.cs").as_uri(), range=ZERO))
        for i in range(30)
    ]

    items = retrieve_lsp_context(context, ["src/Pricing.cs"], max_related_files=30, max_chars=2_500)

    assert len("\n\n".join(items)) <= 2_500
    assert items[0].startswith("[LSP SOURCE FILE]\nFile: src/Pricing.cs")
    assert "privateuser" not in "\n\n".join(items)

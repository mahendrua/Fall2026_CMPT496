"""
@file lsp_relations_test.py
@brief LSP definitions and references (audit M2), with simulated servers.

No language server runs: the clients below answer from fixed data shaped
like lsp-client's results (Location and LocationLink objects).
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

try:
    import lsp_client  # noqa: F401  (optional; not installed in the offline test environment)
except ImportError:
    # Only lsp_client.Position is imported by lsp/base_client.py; nothing
    # here talks to a server.
    import types
    stub = types.ModuleType("lsp_client")
    stub.Position = lambda line, character: SimpleNamespace(line=line, character=character)
    sys.modules["lsp_client"] = stub
    REAL_LSP_CLIENT = False
else:
    REAL_LSP_CLIENT = True

from lsp import relations  # noqa: E402
from lsp.base_client import LSPClient  # noqa: E402

if not REAL_LSP_CLIENT:
    # Other tests skip when lsp_client is missing; do not let the stub change that.
    del sys.modules["lsp_client"]
from lsp.context import FileContext  # noqa: E402
from lsp.formatter import format_file_context  # noqa: E402
from lsp.models import Definition, DocumentSymbol, Location, Position, Range, Reference  # noqa: E402


def rng(line):
    return Range(start=Position(line=line, character=4), end=Position(line=line, character=9))


def symbol(name, kind, line, children=()):
    return DocumentSymbol(name=name, kind=kind, range=rng(line), selection_range=rng(line), children=list(children))


def loc(path, line):
    return Location(file_path=Path(path).as_uri(), range=rng(line))


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    for name in ("cart.py", "checkout.py", "pricing.py"):
        (root / "src" / name).write_text("# code\n", encoding="utf-8")
    return root.resolve()


class FakeClient:
    def __init__(self, definitions=None, references=None, capabilities=None, fail=None):
        self.definitions = definitions or {}
        self.references = references or {}
        self.capabilities = capabilities
        self.fail = fail or {}
        self.calls = []

    def supports(self, provider):
        if self.capabilities is None:
            return None
        return provider in self.capabilities

    async def get_definitions(self, file_path, line, character):
        self.calls.append(("definition", line))
        if "definition" in self.fail:
            raise self.fail["definition"]
        return [Definition(location=l) for l in self.definitions.get(line, [])]

    async def get_references(self, file_path, line, character):
        self.calls.append(("references", line))
        if "references" in self.fail:
            raise self.fail["references"]
        return [Reference(location=l) for l in self.references.get(line, [])]


def collect(client, file_path, root, symbols, budget=None):
    return asyncio.run(relations.collect_relations(
        client, "python", file_path, root, symbols, budget or relations.RelationBudget()))


def test_cross_file_definitions_and_references_are_collected_with_their_symbol(project):
    cart = project / "src" / "cart.py"
    symbols = [symbol("Cart", 5, 0, [symbol("add", 6, 2)])]
    client = FakeClient(
        capabilities={"definitionProvider", "referencesProvider"},
        references={0: [loc(project / "src" / "checkout.py", 3), loc(cart, 0)],          # own file dropped
                    2: [loc(project / "src" / "checkout.py", 9), loc(project / "src" / "checkout.py", 9)]},
        definitions={2: [loc(project / "src" / "pricing.py", 1)]},
    )

    definitions, references = collect(client, cart, project, symbols)

    assert [(Path(r.location.file_path).name if False else r.symbol, r.location.range.start.line) for r in references] == \
        [("Cart", 3), ("Cart.add", 9)]                                                    # deduplicated
    assert [(d.symbol, d.location.range.start.line) for d in definitions] == [("Cart.add", 1)]


def test_locations_outside_the_project_are_never_kept(project, tmp_path):
    outside = tmp_path / "site-packages" / "lib.py"
    outside.parent.mkdir()
    outside.write_text("", encoding="utf-8")
    client = FakeClient(capabilities={"referencesProvider"},
                        references={0: [loc(outside, 1), Location(file_path="file:///C:/Users/x/secret.py", range=rng(1))]})

    _, references = collect(client, project / "src" / "cart.py", project, [symbol("Cart", 5, 0)])

    assert references == []


def test_servers_without_the_capability_are_not_asked(project):
    client = FakeClient(capabilities=set())

    definitions, references = collect(client, project / "src" / "cart.py", project, [symbol("Cart", 5, 0)])

    assert client.calls == [] and definitions == [] and references == []


def test_a_failing_request_type_is_turned_off_and_symbols_continue(project):
    budget = relations.RelationBudget()
    client = FakeClient(fail={"definition": NotImplementedError("method not found")},
                        references={0: [loc(project / "src" / "checkout.py", 2)]})
    symbols = [symbol("Cart", 5, 0), symbol("Order", 5, 4)]

    _, references = collect(client, project / "src" / "cart.py", project, symbols, budget)

    assert [c for c in client.calls if c[0] == "definition"] == [("definition", 0)]        # tried once
    assert ("python", "definitionProvider") in budget.off
    assert len(references) == 1


def test_timeouts_propagate_to_the_callers_limits(project):
    client = FakeClient(fail={"definition": TimeoutError()})
    with pytest.raises(TimeoutError):
        collect(client, project / "src" / "cart.py", project, [symbol("Cart", 5, 0)])


def test_the_run_budget_caps_requests(project):
    budget = relations.RelationBudget(requests=3)
    client = FakeClient()
    symbols = [symbol(f"C{i}", 5, i) for i in range(5)]

    collect(client, project / "src" / "cart.py", project, symbols, budget)

    assert len(client.calls) == 3 and budget.requests == 0


def test_useful_symbols_come_first_and_private_ones_are_skipped():
    symbols = [
        symbol("helper", 12, 0),
        symbol("_private", 12, 1),
        symbol("CONSTANT", 14, 2),                                   # constants are not asked about
        symbol("Cart", 5, 3, [symbol("add", 6, 4), symbol("_secret", 6, 5)]),
    ]

    names = [name for name, _ in relations.prioritized_symbols(symbols, limit=10)]

    assert names == ["Cart", "helper", "Cart.add"]


def test_location_links_and_single_locations_are_converted():
    client = object.__new__(LSPClient)
    link = SimpleNamespace(target_uri="file:///p/a.py", target_selection_range=rng(7), target_range=rng(6))
    plain = SimpleNamespace(uri="file:///p/b.py", range=rng(2))

    assert client._convert_location(link).range.start.line == 7
    assert client._convert_location(plain).file_path == "file:///p/b.py"
    assert LSPClient._as_list(None) == [] and LSPClient._as_list(plain) == [plain]


@pytest.mark.parametrize("capabilities, expected", [
    (SimpleNamespace(definition_provider=True, references_provider=None), (True, False)),
    ({"definitionProvider": False, "referencesProvider": {"workDoneProgress": False}}, (False, True)),
    (None, (None, None)),
])
def test_capabilities_are_read_from_the_client(capabilities, expected):
    client = object.__new__(LSPClient)
    client._client = SimpleNamespace(server_capabilities=capabilities)

    assert (client.supports("definitionProvider"), client.supports("referencesProvider")) == expected


def test_prompts_show_relative_paths_and_the_symbol(project):
    context = FileContext(
        file_path=project / "src" / "cart.py", language="python", symbols=[symbol("Cart", 5, 0)],
        definitions=[Definition(location=loc(project / "src" / "pricing.py", 1), symbol="Cart.add")],
        references=[Reference(location=loc(project / "src" / "checkout.py", 3), symbol="Cart")],
    )

    text = format_file_context(context, root=project)

    assert "Definitions in other files:\n- src/pricing.py: line 2 (Cart.add)" in text
    assert "Used in other files (references):\n- src/checkout.py: line 4 (Cart)" in text
    assert str(project) not in text and project.as_uri() not in text


def test_manager_adds_relations_and_keeps_symbols_when_relations_fail(project, monkeypatch):
    from lsp import manager as manager_module

    class Client(FakeClient):
        async def open_file(self, path, text):
            pass

        async def get_document_symbols(self, path):
            return [symbol("Cart", 5, 0)]

    for failing, expected_refs in ((False, 1), (True, 0)):
        client = Client(references={0: [loc(project / "src" / "checkout.py", 3)]},
                        fail={"references": RuntimeError("boom")} if failing else None)
        lsp = manager_module.LSPManager(project, client_classes={})
        monkeypatch.setattr(lsp, "get_language", lambda path: "python")

        async def start(language, client=client):
            return client

        monkeypatch.setattr(lsp, "start_client", start)
        context = asyncio.run(lsp.get_file_context(project / "src" / "cart.py"))

        assert [s.name for s in context.symbols] == ["Cart"]
        assert len(context.references) == expected_refs


def test_saved_context_round_trips_relations_and_has_a_new_schema(project):
    from lsp import context_storage

    assert context_storage.SCHEMA_VERSION == 3
    ref = Reference(location=loc(project / "src" / "checkout.py", 3), symbol="Cart")
    assert Reference.model_validate(ref.model_dump(mode="json")).symbol == "Cart"
    assert Reference.model_validate({"location": ref.location.model_dump(mode="json")}).symbol is None

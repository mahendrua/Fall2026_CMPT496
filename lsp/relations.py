"""
@file relations.py
@brief Definitions and references for a file's most useful symbols (audit M2).

@details
After a file's document symbols are collected, LSPManager asks the language
server where a few of them are defined and used, so the retriever can pull in
related files and the prompts can show how files connect.

Kept small on purpose:
  - Only servers that advertise definitionProvider / referencesProvider are
    asked. When the capabilities cannot be read, one failure turns the
    request type off for that language for the rest of the run.
  - Only a few symbols per file are asked about (types first, then public
    functions and methods), and the whole run has a request budget.
  - Only locations inside the project and in other files are kept: a symbol's
    own declaration and same-file uses add nothing the symbols do not show.
  - Results are deduplicated and capped per file (lsp/formatter.py budgets).

Paths stay as the server sent them (file:// URIs); they are made
project-relative by lsp.paths.prompt_path when formatted for a prompt.
"""

from __future__ import annotations

import logging
from pathlib import Path

from lsp.paths import local_path

logger = logging.getLogger(__name__)

# Per file and per run. A request is one definition or references call.
MAX_SYMBOLS_PER_FILE = 6
MAX_LOCATIONS_PER_FILE = 40
MAX_REQUESTS_PER_RUN = 240

# Symbol kinds worth asking about, in priority order. Kinds are LSP
# SymbolKind numbers (lsp-client gives .kind.value) or their names.
_KIND_PRIORITY = {
    5: 0, "class": 0, 11: 0, "interface": 0, 23: 0, "struct": 0, 10: 1, "enum": 1,
    12: 2, "function": 2, 6: 3, "method": 3, 9: 3, "constructor": 3,
}


def _kind_rank(kind) -> int | None:
    key = kind.lower() if isinstance(kind, str) else kind
    return _KIND_PRIORITY.get(key)


def _looks_private(name: str) -> bool:
    return not name or name.startswith(("_", "#")) or name in ("constructor", "__init__")


def prioritized_symbols(symbols, limit: int = MAX_SYMBOLS_PER_FILE):
    """
    The symbols to ask about: types, then top-level functions, then members
    of those types; private-looking names skipped. Returns (qualified name,
    symbol) pairs, at most `limit`.
    """
    candidates = []
    order = 0

    def walk(items, owner, depth):
        nonlocal order
        for symbol in items or []:
            name = getattr(symbol, "name", "") or ""
            rank = _kind_rank(getattr(symbol, "kind", None))
            qualified = f"{owner}.{name}" if owner else name
            if rank is not None and not _looks_private(name):
                candidates.append((rank + depth * 2, order, qualified, symbol))
                order += 1
            if depth < 1:
                walk(getattr(symbol, "children", None), qualified, depth + 1)

    walk(symbols, "", 0)
    candidates.sort(key=lambda item: (item[0], item[1]))
    return [(qualified, symbol) for _, _, qualified, symbol in candidates[:limit]]


def _resolved(path_text: str) -> Path | None:
    try:
        return Path(local_path(path_text)).resolve()
    except (OSError, ValueError, TypeError):
        return None


def keep_location(location, file_path: Path, codebase_path: Path) -> bool:
    """Inside the project, and not in the file being collected."""
    target = _resolved(getattr(location, "file_path", ""))
    if target is None or target == file_path:
        return False
    try:
        target.relative_to(codebase_path)
    except ValueError:
        return False
    return True


def merge(items, symbol_name, file_path: Path, codebase_path: Path, seen: set, limit: int):
    """Items (Definition/Reference) to keep: in the project, other files, new, within limit."""
    kept = []
    for item in items or []:
        location = getattr(item, "location", None)
        if location is None or not keep_location(location, file_path, codebase_path):
            continue
        key = (str(_resolved(location.file_path)).lower(), location.range.start.line)
        if key in seen or len(seen) >= limit:
            continue
        seen.add(key)
        item.symbol = symbol_name
        kept.append(item)
    return kept


class RelationBudget:
    """Which request types a language still gets, and how many requests the run has left."""

    def __init__(self, requests: int = MAX_REQUESTS_PER_RUN):
        self.requests = requests
        self.off: dict[tuple[str, str], str] = {}     # (language, provider) -> reason

    def allowed(self, client, language: str, provider: str) -> bool:
        if self.requests <= 0 or (language, provider) in self.off:
            return False
        supported = client.supports(provider) if hasattr(client, "supports") else None
        if supported is False:
            self.off[(language, provider)] = "the server does not offer it"
            return False
        return True

    def spend(self) -> None:
        self.requests -= 1

    def turn_off(self, language: str, provider: str, reason: str) -> None:
        if (language, provider) not in self.off:
            logger.info("LSP %s requests are off for %s in this run: %s", provider, language, reason)
        self.off[(language, provider)] = reason


async def collect_relations(client, language: str, file_path: Path, codebase_path: Path, symbols, budget: RelationBudget):
    """
    (definitions, references) for the file's prioritized symbols. Never
    raises for a server problem: a failed request type is turned off for the
    language and whatever was collected so far is returned. Timeouts and
    cancellation propagate, so the caller's limits still apply.
    """
    definitions, references = [], []
    seen_definitions, seen_references = set(), set()

    for qualified, symbol in prioritized_symbols(symbols):
        start = symbol.selection_range.start
        for provider, method, out, seen in (
            ("definitionProvider", "get_definitions", definitions, seen_definitions),
            ("referencesProvider", "get_references", references, seen_references),
        ):
            if not budget.allowed(client, language, provider):
                continue
            budget.spend()
            try:
                found = await getattr(client, method)(file_path, start.line, start.character)
            except (TimeoutError, KeyboardInterrupt, SystemExit):
                raise
            except Exception as error:     # unsupported method, bad answer: fall back to symbols only
                budget.turn_off(language, provider, type(error).__name__)
                continue
            out.extend(merge(found, qualified, file_path, codebase_path, seen, MAX_LOCATIONS_PER_FILE))
    return definitions, references

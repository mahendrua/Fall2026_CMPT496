"""
@file formatter.py
@brief Formats collected Language Server Protocol (LSP) context for
       consumption by language model agents.

@details
This module provides reusable formatting utilities for converting
structured LSP context into readable text suitable for LLM prompts.

It supports:
- Formatting document symbols and nested symbol hierarchies.
- Formatting file-level language information.
- Formatting symbol definitions and references.
- Producing consistent LSP context representations across pipeline agents.

The formatter is designed to be shared by multiple agents, including
FileSummaryAgent, DirectoryAgent, UTAgent, and ITAgent.

LSP context is treated as supplementary information. Agents should
continue to function when context is unavailable.

Size limits (pre-merge audit item H6)
-------------------------------------
LSP context is bounded at two levels, deterministically (same input, same
output), so a large codebase cannot flood a prompt:

- Per file: at most MAX_SYMBOLS_PER_FILE symbol lines, nested at most
  MAX_SYMBOL_DEPTH levels, and MAX_FILE_CHARS characters.
- Per prompt section: fit_sections() keeps sections in the caller's
  priority order within a character budget. Files that no longer fit in full
  are listed in one compact line each (their top-level symbol names), and any
  still left over are counted, so the model always knows what exists.

Truncation is logged as counts only (files, characters, a label such as a
directory path); no source text or symbol names are logged.

Budgets are in characters. As a rough guide, one token is about four
characters of code-like English text, so 8,000 characters is roughly 2,000
tokens. This is an approximation; the real count depends on the model's
tokenizer.
"""

import logging
from pathlib import Path

from lsp.context import FileContext

logger = logging.getLogger(__name__)

MAX_SYMBOLS_PER_FILE = 80
MAX_SYMBOL_DEPTH = 3
MAX_FILE_CHARS = 4_000
MAX_DEFINITIONS = 30
MAX_REFERENCES = 50

# Prompt-section budgets (characters; about a quarter as many tokens).
RETRIEVED_LSP_BUDGET = 6_000
DIRECTORY_LSP_BUDGET = 8_000

# Share of a budget reserved for full sections before switching to the
# compact one-line-per-file listing.
FULL_SECTION_SHARE = 0.75
MAX_NAMES_PER_COMPACT_LINE = 8


def _text(value, default="") -> str:
    """A symbol field as one line of text, whatever the server sent."""
    if value is None:
        return default
    return " ".join(str(value).split()) or default


def format_lsp_symbol(symbol, depth=0):
    """Format a document symbol and its nested children (unbounded)."""

    indent = "  " * depth
    detail = _text(getattr(symbol, "detail", None))
    detail = f" — {detail}" if detail else ""

    lines = [
        f"{indent}- {_text(getattr(symbol, 'kind', None), '?')}: "
        f"{_text(getattr(symbol, 'name', None), '?')}{detail}"
    ]

    for child in getattr(symbol, "children", None) or []:
        lines.extend(format_lsp_symbol(child, depth + 1))

    return lines


def _symbol_lines(symbols, max_lines: int, max_depth: int) -> tuple[list[str], int]:
    """
    Symbol lines in file order, depth-first, at most max_lines of them and
    max_depth levels deep. Returns (lines, how many symbols were left out).
    """
    lines = []
    omitted = 0

    def walk(items, depth):
        nonlocal omitted
        for symbol in items or []:
            children = getattr(symbol, "children", None) or []
            if depth >= max_depth or len(lines) >= max_lines:
                omitted += 1 + _count(children)
                continue
            detail = _text(getattr(symbol, "detail", None))
            lines.append(
                f"{'  ' * depth}- {_text(getattr(symbol, 'kind', None), '?')}: "
                f"{_text(getattr(symbol, 'name', None), '?')}"
                + (f" — {detail}" if detail else "")
            )
            walk(children, depth + 1)

    walk(symbols, 0)
    return lines, omitted


def _count(symbols) -> int:
    return sum(1 + _count(getattr(s, "children", None) or []) for s in symbols or [])


def _location_line(item) -> str | None:
    try:
        location = item.location
        return f"- {location.file_path}: line {location.range.start.line + 1}"
    except AttributeError:
        return None


def format_file_context(
    file_context: FileContext | None,
    max_symbols: int = MAX_SYMBOLS_PER_FILE,
    max_chars: int = MAX_FILE_CHARS,
) -> str:
    """
    Format the LSP information for one file, within the per-file limits.

    Returns "" for a missing or unreadable context. Says how many symbols were
    left out when the file has more than fit.
    """

    if file_context is None:
        return ""

    try:
        sections = [f"Language: {_text(getattr(file_context, 'language', None), 'unknown')}"]

        symbols = getattr(file_context, "symbols", None) or []
        if symbols:
            lines, omitted = _symbol_lines(symbols, max_symbols, MAX_SYMBOL_DEPTH)
            sections.append("Document Symbols:")
            sections.extend(lines)
            if omitted:
                sections.append(f"... {omitted} more symbol(s) not shown")

        definitions = [line for line in map(_location_line, getattr(file_context, "definitions", None) or [])
                       if line][:MAX_DEFINITIONS]
        if definitions:
            sections.append("Definitions:")
            sections.extend(definitions)

        references = [line for line in map(_location_line, getattr(file_context, "references", None) or [])
                      if line][:MAX_REFERENCES]
        if references:
            sections.append("References:")
            sections.extend(references)
    except Exception as error:  # a malformed context must not break the prompt
        logger.warning("Skipped unreadable LSP context for one file (%s).", type(error).__name__)
        return ""

    text = "\n".join(sections)
    if len(text) > max_chars:
        cut = text.rfind("\n", 0, max_chars)
        text = text[: cut if cut > 0 else max_chars] + "\n... (truncated)"
    return text


def top_level_names(file_context: FileContext | None, limit: int = MAX_NAMES_PER_COMPACT_LINE) -> list[str]:
    """The first top-level symbol names in a file, for compact listings."""
    try:
        names = [_text(getattr(s, "name", None)) for s in (file_context.symbols or [])]
    except AttributeError:
        return []
    return [name for name in names if name][:limit]


def fit_sections(
    sections: list[tuple[str, str]],
    budget: int,
    *,
    compact: dict[str, str] | None = None,
    label: str = "LSP context",
) -> list[str]:
    """
    Keeps prompt sections within a character budget, in the order given
    (the caller puts the most relevant first).

    Args:
        sections: (key, full text) pairs in priority order.
        budget: Characters for all the returned text together.
        compact: Optional one-line summary per key, used for sections that do
            not fit in full, so the model still sees that they exist.
        label: Names the prompt section in the truncation log (no content).

    Returns:
        Texts to include, in order: full sections, then compact lines, then a
        final line counting anything left out entirely.
    """
    compact = compact or {}
    out, used = [], 0
    full_limit = int(budget * FULL_SECTION_SHARE)
    index = 0

    while index < len(sections):
        key, text = sections[index]
        if used + len(text) > (full_limit if index else budget):
            break
        out.append(text)
        used += len(text) + 2
        index += 1

    full = index
    listed = 0
    while index < len(sections):
        key, _ = sections[index]
        line = compact.get(key)
        if line is None or used + len(line) > budget:
            break
        out.append(line)
        used += len(line) + 1
        listed += 1
        index += 1

    left = len(sections) - index
    if left:
        out.append(f"... LSP context for {left} more file(s) not shown (prompt size limit).")

    if full < len(sections):
        logger.info(
            "%s truncated: %d of %d file(s) in full, %d listed by name, %d omitted (budget %d chars).",
            label, full, len(sections), listed, left, budget,
        )
    return out


def format_directory_context(
    files: dict,
    rel_dir: str,
    budget: int = DIRECTORY_LSP_BUDGET,
) -> str:
    """
    LSP context for one directory's summary, within budget.

    Files directly in the directory come first, then files in subdirectories,
    shallowest first; ties are broken by path, so the result is deterministic.
    """
    rel_dir = Path(rel_dir or ".").as_posix()
    chosen = []

    for file_path, file_context in (files or {}).items():
        normalized = Path(file_path).as_posix()
        parent = Path(normalized).parent.as_posix()
        if rel_dir == "." or parent == rel_dir or parent.startswith(rel_dir + "/"):
            depth = 0 if parent == rel_dir or (rel_dir == "." and parent == ".") else normalized.count("/")
            chosen.append((depth, normalized, file_context))

    chosen.sort(key=lambda item: (item[0], item[1]))

    sections, compact = [], {}
    for _, path, file_context in chosen:
        formatted = format_file_context(file_context)
        if not formatted:
            continue
        sections.append((path, f"FILE: {path}\n{formatted}"))
        names = top_level_names(file_context)
        compact[path] = f"FILE: {path} — " + (", ".join(names) if names else "(no top-level symbols)")

    if not sections:
        return "No LSP context available for this directory."

    return "\n\n".join(fit_sections(sections, budget, compact=compact, label=f"Directory LSP context for {rel_dir}"))

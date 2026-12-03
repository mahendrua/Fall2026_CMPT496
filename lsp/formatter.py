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

What a budget covers: exactly the text that reaches the prompt, that is the
returned items joined with blank lines ("\\n\\n", as every agent joins them),
including the "... not shown" note. It is a hard limit: that text is never
longer than the budget. The prompt's own heading in front of it (such as
"RETRIEVED LSP CONTEXT:") is not counted.

Paths: every path printed goes through lsp.paths.prompt_path(), so prompts
show project-relative paths and never the user's local folders.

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
from lsp.paths import prompt_path, scrub_paths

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


def format_lsp_symbol(symbol, depth=0, root=None):
    """Format a document symbol and its nested children (unbounded)."""

    indent = "  " * depth
    detail = scrub_paths(_text(getattr(symbol, "detail", None)), root)
    detail = f" — {detail}" if detail else ""

    lines = [
        f"{indent}- {_text(getattr(symbol, 'kind', None), '?')}: "
        f"{_text(getattr(symbol, 'name', None), '?')}{detail}"
    ]

    for child in getattr(symbol, "children", None) or []:
        lines.extend(format_lsp_symbol(child, depth + 1, root))

    return lines


def _symbol_lines(symbols, max_lines: int, max_depth: int, root=None) -> tuple[list[str], int]:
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
            # Some servers put file paths in detail; they must not reach the AI.
            detail = scrub_paths(_text(getattr(symbol, "detail", None)), root)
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


def _location_line(item, root=None) -> str | None:
    """A definition or reference location, with its path made prompt-safe."""
    try:
        location = item.location
        line = f"- {prompt_path(location.file_path, root)}: line {location.range.start.line + 1}"
        symbol = _text(getattr(item, "symbol", None))
        return f"{line} ({symbol})" if symbol else line
    except AttributeError:
        return None


def format_file_context(
    file_context: FileContext | None,
    max_symbols: int = MAX_SYMBOLS_PER_FILE,
    max_chars: int = MAX_FILE_CHARS,
    root=None,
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
            lines, omitted = _symbol_lines(symbols, max_symbols, MAX_SYMBOL_DEPTH, root)
            sections.append("Document Symbols:")
            sections.extend(lines)
            if omitted:
                sections.append(f"... {omitted} more symbol(s) not shown")

        definitions = [line for line in (_location_line(d, root) for d in getattr(file_context, "definitions", None) or [])
                       if line][:MAX_DEFINITIONS]
        if definitions:
            sections.append("Definitions in other files:")
            sections.extend(definitions)

        references = [line for line in (_location_line(r, root) for r in getattr(file_context, "references", None) or [])
                      if line][:MAX_REFERENCES]
        if references:
            sections.append("Used in other files (references):")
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


SEPARATOR = "\n\n"
TRUNCATED = "\n... (truncated)"


def omitted_note(count: int) -> str:
    return f"... LSP context for {count} more file(s) not shown (prompt size limit)."


def _cut(text: str, limit: int) -> str:
    """text shortened to at most limit characters, at a line break, marked."""
    if len(text) <= limit:
        return text
    room = limit - len(TRUNCATED)
    if room <= 0:
        return ""
    cut = text.rfind("\n", 0, room)
    return text[: cut if cut > 0 else room] + TRUNCATED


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

    The budget is strict and covers exactly what the caller puts in the
    prompt: the returned texts joined with blank lines (SEPARATOR), including
    the closing note. It does not include the heading the prompt places in
    front (such as "RETRIEVED LSP CONTEXT:").

    Args:
        sections: (key, full text) pairs in priority order.
        budget: Characters for SEPARATOR.join(result).
        compact: Optional one-line summary per key, used for sections that do
            not fit in full, so the model still sees that they exist.
        label: Names the prompt section in the truncation log (no content).

    Returns:
        Texts to include, in order: full sections, then compact lines, then a
        final line counting anything left out entirely. The first section is
        shortened rather than dropped when it alone is over the budget.
    """
    compact = compact or {}
    if not sections or budget <= 0:
        return []

    everything = [text for _, text in sections]
    if len(SEPARATOR.join(everything)) <= budget:
        return everything

    # Room for the closing note in the worst case, so it always fits.
    limit = budget - len(SEPARATOR) - len(omitted_note(len(sections)))
    full_limit = min(limit, int(budget * FULL_SECTION_SHARE))
    out, used, index = [], 0, 0

    def cost(text):
        return len(text) + (len(SEPARATOR) if out else 0)

    while index < len(sections):
        text = sections[index][1]
        if used + cost(text) > (full_limit if out else limit):
            if not out:
                text = _cut(text, limit)
                if text:
                    out.append(text)
                    used += len(text)
                    index += 1
            break
        used += cost(text)
        out.append(text)
        index += 1

    full = index
    while index < len(sections):
        line = compact.get(sections[index][0])
        if line is None or used + cost(line) > limit:
            break
        used += cost(line)
        out.append(line)
        index += 1

    listed = index - full
    left = len(sections) - index
    if left:
        out.append(omitted_note(left))

    logger.info(
        "%s truncated: %d of %d file(s) in full, %d listed by name, %d omitted (budget %d chars).",
        label, full, len(sections), listed, left, budget,
    )
    return out


def format_directory_context(
    files: dict,
    rel_dir: str,
    budget: int = DIRECTORY_LSP_BUDGET,
    root=None,
) -> str:
    """
    LSP context for one directory's summary, within budget.

    Files directly in the directory come first, then files in subdirectories,
    shallowest first; ties are broken by path, so the result is deterministic.
    """
    rel_dir = Path(rel_dir or ".").as_posix()
    chosen = []

    for file_path, file_context in (files or {}).items():
        normalized = prompt_path(file_path, root)
        parent = Path(normalized).parent.as_posix()
        if rel_dir == "." or parent == rel_dir or parent.startswith(rel_dir + "/"):
            depth = 0 if parent == rel_dir or (rel_dir == "." and parent == ".") else normalized.count("/")
            chosen.append((depth, normalized, file_context))

    chosen.sort(key=lambda item: (item[0], item[1]))

    sections, compact = [], {}
    for _, path, file_context in chosen:
        formatted = format_file_context(file_context, root=root)
        if not formatted:
            continue
        sections.append((path, f"FILE: {path}\n{formatted}"))
        names = top_level_names(file_context)
        compact[path] = f"FILE: {path} — " + (", ".join(names) if names else "(no top-level symbols)")

    if not sections:
        return "No LSP context available for this directory."

    return "\n\n".join(fit_sections(sections, budget, compact=compact, label=f"Directory LSP context for {rel_dir}"))

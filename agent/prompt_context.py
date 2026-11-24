"""
agent/prompt_context.py

How validated rules and retrieved context are written into downstream
prompts, in one place (token optimization).

A validated rule carries an Explanation: `evidence` (file -> the code lines
that enforce the rule) and `reasoning` (the validator's prose about them).
Downstream steps used to receive the whole object's repr. Workflow grouping
needs only which files and lines a rule rests on; test generation needs the
evidence lines, and the reasoning only repeats them in prose. Each trimming
can be turned off (agent/llm_controls.py).
"""

from __future__ import annotations

from agent import llm_controls


def _evidence(explanation) -> dict:
    evidence = getattr(explanation, "evidence", None)
    if evidence is None and isinstance(explanation, dict):
        evidence = explanation.get("evidence")
    return evidence or {}


def _reasoning(explanation) -> str:
    reasoning = getattr(explanation, "reasoning", None)
    if reasoning is None and isinstance(explanation, dict):
        reasoning = explanation.get("reasoning")
    return reasoning or ""


def format_evidence(explanation) -> str:
    """Evidence as `file: line | line` rows, every snippet kept."""
    rows = []
    for file_name, snippets in _evidence(explanation).items():
        lines = [" ".join(str(s).split()) for s in snippets or [] if str(s).strip()]
        rows.append(f"{file_name}: " + (" | ".join(lines) if lines else "(no snippet)"))
    return "\n".join(rows) or "None"


def grouping_explanation(explanation) -> str:
    """What workflow grouping gets for one rule's validation."""
    if not llm_controls.enabled("GROUPING_EVIDENCE"):
        return str(explanation)
    return format_evidence(explanation)


def generation_explanation(explanation) -> str:
    """What test generation gets for one rule's validation."""
    if not llm_controls.enabled("TRIM_EXPLANATIONS"):
        return str(explanation)
    return "Evidence:\n" + format_evidence(explanation)


def dedupe_chunks(chunks) -> list:
    """Retrieved chunks with exact repeats removed, first occurrence kept, order unchanged."""
    if not llm_controls.enabled("DEDUPE_CONTEXT"):
        return list(chunks or [])
    seen, kept = set(), []
    for chunk in chunks or []:
        key = " ".join(str(chunk).split())
        if key in seen:
            continue
        seen.add(key)
        kept.append(chunk)
    return kept


def context_chars(ctx: dict, keys=("code_context", "summary_context", "lsp_context", "web_context")) -> int:
    return sum(len(str(c)) for key in keys for c in (ctx or {}).get(key) or [])


def merged_context(contexts: list[dict], keys=("code_context", "summary_context", "lsp_context", "web_context")) -> dict:
    """The union of several items' contexts, in first-seen order, repeats removed."""
    merged = {key: [] for key in keys}
    for ctx in contexts:
        for key in keys:
            merged[key].extend((ctx or {}).get(key) or [])
    return {key: dedupe_chunks(value) for key, value in merged.items()}


def plan_batches(items, key_of, context_of, *, max_items, max_chars, growth=1.5):
    """
    Groups of items (rules) that may share one request: same key (source
    directory, files, mode), at most max_items, and a merged context no
    larger than `growth` times the largest single item's context (and under
    max_chars), so batching never shows a rule much more than it would see
    alone. Order within a group follows the input.
    """
    groups: dict = {}
    for item in items:
        groups.setdefault(key_of(item), []).append(item)
    batches = []
    for group in groups.values():
        current = []
        for item in group:
            candidate = current + [item]
            merged = context_chars(merged_context([context_of(i) for i in candidate]))
            largest = max(context_chars(context_of(i)) for i in candidate)
            fits = len(candidate) <= max_items and merged <= max_chars and merged <= largest * growth + 2_000
            if current and not fits:
                batches.append(current)
                current = [item]
            else:
                current = candidate
        if current:
            batches.append(current)
    return batches

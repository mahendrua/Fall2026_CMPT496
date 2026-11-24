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

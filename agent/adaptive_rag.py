"""
@file adaptive_rag.py
@brief Adaptive RAG: decides, per business rule or workflow, how much codebase
       context the test generator needs. Shared by UTAgent and ITAgent.

@details
Every rule or workflow is retrieved for first, exactly as in the Simple
pipeline, so no route ever writes a test without project context. The
classifier then sees each item's real rule or workflow text, the target
language, and a short summary of what that retrieval found, and picks:

    simple    the code already retrieved is enough        no more retrieval
    moderate  more code for the same rule is needed       deeper vector search
    complex   the behaviour spans several components      deeper search, then
                                                          planned follow-ups

Every item is classified in one structured AI call (batched for very long
lists). When classification fails or leaves an item out, that item falls back
to FALLBACK_DECISION: a deeper vector search, which costs no AI call. Adaptive
RAG does not search the web.
"""

import logging
import re
from agent.llm import llm_for_stage
from dataclasses import dataclass, field

from agent.structured_output.UT_output import AdaptiveDecision, AdaptiveDecisions

logger = logging.getLogger(__name__)

DECISIONS = ("simple", "moderate", "complex")

# Used for an item the classifier did not decide: more context, no AI call.
FALLBACK_DECISION = "moderate"
FALLBACK_REASONING = "Classification was unavailable, so the moderate (deeper search) route was used."

# Items per classification call, so a long rule list cannot make one huge prompt.
MAX_ITEMS_PER_CALL = 25

# Code chunks and summaries named per item in the classification prompt.
MAX_DIGEST_ENTRIES = 12

_FIELD = re.compile(r"^(File|Container|Name|Path):\s*(.*)$", re.MULTILINE)


@dataclass
class AdaptiveItem:
    """One rule or workflow to classify."""

    id: str
    description: str
    context: dict = field(default_factory=dict)


def needs_more_context(decisions: dict) -> bool:
    """True when any item was classified moderate or complex."""
    return any(d.decision != "simple" for d in decisions.values())


def decision_for(decisions: dict, key: str) -> str:
    """An item's decision, or the fallback when it has none."""
    decision = decisions.get(key)
    return decision.decision if decision is not None else FALLBACK_DECISION


def context_digest(context: dict) -> str:
    """
    What retrieval found for one item, in a few lines: how many code chunks
    and summaries, and which files and members they came from. Enough to judge
    whether the context covers the behaviour, without resending the code.
    """
    code = context.get("code_context") or []
    summaries = context.get("summary_context") or []

    if not code and not summaries:
        return "Nothing was retrieved."

    entries = []
    for chunk in code:
        fields = dict(_FIELD.findall(chunk))
        member = ".".join(
            part for part in (fields.get("Container"), fields.get("Name"))
            if part and part not in ("unknown", "Global")
        )
        label = fields.get("File", "unknown file")
        entries.append(f"{label} ({member})" if member else label)
    for summary in summaries:
        entries.append(f"summary of {dict(_FIELD.findall(summary)).get('Path', 'unknown')}")

    unique = list(dict.fromkeys(entries))
    shown = unique[:MAX_DIGEST_ENTRIES]
    if len(unique) > len(shown):
        shown.append(f"... and {len(unique) - len(shown)} more")

    files = {
        dict(_FIELD.findall(chunk)).get("File")
        for chunk in code
    } - {None}
    lines = [
        f"{len(code)} code chunk(s) from {len(files)} file(s), {len(summaries)} summary(ies):",
        *(f"  - {entry}" for entry in shown),
    ]
    if context.get("lsp_context"):
        lines.append("  - LSP symbol context is available.")
    return "\n".join(lines)


def classification_prompt(kind: str, target_language: str, items: list[AdaptiveItem]) -> str:
    """
    The prompt for one classification call.

    Args:
        kind: "unit" or "integration".
        target_language: The language the tests will be written in.
        items: The rules or workflows to classify.
    """
    blocks = "\n\n".join(
        f"[ID: {item.id}]\n{item.description}\nRetrieved so far:\n{context_digest(item.context)}"
        for item in items
    )
    subject = "business rule" if kind == "unit" else "business workflow"

    return f"""You decide how much codebase context is needed before a {kind} test is written for each {subject} below.
The tests will be written in {target_language}. For each item you get the {subject} and a summary of the code
already retrieved for it from the project's code and summary database.

Classify each item:
- simple: one condition or check enforced in one place (a single function or method), and the code retrieved
  so far appears to contain it.
- moderate: several conditions, or logic split across a few functions in the same file or component, or the
  retrieved code only partly covers the behaviour.
- complex: the behaviour depends on several classes, modules or files working together (for example, a rule
  that combines order status, payment state and product flags), so follow-up searches are needed for the
  missing pieces.

Judge by the behaviour described and by how well the retrieved code covers it, not by the programming
language. Return exactly one decision for every item, using its ID exactly as written.

ITEMS:

{blocks}
"""


def classify(llm, kind: str, target_language: str, items: list[AdaptiveItem]) -> dict[str, AdaptiveDecision]:
    """
    One decision per item, keyed by item id. Never raises: an item the model
    did not decide (the call failed, or its id was missing, unknown or
    repeated) gets FALLBACK_DECISION.
    """
    decisions: dict[str, AdaptiveDecision] = {}
    if not items:
        return decisions

    structured_llm = llm_for_stage(llm, "adaptive_classification").with_structured_output(AdaptiveDecisions)
    expected = {item.id for item in items}

    for start in range(0, len(items), MAX_ITEMS_PER_CALL):
        batch = items[start:start + MAX_ITEMS_PER_CALL]
        batch_ids = {item.id for item in batch}
        prompt = classification_prompt(kind, target_language, batch)

        try:
            output = structured_llm.invoke([("user", prompt)])
            answers = list(getattr(output, "decisions", None) or [])
        except Exception as error:
            logger.warning(
                "Adaptive RAG classification failed (%s); using the %s route for %d item(s).",
                type(error).__name__, FALLBACK_DECISION, len(batch),
            )
            answers = []

        seen = set()
        for answer in answers:
            key = str(answer.id).strip()
            if key not in batch_ids or key in seen:
                continue
            seen.add(key)
            decisions[key] = answer

    for item in items:
        if item.id not in decisions:
            logger.warning(
                "Adaptive RAG has no decision for %s; using the %s route.", item.id, FALLBACK_DECISION
            )
            decisions[item.id] = AdaptiveDecision(
                id=item.id, decision=FALLBACK_DECISION, reasoning=FALLBACK_REASONING
            )

    for key, decision in decisions.items():
        if key in expected:
            logger.info("Adaptive RAG %s: %s - %s", key, decision.decision, decision.reasoning)

    return {key: decisions[key] for key in (item.id for item in items)}

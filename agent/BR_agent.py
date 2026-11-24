"""
@file BR_agent.py
@brief Defines the BRAgent, a LangGraph-based agent for validating and citing business rules extracted from source code.
@details Implements a condenser-retriever-validator-writer workflow that takes business rules from G1/G2,
condenses duplicates, validates each rule against vector-retrieved code context, and writes the results to JSON.
"""

import logging
logger = logging.getLogger(__name__)
from agent.states.BR_agent_state import BRGraphState
from agent.structured_output.BR_output import (
    CondensedRule, ValidatedRule, DiscardedRule,
    CondenserOutput, ValidatorOutput, RuleCandidate,
    BatchValidatorOutput,
)
from agent.structured_output.file_summary_output import BusinessRule
from agent.BR_input_loader import merge_rule_candidates
from agent.br_condensation_safety import apply_condenser_safety
from langgraph.graph import StateGraph, START, END
from agent.llm import llm_for_stage, make_llm
from agent import llm_controls
from agent.llm_controls import record_event
from agent.prompt_context import dedupe_chunks
import os
import sys
import json
import asyncio
import chromadb
from chromadb.utils.embedding_functions import SentenceTransformerEmbeddingFunction
from pathlib import Path
from collections import defaultdict

from lsp.context import CodebaseContext
from lsp.retriever import retrieve_lsp_context

from backend.progress_logging import progress
from utils.chroma_utils import collection_name
from utils.output_redaction import save_json

MAX_CONCURRENCY = 3
DEFAULT_CODEBASE_K = 8
DEFAULT_FILE_SUMMARY_K = 3
MAX_CODEBASE_K = 30
MAX_FILE_SUMMARY_K = 10


class BRAgent:
    """
    @brief LangGraph-based agent for validating business rules against codebase evidence.

    @details
    The BRAgent constructs and executes a LangGraph workflow that:
    - Condenses duplicate/similar business rules from G1/G2 output.
    - Iteratively retrieves relevant code snippets and file summaries per rule.
    - Validates each rule against retrieved context, producing evidence citations or discarding unsupported rules.
    - Writes validated and discarded rules to JSON output files.
    """

    def __init__(self, model=None):
        """
        @brief Initializes the BRAgent with a specified language model.
        @param model An optional language model to use. If not provided, defaults to gemini-3-flash-preview.
        """
        progress("Initializing business rule agent...", 0)
        if model is None:
            self.llm = make_llm()
        else:
            self.llm = model
        self.graph = self.build_graph()

    def build_graph(self) -> StateGraph:
        """
        @brief Constructs the StateGraph that defines the BRAgent workflow.
        @return A compiled StateGraph object.

        @details
        Graph structure:
            condenser → retriever → validator → conditional → writer → END

        Conditional routing from condenser and validator:
            - If current_rules is non-empty → retriever
            - If current_rules is empty (all rules processed) → writer
        """
        builder = StateGraph(BRGraphState)

        # Set nodes
        builder.add_node("condenser", self.condenser_node)
        builder.add_node("retriever", self.retriever_node)
        builder.add_node("validator", self.validator_node)
        builder.add_node("writer", self.writer_node)

        # Set edges
        builder.set_entry_point("condenser")
        builder.add_conditional_edges(
            "condenser",
            lambda state: "retriever" if state.get("current_rules") else "writer"
        )
        builder.add_edge("retriever", "validator")
        builder.add_conditional_edges(
            "validator",
            lambda state: "retriever" if state.get("current_rules") else "writer"
        )
        builder.add_edge("writer", END)

        return builder.compile()

    def run(self, input_rules: list[RuleCandidate] | dict[str, list[BusinessRule]], codebase_name: str, output_dir=None, lsp_context: CodebaseContext | None = None) -> BRGraphState:
        """
        @brief Executes the BRAgent workflow.
        @param input_rules Rule candidates from load_rule_candidates()/deduplicate_rule_candidates().
               The older form, a dictionary of file paths to lists of BusinessRule objects, is still
               accepted and converted with the original path-to-directory logic.
        @param codebase_name Name of the target codebase, used to look up the correct ChromaDB collections.
        @return Final state of the graph after execution.
        @details With no input rules, the vector databases are not loaded and no LLM is called;
                 the writer still writes empty validated and discarded rule lists.
        """

        if isinstance(input_rules, dict):
            candidates = self._candidates_from_rules_by_file(input_rules, codebase_name)
        else:
            candidates = list(input_rules)

        if candidates:
            code_collection, summary_collection = self._load_collections(codebase_name)
        else:
            progress("No business rules to validate.", 15)
            code_collection, summary_collection = None, None

        initial_state = {
            "input_rules": candidates,
            "current_rules": [],
            "validated_rules": [],
            "discarded_rules": [],
            "rule_contexts": {},
            "codebase_k": DEFAULT_CODEBASE_K,
            "file_summary_k": DEFAULT_FILE_SUMMARY_K,
            "lsp_context": lsp_context,
            "code_collection": code_collection,
            "summary_collection": summary_collection,
            "codebase_name": codebase_name,
            "output_directory": os.path.join(output_dir or ".", "agent", "BR_agent_output")
        }

        self._loop = asyncio.new_event_loop()
        try:
            return self.graph.invoke(initial_state)
        finally:
            self._loop.close()
            self._loop = None

    def _load_collections(self, codebase_name: str):
        """
        @brief Opens the code and summary ChromaDB collections for a codebase.
        @param codebase_name Name of the target codebase.
        @return Tuple of (code_collection, summary_collection).
        """
        progress(
        "Loading business rule validation resources...",
        10
        )
        if getattr(sys, 'frozen', False):
            base_dir = Path(sys.executable).parent
        else:
            base_dir = Path(__file__).parent.parent

        db_dir = (base_dir / "vectorStores").resolve()

        embedding_fn = SentenceTransformerEmbeddingFunction(model_name="all-MiniLM-L6-v2")
        client = chromadb.PersistentClient(path=str(db_dir))

        code_collection = client.get_collection(
            name=collection_name(codebase_name, "code"),
            embedding_function=embedding_fn
        )

        summary_collection = client.get_collection(
            name=collection_name(codebase_name, "summary"),
            embedding_function=embedding_fn
        )

        progress(
            "Vector databases loaded",
            15
        )
        return code_collection, summary_collection

    def _candidates_from_rules_by_file(self, input_rules: dict[str, list[BusinessRule]], codebase_name: str) -> list[RuleCandidate]:
        """
        @brief Converts the older {file_path: [BusinessRule]} input into rule candidates.
        @details Keeps the original directory derivation for this input form: the directory of
                 each file key, starting at the codebase name if it appears in the path.
                 Each rule's source file is its own key.
        @param input_rules Dictionary of file paths to lists of BusinessRule objects.
        @param codebase_name Name of the target codebase.
        @return List of RuleCandidate objects with origin "file".
        """
        candidates = []
        for file_path, rules in input_rules.items():
            abs_dir = os.path.dirname(file_path)

            # Attempt to make the directory relative to the codebase root
            # The codebase root name appears in the path; find it and compute relative
            try:
                path_obj = Path(abs_dir)
                # Walk up to find the codebase root directory
                parts = path_obj.parts
                codebase_idx = None
                for i, part in enumerate(parts):
                    if part == codebase_name:
                        codebase_idx = i
                        break

                if codebase_idx is not None:
                    rel_dir = Path(*parts[codebase_idx:]).as_posix()
                else:
                    rel_dir = Path(abs_dir).as_posix() if abs_dir else "."
            except (ValueError, TypeError):
                rel_dir = abs_dir if abs_dir else "."

            for rule in rules:
                candidates.append(RuleCandidate(
                    rule=rule.rule,
                    source_directory=rel_dir,
                    source_file_paths=[file_path],
                    origin="file",
                ))
        return candidates

    def condenser_node(self, state: BRGraphState) -> BRGraphState:
        """
        @brief Condenses duplicate or near-duplicate business rules from G1/G2 output.

        @details
        Groups input rule candidates by their source_directory (already normalized relative
        to the codebase root, "." for the root). For each directory group with more than one
        rule, prompts the LLM (with CondenserOutput structured output) to identify and merge
        duplicates or near-duplicates; each condensed rule names the input rules it covers.
        Single-rule groups are passed through without an LLM call.
        LLM calls are batched concurrently across directory groups for speed.
        IDs are assigned sequentially after all results are collected, in sorted directory order.
        Each CondensedRule carries only the source files and provenance of the input rules it
        covers. If the LLM call fails, or its source numbers are invalid or leave an input rule
        uncovered, that group's rules are passed through uncondensed.
        Runs exactly once at the start of the graph.

        @param state Current workflow state containing input_rules.
        @return Updated state with current_rules and rule_contexts populated.
        """

        progress(
            "Condensing business rules...",
            25
        )
        input_rules: list[RuleCandidate] = state["input_rules"]

        # Handle empty input
        if not input_rules:
            return {
                "current_rules": [],
                "rule_contexts": {},
            }

        # Group rules by their normalized source directory
        dir_groups: dict[str, list[RuleCandidate]] = defaultdict(list)
        for candidate in input_rules:
            dir_groups[candidate.source_directory].append(candidate)

        # Separate single-rule groups (no LLM call needed) from multi-rule groups
        multi_rule_groups = {
            dir_name: group for dir_name, group in dir_groups.items() if len(group) > 1
        }

        if len(multi_rule_groups) < len(dir_groups):
            record_event("condenser_skipped", items=len(dir_groups) - len(multi_rule_groups))

        # Batch async LLM calls for multi-rule groups. Condensing is a
        # comparison task: low thinking where the model supports it.
        structured_llm = llm_for_stage(self.llm, "condenser").with_structured_output(CondenserOutput)
        sorted_multi_dirs = sorted(multi_rule_groups.keys())

        async def run_batch():
            sem = asyncio.Semaphore(MAX_CONCURRENCY)
            async def guarded(directory: str):
                async with sem:
                    return await _condense_group(
                        structured_llm,
                        directory,
                        multi_rule_groups[directory]
                    )
            return await asyncio.gather(
                *(guarded(d) for d in sorted_multi_dirs)
            )

        if sorted_multi_dirs:
            results = self._loop.run_until_complete(run_batch())
        else:
            results = []

        # Build condensed candidates keyed by directory
        # results[i] corresponds to sorted_multi_dirs[i]
        condensed_by_dir: dict[str, list[RuleCandidate]] = {}
        for dir_name, (returned_dir, condensed_outputs, err) in zip(sorted_multi_dirs, results):
            group = multi_rule_groups[dir_name]
            if err is not None:
                # On error, pass through original rules uncondensed
                progress((f"Condensation error for {dir_name}: {err}"))
                logger.error(f"Condensation error for {dir_name}: {err}")
                condensed_by_dir[dir_name] = group
                continue

            mapped = _map_condensed_rules(group, condensed_outputs)
            if mapped is None:
                progress(f"Condenser returned an incomplete source mapping for {dir_name}; keeping its rules uncondensed.")
                logger.warning(f"Condenser returned an incomplete source mapping for {dir_name}; keeping its rules uncondensed.")
                condensed_by_dir[dir_name] = group
                continue

            safe = apply_condenser_safety(group, condensed_outputs)
            if safe is None:
                progress(
                    f"Condenser assigned overlapping or duplicate source numbers "
                    f"for {dir_name}; keeping its rules uncondensed."
                )
                logger.warning(
                    f"Condenser assigned overlapping or duplicate source numbers "
                    f"for {dir_name}; keeping its rules uncondensed."
                )
                condensed_by_dir[dir_name] = group
                continue
            condensed_by_dir[dir_name] = safe

        # Assign sequential IDs across all groups in sorted directory order
        all_condensed: list[CondensedRule] = []
        rule_id = 1

        for dir_name in sorted(dir_groups.keys()):
            # Multi-rule groups use condensed results; single-rule groups pass through
            for candidate in condensed_by_dir.get(dir_name, dir_groups[dir_name]):
                all_condensed.append(CondensedRule(
                    id=rule_id,
                    rule=candidate.rule,
                    source_directory=dir_name,
                    source_file_paths=list(candidate.source_file_paths),
                    provenance=[p.model_copy(deep=True) for p in candidate.provenance],
                ))
                rule_id += 1

        progress(f"Condensed {len(input_rules)} input rules "
                    f"into {len(all_condensed)} condensed rules across {len(dir_groups)} directory groups.",
                    35)

        return {
            "current_rules": all_condensed,
            "rule_contexts": {},
        }

    def retriever_node(self, state: BRGraphState) -> BRGraphState:
        """
        @brief Retrieves relevant code snippets and file summaries for all current business rules.

        @details
        Iterates over every rule in current_rules and queries two ChromaDB vector
        collections (code and summary) for each. Results are prioritized in three tiers:
            1. Results from the rule's source files (highest priority)
            2. Results from the rule's source directory
            3. All other results (fallback)

        Per-rule context is stored in rule_contexts[rule.id] and accumulates across
        retrieval iterations for the same rule (deduplication against prior results).
        Retrieval depth is controlled by codebase_k and file_summary_k, which may be
        increased by the validator on "need_more_context" decisions.

        @param state Current workflow state containing current_rules and retrieval parameters.
        @return Updated state with rule_contexts populated/extended.
        @raises ValueError If current_rules is empty.
        """

        progress(
            "Retrieving code evidence...",
            45
        )
        current_rules = state.get("current_rules", [])
        if not current_rules:
            raise ValueError("No current rules to retrieve context for.")

        code_collection = state["code_collection"]
        summary_collection = state["summary_collection"]
        code_k = state["codebase_k"]
        summary_k = state["file_summary_k"]

        existing_contexts = state.get("rule_contexts", {})
        updated_contexts = dict(existing_contexts)
        total_rules = len(current_rules)

        for index, rule in enumerate(current_rules):

            progress(
                f"Retrieving evidence {index+1}/{total_rules}",
                min(60, 45 + int((index / total_rules) * 15))
            )
            source_directory = rule.source_directory
            source_file_paths = rule.source_file_paths
            query_text = f"{rule.rule} {source_directory}"

            safe_code_k = min(code_k, code_collection.count()) or 1
            safe_summary_k = min(summary_k, summary_collection.count()) or 1

            code_results = code_collection.query(
                query_texts=[query_text],
                n_results=safe_code_k
            )
            summary_results = summary_collection.query(
                query_texts=[query_text],
                n_results=safe_summary_k
            )

            # Get existing per-rule context for deduplication (str key for JSON serialization safety)
            rule_key = str(rule.id)
            rule_ctx = updated_contexts.get(rule_key, {"code_context": [], "summary_context": [], "lsp_context": []})
            existing_code = set(rule_ctx["code_context"])
            existing_summary = set(rule_ctx["summary_context"])
            existing_lsp = set(rule_ctx["lsp_context"])

            # Process code results with three-tier prioritization
            code_docs = code_results.get("documents", [[]])[0]
            code_metas = code_results.get("metadatas", [[]])[0]

            source_file_code, directory_code, fallback_code = [], [], []
            for doc, meta in zip(code_docs, code_metas):
                file_path = self._normalize_path(meta.get("file", ""))
                formatted = self._format_code_result(doc, meta, source_directory)
                if self._is_from_source_file(file_path, source_file_paths):
                    source_file_code.append(formatted)
                elif self._is_in_directory(file_path, source_directory):
                    directory_code.append(formatted)
                else:
                    fallback_code.append(formatted)

            # Process summary results with three-tier prioritization
            summary_docs = summary_results.get("documents", [[]])[0]
            summary_metas = summary_results.get("metadatas", [[]])[0]

            source_file_summary, directory_summary, fallback_summary = [], [], []
            for doc, meta in zip(summary_docs, summary_metas):
                summary_path = self._normalize_path(meta.get("path", ""))
                formatted = self._format_summary_result(doc, meta, source_directory)
                if self._is_from_source_file(summary_path, source_file_paths):
                    source_file_summary.append(formatted)
                elif self._is_in_directory(summary_path, source_directory):
                    directory_summary.append(formatted)
                else:
                    fallback_summary.append(formatted)

            # Append new results (prioritized order, no duplicates)
            new_code = list(rule_ctx["code_context"])
            for item in source_file_code + directory_code + fallback_code:
                if item not in existing_code:
                    new_code.append(item)

            new_summary = list(rule_ctx["summary_context"])
            for item in source_file_summary + directory_summary + fallback_summary:
                if item not in existing_summary:
                    new_summary.append(item)

            # retrieve LSP context that goes with this business rule

            lsp_results = retrieve_lsp_context(state.get("lsp_context"), source_file_paths)
            new_lsp = list(rule_ctx["lsp_context"])
            for item in lsp_results:
                if item not in existing_lsp:
                    new_lsp.append(item)
                    existing_lsp.add(item)

            updated_contexts[rule_key] = {"code_context": new_code, "summary_context": new_summary, "lsp_context": new_lsp}

        return {
            "rule_contexts": updated_contexts,
        }

    def validator_node(self, state: BRGraphState) -> BRGraphState:
        """
        @brief Validates all current business rules against retrieved context in batched async LLM calls.

        @details
        For each rule in current_rules, makes a single LLM call that assesses context
        sufficiency and rule validity simultaneously, using ValidatorOutput structured output.
        Calls are batched concurrently (up to MAX_CONCURRENCY) for speed.

        After all calls complete, results are partitioned:
        - "valid" → ValidatedRule appended to validated_rules
        - "discard" → DiscardedRule appended to discarded_rules
        - "need_more_context" → rule kept for a second retrieval pass at max k values
        - "valid" with no explanation → treated like "need_more_context"

        If k values are already at their maximums (final pass), "need_more_context" is
        force-treated as a discard. This guarantees at most 2 LLM calls per rule.

        @param state Current workflow state containing current_rules, rule_contexts, and retrieval params.
        @return Updated state reflecting the decision outcomes for all rules.
        """

        progress(
            "Validating business rules...",
            65
        )
        current_rules = state.get("current_rules", [])
        rule_contexts = state.get("rule_contexts", {})

        codebase_k = state["codebase_k"]
        is_final_pass = codebase_k >= MAX_CODEBASE_K

        structured_llm = self.llm.with_structured_output(ValidatorOutput)

        def short(text, limit=80):
            text = " ".join(str(text).split())
            return text if len(text) <= limit else text[: limit - 3] + "..."

        batch_llm = self.llm.with_structured_output(BatchValidatorOutput)

        async def run_batch():
            sem = asyncio.Semaphore(MAX_CONCURRENCY)

            completed = 0
            total = len(current_rules)

            async def guarded_batch(rules: list[CondensedRule]):
                # Several rules that share source files and context, in one call.
                nonlocal completed
                async with sem:
                    progress(
                        f"Validating rules {', '.join(str(r.id) for r in rules)} together "
                        f"({total} in this pass)",
                        75
                    )
                    results = await _validate_rule_batch(
                        batch_llm, structured_llm, rules, rule_contexts, is_final_pass
                    )
                    completed += len(rules)
                    progress(f"Completed validation {completed}/{total}", 75 + int((completed / total) * 10))
                    return results

            async def guarded(rule: CondensedRule):
                nonlocal completed
                async with sem:

                    progress(
                        # rule.id is an identifier, not a position in this pass.
                        f"Validating rule {rule.id} ({total} in this pass): {short(rule.rule)}",
                        75
                    )
                    ctx = rule_contexts.get(str(rule.id), {"code_context": [], "summary_context": [], "lsp_context": []})
                    result = await _validate_single_rule(
                        structured_llm,
                        rule,
                        ctx["code_context"],
                        ctx["summary_context"],
                        is_final_pass,
                        lsp_context=ctx.get("lsp_context"),
                    )
                
                    completed += 1

                    progress(
                        f"Completed validation {completed}/{total} "
                        f"(Rule {rule.id}): {short(rule.rule)}",
                        75 + int((completed / total) * 10)
                    )

                    return result
            batches = plan_validation_batches(current_rules, rule_contexts)
            outcomes = await asyncio.gather(*(
                guarded(batch[0]) if len(batch) == 1 else guarded_batch(batch)
                for batch in batches
            ))
            # Flatten back to one (rule, output, error) per rule, in input order.
            by_id = {}
            for outcome in outcomes:
                for item in (outcome if isinstance(outcome, list) else [outcome]):
                    by_id[item[0].id] = item
            return [by_id[r.id] for r in current_rules]

        progress(
            "Running validation models...",
            75
        )
        results = self._loop.run_until_complete(run_batch())

        progress(
            "Validation complete",
            85
        )

        new_validated = []
        new_discarded = []
        needs_context = []

        for rule, output, err in results:
            if err is not None:
                progress(f"Validation error for rule {rule.id}: {err}")
                logger.error(f"Validation error for rule {rule.id}: {err}")
                new_discarded.append(DiscardedRule(
                    id=rule.id,
                    rule=rule.rule,
                    source_directory=rule.source_directory,
                    source_file_paths=rule.source_file_paths,
                    reason=f"Validation failed with error: {err}",
                    provenance=rule.provenance,
                ))
                continue

            if output.decision == "valid" and output.explanation is None:
                # A validated rule must carry its evidence. Building one without
                # it raised here, which lost every rule's result in the step.
                if is_final_pass:
                    new_discarded.append(DiscardedRule(
                        id=rule.id,
                        rule=rule.rule,
                        source_directory=rule.source_directory,
                        source_file_paths=rule.source_file_paths,
                        reason="Marked valid, but no evidence was given.",
                        provenance=rule.provenance,
                    ))
                else:
                    needs_context.append(rule)
                continue

            if output.decision == "valid":
                new_validated.append(ValidatedRule(
                    id=rule.id,
                    rule=rule.rule,
                    source_directory=rule.source_directory,
                    source_file_paths=rule.source_file_paths,
                    explanation=output.explanation,
                    provenance=rule.provenance,
                ))
            elif output.decision == "discard":
                new_discarded.append(DiscardedRule(
                    id=rule.id,
                    rule=rule.rule,
                    source_directory=rule.source_directory,
                    source_file_paths=rule.source_file_paths,
                    reason=output.discard_reason or "No reason provided.",
                    provenance=rule.provenance,
                ))
            elif output.decision == "need_more_context":
                if is_final_pass:
                    new_discarded.append(DiscardedRule(
                        id=rule.id,
                        rule=rule.rule,
                        source_directory=rule.source_directory,
                        source_file_paths=rule.source_file_paths,
                        reason="Insufficient evidence after maximum context retrieval.",
                        provenance=rule.provenance,
                    ))
                else:
                    needs_context.append(rule)

        progress(f"Validation pass complete: {len(new_validated)} valid, "
                    f"{len(new_discarded)} discarded, {len(needs_context)} need more context.", 85)

        update: dict = {
            "validated_rules": new_validated,
            "discarded_rules": new_discarded,
        }

        if needs_context:
            update["current_rules"] = needs_context
            update["codebase_k"] = MAX_CODEBASE_K
            update["file_summary_k"] = MAX_FILE_SUMMARY_K
            # Keep only contexts for unresolved rules
            update["rule_contexts"] = {str(r.id): rule_contexts.get(str(r.id), {"code_context": [], "summary_context": [], "lsp_context": []})
                                       for r in needs_context}
        else:
            update["current_rules"] = []
            update["codebase_k"] = DEFAULT_CODEBASE_K
            update["file_summary_k"] = DEFAULT_FILE_SUMMARY_K
            update["rule_contexts"] = {}

        return update

    def writer_node(self, state: BRGraphState) -> BRGraphState:
        """
        @brief Writes validated and discarded rules to JSON output files.

        @details
        Serializes validated_rules and discarded_rules to separate JSON files
        under {output_directory}/{codebase_name}/. Creates directories if needed.
        Runs exactly once at the end of the graph.

        @param state Current workflow state containing validated_rules and discarded_rules.
        @return Empty dict (terminal node).
        """

        progress(
            "Writing validated rules...",
            95
        )
        base_output_dir = state.get("output_directory", "./agent/BR_agent_output")
        codebase_subdir = os.path.join(base_output_dir, state["codebase_name"])
        os.makedirs(codebase_subdir, exist_ok=True)

        validated = state.get("validated_rules", [])
        discarded = state.get("discarded_rules", [])

        # Cleaned of secrets (T-078): the evidence quotes code, and a
        # discard reason can quote the error that caused it.
        validated_path = os.path.join(codebase_subdir, "validated_rules.json")
        save_json(validated_path, [r.model_dump(mode="json") for r in validated])

        discarded_path = os.path.join(codebase_subdir, "discarded_rules.json")
        save_json(discarded_path, [r.model_dump(mode="json") for r in discarded])

        
        progress(f"Wrote {len(validated)} validated rules to {validated_path}\nWrote {len(discarded)} discarded rules to {discarded_path}", 98)

        return {}

    # Helper methods

    def _normalize_path(self, path_value: str) -> str:
        """
        @brief Normalizes a filesystem path to POSIX format.
        @param path_value The path to normalize.
        @return The normalized POSIX-style path, or an empty string if the input is empty.
        """
        if not path_value:
            return ""
        return Path(path_value).as_posix()

    def _is_in_directory(self, candidate_path: str, target_rel_dir: str) -> bool:
        """
        @brief Checks whether a file path belongs to a specified directory.
        @param candidate_path The file path being evaluated.
        @param target_rel_dir The relative directory to check membership against.
        @return True if the path belongs to the directory or one of its subdirectories.
        """
        candidate_path = self._normalize_path(candidate_path)

        if target_rel_dir == ".":
            return True

        parent_dir = Path(candidate_path).parent.as_posix()
        return parent_dir == target_rel_dir or parent_dir.startswith(target_rel_dir + "/")

    def _is_from_source_file(self, candidate_path: str, source_file_paths: list[str]) -> bool:
        """
        @brief Checks whether a retrieved result's file path matches any of the rule's source files.
        @param candidate_path The file path from the retrieved result's metadata.
        @param source_file_paths List of source file paths from the CondensedRule.
        @return True if the candidate matches any source file path.
        """
        candidate_normalized = self._normalize_path(candidate_path)
        for source_path in source_file_paths:
            source_normalized = self._normalize_path(source_path)
            if candidate_normalized == source_normalized:
                return True
            # Suffix match on path boundary (must align to a '/' separator)
            if (candidate_normalized.endswith("/" + source_normalized)
                    or source_normalized.endswith("/" + candidate_normalized)):
                return True
        return False

    def _format_code_result(self, doc: str, meta: dict, source_directory: str) -> str:
        """
        @brief Formats a retrieved code chunk and its metadata for inclusion in context.
        @param doc The retrieved code snippet content.
        @param meta Metadata associated with the snippet.
        @param source_directory The source directory of the current rule.
        @return A formatted string representing the code context entry.
        """
        file_path = self._normalize_path(str(meta.get("file", "unknown")))

        return (
            f"[CODE CHUNK]\n"
            f"Directory: {source_directory}\n"
            f"File: {file_path}\n"
            f"Container: {meta.get('container', 'unknown')}\n"
            f"Name: {meta.get('name', 'unknown')}\n"
            f"Type: {meta.get('type', 'unknown')}\n"
            f"Namespace: {meta.get('namespace', 'unknown')}\n"
            f"Lines: {meta.get('start_line', '?')}-{meta.get('end_line', '?')}\n"
            f"Content:\n{doc}"
        )

    def _format_summary_result(self, doc: str, meta: dict, source_directory: str) -> str:
        """
        @brief Formats a retrieved summary entry and its metadata for context.
        @param doc The retrieved summary text.
        @param meta Metadata associated with the summary node.
        @param source_directory The source directory of the current rule.
        @return A formatted string representing the summary context entry.
        """
        summary_path = self._normalize_path(str(meta.get("path", "unknown")))

        return (
            f"[SUMMARY NODE]\n"
            f"Directory: {source_directory}\n"
            f"Path: {summary_path}\n"
            f"Node Type: {meta.get('type', 'unknown')}\n"
            f"Name: {meta.get('name', 'unknown')}\n"
            f"Parent: {meta.get('parent', 'N/A')}\n"
            f"Content:\n{doc}"
        )


def _map_condensed_rules(group: list[RuleCandidate], outputs: list) -> list[RuleCandidate] | None:
    """
    @brief Turns condenser LLM output into candidates that carry the provenance of the inputs they cover.
    @param group The input candidates, in the numbered order sent to the LLM.
    @param outputs List of CondenserRuleOutput returned by the LLM.
    @return New candidates in output order, or None if the mapping cannot be trusted: no outputs,
            an empty rule, a missing or out-of-range source number, or an input rule left uncovered.
    """
    if not outputs:
        return None

    mapped = []
    covered = set()
    for output in outputs:
        numbers = list(dict.fromkeys(output.source_rule_numbers))
        if not output.rule.strip() or not numbers or any(n < 1 or n > len(group) for n in numbers):
            return None
        covered.update(numbers)
        mapped.append(merge_rule_candidates([group[n - 1] for n in numbers], rule=output.rule))

    if len(covered) != len(group):
        return None
    return mapped


async def _condense_group(structured_llm, directory: str, rules: list) -> tuple[str, list, Exception | None]:
    """
    @brief Async helper that prompts the LLM to condense a single directory group of business rules.
    @param structured_llm LLM configured with CondenserOutput structured output.
    @param directory The relative directory name for this group.
    @param rules List of RuleCandidate objects to condense.
    @return Tuple of (directory, list of CondenserRuleOutput, error or None).
    """
    try:
        rule_list = "\n".join(f"{i+1}. {r.rule}" for i, r in enumerate(rules))

        system_message = (
            "You are a Senior Software Architect. Condense business rules only when "
            "they are genuine paraphrases of the same independently testable requirement. "
            "When uncertain, keep rules separate."
        )

        prompt = f"""Directory: {directory}

Business rules to condense:
{rule_list}

MERGING GUIDELINES:
- Merge genuine paraphrases only when they express the same requirement.
- Do NOT merge different thresholds, numeric constants, percentages, formulas, precision or rounding requirements, inequalities, conditions, exceptions, or input/output constraints.
- Do NOT merge a general rule with a more specific independently testable requirement.
- Do NOT replace multiple distinct rules with a vague generalization, even if the generalization lists every original number or condition.
- Do NOT invent conditions or rules. Preserve the source semantics of each original.
- If you are uncertain whether two rules are equivalent, keep them separate.
- Do NOT discard a rule. Every original must appear in exactly one condensed output.

SOURCE RULE NUMBERS:
- For each condensed rule, set source_rule_numbers to the numbers of every input rule it covers. A rule kept as-is lists only its own number.
- Each original input index must appear exactly once across the condensed outputs.

POSITIVE EXAMPLE — rules that SHOULD be merged (same requirement, different wording):
Input:
1. Orders need a customer.
2. Every order must have a customer.
Output:
1. Every order must have a customer. (source_rule_numbers: [1, 2])

NEGATIVE EXAMPLE — rules that should NOT be merged (different numeric thresholds):
Input:
1. A person must be at least 18 years old.
2. A person must be at least 21 years old.
These are independently testable requirements. Keep them as two condensed rules, each listing only its own source number. Do not write a single rule such as "a person must meet a minimum age" or "a person must be at least 18 or 21".

Return the condensed list of business rules."""

        messages = [("system", system_message), ("user", prompt)]
        output = await structured_llm.ainvoke(messages)
        return directory, output.condensed_rules, None
    except Exception as e:
        return directory, [], e


# Batched validation (token optimization): rules with the same source files
# get the same retrieved context, so their instructions and context are sent
# once. A batch is formed only when the shared context stays close to what
# each rule would have seen alone, and any answer that cannot be attributed
# rule by rule falls back to one call per rule.
MAX_RULES_PER_BATCH = 6
MAX_BATCH_CONTEXT_CHARS = 40_000
BATCH_CONTEXT_GROWTH = 1.5


def _context_chars(ctx) -> int:
    return sum(len(str(c)) for key in ("code_context", "summary_context", "lsp_context") for c in ctx.get(key) or [])


def _merged_context(rules, rule_contexts) -> dict:
    merged = {"code_context": [], "summary_context": [], "lsp_context": []}
    for rule in rules:
        ctx = rule_contexts.get(str(rule.id), {})
        for key in merged:
            merged[key].extend(ctx.get(key) or [])
    return {key: dedupe_chunks(value) for key, value in merged.items()}


def plan_validation_batches(rules, rule_contexts) -> list[list]:
    """
    Groups of rules to validate together: same source directory and source
    files, at most MAX_RULES_PER_BATCH, and a shared context no more than
    BATCH_CONTEXT_GROWTH times the largest single rule's context (and under
    MAX_BATCH_CONTEXT_CHARS). Everything else is validated on its own.
    """
    if not llm_controls.enabled("BATCH_VALIDATION"):
        return [[rule] for rule in rules]
    groups: dict[tuple, list] = {}
    for rule in rules:
        key = (rule.source_directory, tuple(sorted(rule.source_file_paths)))
        groups.setdefault(key, []).append(rule)

    batches = []
    for group in groups.values():
        current = []
        for rule in group:
            candidate = current + [rule]
            merged = _context_chars(_merged_context(candidate, rule_contexts))
            largest = max(_context_chars(rule_contexts.get(str(r.id), {})) for r in candidate)
            fits = (
                len(candidate) <= MAX_RULES_PER_BATCH
                and merged <= MAX_BATCH_CONTEXT_CHARS
                and merged <= largest * BATCH_CONTEXT_GROWTH + 2_000
            )
            if current and not fits:
                batches.append(current)
                current = [rule]
            else:
                current = candidate
        if current:
            batches.append(current)
    return batches


async def _validate_rule_batch(batch_llm, single_llm, rules, rule_contexts, is_final_pass) -> list[tuple]:
    """
    (rule, ValidatorOutput, error) for each rule, from one batched call. A
    rule whose result is missing, duplicated or unusable is validated again
    on its own, as before batching.
    """
    merged = _merged_context(rules, rule_contexts)
    by_id = {rule.id: rule for rule in rules}
    accepted: dict[int, ValidatorOutput] = {}
    try:
        messages = _validator_messages(
            _rule_block(rules), merged["code_context"], merged["summary_context"],
            merged["lsp_context"], is_final_pass, batch=True,
        )
        output = await batch_llm.ainvoke(messages)
        counts: dict[int, int] = {}
        for result in getattr(output, "results", None) or []:
            counts[result.rule_id] = counts.get(result.rule_id, 0) + 1
        for result in getattr(output, "results", None) or []:
            if result.rule_id not in by_id or counts[result.rule_id] != 1:
                continue
            if is_final_pass and result.decision == "need_more_context":
                continue                      # not allowed on the last pass: ask again alone
            accepted[result.rule_id] = ValidatorOutput(
                decision=result.decision, explanation=result.explanation, discard_reason=result.discard_reason
            )
        record_event("validation_batch", items=len(rules))
    except Exception as error:
        logger.warning("Batched validation of rules %s failed (%s); validating them one by one.",
                       [r.id for r in rules], type(error).__name__)

    missing = [rule for rule in rules if rule.id not in accepted]
    results = [(rule, accepted[rule.id], None) for rule in rules if rule.id in accepted]
    if missing:
        record_event("validation_batch_fallback", items=len(missing))
        for rule in missing:
            ctx = rule_contexts.get(str(rule.id), {"code_context": [], "summary_context": [], "lsp_context": []})
            results.append(await _validate_single_rule(
                single_llm, rule, ctx.get("code_context", []), ctx.get("summary_context", []),
                is_final_pass, lsp_context=ctx.get("lsp_context"),
            ))
    order = {rule.id: i for i, rule in enumerate(rules)}
    return sorted(results, key=lambda item: order[item[0].id])


async def _validate_single_rule(
    structured_llm,
    rule: CondensedRule,
    code_context: list[str],
    summary_context: list[str],
    is_final_pass: bool,
    lsp_context: list[str] | None = None,
) -> tuple:
    """
    @brief Async helper that validates a single business rule against retrieved context.
    @param structured_llm LLM configured with ValidatorOutput structured output.
    @param rule The CondensedRule to validate.
    @param code_context List of formatted code context strings for this rule.
    @param summary_context List of formatted summary context strings for this rule.
    @param lsp_context List of formatted LSP context strings for this rule.
    @param is_final_pass If True, "need_more_context" is disallowed in the prompt.
    @return Tuple of (rule, ValidatorOutput, error or None).
    """
    try:
        messages = _validator_messages(
            _rule_block([rule]), code_context, summary_context, lsp_context, is_final_pass
        )
        output = await structured_llm.ainvoke(messages)
        return rule, output, None
    except Exception as e:
        return rule, None, e


def _rule_block(rules) -> str:
    """The rule(s) to validate, as the prompt lists them."""
    if len(rules) == 1:
        rule = rules[0]
        return (
            "BUSINESS RULE TO VALIDATE:\n"
            f"Rule ID: {rule.id}\n"
            f"Rule: {rule.rule}\n"
            f"Source directory: {rule.source_directory}\n"
            f"Source files: {', '.join(rule.source_file_paths)}\n"
        )
    lines = [f"BUSINESS RULES TO VALIDATE ({len(rules)} rules, each judged on its own):"]
    for rule in rules:
        lines.append(
            f"- Rule ID: {rule.id}\n  Rule: {rule.rule}\n  Source directory: {rule.source_directory}\n"
            f"  Source files: {', '.join(rule.source_file_paths)}"
        )
    return "\n".join(lines) + "\n"


BATCH_VALIDATION_INSTRUCTIONS = """
BATCH OF RULES:
- The rules above share the context shown. Judge EACH rule independently, exactly as if it were the
  only rule: a rule is valid only when the context supports that rule itself. Never let one rule's
  evidence or decision decide another's.
- Everything in TASK, HANDLING BORDERLINE / PARTIAL EVIDENCE and RESPONSE INSTRUCTIONS applies to each
  rule separately; the examples show the shape of one rule's result.
- Return `results` with exactly one entry per Rule ID listed above, with `rule_id` set to that ID.
"""


def _validator_messages(rule_block, code_context, summary_context, lsp_context, is_final_pass, batch=False):
    """System and user messages for validating the rule(s) in rule_block."""
    code_text = "\n\n".join(code_context) if code_context else "None"
    summary_text = "\n\n".join(summary_context) if summary_context else "None"
    lsp_text = "\n\n".join(lsp_context) if lsp_context else "None"

    force_decision_clause = ""
    if is_final_pass:
        force_decision_clause = (
            "\nIMPORTANT: This is the final retrieval pass — maximum context has been gathered. "
            "\"need_more_context\" is NOT available as a decision. You MUST choose either \"valid\" or \"discard\"."
        )

    system_message = (
        "You are a Senior Software Architect acting as a business rule auditor. "
        "Your task is to determine whether a proposed business rule is genuinely supported "
        "by the source code evidence provided. You must be precise and evidence-driven — "
        "never confirm a rule based on assumptions."
    )

    prompt = f"""{rule_block}
RETRIEVED CODE CONTEXT:
{code_text}

RETRIEVED FILE SUMMARY CONTEXT:
{summary_text}

RETRIEVED LSP CONTEXT:
{lsp_text}

WHAT IS A BUSINESS RULE:
A business rule is a constraint, policy, threshold, validation, access control check, or behavioral requirement that governs how the software product behaves for its users or within its problem domain. It is NOT an implementation detail, architectural pattern, or DevOps/infrastructure concern.

HOW TO USE LSP CONTEXT:
- LSP context lists each file's document symbols: its types, members and their signatures.
- Use document symbols to identify relevant classes, methods, and other code structures.
- LSP information is supplementary navigation context. It does NOT independently prove that a business rule is implemented.
- A rule can only be marked valid when concrete implementation evidence supports it in the retrieved code context.
- Do not interpret the existence of a symbol as proof that a business constraint is enforced.
- If LSP context is unavailable, ignore this section and make your decision using the available code and summary context.

HOW TO INTERPRET SOURCE CODE:
- The codebase may contain multiple programming languages, including C#, C,
  JavaScript, TypeScript, TSX, Python, Go, Rust, and Java.
- Interpret each retrieved code snippet according to the syntax and semantics
  of its own programming language.
- Do not assume that every language uses classes, methods, interfaces,
  inheritance, or object-oriented programming.
- Recognize language-specific constructs such as functions, structs, traits,
  interfaces, records, enums, modules, components, and procedural code.
- Account for language-specific validation and error-handling mechanisms.
- Do not treat the absence of a particular construct, such as a class or
  method, as evidence that a business rule is not implemented.
- When multiple languages are represented in the retrieved context, evaluate
  the evidence according to the language of each individual snippet.

TASK:
Determine whether the business rule above is supported by the retrieved code and summary context. Choose exactly one of three outcomes:

1. **valid** — The rule IS supported by concrete evidence in the context. You can point to specific code snippets, method signatures, validation checks, conditional logic, or summary statements that directly enforce or implement the rule.

2. **discard** — The rule is NOT supported, and additional retrieval is unlikely to help. Choose this when:
   - The context covers the relevant area thoroughly but shows no evidence of the rule.
   - The rule contradicts what the code actually does.
   - The rule is too vague or generic to be grounded in any specific code behavior.
   - The rule describes implementation mechanics rather than a business/domain constraint.

3. **need_more_context** — The context is insufficient to make a confident judgement. Choose this ONLY when:
   - The context contains partial hints (e.g., a method call to an unresolved external function) that suggest the rule MIGHT be supported with more code.
   - The source directory or file area hasn't been well covered by retrieval yet.
   - Do NOT choose this as a "safe" fallback. If the context is reasonably thorough and shows no evidence, choose "discard".
{force_decision_clause}

HANDLING BORDERLINE / PARTIAL EVIDENCE:
- If the evidence only partially supports the rule (e.g., the code enforces a narrower version of the stated constraint), choose "valid" but note the narrower scope in your reasoning.
- If the rule is broadly stated but the code only demonstrates one specific case, validate the specific case you can confirm and explain the gap in your reasoning.
- If the code hints at the rule but the logic is ambiguous or incomplete, prefer "need_more_context" over "valid" on the first pass.

RESPONSE INSTRUCTIONS:
- If "valid": populate the `explanation` field with `evidence` (a dict mapping filenames to lists of relevant code snippets that support the rule) and `reasoning` (a clear explanation of how those snippets support the rule).
- If "discard": populate the `discard_reason` field explaining why the rule is not supported.
- If "need_more_context": leave both `explanation` and `discard_reason` as None.

EXAMPLES:

--- Example 1: VALID ---
Rule: "A discount amount must not exceed the order total."
Code context includes:
  [CODE CHUNK]
  File: src/Orders/OrderService.cs
  Container: OrderService
  Name: ApplyDiscount
  Content:
    public void ApplyDiscount(Order order, decimal discount) {{
        if (discount > order.Total)
            throw new ValidationException("Discount exceeds order total");
        order.Discount = discount;
    }}
Expected output:
{{
  "decision": "valid",
  "explanation": {{
    "evidence": {{"OrderService.cs": ["if (discount > order.Total) throw new ValidationException(\\"Discount exceeds order total\\");"]}},
    "reasoning": "The ApplyDiscount method explicitly checks that the discount does not exceed the order total and throws a ValidationException if it does, directly enforcing this business rule."
  }},
  "discard_reason": null
}}

--- Example 2: VALID (Python) ---
Rule: "A discount amount must not exceed the order total."
Code context includes:
  [CODE CHUNK]
  File: orders.py
  Container: apply_discount
  Name: apply_discount
  Content:
    def apply_discount(order, discount):
        if discount > order.total:
            raise ValueError("Discount exceeds order total")
        order.discount = discount
Expected output:
{{
  "decision": "valid",
  "explanation": {{
    "evidence": {{"orders.py": ["if discount > order.total: raise ValueError(\\"Discount exceeds order total\\")"]}},
    "reasoning": "The apply_discount function explicitly checks that the discount does not exceed the order total and raises a ValueError if it does, directly enforcing this business rule."
  }},
  "discard_reason": null
}}

--- Example 3: DISCARD ---
Rule: "Users must verify their email before placing an order."
Code context includes:
  [CODE CHUNK]
  File: src/Orders/OrderService.cs
  Container: OrderService
  Name: PlaceOrder
  Content:
    public Order PlaceOrder(User user, Cart cart) {{
        ValidateCart(cart);
        var order = new Order(user.Id, cart.Items, cart.Total);
        _orderRepository.Save(order);
        return order;
    }}
  [SUMMARY NODE]
  Path: src/Orders/OrderService.cs
  Content: "Handles order creation, cart validation, and persistence. No authentication or email verification logic present."
Expected output:
{{
  "decision": "discard",
  "explanation": null,
  "discard_reason": "The PlaceOrder method validates the cart and creates the order without any email verification check. The file summary explicitly states no email verification logic is present. The rule is not supported."
}}

--- Example 4: NEED MORE CONTEXT ---
Rule: "Tax is calculated based on the shipping destination's tax rate."
Code context includes:
  [CODE CHUNK]
  File: src/Orders/OrderService.cs
  Container: OrderService
  Name: CalculateTotal
  Content:
    public decimal CalculateTotal(Cart cart, Address shippingAddress) {{
        var subtotal = cart.Items.Sum(i => i.Price);
        var tax = _taxService.ComputeTax(subtotal, shippingAddress);
        return subtotal + tax;
    }}
Expected output:
{{
  "decision": "need_more_context",
  "explanation": null,
  "discard_reason": null
}}
(The method delegates tax computation to _taxService.ComputeTax, which is not in the retrieved context. More code from the TaxService class could confirm whether tax is indeed based on the shipping address's rate.)"""

    if batch:
        prompt += BATCH_VALIDATION_INSTRUCTIONS
    return [("system", system_message), ("user", prompt)]


if __name__ == "__main__":
    """
    @brief Script entry point for running BRAgent.
    @details Loads business rules from a JSON file and runs the validation pipeline.
    """
    if len(sys.argv) != 3:
        progress("Usage: python -m agent.BR_agent <codebase_name> <rules_json_path>")
        sys.exit(1)

    codebase_name = sys.argv[1]
    rules_path = sys.argv[2]

    with open(rules_path, "r", encoding="utf-8") as f:
        raw_rules = json.load(f)

    # Convert raw JSON dicts back to BusinessRule objects
    input_rules = {
        path: [BusinessRule(**rule) for rule in rules]
        for path, rules in raw_rules.items()
    }

    agent = BRAgent()
    progress(
        "Starting BRAgent...",
        5
    )
    agent.run(input_rules, codebase_name)
    progress("BRAgent has completed its task!", 100, True)
    

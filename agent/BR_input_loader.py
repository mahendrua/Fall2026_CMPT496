"""
@file BR_input_loader.py
@brief Loads file-level (G1) and directory-level (G2) business rules into one common format.
@details Reads the business_rules.json files written by FileSummaryAgent and
DirectoryAgent, validates them against their existing output models, normalizes
paths against the codebase root, and returns a flat list of RuleCandidate objects.
Rules are not validated or condensed here. load_rule_candidates() keeps every
candidate; deduplicate_rule_candidates() is a separate, explicit step that
merges exact duplicates:

    inputs = load_rule_candidates(codebase_root)
    candidates = deduplicate_rule_candidates(inputs.candidates)
"""

import json
import logging
import os
import posixpath
import re
from pathlib import Path
from typing import NamedTuple

from pydantic import ValidationError

from agent.structured_output.BR_output import RuleCandidate, RuleProvenance
from agent.structured_output.directory_output import BusinessRulesOutput
from agent.structured_output.file_summary_output import BusinessRule

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent.parent

_DRIVE_RE = re.compile(r"^[A-Za-z]:/")


class RuleInputError(ValueError):
    """
    @brief Raised when a business rule input file is malformed or does not match its schema.
    """


class RuleInputs(NamedTuple):
    """
    @brief Result of load_rule_candidates().
    @var candidates All loaded rule candidates, file-level first, in input order.
    @var missing_inputs Optional default inputs that were not found, keyed by "file" or "directory".
    """
    candidates: list[RuleCandidate]
    missing_inputs: dict[str, Path]


def default_rule_input_paths(codebase_name: str, app_dir: Path = APP_DIR) -> dict[str, Path]:
    """
    @brief Returns the default business_rules.json locations written by G1 and G2.
    @param codebase_name Name of the codebase (the root folder name).
    @param app_dir Application directory containing the agent output folders.
    @return Dict with "file" and "directory" input paths.
    """
    app_dir = Path(app_dir)
    return {
        "file": app_dir / "agent" / "file_summary_agent_output" / codebase_name / "business_rules" / "business_rules.json",
        "directory": app_dir / "agent" / "directory_agent_output" / codebase_name / "business_rules" / "business_rules.json",
    }


def load_rule_candidates(
    codebase_root,
    file_rules_path=None,
    directory_rules_path=None,
    app_dir: Path = APP_DIR,
) -> RuleInputs:
    """
    @brief Loads file-level and directory-level business rules as RuleCandidate objects.

    @details
    A path passed explicitly must exist. A path left as None falls back to the
    default output location and is optional: if only one default exists it is
    loaded and the other is reported in missing_inputs. A path passed as False
    skips that input entirely (it is neither loaded nor reported missing). If no
    input exists at all, FileNotFoundError is raised.

    @param codebase_root The selected codebase root directory.
    @param file_rules_path File-level rules JSON (path -> list of BusinessRule dicts), None for the default, or False to skip.
    @param directory_rules_path Directory-level rules JSON (path -> BusinessRulesOutput dict), None for the default, or False to skip.
    @param app_dir Application directory used to resolve default input paths.
    @return RuleInputs with the candidates and any missing optional inputs.
    @raises FileNotFoundError If an explicit input is missing, or no input exists.
    @raises RuleInputError If an input contains malformed JSON or invalid entries.
    """
    root = _normalize_root(codebase_root)
    defaults = default_rule_input_paths(Path(root["abs"]).name, app_dir)
    requested = {"file": file_rules_path, "directory": directory_rules_path}

    found: dict[str, Path] = {}
    missing: dict[str, Path] = {}
    for kind, explicit in requested.items():
        if explicit is False:
            continue
        path = Path(explicit) if explicit is not None else defaults[kind]
        if path.is_file():
            found[kind] = path
        elif explicit is not None:
            raise FileNotFoundError(f"{kind.capitalize()}-level business rules not found: {path}")
        else:
            missing[kind] = path

    if not found:
        if not missing:
            raise FileNotFoundError("No business rule inputs were requested.")
        raise FileNotFoundError(
            "No business rule inputs found. Expected at least one of: "
            + ", ".join(f"{kind}-level rules at {path}" for kind, path in missing.items())
        )

    for kind, path in missing.items():
        logger.warning(f"{kind.capitalize()}-level business rules not found, continuing without them: {path}")

    candidates: list[RuleCandidate] = []
    if "file" in found:
        candidates.extend(_load_file_rules(found["file"], root))
    if "directory" in found:
        candidates.extend(_load_directory_rules(found["directory"], root))

    return RuleInputs(candidates=candidates, missing_inputs=missing)


def deduplicate_rule_candidates(candidates: list[RuleCandidate]) -> list[RuleCandidate]:
    """
    @brief Merges exact duplicate rule candidates within the same source directory.

    @details
    Matching policy (deliberately conservative; semantic merging is left to the
    BR agent's AI condenser):
    - Two candidates match only if their source_directory strings are equal
      (paths are already normalized by load_rule_candidates()) and their rule
      text is equal after trimming and collapsing runs of whitespace.
    - Case, punctuation and "Inference:" prefixes are significant, so
      differently worded rules and rules from different directories stay separate.

    Each merged candidate keeps the first candidate's rule text and origin, the
    union of all source_file_paths, and every distinct provenance record (origin
    plus its source files) in first-seen order. Output order follows the first
    occurrence of each group. Inputs are not modified, and running this on its
    own output returns an equal result.

    @param candidates Rule candidates, typically from load_rule_candidates().
    @return New list of merged RuleCandidate objects.
    """
    from agent import llm_controls

    groups: dict[tuple[str, str], list[RuleCandidate]] = {}
    for candidate in candidates:
        key = (candidate.source_directory, " ".join(candidate.rule.split()))
        groups.setdefault(key, []).append(candidate)

    merged = [merge_rule_candidates(group) for group in groups.values()]
    if len(merged) < len(candidates):
        llm_controls.record_event("duplicate_rules_merged", items=len(candidates) - len(merged))
    near = near_duplicate_pairs(merged)
    if near:
        # Reported only: wording differences may hide different requirements,
        # so merging stays with the condenser, which keeps them apart when unsure.
        llm_controls.record_event("near_duplicate_rules_seen", items=len(near))
    return merged


_INFERENCE_PREFIX = "inference:"
_TRAILING = ".;:!"


def rule_identity(text: str) -> str:
    """
    A looser comparison key used only to report near duplicates: case,
    trailing punctuation and an "Inference:" label ignored. Merging keeps the
    stricter policy above (only whitespace is ignored).
    """
    normal = " ".join(text.split()).casefold()
    if normal.startswith(_INFERENCE_PREFIX):
        normal = normal[len(_INFERENCE_PREFIX):].strip()
    return normal.rstrip(_TRAILING).strip()


def near_duplicate_pairs(candidates: list[RuleCandidate], threshold: float = 0.8) -> list[tuple[int, int]]:
    """
    Pairs of rules in one directory that share most of their words and all
    their numbers. Used only for reporting; nothing is merged.
    """
    import re

    def words(text):
        return set(re.findall(r"[a-z0-9.]+", rule_identity(text)))

    def numbers(text):
        return sorted(re.findall(r"\d+(?:\.\d+)?", text))

    pairs = []
    for i, a in enumerate(candidates):
        for j in range(i + 1, len(candidates)):
            b = candidates[j]
            if a.source_directory != b.source_directory or numbers(a.rule) != numbers(b.rule):
                continue
            wa, wb = words(a.rule), words(b.rule)
            if wa and wb and len(wa & wb) / len(wa | wb) >= threshold:
                pairs.append((i, j))
    return pairs


def merge_rule_candidates(group: list[RuleCandidate], rule: str = None) -> RuleCandidate:
    """
    @brief Combines the provenance of several candidates into one new candidate.

    @details
    Keeps the first candidate's source_directory and origin, the union of all
    source_file_paths, and every distinct provenance record (origin plus its
    source files) in first-seen order. Does not decide whether the candidates
    should be merged; callers choose the group.

    @param group Non-empty list of candidates to combine.
    @param rule Rule text for the result. Defaults to the first candidate's text.
    @return New RuleCandidate; the inputs are not modified.
    """
    first = group[0]
    provenance = []
    seen = set()
    for candidate in group:
        for record in candidate.provenance:
            files = list(dict.fromkeys(record.source_file_paths))
            record_key = (record.origin, tuple(files))
            if record_key not in seen:
                seen.add(record_key)
                provenance.append(RuleProvenance(origin=record.origin, source_file_paths=files))

    return RuleCandidate(
        rule=first.rule if rule is None else rule,
        source_directory=first.source_directory,
        source_file_paths=list(dict.fromkeys(p for c in group for p in c.source_file_paths)),
        origin=first.origin,
        provenance=provenance,
    )


def _load_file_rules(path: Path, root: dict) -> list[RuleCandidate]:
    """
    @brief Converts file-level output ({file_path: [BusinessRule, ...]}) into candidates.
    @details FileSummaryAgent keys this output by the path the LLM wrote back, which may be
             shortened (e.g. just the file name). Each rule's source_file is set by agent code
             from the real path, so it decides the rule's file and directory when present; the
             key is only used for rules without a source_file.
    """
    raw = _read_json_object(path)
    candidates = []
    for file_key, rules in raw.items():
        if not isinstance(rules, list):
            raise RuleInputError(f"{path}: entry {file_key!r} must be a list of rules, got {type(rules).__name__}.")

        for index, item in enumerate(rules):
            location = f"{path}: entry {file_key!r}, rule #{index}"
            if not isinstance(item, dict):
                raise RuleInputError(f"{location}: expected an object with a 'rule' field, got {type(item).__name__}.")
            try:
                rule = BusinessRule.model_validate(item)
            except ValidationError as e:
                raise RuleInputError(f"{location}: {_describe(e)}") from e
            _require_text(rule.rule, location)

            rel_file = normalize_rule_path(rule.source_file or file_key, root)

            candidates.append(RuleCandidate(
                rule=rule.rule,
                source_directory=posixpath.dirname(rel_file) or ".",
                source_file_paths=[rel_file],
                origin="file",
            ))
    return candidates


def _load_directory_rules(path: Path, root: dict) -> list[RuleCandidate]:
    """
    @brief Converts directory-level output ({dir_path: BusinessRulesOutput}) into candidates.
    @details Source files are unknown for directory rules, so source_file_paths stays empty.
    """
    raw = _read_json_object(path)
    candidates = []
    for dir_key, entry in raw.items():
        location = f"{path}: entry {dir_key!r}"
        if not isinstance(entry, dict):
            raise RuleInputError(f"{location}: expected an object with observed_rules/inferred_rules, got {type(entry).__name__}.")
        try:
            output = BusinessRulesOutput.model_validate(entry)
        except ValidationError as e:
            raise RuleInputError(f"{location}: {_describe(e)}") from e

        # directory_path is written root-relative by DirectoryAgent; the key is
        # the absolute path on the machine that generated the output.
        source_dir = normalize_rule_path(output.directory_path or dir_key, root)

        for field, origin in (("observed_rules", "directory_observed"), ("inferred_rules", "directory_inferred")):
            for index, text in enumerate(getattr(output, field)):
                _require_text(text, f"{location}, {field}[{index}]")
                candidates.append(RuleCandidate(
                    rule=text,
                    source_directory=source_dir,
                    source_file_paths=[],
                    origin=origin,
                ))
    return candidates


def normalize_rule_path(path_value: str, root: dict) -> str:
    """
    @brief Normalizes a rule path to a POSIX path relative to the codebase root.

    @details
    Handles Windows separators, absolute paths under the root, absolute paths
    from another machine that contain the codebase folder name, paths relative
    to the working directory that include the root, and paths prefixed with the
    codebase name. Returns "." for the root itself. An absolute path that cannot
    be related to the root is returned unchanged (normalized to POSIX).

    @param path_value The raw path from the input JSON.
    @param root Normalized root info from _normalize_root().
    @return The normalized path.
    """
    path = posixpath.normpath(str(path_value).strip().replace("\\", "/"))
    name = root["name"]

    if _is_abs(path):
        rel = _strip_prefix(path, root["abs"])
        if rel is None:
            # Generated on another machine/location: cut after the codebase folder.
            parts = path.split("/")
            ignore_case = bool(_DRIVE_RE.match(path))
            for i, part in enumerate(parts[1:], start=1):
                if _same(part, name, ignore_case):
                    rel = "/".join(parts[i + 1:])
                    break
        return (rel or ".") if rel is not None else path

    if path == ".":
        return "."
    if root["rel"]:
        rel = _strip_prefix(path, root["rel"])
        if rel is not None:
            return rel or "."
    head, _, rest = path.partition("/")
    if head == name and not (Path(root["abs"]) / path).exists():
        return rest or "."
    return path


def _normalize_root(codebase_root) -> dict:
    """
    @brief Precomputes the root forms used by normalize_rule_path().
    @return Dict with "abs" (absolute POSIX root), "rel" (the root as given, if relative), and "name".
    """
    given = posixpath.normpath(str(codebase_root).strip().replace("\\", "/"))
    abs_root = posixpath.normpath(os.path.abspath(str(codebase_root)).replace("\\", "/"))
    return {
        "abs": abs_root,
        "rel": None if _is_abs(given) or given == "." else given,
        "name": posixpath.basename(abs_root),
    }


def _is_abs(path: str) -> bool:
    return path.startswith("/") or bool(_DRIVE_RE.match(path))


def _same(a: str, b: str, ignore_case: bool) -> bool:
    return a.casefold() == b.casefold() if ignore_case else a == b


def _strip_prefix(path: str, prefix: str) -> str | None:
    """
    @brief Returns path relative to prefix ("" if equal), or None if path is not under prefix.
    @details Comparison ignores case for Windows drive paths.
    """
    ignore_case = bool(_DRIVE_RE.match(path) or _DRIVE_RE.match(prefix))
    if _same(path, prefix, ignore_case):
        return ""
    head = prefix.rstrip("/") + "/"
    if _same(path[:len(head)], head, ignore_case):
        return path[len(head):]
    return None


def _read_json_object(path: Path) -> dict:
    """
    @brief Reads a JSON file whose top level must be an object.
    @raises RuleInputError On malformed JSON or a non-object top level.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        raise RuleInputError(f"{path}: malformed JSON at line {e.lineno}, column {e.colno}: {e.msg}.") from e
    if not isinstance(data, dict):
        raise RuleInputError(f"{path}: expected a JSON object at the top level, got {type(data).__name__}.")
    return data


def _require_text(text: str, location: str) -> None:
    if not text.strip():
        raise RuleInputError(f"{location}: rule text is empty.")


def _describe(error: ValidationError) -> str:
    """
    @brief Summarizes a pydantic ValidationError as 'field: message; ...'.
    """
    return "; ".join(
        f"{'.'.join(str(p) for p in err['loc']) or 'value'}: {err['msg']}"
        for err in error.errors()
    )

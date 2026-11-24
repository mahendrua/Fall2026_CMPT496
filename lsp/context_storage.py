
"""
@file backend/lsp/context_storage.py
@brief Persistent storage for collected LSP codebase context.
@details Serializes CodebaseContext and its nested models to JSON and
         reconstructs their original Python types when loading.
"""

import hashlib
import json
import logging
import re
import sys

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from lsp.context import CodebaseContext, FileContext
from lsp.freshness import compare, source_fingerprint
from utils.output_redaction import OutputRedactionError, save_json
from lsp.models import (
    DocumentSymbol,
    Definition,
    Reference,
    Location,
    Range,
    Position,
)

logger = logging.getLogger(__name__)

# 2: metadata records the project's source fingerprint (lsp/freshness.py).
SCHEMA_VERSION = 3  # 3: definitions and references carry their symbol (M2)


class ContextStorageError(Exception):
    """Raised when saved LSP context cannot be read or reconstructed."""


class StaleContextError(ContextStorageError):
    """Raised when saved LSP context no longer matches the project's source."""


REFRESH_HINT = "Run Create LSP Context again to refresh it."


def get_context_storage_dir(codebase_path: str | Path, output_dir=None) -> Path:
    """
    Return the storage directory for a particular codebase.

    Storage layout:
        agent/lsp_context_output/<codebase_name>_<path_hash>/
    """

    codebase_path = Path(codebase_path).resolve()

    if output_dir is not None:
        base_dir = Path(output_dir).resolve()
    elif getattr(sys, "frozen", False):
        # Packaged app: next to the executable, like the other agents' output.
        base_dir = Path(sys.executable).parent
    else:
        # context_storage.py is in <repo>/lsp/, so parents[1] is the repo.
        base_dir = Path(__file__).resolve().parents[1]

    safe_name = re.sub(r"[^a-zA-Z0-9_-]", "_", codebase_path.name)

    path_hash = hashlib.sha256(
        str(codebase_path).encode("utf-8")
    ).hexdigest()[:10]

    return (
        base_dir
        / "agent"
        / "lsp_context_output"
        / f"{safe_name}_{path_hash}"
    )


def _serialize_symbol(symbol: DocumentSymbol) -> dict:
    """Convert a DocumentSymbol and its children into JSON-compatible data."""

    return {
        "name": symbol.name,
        "kind": symbol.kind,
        "range": symbol.range.model_dump(mode="json"),
        "selection_range": symbol.selection_range.model_dump(mode="json"),
        "detail": symbol.detail,
        "children": [
            _serialize_symbol(child)
            for child in symbol.children
        ],
    }


def _deserialize_symbol(data: dict) -> DocumentSymbol:
    """Reconstruct a DocumentSymbol, including nested children."""

    return DocumentSymbol(
        name=data["name"],
        kind=data["kind"],
        range=Range.model_validate(data["range"]),
        selection_range=Range.model_validate(data["selection_range"]),
        detail=data.get("detail"),
        children=[
            _deserialize_symbol(child)
            for child in data.get("children", [])
        ],
    )


def _serialize_file_context(file_context: FileContext) -> dict:
    """Convert a FileContext into JSON-compatible data."""

    return {
        "file_path": str(file_context.file_path),
        "language": file_context.language,
        "symbols": [
            _serialize_symbol(symbol)
            for symbol in file_context.symbols
        ],
        "definitions": [
            definition.model_dump(mode="json")
            for definition in file_context.definitions
        ],
        "references": [
            reference.model_dump(mode="json")
            for reference in file_context.references
        ],
    }


def _deserialize_file_context(data: dict) -> FileContext:
    """Reconstruct a FileContext and its nested LSP models."""

    return FileContext(
        file_path=Path(data["file_path"]),
        language=data["language"],
        symbols=[
            _deserialize_symbol(symbol)
            for symbol in data.get("symbols", [])
        ],
        definitions=[
            Definition.model_validate(definition)
            for definition in data.get("definitions", [])
        ],
        references=[
            Reference.model_validate(reference)
            for reference in data.get("references", [])
        ],
    )


def save_codebase_context(
    context: CodebaseContext,
    output_dir=None,
) -> Path:
    """
    Save collected LSP context to disk.

    Args:
        context: The collected CodebaseContext.
        output_dir: Optional writable application output directory.

    Returns:
        Path to the saved context.json file.
    """

    if not isinstance(context, CodebaseContext):
        raise TypeError("context must be a CodebaseContext instance")

    storage_dir = get_context_storage_dir(
        context.codebase_path,
        output_dir,
    )

    logger.info("LSP context storage location: %s", storage_dir)
    storage_dir.mkdir(parents=True, exist_ok=True)

    context_data = {
        "codebase_path": str(context.codebase_path.resolve()),
        "languages": sorted(context.languages),
        "warnings": context.warnings,
        "files": {
            relative_path: _serialize_file_context(file_context)
            for relative_path, file_context in context.files.items()
        },
    }

    fingerprint = context.source_fingerprint
    if fingerprint is None:
        fingerprint = source_fingerprint(context.codebase_path)

    metadata = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "codebase_path": str(context.codebase_path.resolve()),
        "file_count": len(context.files),
        "languages": sorted(context.languages),
        "source_fingerprint": fingerprint,
    }

    context_file = storage_dir / "context.json"
    metadata_file = storage_dir / "metadata.json"

    try:
        # Cleaned of secrets (T-078): symbols and hover text quote the code.
        # save_json writes a temporary file and swaps it in, so a failure
        # never leaves partially written JSON.
        save_json(context_file, context_data)
        save_json(metadata_file, metadata)

    except (OSError, TypeError, ValueError, OutputRedactionError) as exc:
        raise ContextStorageError(
            f"Failed to save LSP context: {exc}"
        ) from exc

    logger.info(
        "Saved LSP context for %s (%d files)",
        context.codebase_path,
        len(context.files),
    )

    return context_file


def load_codebase_context(
    codebase_path: str | Path,
    output_dir=None,
    check_freshness: bool = True,
) -> CodebaseContext | None:
    """
    Load previously collected LSP context.

    Args:
        codebase_path: The project the context must belong to.
        output_dir: Optional application output directory.
        check_freshness: Reject context whose source files have changed
            since it was collected (lsp/freshness.py). Only reads the
            project; never starts a language server.

    Returns:
        A reconstructed CodebaseContext, or None if no saved context exists.

    Raises:
        StaleContextError: The project's source changed since collection.
        ContextStorageError: If the saved context is invalid or incompatible.
    """

    codebase_path = Path(codebase_path).resolve()

    storage_dir = get_context_storage_dir(
        codebase_path,
        output_dir,
    )

    context_file = storage_dir / "context.json"
    metadata_file = storage_dir / "metadata.json"

    if not context_file.exists() or not metadata_file.exists():
        logger.info("No saved LSP context found for %s", codebase_path)
        return None

    try:
        context_data = json.loads(context_file.read_text(encoding="utf-8"))
        metadata = json.loads(metadata_file.read_text(encoding="utf-8"))

        if metadata.get("schema_version") != SCHEMA_VERSION:
            raise ContextStorageError(
                "Saved LSP context was made by an older version of Checkpoint "
                f"(schema {metadata.get('schema_version')}) and cannot be checked "
                f"for changes. {REFRESH_HINT}"
            )

        saved_path = Path(metadata["codebase_path"]).resolve()

        if saved_path != codebase_path:
            raise ContextStorageError(
                "Saved LSP context belongs to a different codebase."
            )

        if check_freshness:
            try:
                changes = compare(metadata.get("source_fingerprint"), codebase_path)
            except ValueError as exc:
                raise ContextStorageError(
                    f"Saved LSP context has no record of the source it was made from. {REFRESH_HINT}"
                ) from exc

            if changes.stale:
                raise StaleContextError(
                    "Saved LSP context is out of date: the project's source files changed "
                    f"since it was created ({changes.summary()}). {REFRESH_HINT}"
                )

        files = {
            relative_path: _deserialize_file_context(file_data)
            for relative_path, file_data in context_data.get("files", {}).items()
        }

        context = CodebaseContext(
            codebase_path=Path(context_data["codebase_path"]),
            files=files,
            languages=set(context_data.get("languages", [])),
            warnings=context_data.get("warnings", []),
        )

        logger.info(
            "Loaded LSP context for %s (%d files)",
            codebase_path,
            len(context.files),
        )

        return context

    except ContextStorageError:
        raise

    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ContextStorageError(
            f"Failed to load LSP context: {exc}"
        ) from exc


def has_codebase_context(
    codebase_path: str | Path,
    output_dir=None,
) -> bool:
    """Check whether both saved context files exist."""

    storage_dir = get_context_storage_dir(codebase_path, output_dir)

    return (
        (storage_dir / "context.json").is_file()
        and (storage_dir / "metadata.json").is_file()
    )


def delete_codebase_context(
    codebase_path: str | Path,
    output_dir=None,
) -> bool:
    """
    Delete saved LSP context for a codebase.

    Returns:
        True if the saved context directory was deleted, otherwise False.
    """

    import shutil

    storage_dir = get_context_storage_dir(codebase_path, output_dir)

    if not storage_dir.exists():
        return False

    shutil.rmtree(storage_dir)

    logger.info("Deleted LSP context for %s", codebase_path)

    return True

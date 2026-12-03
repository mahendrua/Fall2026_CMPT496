"""
LSP context retrieval functions.
"""

from pathlib import Path

from lsp.context import CodebaseContext
from lsp.formatter import RETRIEVED_LSP_BUDGET, fit_sections, format_file_context, top_level_names
from lsp.paths import local_path, prompt_path


def retrieve_lsp_context(
        lsp_context: CodebaseContext | None,
        source_file_paths: list[str],
        max_related_files: int = 10,
        max_chars: int = RETRIEVED_LSP_BUDGET,
    ) -> list[str]:
        """
        @brief Retrieves LSP context for a rule's source files and related files.

        @details
        Retrieves document symbols, definitions, and references from the
        original source files. It then follows definition and reference
        locations to retrieve context from related files.

        @param lsp_context Complete codebase LSP context.
        @param source_file_paths Files associated with the business rule.
        @param max_related_files Maximum number of additional related files.
        @param max_chars Character budget for everything returned (see
               lsp/formatter.py); source files are kept in full first.
        @return Formatted LSP context strings.
        """
        if lsp_context is None:
            return []

        def lookup(path):
            """A file's context and its key, or (None, None) for a bad path."""
            try:
                # Servers report locations as file:// URIs.
                file_context = lsp_context.get_file_context(local_path(path))
                if file_context is None:
                    return None, None
                return file_context, str(Path(file_context.file_path).resolve())
            except (TypeError, ValueError, OSError, AttributeError):
                return None, None

        # Retrieve the original source files first.
        source_contexts = {}
        for path in source_file_paths or []:
            file_context, key = lookup(path)

            if file_context is not None:
                source_contexts[key] = file_context

        # Identify files connected through definitions and references.
        related_paths = set()

        for file_context in source_contexts.values():
            for item in [*(file_context.definitions or []), *(file_context.references or [])]:
                location = getattr(item, "location", None)
                if location is not None and getattr(location, "file_path", None):
                    related_paths.add(str(location.file_path))

        # Retrieve related file contexts, excluding original source files.
        related_contexts = {}

        for path in sorted(related_paths):
            file_context, key = lookup(path)

            if file_context is None:
                continue

            if key in source_contexts or key in related_contexts:
                continue

            related_contexts[key] = file_context

            if len(related_contexts) >= max_related_files:
                break

        # Format the source files first, followed by related files: the
        # rule's own files are the most relevant, so they are kept in full
        # first when the budget runs short.
        sections, compact = [], {}
        root = lsp_context.codebase_path

        for tag, contexts in (("SOURCE", source_contexts), ("RELATED", related_contexts)):
            for key, file_context in contexts.items():
                formatted = format_file_context(file_context, root=root)
                # Project-relative: the absolute path names the user's folders.
                shown_path = prompt_path(file_context.file_path, root)

                if formatted:
                    sections.append((key, (
                        f"[LSP {tag} FILE]\n"
                        f"File: {shown_path}\n"
                        f"{formatted}"
                    )))
                    names = top_level_names(file_context)
                    compact[key] = (
                        f"[LSP {tag} FILE] {shown_path} — "
                        + (", ".join(names) if names else "(no top-level symbols)")
                    )

        return fit_sections(sections, max_chars, compact=compact, label="Retrieved LSP context")


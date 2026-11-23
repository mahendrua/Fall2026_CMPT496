
"""
@file collector.py
@brief Collects LSP context across an entire codebase.

Uses one LSPManager session to collect document symbols from supported
source files. The resulting CodebaseContext can be shared with analysis
agents so they do not need to initialize their own language servers.

Like lsp/symbols.py, it does nothing unless CHECKPOINT_LSP is on, and the
whole collection (starting servers and reading every file) has one time
limit, so a slow or stuck server cannot hold up the step.
"""

import asyncio
import logging
from pathlib import Path

from lsp.context import CodebaseContext
from lsp.freshness import lsp_source_files, source_fingerprint
from lsp.language import detect_language
from lsp.manager import LSPManager
from lsp.symbols import TOTAL_TIMEOUT, lsp_enabled

logger = logging.getLogger(__name__)


async def collect_codebase_context(
    codebase_path: str | Path,
    *,
    enabled: bool | None = None,
    request_timeout: float | None = None,
    total_timeout: float = TOTAL_TIMEOUT,
    manager_factory=None,
) -> CodebaseContext:
    """
    Collects document symbols for supported files in a codebase.

    Uses one LSPManager session and reuses language clients across files.
    Failed requests are recorded as warnings rather than stopping collection.

    Args:
        codebase_path: Root folder of the codebase.
        enabled: Overrides the CHECKPOINT_LSP setting.
        request_timeout: Seconds a server may take to answer one request.
        total_timeout: Seconds for the whole collection. When it runs out,
            the servers are stopped and the files finished so far are kept.
        manager_factory: Builds the LSPManager. Tests pass fakes.
    """

    codebase_path = Path(codebase_path).resolve()

    # Create the result container, even when collection cannot run.
    context = CodebaseContext(codebase_path=codebase_path)

    if enabled is None:
        enabled = lsp_enabled()

    if not enabled:
        context.warnings.append("LSP collection is disabled.")
        return context

    if not codebase_path.is_dir():
        context.warnings.append(
            f"Codebase directory does not exist: {codebase_path}"
        )
        return context

    # Recorded before any file is read, so a file changed while collection
    # runs makes the saved context stale rather than wrongly current.
    context.source_fingerprint = source_fingerprint(codebase_path)

    files_by_language = {}

    # Find files that have a registered LSP client (the same files the
    # freshness check looks at).
    for file_path in lsp_source_files(codebase_path).values():
        language = detect_language(file_path.name)
        files_by_language.setdefault(language, []).append(file_path.resolve())

    if not files_by_language:
        context.warnings.append(
            "No files with supported LSP languages were found."
        )
        return context

    # Record detected languages (not necessarily successfully started servers).
    context.languages.update(files_by_language.keys())

    total_files = sum(len(files) for files in files_by_language.values())

    logger.info(
        "Starting LSP collection for %d languages and %d files.",
        len(files_by_language),
        total_files,
    )

    manager_kwargs = {}

    if request_timeout is not None:
        manager_kwargs["request_timeout"] = request_timeout

    if manager_factory is None:
        manager_factory = LSPManager

    # One limit for the whole collection. When it runs out, the work in
    # progress is cancelled, which exits the manager's context below: every
    # server started is asked to stop (seconds each, SHUTDOWN_REQUEST_TIMEOUT)
    # and the files already collected are kept.
    budget = asyncio.timeout(total_timeout)

    try:
        # One manager session keeps each language server alive while its
        # files are processed, then shuts everything down when finished.
        async with budget, manager_factory(
            codebase_path,
            **manager_kwargs,
        ) as manager:

            for language, files in files_by_language.items():
                logger.info(
                    "Collecting LSP context for %s (%d files).",
                    language,
                    len(files),
                )

                # Process sequentially initially to avoid overwhelming
                # language servers with simultaneous requests.
                for file_path in files:
                    relative_path = str(
                        file_path.relative_to(codebase_path)
                    )

                    try:
                        file_context = await manager.get_file_context(
                            file_path
                        )

                        if file_context is None:
                            reason = manager.failed.get(language)

                            if reason:
                                warning = (
                                    f"{relative_path}: "
                                    f"LSP unavailable for {language}: {reason}"
                                )
                            else:
                                warning = (
                                    f"{relative_path}: "
                                    "No LSP context returned."
                                )

                            context.warnings.append(warning)
                            continue

                        # Store context using the file's relative path
                        # so agents can retrieve it consistently.
                        context.files[relative_path] = file_context

                    except Exception as error:
                        warning = (
                            f"{relative_path}: "
                            f"LSP collection failed: {error}"
                        )

                        context.warnings.append(warning)
                        logger.warning(warning, exc_info=True)

    except Exception as error:
        if budget.expired():
            # lsp-client may report this as an ExceptionGroup from stopping a
            # server mid-request rather than as a plain TimeoutError.
            warning = (
                f"LSP collection took longer than {total_timeout:g} s, so it "
                f"stopped there; the {len(context.files)} file(s) it had "
                "finished are kept."
            )
            context.warnings.append(warning)
            logger.warning(warning)
        else:
            warning = f"LSP collection encountered an error: {error}"
            context.warnings.append(warning)
            logger.exception(warning)

    logger.info(
        "LSP collection completed: %d/%d files collected, %d warnings.",
        len(context.files),
        total_files,
        len(context.warnings),
    )

    return context


def collect_codebase_context_sync(
    codebase_path: str | Path,
    *,
    enabled: bool | None = None,
    request_timeout: float | None = None,
    total_timeout: float = TOTAL_TIMEOUT,
    manager_factory=None,
) -> CodebaseContext:
    """
    Synchronous wrapper for workflows that are not running an event loop.

    asyncio.run() also cancels anything still running when it returns, so a
    timed-out collection leaves no pending work behind.
    """

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(
            collect_codebase_context(
                codebase_path,
                enabled=enabled,
                request_timeout=request_timeout,
                total_timeout=total_timeout,
                manager_factory=manager_factory,
            )
        )

    raise RuntimeError(
        "collect_codebase_context_sync cannot be called "
        "from an active event loop. Use await collect_codebase_context()."
    )

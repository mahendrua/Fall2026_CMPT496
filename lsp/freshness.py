"""
@file freshness.py
@brief Tells whether saved LSP context still matches the project's source.

@details
When LSP context is collected, source_fingerprint() records, for every source
file in a language LSP covers (the same files the collector visits): its size,
its modification time and a SHA-256 hash of its content. When the context is
loaded, compare() looks at the project again:

- a new file is "added", a missing one "deleted" (a rename is both);
- a file whose size and modification time are unchanged is taken as
  unchanged without being read, so the usual check reads no file contents;
- a file whose size changed is "modified";
- a file whose size is the same but whose modification time changed (a
  checkout, a copy, an editor that rewrites the file) is read and hashed,
  so it only counts as modified when its content really changed.

Tradeoff: size and time alone would be cheaper to record but would call a
re-checked-out project stale; hashing every file on every load would be
exact but read the whole project each time. This reads files only when
their metadata changed. An edit that keeps both the size and the
modification time (deliberately reset) is not detected.

Nothing here starts a language server, installs anything or writes files.
"""

import hashlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from agent.crawl_config import prune
from lsp.language import LSP_LANGUAGES, detect_language

FINGERPRINT_VERSION = 1
_CHUNK = 1 << 16


def lsp_source_files(codebase_path) -> dict[str, Path]:
    """
    Source files LSP covers, keyed by POSIX path relative to the project.
    Skips the folders the crawlers skip; directory symlinks are not followed.
    """
    root = Path(codebase_path).resolve()
    found = {}
    for current, dirs, filenames in os.walk(root):
        prune(current, dirs)
        for name in filenames:
            if detect_language(name) in LSP_LANGUAGES:
                path = Path(current) / name
                found[path.relative_to(root).as_posix()] = path
    return found


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def source_fingerprint(codebase_path) -> dict:
    """What the project's LSP source files look like now. Reads every file once."""
    files = {}
    for relative, path in sorted(lsp_source_files(codebase_path).items()):
        try:
            stat = path.stat()
            files[relative] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sha256": _sha256(path)}
        except OSError:
            continue
    return {"version": FINGERPRINT_VERSION, "files": files}


@dataclass
class Changes:
    added: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)

    @property
    def stale(self) -> bool:
        return bool(self.added or self.deleted or self.modified)

    def summary(self) -> str:
        """Counts, e.g. '2 modified, 1 added', for a warning (no file contents)."""
        parts = [
            f"{len(items)} {label}"
            for label, items in (("modified", self.modified), ("added", self.added), ("deleted", self.deleted))
            if items
        ]
        return ", ".join(parts) or "no changes"


def compare(fingerprint: dict, codebase_path) -> Changes:
    """
    How the project differs from a saved fingerprint.

    Raises:
        ValueError: The fingerprint is missing or not in a known format.
    """
    if not isinstance(fingerprint, dict) or fingerprint.get("version") != FINGERPRINT_VERSION:
        raise ValueError("no usable source fingerprint")
    saved = fingerprint.get("files")
    if not isinstance(saved, dict):
        raise ValueError("no usable source fingerprint")

    changes = Changes()
    current = lsp_source_files(codebase_path)

    for relative, path in sorted(current.items()):
        before = saved.get(relative)
        if not isinstance(before, dict):
            changes.added.append(relative)
            continue
        try:
            stat = path.stat()
            if stat.st_size == before.get("size") and stat.st_mtime_ns == before.get("mtime_ns"):
                continue
            if stat.st_size != before.get("size") or _sha256(path) != before.get("sha256"):
                changes.modified.append(relative)
        except OSError:
            changes.modified.append(relative)

    changes.deleted = sorted(set(saved) - set(current))
    return changes

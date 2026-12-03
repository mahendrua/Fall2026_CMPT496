"""
@file paths.py
@brief Turns the paths in LSP context into text that is safe to put in an AI
       prompt: relative to the project, never revealing local directories.

@details
LSP context keeps absolute paths internally (to read files and to match
locations), and language servers report locations as file:// URIs. Neither
belongs in a prompt: they name the user's account and folder layout
(C:\\Users\\<name>\\..., /home/<name>/...). prompt_path() rewrites them:

    inside the project   ->  src/orders/Cart.cs       (POSIX separators)
    outside the project  ->  <outside project>/Cart.cs (file name only)
    no project known     ->  .../Cart.cs               (file name only)

It handles Windows and POSIX paths whichever OS it runs on (a context saved
on Windows can be read elsewhere), Windows drive letters and case, `..` that
would climb out of the project, and symlinks (resolved when the path exists
on this machine).
"""

import re
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlparse

OUTSIDE = "<outside project>"
HIDDEN = "..."

_WINDOWS_ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def local_path(value) -> str:
    """A path as text, with file:// URIs turned back into paths."""
    text = str(value)
    if not text.lower().startswith("file:"):
        return text

    parsed = urlparse(text)
    path = unquote(parsed.path)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        return f"//{parsed.netloc}{path}"                      # UNC share
    if re.match(r"^/[A-Za-z]:", path):                         # file:///C:/x
        return path[1:]
    return path


def _is_windows_style(text: str) -> bool:
    """A drive letter, a UNC share, or backslash separators."""
    return bool(_WINDOWS_ABSOLUTE.match(text)) or "\\" in text


def _flavor(*texts):
    """
    Windows rules (case-insensitive, drives) when any of the paths is written
    the Windows way, POSIX rules otherwise. Decided by the paths themselves,
    not by the OS: a POSIX path must not be read as a relative Windows path.
    """
    if any(_is_windows_style(t) for t in texts if t):
        return PureWindowsPath, True
    return PurePosixPath, False


def _normal_parts(parts):
    """Path parts with `.` dropped and `..` applied; None if `..` climbs above the start."""
    out = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not out:
                return None
            out.pop()
            continue
        out.append(part)
    return out


def _resolved(text: str) -> str:
    """The real path when it exists on this machine (follows symlinks)."""
    try:
        candidate = Path(text)
        if candidate.is_absolute() and candidate.exists():
            return str(candidate.resolve())
    except (OSError, ValueError):
        pass
    return text


# Absolute paths written inside free text, such as an LSP symbol's detail
# ("from C:\Users\me\shop\cart.py", "/home/me/shop/cart.py").
_PATH_IN_TEXT = re.compile(
    r"file:///?[^\s\"'<>|]+"                                   # file:// URI
    r"|(?<![\w])[A-Za-z]:[\\/][^\s\"'<>|,;()]*"                # C:\x or C:/x
    r"|\\\\[^\s\"'<>|,;()]+"                                   # \\server\share
    r"|(?<![\w.~:/])/(?:[^\s/\"'<>|,;():]+/)+[^\s\"'<>|,;():]*"  # /a/b/...
)


def scrub_paths(text, root=None) -> str:
    """
    `text` with every absolute path in it made prompt-safe: relative to the
    project when inside it, `<outside project>/name` otherwise.
    """
    if not text:
        return text
    return _PATH_IN_TEXT.sub(lambda match: prompt_path(match.group(0), root), str(text))


def prompt_path(value, root=None) -> str:
    """
    A path from LSP context, as it may appear in an AI prompt.

    Args:
        value: A path or file:// URI, absolute or relative to the project.
        root: The project root, or None when it is not known.
    """
    text = local_path(value).strip()
    if not text:
        return HIDDEN

    root_text = local_path(root).strip() if root is not None else ""
    flavor, case_insensitive = _flavor(text, root_text)
    path = flavor(text)
    name = path.name or HIDDEN

    # Rooted counts as absolute: "/home/x" read with Windows rules has no
    # drive, but it still names a location outside the project's folder tree.
    if not path.anchor:
        parts = _normal_parts(path.parts)
        if parts is None:                       # ../ climbs out of the project
            return f"{OUTSIDE}/{name}"
        return "/".join(parts) or "."

    if not root_text:
        return f"{HIDDEN}/{name}"

    path = flavor(_resolved(text))
    root_path = flavor(_resolved(root_text))

    full = _normal_parts(path.parts[1:]) or []
    base = _normal_parts(root_path.parts[1:]) or []
    same_anchor = path.anchor == root_path.anchor
    if case_insensitive:
        same_anchor = path.anchor.lower() == root_path.anchor.lower()
        prefix_matches = [p.lower() for p in full[:len(base)]] == [p.lower() for p in base]
    else:
        prefix_matches = full[:len(base)] == base

    if same_anchor and prefix_matches and len(full) >= len(base):
        return "/".join(full[len(base):]) or "."

    return f"{OUTSIDE}/{flavor(text).name or HIDDEN}"

"""
@file build_tools.py
@brief Picks the command that runs a JVM project's Maven or Gradle build, on
       Windows, Linux and macOS. Used by the Java and Kotlin test harnesses.

@details
A project's own wrapper is preferred, as its build expects:
    Windows:       gradlew.bat, mvnw.cmd (or mvnw.bat)
    Linux, macOS:  gradlew, mvnw (they must be executable)
The extension-less gradlew and mvnw are Unix shell scripts: Windows cannot run
them ("not a valid Win32 application"), so on Windows they are never chosen.
Without a usable wrapper, the build tool on PATH (gradle, mvn) is used.

Nothing here downloads or installs anything. When no command can be found,
the error says what is missing and how to fix it.
"""

import os
import shutil
from pathlib import Path


class BuildToolNotFound(Exception):
    """No way to run the project's build was found. The message says why."""


# wrapper -> (tool name, command on PATH, Windows wrapper files in preference order)
WRAPPERS = {
    "gradlew": ("Gradle", "gradle", ("gradlew.bat",)),
    "mvnw": ("Maven", "mvn", ("mvnw.cmd", "mvnw.bat")),
}

# What regenerates a wrapper, for the error message.
WRAPPER_SETUP = {
    "gradlew": "gradle wrapper",
    "mvnw": "mvn wrapper:wrapper",
}


def is_windows() -> bool:
    return os.name == "nt"


def find_build_command(
    root: str | Path,
    wrapper: str,
    *,
    windows: bool | None = None,
    which=None,
    is_executable=None,
) -> str:
    """
    The executable that runs the project's build, as the first item of a
    subprocess argument list (never a shell string).

    Args:
        root: The project folder holding the build file.
        wrapper: "gradlew" or "mvnw".
        windows: Overrides the platform check. Tests pass it.
        which: Looks a command up on PATH. Tests pass fakes.
        is_executable: Whether a file may be executed (Unix only). Tests pass fakes.

    Raises:
        BuildToolNotFound: Neither a usable wrapper nor the tool on PATH.
    """
    tool, system_command, windows_wrappers = WRAPPERS[wrapper]
    root = Path(root)
    windows = is_windows() if windows is None else windows
    if which is None:
        which = shutil.which
    if is_executable is None:
        is_executable = lambda path: os.access(path, os.X_OK)  # noqa: E731

    unix_script_only = False
    not_executable = False

    if windows:
        for name in windows_wrappers:
            candidate = root / name
            if candidate.is_file():
                return str(candidate)
        unix_script_only = (root / wrapper).is_file()
    else:
        candidate = root / wrapper
        if candidate.is_file():
            if is_executable(candidate):
                return str(candidate)
            not_executable = True

    on_path = which(system_command)
    if on_path:
        return on_path

    install = f"or install {tool} and make sure `{system_command}` is on PATH"
    if unix_script_only:
        raise BuildToolNotFound(
            f"{tool} project detected, but it only has the Unix wrapper `{wrapper}`, which Windows "
            f"cannot run, and no {' or '.join(windows_wrappers)}. Add the Windows wrapper (run "
            f"`{WRAPPER_SETUP[wrapper]}` in {root}) {install}. Checkpoint does not download build tools."
        )
    if not_executable:
        raise BuildToolNotFound(
            f"{tool} project detected, but its wrapper `{wrapper}` is not executable. Run "
            f"`chmod +x {wrapper}` in {root} {install}. Checkpoint does not download build tools."
        )
    wrappers = " or ".join(windows_wrappers) if windows else wrapper
    raise BuildToolNotFound(
        f"{tool} project detected, but neither its wrapper ({wrappers}) nor {tool} (`{system_command}` "
        f"on PATH) is available. Add the project's {tool} wrapper {install}. "
        "Checkpoint does not download build tools."
    )


def start_failure_message(tool: str, command: str, error: OSError) -> str:
    """An actionable message for a build command that could not be started."""
    return (
        f"Could not start {tool} ({command}): {error}. Check that {tool} is installed "
        "and that the project's wrapper script is valid for this operating system."
    )


# ---------------------------------------------------------------------------
# Offline-first dependency policy (audit M8)
# ---------------------------------------------------------------------------
# Checkpoint adds JUnit to the build it runs, and a build can fetch anything.
# Unless the user allows downloads (CHECKPOINT_DOWNLOADS=on), Gradle runs
# with --offline and Maven with -o, so dependencies come only from the local
# caches, and a project wrapper whose distribution is not cached yet is not
# run at all, because it would download it first.
#
# These flags stop the build tools' own dependency resolution. They are not
# network isolation: a build script can still open connections itself.
# Project files, including dependency-verification metadata, are never
# changed; verification still applies in offline mode.

_WRAPPER_PROPERTIES = {
    "gradle": ("gradle", "wrapper", "gradle-wrapper.properties"),
    "maven": (".mvn", "wrapper", "maven-wrapper.properties"),
}


def _wrapper_distribution(root: Path, tool: str) -> str | None:
    """The distributionUrl from the project's wrapper properties, if any."""
    properties = Path(root).joinpath(*_WRAPPER_PROPERTIES[tool])
    try:
        for line in properties.read_text(encoding="utf-8", errors="replace").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "distributionUrl" and value.strip():
                return value.strip().replace(r"\:", ":")    # .properties escapes ':'
    except OSError:
        return None
    return None


def _distribution_cached(url: str, tool: str) -> bool:
    """Whether the wrapper's distribution has already been unpacked locally."""
    name = url.rstrip("/").rsplit("/", 1)[-1]
    name = name[:-4] if name.endswith(".zip") else name
    if tool == "gradle":
        home = Path(os.environ.get("GRADLE_USER_HOME") or Path.home() / ".gradle")
    else:
        home = Path(os.environ.get("MAVEN_USER_HOME") or Path.home() / ".m2")
    dists = home / "wrapper" / "dists" / name
    try:
        # Gradle: dists/<name>/<hash>/<name>.zip.ok marks a finished unpack.
        # Maven:  dists/<name>/<hash>/<unpacked folder>.
        for entry in dists.iterdir():
            if entry.is_dir() and any(entry.iterdir()):
                if tool != "gradle" or any(p.name.endswith(".ok") for p in entry.iterdir()):
                    return True
    except OSError:
        return False
    return False


def offline_build_args(command: str, root: Path, tool: str) -> list[str]:
    """
    Extra arguments for running `command` (a Gradle or Maven command) under
    the download policy: [] when downloads are allowed, else the tool's
    offline flag.

    Raises BuildToolNotFound when downloads are off and `command` is the
    project's wrapper whose distribution is not cached, since running it
    would download that distribution.
    """
    from agent.dependency_cache import DOWNLOAD_SETTING, downloads_enabled

    if downloads_enabled():
        return []
    is_wrapper = Path(str(command)).name.lower().startswith(("gradlew", "mvnw"))
    if is_wrapper:
        url = _wrapper_distribution(root, tool)
        if url and not _distribution_cached(url, tool):
            label = "Gradle" if tool == "gradle" else "Maven"
            raise BuildToolNotFound(
                f"The project's {label} wrapper would download {label} from {url} before building, "
                f"and Checkpoint does not download build tools unless you allow it. Run the wrapper "
                f"once yourself (for example `{Path(str(command)).name} --version` in {root}), install "
                f"{label} on PATH, or add {DOWNLOAD_SETTING}=on to .env."
            )
    return ["--offline"] if tool == "gradle" else ["-o"]


OFFLINE_FAILURE_HINT = (
    "Checkpoint runs builds offline unless CHECKPOINT_DOWNLOADS=on is set, so every dependency, "
    "including the JUnit libraries Checkpoint adds, must already be in the local Gradle or Maven "
    "cache. Build the project once with network access, or add CHECKPOINT_DOWNLOADS=on to .env."
)


def offline_failure_hint(output: str) -> str:
    """OFFLINE_FAILURE_HINT when a build failed because something was not cached offline, else ""."""
    text = (output or "").lower()
    markers = ("no cached version", "offline mode", "cannot access central", "in offline mode",
               "could not resolve dependencies", "could not resolve all", "non-resolvable")
    return OFFLINE_FAILURE_HINT if any(marker in text for marker in markers) else ""

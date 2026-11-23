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

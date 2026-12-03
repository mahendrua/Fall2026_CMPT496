"""
agent/harness_common.py

Behaviour every test harness shares (audit M10), kept in one place so a fix
reaches every language at once. Language-specific compiling, running and
result parsing stay in each harness.

run_owned_tool() replaces the harnesses' own subprocess.run(timeout=...)
calls for builds and test runs. subprocess.run stops only the process it
started: a Gradle/Maven wrapper's JVM, a compiled test that starts helpers,
or pytest's children kept running after a timeout, and could keep the run
waiting on their output pipes (the defect fixed for Vitest in Step 10, which
was duplicated in every harness). The Python harness had its own copy of the
cleanup, which on Windows stopped only the root process.
"""

from __future__ import annotations

import subprocess

from agent import process_tree


def run_owned_tool(
    command,
    *,
    cwd=None,
    timeout: float,
    env=None,
    capture_output: bool = True,
    text: bool = True,
    check: bool = False,
    encoding: str | None = None,
    errors: str | None = None,
) -> subprocess.CompletedProcess:
    """
    Drop-in for subprocess.run(command, capture_output=True, text=True,
    timeout=..., check=False): same result and the same TimeoutExpired on
    timeout (with the output captured so far), but the command's whole
    process tree is stopped on timeout, on cancellation and when it exits.

    OSError (the program cannot be started) propagates as before.
    """
    if not capture_output or not text or check:
        raise ValueError("run_owned_tool always captures text output and never checks the exit code.")
    try:
        return process_tree.run(command, cwd=cwd, env=env, timeout=timeout)
    except process_tree.ProcessTimeout as exc:
        raise subprocess.TimeoutExpired(command, timeout, output=exc.stdout, stderr=exc.stderr) from None

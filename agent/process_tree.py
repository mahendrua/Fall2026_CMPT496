"""
agent/process_tree.py

Runs a test tool (Vitest) so that the tool and every process it starts are
stopped when Checkpoint stops waiting for it: on timeout, on cancellation
(KeyboardInterrupt, SystemExit, any other exception) and, on Windows, when
Checkpoint's own process is killed.

subprocess.run(timeout=...) only kills the process it started. Vitest's
worker processes survived, and because they still held its output pipes,
subprocess.run could then wait for those pipes forever.

How the tree is found, without any extra package:
  - Windows: the process is put in a Job Object that kills every process in
    it when the job is closed or Checkpoint exits. If a job cannot be made,
    `taskkill /T` stops the tree while its root is still running.
  - Unix: the process starts its own session (process group); the whole group
    gets SIGTERM, then SIGKILL after a short grace period.

Only processes started by this run are signalled; nothing is found by name.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

GRACE_SECONDS = 3
DRAIN_SECONDS = 5
POLL_SECONDS = 0.5

IS_WINDOWS = sys.platform == "win32"


class ProcessTimeout(Exception):
    """The command ran past its timeout; its process tree has been stopped."""

    def __init__(self, timeout: float, stdout: str, stderr: str):
        super().__init__(f"exceeded {timeout} seconds")
        self.timeout = timeout
        self.stdout = stdout
        self.stderr = stderr


# ---------------------------------------------------------------------------
# Windows Job Object (ctypes; kernel32 only)
# ---------------------------------------------------------------------------

class _WindowsJob:
    """A Job Object that kills all its processes when closed."""

    JobObjectExtendedLimitInformation = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        kernel32.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
        kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        self._kernel32 = kernel32

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC_LIMIT),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObject failed")
        self.handle = handle
        info = EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            handle, self.JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        ):
            error = ctypes.get_last_error()
            self.close()
            raise OSError(error, "SetInformationJobObject failed")

    def assign(self, process: subprocess.Popen) -> bool:
        return bool(self._kernel32.AssignProcessToJobObject(self.handle, int(process._handle)))

    def terminate(self) -> None:
        if self.handle:
            self._kernel32.TerminateJobObject(self.handle, 1)

    def close(self) -> None:
        if self.handle:
            self._kernel32.CloseHandle(self.handle)
            self.handle = None


def _taskkill(pid: int) -> None:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    taskkill = os.path.join(system_root, "System32", "taskkill.exe")
    subprocess.run(
        [taskkill, "/PID", str(pid), "/T", "/F"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )


# ---------------------------------------------------------------------------
# Starting and stopping
# ---------------------------------------------------------------------------

class OwnedProcess:
    """A started command plus what is needed to stop its whole tree."""

    def __init__(self, command, *, cwd=None, env=None):
        self.job = None
        kwargs = dict(
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if IS_WINDOWS:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True

        self.process = subprocess.Popen(command, **kwargs)

        if IS_WINDOWS:
            try:
                job = _WindowsJob()
                if job.assign(self.process):
                    self.job = job
                else:
                    job.close()
            except (OSError, AttributeError, ImportError):
                self.job = None

    def stop_tree(self) -> None:
        """Stop the process and everything it started. Safe to call twice."""
        process = self.process
        if IS_WINDOWS:
            if self.job is not None:
                self.job.terminate()
            elif process.poll() is None:
                # Only while the root still runs: its PID cannot have been
                # reused, so the tree taskkill walks is ours.
                _taskkill(process.pid)
            if process.poll() is None:
                process.kill()
            return

        # Unix: the group id is the child's PID (start_new_session). A group
        # id is never reused while any member is alive, so this only reaches
        # processes this run started.
        sigkill = getattr(signal, "SIGKILL", 9)
        for sig, wait in ((signal.SIGTERM, GRACE_SECONDS), (sigkill, 0)):
            try:
                os.killpg(process.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and _group_alive(process.pid):
                time.sleep(0.05)
            if not _group_alive(process.pid):
                break
        if process.poll() is None:
            process.kill()

    def close(self) -> None:
        if self.job is not None:
            self.job.close()  # kill-on-close: anything still in the job ends here
            self.job = None


def pid_alive(pid: int) -> bool:
    """
    True when a process with this ID is running. Only reads; never signals
    on Windows (os.kill there would terminate the process). A reused ID reads
    as alive, which only ever makes callers more cautious.
    """
    if pid <= 0:
        return False
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        PROCESS_QUERY_LIMITED_INFORMATION, STILL_ACTIVE, ERROR_ACCESS_DENIED = 0x1000, 259, 5
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _drain(process: subprocess.Popen) -> tuple[str, str]:
    """Output collected so far, without waiting on pipes a stray process may hold."""
    try:
        stdout, stderr = process.communicate(timeout=DRAIN_SECONDS)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        stdout, stderr = "", ""
        for stream in (process.stdout, process.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
    return stdout or "", stderr or ""


def run(command, *, cwd=None, env=None, timeout: float) -> subprocess.CompletedProcess:
    """
    Run `command`, capturing text output, like subprocess.run(check=False).

    On timeout the whole process tree is stopped and ProcessTimeout is raised
    with the output captured so far. On any other interruption the tree is
    stopped and the interruption propagates.
    """
    owned = OwnedProcess(command, cwd=cwd, env=env)
    process = owned.process
    deadline = time.monotonic() + timeout
    try:
        try:
            while True:
                try:
                    # Short waits, so a tool that has exited while a worker
                    # still holds its output pipes is noticed straight away.
                    # communicate() keeps what it has read between calls.
                    stdout, stderr = process.communicate(
                        timeout=max(0.01, min(POLL_SECONDS, deadline - time.monotonic()))
                    )
                    break
                except subprocess.TimeoutExpired:
                    if process.poll() is not None:
                        owned.stop_tree()          # workers it left behind
                        stdout, stderr = _drain(process)
                        break
                    if time.monotonic() >= deadline:
                        owned.stop_tree()
                        stdout, stderr = _drain(process)
                        raise ProcessTimeout(timeout, stdout, stderr) from None
        except ProcessTimeout:
            raise
        except BaseException:
            owned.stop_tree()
            _drain(process)
            raise
        # The tool finished; anything it started must not outlive it.
        owned.stop_tree()
        return subprocess.CompletedProcess(command, process.returncode, stdout or "", stderr or "")
    finally:
        owned.close()

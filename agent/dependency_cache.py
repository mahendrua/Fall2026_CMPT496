"""
agent/dependency_cache.py

Test dependencies Checkpoint keeps outside the user's project: Unity for C
tests and the JUnit console launcher for plain Java tests.

Where a dependency comes from, in order:
  1. A copy the user points to (CHECKPOINT_UNITY_DIR, CHECKPOINT_JUNIT_CONSOLE_JAR).
     It is the user's choice and is used as given ("not verified").
  2. Checkpoint's cache in ~/.cache/checkpoint, which keeps working offline.
     Checked against the pinned SHA-256 when one is listed; otherwise used
     and reported as unverified.
  3. A download, only when BOTH hold:
       - the user allowed it (CHECKPOINT_DOWNLOADS=on, in .env or the environment);
       - every file has a reviewed SHA-256 in `pinned_sha256`.
     A download is announced, HTTPS-only (redirects too), size-capped,
     staged in a temporary folder, checked against the pinned hash, and only
     then moved into the cache, under a lock so concurrent runs cannot mix
     files.

No pinned values are listed yet: they must come from a reviewed release,
never be guessed, and a first download's hash is never treated as proof. So
automatic downloads are currently disabled for both dependencies, and the
error says how to provide them.

Nothing here installs anything into the user's project.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from dotenv import dotenv_values

from agent.llm import ENV_PATH
from backend.progress_logging import progress


DOWNLOAD_SETTING = "CHECKPOINT_DOWNLOADS"
ON_VALUES = {"1", "true", "on", "yes"}
DOWNLOAD_TIMEOUT_SECONDS = 120
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
LOCK_WAIT_SECONDS = 180
STALE_LOCK_SECONDS = 600
CACHE_ROOT = Path.home() / ".cache" / "checkpoint"


class DependencyError(Exception):
    """A test dependency is unavailable or failed verification."""


@dataclass(frozen=True)
class Dependency:
    """One test dependency: its files, where they come from and where they are cached."""

    name: str                       # "Unity 2.6.1", shown to the user
    urls: dict[str, str]            # file name -> download URL
    cache_dir: Path                 # the files live directly in this folder
    local_setting: str              # names a user-supplied copy (folder, or file when there is one)
    pinned_sha256: dict[str, str] = field(default_factory=dict)  # file name -> reviewed SHA-256

    def __post_init__(self):
        for name, url in self.urls.items():
            if Path(name).name != name or name in ("", ".", ".."):
                raise ValueError(f"Dependency file names must be plain names: {name!r}")
            if not url.startswith("https://"):
                raise ValueError(f"Dependency URLs must use HTTPS: {url}")

    @property
    def fully_pinned(self) -> bool:
        return all(self.pinned_sha256.get(name) for name in self.urls)


@dataclass
class Resolved:
    """Where each file came from, and whether its hash was checked against a pinned value."""

    files: dict[str, Path]
    source: str            # "user copy", "cache" or "download"
    verified: bool


def setting(name: str, env_path: Path = ENV_PATH) -> str | None:
    """A setting from the environment, else from .env (read on every call)."""
    value = os.environ.get(name)
    if value is None:
        try:
            value = dotenv_values(env_path).get(name)
        except OSError:
            value = None
    return value.strip() if value else None


def downloads_enabled(env_path: Path = ENV_PATH) -> bool:
    """True when the user has allowed Checkpoint to download test dependencies."""
    return (setting(DOWNLOAD_SETTING, env_path) or "").lower() in ON_VALUES


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _user_copy(dependency: Dependency, env_path: Path) -> dict[str, Path] | None:
    value = setting(dependency.local_setting, env_path)
    if not value:
        return None
    given = Path(value).expanduser()
    names = list(dependency.urls)
    if len(names) == 1 and given.is_file():
        files = {names[0]: given}
    else:
        files = {name: given / name for name in names}
    missing = [name for name, path in files.items() if not path.is_file() or path.stat().st_size == 0]
    if missing:
        raise DependencyError(
            f"{dependency.local_setting} is set to {given}, but {', '.join(missing)} "
            f"{'is' if len(missing) == 1 else 'are'} not there. Point it at "
            f"{'the file' if len(names) == 1 else 'a folder holding ' + ', '.join(names)} for {dependency.name}."
        )
    return files


def _cached(dependency: Dependency) -> dict[str, Path] | None:
    files = {name: dependency.cache_dir / name for name in dependency.urls}
    if not all(path.is_file() and not path.is_symlink() and path.stat().st_size > 0 for path in files.values()):
        return None
    for name, path in files.items():
        pinned = dependency.pinned_sha256.get(name)
        if pinned and sha256_of(path) != pinned.lower():
            raise DependencyError(
                f"The cached {dependency.name} file {name} does not match its pinned SHA-256, so it "
                f"was not used. Delete {dependency.cache_dir} and provide the file again."
            )
    return files


def _instructions(dependency: Dependency) -> str:
    names = ", ".join(dependency.urls)
    return (
        f"  - put {names} in {dependency.cache_dir}\n"
        f"  - set {dependency.local_setting} to "
        f"{'the file' if len(dependency.urls) == 1 else 'a folder holding them'}"
    )


def _unavailable(dependency: Dependency) -> DependencyError:
    if dependency.fully_pinned:
        hosts = sorted({url.split("/")[2] for url in dependency.urls.values()})
        allow = (f"\n  - add {DOWNLOAD_SETTING}=on to .env to let Checkpoint download "
                 f"{'it' if len(dependency.urls) == 1 else 'them'} from {', '.join(hosts)} (checked against pinned SHA-256)")
    else:
        allow = ""
    return DependencyError(
        f"{dependency.name} is not available locally, and Checkpoint does not download test "
        f"dependencies unless you allow it. To fix this, do one of:\n{_instructions(dependency)}{allow}"
    )


def _unpinned(dependency: Dependency) -> DependencyError:
    return DependencyError(
        f"{dependency.name} is not available locally. {DOWNLOAD_SETTING} is on, but automatic download "
        f"of {dependency.name} is disabled because Checkpoint has no reviewed SHA-256 for it to check the "
        f"download against. To fix this, do one of:\n{_instructions(dependency)}\n"
        f"Get the files from the official release ({', '.join(sorted(set(dependency.urls.values())))})."
    )


def _curl_download(url: str, destination: Path, timeout: int) -> None:
    curl = shutil.which("curl")
    if not curl:
        raise DependencyError("curl is needed to download test dependencies but was not found on PATH.")
    try:
        result = subprocess.run(
            [curl, "--fail", "--location", "--proto", "=https", "--proto-redir", "=https",
             "--max-redirs", "5", "--max-filesize", str(MAX_DOWNLOAD_BYTES),
             "--silent", "--show-error", "--output", str(destination), url],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise DependencyError(f"Downloading {url} timed out after {timeout} seconds.") from error
    if result.returncode != 0:
        raise DependencyError(f"Could not download {url}: {result.stderr.strip() or 'curl failed'}")


class _CacheLock:
    """A lock file next to the cache folder, so two runs never fill it at once."""

    def __init__(self, path: Path, wait: float = LOCK_WAIT_SECONDS):
        self.path = path
        self.wait = wait

    def __enter__(self):
        deadline = time.monotonic() + self.wait
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode())
                os.close(fd)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > STALE_LOCK_SECONDS:
                        self.path.unlink(missing_ok=True)      # left by a run that was killed
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise DependencyError(
                        f"Another Checkpoint run is filling {self.path.parent}; try again when it finishes."
                    )
                time.sleep(0.2)

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)
        return False


def _download(dependency: Dependency, notify: Callable[[str], None], fetch) -> dict[str, Path]:
    dependency.cache_dir.mkdir(parents=True, exist_ok=True)
    lock = dependency.cache_dir.parent / f".{dependency.cache_dir.name}.lock"
    with _CacheLock(lock):
        files = _cached(dependency)          # another run may have filled it meanwhile
        if files:
            return files
        staging = Path(tempfile.mkdtemp(prefix=".download-", dir=dependency.cache_dir.parent))
        try:
            for name, url in dependency.urls.items():
                notify(f"Downloading {dependency.name} file {name} from {url} ({DOWNLOAD_SETTING} is on).")
                target = staging / name
                fetch(url, target, DOWNLOAD_TIMEOUT_SECONDS)
                if not target.is_file() or target.stat().st_size == 0:
                    raise DependencyError(f"The downloaded {dependency.name} file {name} is empty.")
                if target.stat().st_size > MAX_DOWNLOAD_BYTES:
                    raise DependencyError(f"The downloaded {dependency.name} file {name} is too large.")
                digest = sha256_of(target)
                pinned = dependency.pinned_sha256[name].lower()
                if digest != pinned:
                    raise DependencyError(
                        f"The downloaded {dependency.name} file {name} does not match its pinned SHA-256 "
                        f"(expected {pinned}, got {digest}). Nothing was saved."
                    )
            # Only after every file has been fetched and checked does any of
            # it replace the cache.
            for name in dependency.urls:
                os.replace(staging / name, dependency.cache_dir / name)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    notify(f"{dependency.name} downloaded and verified against its pinned SHA-256.")
    return {name: dependency.cache_dir / name for name in dependency.urls}


def resolve(
    dependency: Dependency,
    *,
    env_path: Path = ENV_PATH,
    notify: Callable[[str], None] = progress,
    fetch=_curl_download,
) -> Resolved:
    """
    The dependency's files, from the user's copy, the cache, or (only when
    allowed and pinned) a verified download, with where they came from.

    Raises DependencyError with what to do when none of those is possible.
    """
    files = _user_copy(dependency, env_path)
    if files:
        notify(f"Using your own {dependency.name} from {dependency.local_setting} (not verified by Checkpoint).")
        return Resolved(files, "user copy", verified=False)
    files = _cached(dependency)
    if files:
        if not dependency.fully_pinned:
            notify(f"Using the cached {dependency.name} in {dependency.cache_dir} "
                   "(unverified: Checkpoint has no reviewed SHA-256 for it).")
        return Resolved(files, "cache", verified=dependency.fully_pinned)
    if not downloads_enabled(env_path):
        raise _unavailable(dependency)
    if not dependency.fully_pinned:
        raise _unpinned(dependency)
    return Resolved(_download(dependency, notify, fetch), "download", verified=True)


def ensure(dependency: Dependency, **kwargs) -> dict[str, Path]:
    """The dependency's files (file name -> path); see resolve()."""
    return resolve(dependency, **kwargs).files


# ---------------------------------------------------------------------------
# The dependencies the harnesses use
# ---------------------------------------------------------------------------

UNITY_VERSION = "2.6.1"
UNITY_FILES = ("unity.c", "unity.h", "unity_internals.h")
UNITY = Dependency(
    name=f"Unity {UNITY_VERSION}",
    urls={
        name: f"https://raw.githubusercontent.com/ThrowTheSwitch/Unity/v{UNITY_VERSION}/src/{name}"
        for name in UNITY_FILES
    },
    cache_dir=CACHE_ROOT / "c" / f"unity-{UNITY_VERSION}" / "src",
    local_setting="CHECKPOINT_UNITY_DIR",
    # Add values only from a reviewed Unity v2.6.1 release; until then
    # automatic download stays disabled.
    pinned_sha256={},
)

JUNIT_CONSOLE_VERSION = "1.11.4"
JUNIT_CONSOLE_JAR = f"junit-platform-console-standalone-{JUNIT_CONSOLE_VERSION}.jar"
JUNIT_CONSOLE = Dependency(
    name=f"JUnit console launcher {JUNIT_CONSOLE_VERSION}",
    urls={
        JUNIT_CONSOLE_JAR: (
            "https://repo.maven.apache.org/maven2/org/junit/platform/"
            f"junit-platform-console-standalone/{JUNIT_CONSOLE_VERSION}/{JUNIT_CONSOLE_JAR}"
        )
    },
    cache_dir=CACHE_ROOT / "java",
    local_setting="CHECKPOINT_JUNIT_CONSOLE_JAR",
    # Add a value only from Maven Central's published, reviewed checksum for
    # this exact version; until then automatic download stays disabled.
    pinned_sha256={},
)

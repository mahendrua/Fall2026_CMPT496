"""
agent/llm_controls.py

Request and token controls shared by every agent (token optimization).

  - Request-rate limiting: one limiter for the whole backend process, so
    agents running their own event loops and threads still share the
    provider's per-minute limit. A burst of calls is spaced out instead of
    being rejected with 429s and retried.
  - Daily-quota breaker: once the provider says the daily quota is used up,
    no further request is sent in this run; each one fails immediately with
    the same DailyLimitError. Temporary (per-minute) 429s keep their retries.
  - Thinking levels per pipeline stage, for providers and models that
    support them (Gemini 2.5 thinking_budget, Gemini 3 thinking_level).
  - Optimization switches, so each optimization can be turned off.

Settings are read from the environment, then .env, on every use:

  CHECKPOINT_MAX_REQUESTS_PER_MINUTE   number; 0 = no limit. Default: 10 for
                                       Google (the free tier's order of
                                       magnitude), no limit otherwise.
  CHECKPOINT_THINKING                  "stages" (default): low thinking for
                                       extraction, condensing, grouping and
                                       classification; the provider default
                                       elsewhere. "provider": never set a
                                       thinking level (previous behaviour).
  CHECKPOINT_OPT_<NAME>                "off" turns one optimization off; see
                                       OPTIMIZATIONS.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from pathlib import Path

from dotenv import dotenv_values

ENV_PATH = Path(__file__).resolve().parents[1] / ".env"

OFF_VALUES = {"0", "off", "false", "no"}

# Each optimization and what turning it off restores.
OPTIMIZATIONS = {
    "GROUPING_EVIDENCE": "integration-test grouping gets evidence file names, not full explanations",
    "BATCH_VALIDATION": "business rules from the same source files are validated in one call",
    "BATCH_UNIT_TESTS": "unit tests for rules from the same source files are generated in one call",
    "DIRECTORY_SCALING": "directory summary length scales with project size",
    "SKIP_CONTEXT_ANALYSIS": "the directory context analyser is skipped when retrieval covered every file",
    "PARSER_STRUCTURE": "file-summary signatures and UML come from the parser where it is reliable",
    "DEDUPE_CONTEXT": "identical retrieved chunks are sent once per prompt",
    "TRIM_EXPLANATIONS": "downstream prompts get validation evidence, not the full reasoning",
    "LEAN_TEST_OUTPUT": "test generation returns only imports and test code, not the rule's known fields",
}

DEFAULT_RPM = {"google": 10}

# Stages whose task is comparing, grouping or classifying what is already
# in front of the model. Everything that decides coverage or correctness
# keeps the provider's default: file and directory summaries and the rules
# extracted with them, rule validation, test generation and repair.
LOW_THINKING_STAGES = frozenset({
    "condenser", "context_analyser", "judgement", "workflow_grouper",
    "adaptive_classification", "corrective_grading", "web_queries",
})


def setting(name: str, env_path: Path = ENV_PATH) -> str | None:
    value = os.environ.get(name)
    if value is None:
        try:
            value = dotenv_values(env_path).get(name)
        except OSError:
            value = None
    return value.strip() if value else None


def enabled(optimization: str) -> bool:
    """True unless CHECKPOINT_OPT_<optimization>=off."""
    if optimization not in OPTIMIZATIONS:
        raise KeyError(optimization)
    return (setting(f"CHECKPOINT_OPT_{optimization}") or "on").lower() not in OFF_VALUES


# ---------------------------------------------------------------------------
# Thinking levels
# ---------------------------------------------------------------------------

def thinking_kwargs(provider: str, model: str, stage: str | None) -> dict:
    """
    Model constructor arguments that lower thinking for `stage`, or {} to
    keep the provider's default. Only for models known to accept them.
    """
    mode = (setting("CHECKPOINT_THINKING") or "stages").lower()
    if mode == "provider" or stage not in LOW_THINKING_STAGES or provider != "google":
        return {}
    name = (model or "").lower()
    if name.startswith("gemini-3"):
        return {"thinking_level": "low"}
    if name.startswith("gemini-2.5-flash"):
        return {"thinking_budget": 512}
    return {}       # Gemini 2.5 Pro cannot turn thinking down this far; others: unknown


# ---------------------------------------------------------------------------
# Rate limiting and the daily-quota breaker
# ---------------------------------------------------------------------------

class RequestLimiter:
    """
    A sliding one-minute window shared by every thread and event loop.

    reserve() books the next free slot and returns how long the caller must
    wait before sending; callers sleep (or asyncio.sleep) that long.
    """

    WINDOW = 60.0

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._sent: deque[float] = deque()

    def reserve(self, per_minute: int) -> float:
        if per_minute <= 0:
            return 0.0
        with self._lock:
            now = self._clock()
            while self._sent and self._sent[0] <= now - self.WINDOW:
                self._sent.popleft()
            if len(self._sent) < per_minute:
                start = now
            else:
                start = self._sent[-per_minute] + self.WINDOW
            self._sent.append(start)
            return max(0.0, start - now)

    def reset(self) -> None:
        with self._lock:
            self._sent.clear()


class QuotaBreaker:
    """Remembers a confirmed daily-quota error so no more requests are sent."""

    def __init__(self):
        self._lock = threading.Lock()
        self.tripped_by: Exception | None = None

    def trip(self, error: Exception) -> None:
        with self._lock:
            if self.tripped_by is None:
                self.tripped_by = error

    def reset(self) -> None:
        with self._lock:
            self.tripped_by = None


LIMITER = RequestLimiter()
BREAKER = QuotaBreaker()


def requests_per_minute(provider: str) -> int:
    value = setting("CHECKPOINT_MAX_REQUESTS_PER_MINUTE")
    if value is not None:
        try:
            return max(0, int(float(value)))
        except ValueError:
            pass
    return DEFAULT_RPM.get(provider, 0)


DEFAULT_REQUEST_TIMEOUT_SECONDS = 300


def request_timeout_seconds() -> float | None:
    """
    How long one request to the AI provider may take before it is abandoned
    (CHECKPOINT_REQUEST_TIMEOUT_SECONDS; 0 = no limit). Without a limit a
    request the provider never answers blocks the run forever.
    """
    value = setting("CHECKPOINT_REQUEST_TIMEOUT_SECONDS")
    if value is not None:
        try:
            seconds = float(value)
            return seconds if seconds > 0 else None
        except ValueError:
            pass
    return float(DEFAULT_REQUEST_TIMEOUT_SECONDS)


def reset_run_state() -> None:
    """Start of a command: a new run may try again after a daily-quota stop."""
    BREAKER.reset()


# ---------------------------------------------------------------------------
# Counters for the run log (batches, fallbacks, skipped calls)
# ---------------------------------------------------------------------------

def record_event(kind: str, **data) -> None:
    """An optimization event for the current run's log; ignored outside a run."""
    try:
        from backend.token_usage import record_event as _record
        _record(kind, **data)
    except Exception:
        pass

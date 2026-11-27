"""
agent/llm.py

The one place the agents get their chat model from.

make_llm() reads the key the user selected in "Manage API Keys" (the
ACTIVE_LLM_* values main.js writes to .env) and returns the matching
LangChain chat model for that provider. Every model it returns waits and
retries instead of failing the run:

    429 rate limit   per-minute: wait as long as the provider asks
                     daily limit / out of credit: stop at once, clear message
    503 and friends  provider busy: back off and retry
    network errors   back off and retry

The providers' own SDK retries are switched off (or minimised) because they
give up within seconds and ignore the wait the provider asks for.

Every model it returns also replaces secrets in what it sends with
placeholders (T-077, US-034); see redacting() below.
"""

import asyncio
import random
import re
import sys
import time
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import dotenv_values
from langchain_core.runnables import Runnable

from agent import llm_controls
from agent.request_redaction import redact_model_input, redact_prompts
from backend.progress_logging import progress
from backend.token_usage import REDACTION_METADATA_KEY, record_wait, status_code


# Kept so older imports keep working, and used as the model for a legacy
# GOOGLE_API_KEY that has not been migrated yet.
GEMINI_MODEL = "gemini-3-flash-preview"

# Must match where main.js puts the .env (the exe's folder, or the repo root).
if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).parent
else:
    APP_DIR = Path(__file__).resolve().parent.parent

ENV_PATH = APP_DIR / ".env"

PROVIDER_NAMES = {
    "google": "Google",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "mistral": "Mistral",
    "groq": "Groq",
    "deepseek": "DeepSeek",
    "xai": "xAI",
    "openrouter": "OpenRouter",
}

OPENROUTER_URL = "https://openrouter.ai/api/v1"

# Anthropic requires an explicit output cap on every call.
DEFAULT_MAX_TOKENS = {"anthropic": 8192}

# Longest one AI call keeps waiting and retrying before the run fails.
RETRY_BUDGET_SECONDS = 600

# Wait on a 429 when the provider does not say how long.
DEFAULT_RATE_LIMIT_WAIT = 30

# Back off 2, 4, 8 ... seconds, capped.
BACKOFF_START_SECONDS = 2
BACKOFF_MAX_SECONDS = 60

# Retrying these can help. 429 is handled separately.
TRANSIENT_STATUS_CODES = {408, 500, 502, 503, 504}

NETWORK_ERROR_NAMES = {
    "APIConnectionError", "APITimeoutError", "ConnectError", "ConnectTimeout",
    "ReadTimeout", "RemoteProtocolError", "Timeout",
}

# A 429 containing one of these will not clear in a few minutes.
QUOTA_EXHAUSTED_MARKERS = (
    "perday", "per day", "(rpd)", "(tpd)", "insufficient_quota",
)


class DailyLimitError(RuntimeError):
    """The key's daily quota is used up or it is out of credit."""


class RequestTimeoutError(RuntimeError):
    """The provider did not answer a request in time, even after a retry."""


# A request that timed out is tried this many more times before the run stops.
MAX_TIMEOUT_RETRIES = 1
TIMEOUT_ERROR_NAMES = {"ReadTimeout", "ConnectTimeout", "WriteTimeout", "PoolTimeout", "Timeout",
                       "TimeoutException", "APITimeoutError", "TimeoutError", "DeadlineExceeded"}


def _is_timeout(exc):
    return any(type(link).__name__ in TIMEOUT_ERROR_NAMES for link in _chain(exc))


def _timeout_error(model, label, attempts, exc):
    seconds = getattr(model, "timeout", None) or getattr(model, "request_timeout", None)
    within = f"within {float(seconds):.0f} seconds " if seconds else ""
    return RequestTimeoutError(
        f"{label} did not answer {within}({attempts} attempts), so the step stopped. Check your "
        "connection and try again, or raise CHECKPOINT_REQUEST_TIMEOUT_SECONDS in .env."
    )


class RateLimitTimeoutError(RuntimeError):
    """The provider kept refusing for the whole retry budget."""


# ---------------------------------------------------------
# Configuration
# ---------------------------------------------------------

@dataclass
class LLMConfig:
    provider: str
    model: str
    api_key: str


def get_active_config() -> LLMConfig:
    """
    Read the selected key fresh from .env on every call, so changing the key
    or model in the UI takes effect without restarting the backend.
    """
    env = dotenv_values(ENV_PATH)

    key = (env.get("ACTIVE_LLM_API_KEY") or "").strip()
    provider = (env.get("ACTIVE_LLM_PROVIDER") or "").strip().lower()
    model = (env.get("ACTIVE_LLM_MODEL") or "").strip()

    if not key:
        # An old .env that main.js has not migrated yet.
        legacy = (env.get("GOOGLE_API_KEY") or "").strip()
        if legacy:
            return LLMConfig("google", GEMINI_MODEL, legacy)

        raise ValueError(
            "No API key is selected. Open Manage API Keys to add or select one."
        )

    if provider not in PROVIDER_NAMES:
        raise ValueError(f"Unsupported provider in .env: '{provider}'.")

    if not model:
        raise ValueError(
            "The selected API key has no model set. Enter a model name in "
            "Manage API Keys."
        )

    return LLMConfig(provider, model, key)


# ---------------------------------------------------------
# Retry logic (provider-neutral)
# ---------------------------------------------------------

def _chain(exc):
    """The error and everything it was raised from."""
    seen = set()

    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _is_quota_exhausted(exc):
    return any(
        marker in str(link).lower()
        for link in _chain(exc)
        for marker in QUOTA_EXHAUSTED_MARKERS
    )


def _is_network_error(exc):
    return any(type(link).__name__ in NETWORK_ERROR_NAMES for link in _chain(exc))


def _suggested_wait(exc):
    """
    Seconds the provider asked us to wait: a Retry-After header, Google's
    RetryInfo ("retryDelay": "31s"), or "try again in 6.5s" in the message.
    Falls back to DEFAULT_RATE_LIMIT_WAIT.
    """
    for link in _chain(exc):
        headers = getattr(getattr(link, "response", None), "headers", None)

        if headers:
            try:
                value = headers.get("retry-after")
                if value:
                    return float(value)
            except (TypeError, ValueError, AttributeError):
                pass

    text = str(exc)

    match = re.search(
        r"retry_?[dD]elay['\"]?\s*[:{]\s*['\"]?(?:seconds:\s*)?(\d+(?:\.\d+)?)", text
    )
    if match:
        return float(match.group(1))

    match = re.search(r"try again in (\d+(?:\.\d+)?)\s*(ms|s|m)\b", text, re.I)
    if match:
        amount, unit = float(match.group(1)), match.group(2).lower()
        return amount / 1000 if unit == "ms" else amount * 60 if unit == "m" else amount

    return DEFAULT_RATE_LIMIT_WAIT


def _plan_retry(exc, attempt, waited, label):
    """
    Decide what to do after a failed call.

    Returns (seconds_to_wait, reason) to retry, or raises to give up.
    """
    code = status_code(exc)

    if code == 429:
        if _is_quota_exhausted(exc):
            error = DailyLimitError(
                f"This {label} API key has hit its daily limit or is out of "
                "credit. Try again later, check your plan and billing, or "
                "select a different key."
            )
            # No further request is sent in this run (llm_controls).
            llm_controls.BREAKER.trip(error)
            raise error from exc

        # Jitter so a batch of calls that hit the limit together does not
        # all retry in the same instant.
        wait = _suggested_wait(exc) + random.uniform(0, 3)
        reason = "429"

    elif code in TRANSIENT_STATUS_CODES or (code is None and _is_network_error(exc)):
        wait = min(BACKOFF_START_SECONDS * (2 ** attempt), BACKOFF_MAX_SECONDS)
        wait += random.uniform(0, 1)
        reason = str(code) if code else "network"

    else:
        raise exc

    if waited + wait > RETRY_BUDGET_SECONDS:
        minutes = RETRY_BUDGET_SECONDS // 60

        if reason == "429":
            message = (
                f"{label} kept rate-limiting this API key for over {minutes} "
                "minutes, so the run stopped. Wait a few minutes and try "
                "again, or use a key with a higher limit."
            )
        else:
            message = (
                f"{label} was unavailable or kept turning away requests for "
                f"over {minutes} minutes, so the run stopped. Try again "
                "later, or select a different key."
            )

        raise RateLimitTimeoutError(message) from exc

    return wait, reason


def _announce(reason, wait, label):
    if reason == "429":
        message = f"{label} rate limit reached, waiting {wait:.0f} s before retrying..."
    elif reason == "network":
        message = f"Connection to {label} failed, waiting {wait:.0f} s before retrying..."
    else:
        message = f"{label}'s AI is busy ({reason}), waiting {wait:.0f} s before retrying..."

    progress(message)
    record_wait(reason, wait)


# Options for the requests made inside one stage call, such as
# {"thinking_level": "low"} (llm_for_stage). A ContextVar, so concurrent
# calls in other threads or asyncio tasks keep their own options.
_REQUEST_OPTIONS: ContextVar[dict] = ContextVar("checkpoint_request_options", default={})


def _before_request(label, provider):
    """
    Seconds to wait before sending, from the shared request limiter.

    Raises the run's DailyLimitError without sending anything once the daily
    quota is known to be used up.
    """
    tripped = llm_controls.BREAKER.tripped_by
    if tripped is not None:
        record_wait("daily_quota_blocked", 0)
        raise DailyLimitError(str(tripped))
    return llm_controls.LIMITER.reserve(llm_controls.requests_per_minute(provider))


@lru_cache(maxsize=None)
def _retrying(base, label):
    """
    A subclass of the given LangChain chat model that waits out rate limits
    and busy servers.

    Retrying inside _generate/_agenerate, rather than wrapping the model, keeps
    it a chat model: the agents' with_structured_output() still works, and
    token recording sees one call per successful answer.

    Every attempt first takes a slot from the shared request limiter, so
    concurrent calls from all agents stay within the per-minute limit.
    """
    provider = next((key for key, name in PROVIDER_NAMES.items() if name == label), None)

    def _generate(self, *args, **kwargs):
        attempt, waited, timeouts = 0, 0.0, 0

        while True:
            spacing = _before_request(label, provider)
            if spacing:
                record_wait("request_spacing", spacing)
                time.sleep(spacing)
            try:
                return base._generate(self, *args, **{**_REQUEST_OPTIONS.get(), **kwargs})
            except Exception as exc:
                if _is_timeout(exc):
                    timeouts += 1
                    if timeouts > MAX_TIMEOUT_RETRIES:
                        raise _timeout_error(self, label, timeouts, exc) from exc
                wait, reason = _plan_retry(exc, attempt, waited, label)

            _announce(reason, wait, label)
            time.sleep(wait)
            attempt, waited = attempt + 1, waited + wait

    async def _agenerate(self, *args, **kwargs):
        attempt, waited, timeouts = 0, 0.0, 0

        while True:
            spacing = _before_request(label, provider)
            if spacing:
                record_wait("request_spacing", spacing)
                await asyncio.sleep(spacing)
            try:
                return await base._agenerate(self, *args, **{**_REQUEST_OPTIONS.get(), **kwargs})
            except Exception as exc:
                if _is_timeout(exc):
                    timeouts += 1
                    if timeouts > MAX_TIMEOUT_RETRIES:
                        raise _timeout_error(self, label, timeouts, exc) from exc
                wait, reason = _plan_retry(exc, attempt, waited, label)

            _announce(reason, wait, label)
            await asyncio.sleep(wait)
            attempt, waited = attempt + 1, waited + wait

    return type(
        f"Checkpoint{base.__name__}",
        (base,),
        {"__module__": __name__, "_generate": _generate, "_agenerate": _agenerate},
    )


# ---------------------------------------------------------
# Secret redaction
# ---------------------------------------------------------
# A chat model reports a call to its callbacks (token usage, any tracer)
# with the messages *before* _generate runs, inside generate(), agenerate(),
# stream() and astream(). So redaction happens on the way into those four,
# not in _generate like the retries: callbacks, retries and the provider all
# get the redacted copy. invoke, ainvoke, batch, abatch and every
# with_structured_output() or bind_tools() binding go through them.
#
# with_structured_output() returns a chain, and a chain reports its raw input
# to callbacks before it reaches the model, so that input is redacted first
# too (_RedactedInput).
#
# If a request cannot be checked, SecretRedactionError is raised before any
# callback fires or anything is sent.
#
# Still unredacted, outside this boundary:
#   - LangGraph reports each node's input (the graph state, which holds
#     source code and summaries) to chain callbacks before the node calls
#     the model. Checkpoint registers no tracer and its token-usage handler
#     ignores chain events. A LangSmith tracer switched on through
#     environment variables (LANGSMITH_TRACING) would receive that state, so
#     backend/run_protection.py turns tracing off for every backend request
#     and command (T-078).
#   - Other wrappers that report their raw input (with_retry,
#     with_fallbacks, prompt | model chains). The agents do not use them.
#   - Structured-output and tool schemas, which come from this repository's
#     pydantic models, not from the code being analysed.
#   - The model's answers. The logs, run records and saved outputs built
#     from them are cleaned on the way out instead (T-078,
#     utils/output_redaction.py).
#
# REDACTION_METADATA_KEY ("redacted_secrets", defined in
# backend/token_usage.py, which records it per call in last_run_log.json)
# carries how many secrets a call had replaced, by category. Counts only,
# never values.


def _with_report(metadata, report):
    """metadata plus this call's redaction counts, if anything was replaced."""
    if not report.total:
        return metadata
    return {**(metadata or {}), REDACTION_METADATA_KEY: dict(report.replaced)}


def _config_with_report(config, report):
    if not report.total:
        return config
    config = dict(config or {})
    config["metadata"] = _with_report(config.get("metadata"), report)
    return config


class _RedactedInput(Runnable):
    """
    The runnable with_structured_output() returns, with its input redacted
    before it starts. Fires no callbacks of its own, so nothing sees the
    input before it is redacted.
    """

    def __init__(self, bound):
        self.bound = bound

    @property
    def InputType(self):
        return self.bound.InputType

    @property
    def OutputType(self):
        return self.bound.OutputType

    def get_input_schema(self, config=None):
        return self.bound.get_input_schema(config)

    def get_output_schema(self, config=None):
        return self.bound.get_output_schema(config)

    def invoke(self, input, config=None, **kwargs):
        safe, report = redact_model_input(input)
        return self.bound.invoke(safe, _config_with_report(config, report), **kwargs)

    async def ainvoke(self, input, config=None, **kwargs):
        safe, report = redact_model_input(input)
        return await self.bound.ainvoke(safe, _config_with_report(config, report), **kwargs)

    def stream(self, input, config=None, **kwargs):
        safe, report = redact_model_input(input)
        yield from self.bound.stream(safe, _config_with_report(config, report), **kwargs)

    async def astream(self, input, config=None, **kwargs):
        safe, report = redact_model_input(input)
        async for chunk in self.bound.astream(safe, _config_with_report(config, report), **kwargs):
            yield chunk


@lru_cache(maxsize=None)
def redacting(base):
    """
    A subclass of the given LangChain chat model that replaces secrets in
    every request with placeholders before callbacks or the provider see it.

    build_chat_model() applies it to every provider. Tests apply it to a fake
    model to exercise the same protection without a real provider.
    """

    def generate(self, messages, *args, metadata=None, **kwargs):
        safe, report = redact_prompts(messages)
        return base.generate(self, safe, *args, metadata=_with_report(metadata, report), **kwargs)

    async def agenerate(self, messages, *args, metadata=None, **kwargs):
        safe, report = redact_prompts(messages)
        return await base.agenerate(
            self, safe, *args, metadata=_with_report(metadata, report), **kwargs
        )

    def stream(self, input, config=None, **kwargs):
        safe, report = redact_model_input(input)
        yield from base.stream(self, safe, _config_with_report(config, report), **kwargs)

    async def astream(self, input, config=None, **kwargs):
        safe, report = redact_model_input(input)
        async for chunk in base.astream(self, safe, _config_with_report(config, report), **kwargs):
            yield chunk

    def with_structured_output(self, *args, **kwargs):
        return _RedactedInput(base.with_structured_output(self, *args, **kwargs))

    return type(
        f"Redacting{base.__name__}",
        (base,),
        {
            "__module__": __name__,
            "generate": generate,
            "agenerate": agenerate,
            "stream": stream,
            "astream": astream,
            "with_structured_output": with_structured_output,
        },
    )


# ---------------------------------------------------------
# Model construction
# ---------------------------------------------------------

def build_chat_model(
    config: LLMConfig,
    max_output_tokens=None,
    retry=True,
    timeout=None,
    stage=None,
):
    """
    The LangChain chat model for one provider.

    Imports are inside the branches so a provider's package is only needed
    when that provider is used (PyInstaller still finds them).

    timeout, when set, is the provider SDK request timeout in seconds.
    Google treats max_retries=0 as "use the SDK default", so verification
    keeps max_retries=1 (one HTTP attempt, no extra retries).
    """
    provider = config.provider
    label = PROVIDER_NAMES[provider]
    limit = max_output_tokens or DEFAULT_MAX_TOKENS.get(provider)

    if provider == "google":
        from langchain_google_genai import ChatGoogleGenerativeAI as model_class
        # 1 = no SDK retries (0 would mean "SDK default").
        kwargs = dict(max_retries=1)
        if limit:
            kwargs["max_output_tokens"] = limit

    elif provider in ("openai", "openrouter"):
        from langchain_openai import ChatOpenAI as model_class
        kwargs = dict(max_retries=0)
        if provider == "openrouter":
            kwargs["base_url"] = OPENROUTER_URL
        if limit:
            kwargs["max_tokens"] = limit

    elif provider == "anthropic":
        from langchain_anthropic import ChatAnthropic as model_class
        kwargs = dict(max_retries=0, max_tokens=limit)

    elif provider == "mistral":
        from langchain_mistralai import ChatMistralAI as model_class
        kwargs = dict(max_retries=1)
        if limit:
            kwargs["max_tokens"] = limit

    elif provider == "groq":
        from langchain_groq import ChatGroq as model_class
        kwargs = dict(max_retries=0)
        if limit:
            kwargs["max_tokens"] = limit

    elif provider == "deepseek":
        from langchain_deepseek import ChatDeepSeek as model_class
        kwargs = dict(max_retries=0)
        if limit:
            kwargs["max_tokens"] = limit

    elif provider == "xai":
        from langchain_xai import ChatXAI as model_class
        kwargs = dict(max_retries=0)
        if limit:
            kwargs["max_tokens"] = limit

    else:
        raise ValueError(f"Unsupported provider: {provider}")

    if timeout is None and retry:
        # Agent models: no request may wait forever (key checks pass their own).
        timeout = llm_controls.request_timeout_seconds()
    if timeout is not None:
        kwargs["timeout"] = timeout

    # A lower thinking level for simple stages, where the model supports it.
    kwargs.update(llm_controls.thinking_kwargs(provider, config.model, stage))

    if retry:
        model_class = _retrying(model_class, label)

    # Always, including the key check: nothing reaches a provider unredacted.
    model_class = redacting(model_class)

    return model_class(model=config.model, api_key=config.api_key, **kwargs)


def make_llm(max_output_tokens=None, stage=None):
    """
    The chat model every agent uses unless a test passes its own.

    max_output_tokens caps one answer (thinking included on models that
    think). Left unset, each provider uses its own default. stage selects
    the stage's thinking level (agent/llm_controls.py).
    """
    return build_chat_model(get_active_config(), max_output_tokens, stage=stage)


class _StageRunnable:
    """
    A structured-output chain whose calls carry the stage's request options.

    The options are set only while this chain runs, and only in the current
    thread or asyncio task (a ContextVar), so other calls are unaffected.
    """

    def __init__(self, chain, options):
        self._chain = chain
        self._options = dict(options)

    def invoke(self, *args, **kwargs):
        token = _REQUEST_OPTIONS.set({**_REQUEST_OPTIONS.get(), **self._options})
        try:
            return self._chain.invoke(*args, **kwargs)
        finally:
            _REQUEST_OPTIONS.reset(token)

    async def ainvoke(self, *args, **kwargs):
        token = _REQUEST_OPTIONS.set({**_REQUEST_OPTIONS.get(), **self._options})
        try:
            return await self._chain.ainvoke(*args, **kwargs)
        finally:
            _REQUEST_OPTIONS.reset(token)

    def batch(self, inputs, *args, **kwargs):
        return [self.invoke(item, *args, **kwargs) for item in inputs]

    async def abatch(self, inputs, *args, **kwargs):
        return [await self.ainvoke(item, *args, **kwargs) for item in inputs]

    def __getattr__(self, name):
        return getattr(self._chain, name)


class _StageModel:
    """
    The agent's own model, used for one stage with extra request options
    (e.g. low thinking).

    Not a copy and not a second model: the same object, and so the same
    provider client, is used for every call. (A model_copy() shared the
    client and closed it when the copy was garbage-collected; a separately
    built model opened a second client per agent.)
    """

    def __init__(self, base, options):
        self.base = base
        self.options = dict(options)

    def with_structured_output(self, *args, **kwargs):
        return _StageRunnable(self.base.with_structured_output(*args, **kwargs), self.options)

    def invoke(self, *args, **kwargs):
        return _StageRunnable(self.base, self.options).invoke(*args, **kwargs)

    async def ainvoke(self, *args, **kwargs):
        return await _StageRunnable(self.base, self.options).ainvoke(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.base, name)


def llm_for_stage(base, stage):
    """
    `base`, used with `stage`'s thinking level when the provider and model
    support one; `base` itself otherwise. A model a test injected is
    returned unchanged.

    The thinking level is sent with each request of the stage (the Google
    model reads thinking_level from its request options); the model and its
    client are the agent's own, as everywhere else.
    """
    if type(base).__module__ != __name__:
        return base
    is_google = any(cls.__name__ == "ChatGoogleGenerativeAI" for cls in type(base).__mro__)
    options = llm_controls.thinking_kwargs("google" if is_google else "", getattr(base, "model", ""), stage)
    if not options:
        return base
    return _StageModel(base, options)

# ---------------------------------------------------------
# Key verification
# ---------------------------------------------------------

def _is_timeout_error(exc):
    if isinstance(exc, TimeoutError):
        return True
    name = type(exc).__name__
    if name in {"Timeout", "APITimeoutError", "ReadTimeout", "ConnectTimeout"}:
        return True
    text = str(exc).lower()
    return "timed out" in text or "timeout" in text or "deadline" in text


def verify_llm_key(provider, model, api_key, timeout=None):
    """
    Check a key by making one tiny real call with the exact provider and model
    the pipeline will use, so a key with no access to that model is caught now
    rather than part-way through a run.

    Returns {"status": "accepted" | "rejected" | "unverified", "message", ...}.
    "unverified" means we could not ask (network down, rate limited, timeout).
    That is not evidence the credential is invalid; the key is not saved.
    """
    provider = (provider or "").strip().lower()

    if provider not in PROVIDER_NAMES:
        raise ValueError(f"Unsupported provider: '{provider}'.")

    label = PROVIDER_NAMES[provider]
    config = LLMConfig(provider, model, api_key)

    # Not inside the try: a missing package should surface as an error, not
    # be mistaken for an unverifiable key.
    llm = build_chat_model(
        config,
        max_output_tokens=32,
        retry=False,
        timeout=timeout,
    )

    try:
        reply = llm.invoke("hi")

    except Exception as exc:
        code = status_code(exc)
        detail = str(exc).strip()[:300] or type(exc).__name__

        if (
            _is_timeout_error(exc)
            or code is None
            or code in (408, 429)
            or code >= 500
        ):
            return {
                "status": "unverified",
                "message": (
                    f"Could not verify this key with {label} ({detail}). "
                    "The key was not saved."
                ),
                "model": None,
                "tokens": None,
            }

        return {
            "status": "rejected",
            "message": f"{label} rejected this key or model: {detail}",
            "model": None,
            "tokens": None,
        }

    usage = getattr(reply, "usage_metadata", None) or {}
    tokens = usage.get("total_tokens")
    answered_by = (
        (getattr(reply, "response_metadata", None) or {}).get("model_name") or model
    )

    cost = f" - {tokens} {'token' if tokens == 1 else 'tokens'} used" if tokens else ""

    return {
        "status": "accepted",
        "message": f"Key verified against {answered_by}{cost}. Saved.",
        "model": answered_by,
        "tokens": tokens,
    }
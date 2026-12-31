import asyncio
import json
import logging
import math
import os
import random
import time
import typing
import weakref
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx2
import openai
from pydantic import BaseModel, Field, ValidationError

from .. import config

# ----------------------------------------------------------------------#


class LLMRateLimitError(RuntimeError):
    """An OpenAI-compatible provider remained rate limited beyond the retry budget."""


class LLMResponse(BaseModel):
    """Normalized result returned by an AI provider.

    Attributes:
        is_error: Whether the provider reported that the request failed.
        completion: Provider response text. On failure, this may contain provider
            error details instead of generated content.
        error_msg: Provider error text when available, otherwise ``None``.
        time_taken_ms: Time taken to complete the request in milliseconds.
        tokens_prompt: Number of input or prompt tokens reported by the provider.
        tokens_completion: Number of generated tokens reported by the provider.
        tokens_thought: Number of thought or reasoning tokens reported by the provider.
        tokens_tool: Number of tool usage tokens reported by the provider.
        tokens_cache: Number of cached tokens reported by the provider.
        tokens_total: Total tokens reported by the provider.
        citation_urls: Provider-issued URL citations attached to the generated response.
    """

    is_error: bool = False
    error_msg: str | None = None
    completion: str = ""
    time_taken_ms: int = 0
    tokens_prompt: int = 0
    tokens_completion: int = 0
    tokens_thought: int = 0
    tokens_tool: int = 0
    tokens_cache: int = 0
    tokens_total: int = 0
    citation_urls: list[str] = Field(default_factory=list)


def _schema_field_names(response_model: type[BaseModel]) -> set[str]:
    field_names: set[str] = set()
    pending: list[object] = [response_model.model_json_schema()]
    while pending:
        value = pending.pop()
        if isinstance(value, Mapping):
            properties = value.get("properties")
            if isinstance(properties, Mapping):
                field_names.update(properties)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return field_names


def log_structured_validation_failure(
    feature: str,
    stage: str,
    error: Exception,
    *,
    response_model: type[BaseModel] | None = None,
) -> None:
    """Log a safe summary of a structured-output validation failure.

    Args:
        feature: Non-sensitive business-feature label used to identify the log entry.
        stage: Non-sensitive processing-stage label used to identify the failure.
        error: Validation failure to summarize. Pydantic validation errors contribute
            error counts, types, and numeric maximum-length limits; other exceptions
            contribute only their class name.
        response_model: Optional expected schema used to allow only declared field
            names in logged paths. Collection indexes and unrecognized location
            keys are redacted.

    Returns:
        None.

    Notes:
        Rejected values, exception messages, and other validation context are never logged.
        Callers must keep ``feature`` and ``stage`` free of sensitive data because
        those labels are included verbatim.
    """

    if isinstance(error, ValidationError):
        errors = error.errors(
            include_url=False,
            include_context=True,
            include_input=False,
        )
        field_names = _schema_field_names(response_model) if response_model is not None else set()
        error_details = []
        for item in errors[:8]:
            detail = str(item["type"])
            if response_model is not None:
                location = ""
                for component in item["loc"]:
                    if isinstance(component, int):
                        location += "[*]"
                    else:
                        name = component if component in field_names else "<field>"
                        location += f"{'.' if location else ''}{name}"
                detail = f"{location or '<root>'}: {detail}"
            max_length = item.get("ctx", {}).get("max_length")
            if type(max_length) is int:
                detail += f" (max_length={max_length})"
            error_details.append(detail)
        if len(errors) > len(error_details):
            error_details.append(f"{len(errors) - len(error_details)} additional")
        summary = f"{len(errors)} validation error(s): {'; '.join(error_details)}"
    else:
        summary = type(error).__name__

    logging.warning(
        "[%s] %s structured-output validation failed: %s",
        feature,
        stage,
        summary[:2000],
    )


def _is_debug_mode() -> bool:
    return os.getenv("LLM_DEBUG_MODE", "").lower() in ("1", "true", "yes")


_PROVIDER_LOG_ITEM_LIMIT = 20
_PROVIDER_LOG_TEXT_LIMIT = 2000
_PROVIDER_RAW_LOG_LIMIT = 32_000
_CONTENT_FILTER_CATEGORIES = (
    "hate",
    "sexual",
    "violence",
    "self_harm",
    "jailbreak",
    "indirect_attack",
    "protected_material_text",
    "protected_material_code",
    "personally_identifiable_information",
    "profanity",
    "custom_blocklists",
    "custom_topics",
    "task_adherence",
    "ungrounded_material",
)
_CONTENT_FILTER_SOURCE_TYPES = frozenset(
    {"prompt", "completion", "input", "output", "system", "user", "assistant", "tool", "tool_response"}
)


def _provider_field(value: object, name: str) -> typing.Any:
    return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)


def _provider_debug_text(value: object) -> str | None:
    return str(value)[:_PROVIDER_LOG_TEXT_LIMIT] if value is not None else None


def _provider_json_default(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    return vars(value) if hasattr(value, "__dict__") else str(value)


def _provider_content_filter_metadata(value: object) -> dict[str, object]:
    """Summarize Azure guardrail annotations without logging matched content.

    Returns bounded recognized categories, severity and boolean detection/filter
    signals, with source labels and total/blocked counts. Blocking annotations
    take priority when the list is truncated. Missing or malformed annotations
    contribute no results; free-form text, unknown labels, offsets, citations,
    PII matches and custom-policy details are never included.
    """
    annotations = value if isinstance(value, list | tuple) else ()
    blocked_count = sum(_provider_field(item, "blocked") is True for item in annotations)
    summaries = []
    for item in sorted(annotations, key=lambda item: _provider_field(item, "blocked") is not True)[
        :_PROVIDER_LOG_ITEM_LIMIT
    ]:
        source_type = _provider_field(item, "source_type")
        blocked = _provider_field(item, "blocked")
        results = _provider_field(item, "content_filter_results")
        categories = {}
        for name in _CONTENT_FILTER_CATEGORIES:
            category = _provider_field(results, name)
            if category is None:
                continue
            signals = {}
            severity = _provider_field(category, "severity")
            if isinstance(severity, str) and severity in {"safe", "low", "medium", "high"}:
                signals["severity"] = severity
            for flag in ("detected", "filtered"):
                flag_value = _provider_field(category, flag)
                if type(flag_value) is bool:
                    signals[flag] = flag_value
            categories[name] = signals
        summaries.append(
            {
                "source_type": (
                    source_type
                    if isinstance(source_type, str) and source_type in _CONTENT_FILTER_SOURCE_TYPES
                    else None
                ),
                "blocked": blocked if type(blocked) is bool else None,
                "content_filter_results": categories,
            }
        )
    return {
        "content_filter_count": len(annotations),
        "content_filter_blocked_count": blocked_count,
        "content_filters": summaries,
    }


def _log_provider_diagnostics(
    task_cfg: config.LLMTaskConfig,
    details: dict[str, object],
    raw_response: object,
    *,
    failed: bool,
) -> None:
    level = logging.WARNING if failed else logging.INFO
    metadata = {
        "task": task_cfg.task_name,
        "vendor": task_cfg.vendor,
        "tier": task_cfg.tier,
        "model": task_cfg.model,
        **details,
    }
    logging.log(level, "Provider diagnostics: %s", json.dumps(metadata, default=_provider_json_default))
    if _is_debug_mode():
        raw_json = json.dumps(raw_response, default=_provider_json_default)
        suffix = " [truncated]" if len(raw_json) > _PROVIDER_RAW_LOG_LIMIT else ""
        logging.log(
            level,
            "Raw provider response for '%s' (LLM_DEBUG_MODE): %s%s",
            task_cfg.task_name,
            raw_json[:_PROVIDER_RAW_LOG_LIMIT],
            suffix,
        )


def _log_openai_response_diagnostics(
    task_cfg: config.LLMTaskConfig,
    response: object,
    *,
    is_error: bool,
) -> None:
    output = _provider_field(response, "output") or []
    choices = _provider_field(response, "choices") or []
    error = _provider_field(response, "error")
    refusals = [
        _provider_field(content, "refusal")
        for item in output
        for content in (_provider_field(item, "content") or [])
        if _provider_field(content, "type") == "refusal"
    ] + [
        _provider_field(_provider_field(choice, "message"), "refusal")
        for choice in choices
        if _provider_field(_provider_field(choice, "message"), "refusal")
    ]
    finish_reasons = [_provider_field(choice, "finish_reason") for choice in choices]
    content_filters = _provider_field(response, "content_filters")
    if content_filters is None:
        content_filters = _provider_field(_provider_field(response, "model_extra"), "content_filters")
    filter_metadata = _provider_content_filter_metadata(content_filters)
    details = {
        "response_id": _provider_field(response, "id"),
        "request_id": _provider_field(response, "_request_id"),
        "response_model": _provider_field(response, "model"),
        "status": _provider_field(response, "status"),
        "error_code": _provider_field(error, "code"),
        "incomplete_reason": _provider_field(_provider_field(response, "incomplete_details"), "reason"),
        "refusal_count": len(refusals),
        "finish_reasons": finish_reasons[:_PROVIDER_LOG_ITEM_LIMIT],
        "output_count": len(output),
        "output": [
            {
                "type": _provider_field(item, "type"),
                "status": _provider_field(item, "status"),
                "action_type": _provider_field(_provider_field(item, "action"), "type"),
                "content_types": [
                    _provider_field(content, "type")
                    for content in (_provider_field(item, "content") or [])[:_PROVIDER_LOG_ITEM_LIMIT]
                ],
            }
            for item in output[:_PROVIDER_LOG_ITEM_LIMIT]
        ],
        **filter_metadata,
    }
    if _is_debug_mode():
        details["error_message"] = _provider_debug_text(_provider_field(error, "message"))
        details["refusals"] = [_provider_debug_text(refusal) for refusal in refusals[:_PROVIDER_LOG_ITEM_LIMIT]]
    _log_provider_diagnostics(
        task_cfg,
        details,
        response,
        failed=(
            is_error
            or error is not None
            or bool(refusals)
            or "content_filter" in finish_reasons
            or bool(filter_metadata["content_filter_blocked_count"])
        ),
    )


def _log_openai_http_error_diagnostics(
    task_cfg: config.LLMTaskConfig,
    error: openai.APIStatusError,
) -> None:
    body = _provider_field(error.body, "error") or error.body
    inner_error = _provider_field(body, "innererror") or _provider_field(body, "inner_error")
    content_filters = _provider_field(body, "content_filters")
    if content_filters is None:
        content_filters = _provider_field(error.body, "content_filters")
    if content_filters is None and _provider_field(body, "code") == "content_filter":
        filter_results = _provider_field(inner_error, "content_filter_result")
        if filter_results is None:
            filter_results = _provider_field(inner_error, "content_filter_results")
        if filter_results is not None:
            content_filters = [{"source_type": "prompt", "blocked": True, "content_filter_results": filter_results}]
    _log_provider_diagnostics(
        task_cfg,
        {
            "http_status": error.status_code,
            "request_id": (
                error.request_id
                or error.response.headers.get("apim-request-id")
                or error.response.headers.get("x-ms-request-id")
            ),
            "error_code": _provider_field(body, "code"),
            "error_type": _provider_field(body, "type"),
            "inner_error_code": _provider_field(inner_error, "code"),
            **_provider_content_filter_metadata(content_filters),
        },
        error.body,
        failed=True,
    )


def _extract_url_citations(response: object) -> list[str]:
    output = getattr(response, "output", None)
    if output is None:
        return []

    citation_urls: list[str] = []

    def collect(value: object) -> None:
        if isinstance(value, BaseModel):
            collect(value.model_dump(mode="python"))
            return
        if isinstance(value, Mapping):
            if value.get("type") == "url_citation" and isinstance(value.get("url"), str):
                citation_urls.append(value["url"])
            for nested_value in value.values():
                collect(nested_value)
            return
        if isinstance(value, list | tuple):
            for nested_value in value:
                collect(nested_value)
            return
        if hasattr(value, "__dict__"):
            collect(vars(value))

    collect(output)
    return list(dict.fromkeys(citation_urls))


_OPENAI_SUPPORTED_STRING_FORMATS = frozenset(
    {
        "date-time",
        "time",
        "date",
        "duration",
        "email",
        "hostname",
        "ipv4",
        "ipv6",
        "uuid",
    }
)


def _openai_compatible_json_schema(schema: Mapping[str, object]) -> dict[str, object]:
    """Return a strict OpenAI-compatible schema copy with nullable types preserved."""
    if "$ref" in schema:
        return {"$ref": schema["$ref"]}
    result = {
        key: _openai_compatible_json_schema_value(value)
        for key, value in schema.items()
        if not (key == "format" and isinstance(value, str) and value not in _OPENAI_SUPPORTED_STRING_FORMATS)
    }
    properties = result.get("properties")
    schema_type = result.get("type")
    is_object = schema_type == "object" or isinstance(schema_type, list) and "object" in schema_type
    if is_object and isinstance(properties, Mapping):
        result["required"] = list(properties)
    return result


def _openai_compatible_json_schema_value(value: object) -> object:
    if isinstance(value, Mapping):
        return _openai_compatible_json_schema(value)
    if isinstance(value, list | tuple):
        return [_openai_compatible_json_schema_value(item) for item in value]
    return value


# ----------------------------------------------------------------------#


async def ai_exec_task(
    task_id: str,
    prompt: str,
    *,
    system_prompt: str | None = None,
    country: str = "",
    response_json_schema: Mapping[str, object] | None = None,
    schema_name: str = "json_responses",
    allow_web_search: bool = True,
) -> LLMResponse:
    """Execute a configured AI task and return its normalized provider response.

    Args:
        task_id: Exact key in ``settings_llm_task.tasks`` identifying the model,
            vendor, tier, reasoning, and web-search configuration to use.
        prompt: Request text sent as user input. Without ``system_prompt``,
            existing callers may continue supplying a complete prompt.
        system_prompt: Optional trusted application instructions sent separately
            at system priority. Never include user-controlled, external, or
            model-generated data here. Empty instructions are omitted.
        country: Optional ISO country code used as approximate web-search context
            by providers that support it.
        response_json_schema: Optional JSON schema requested for structured output.
            OpenAI-compatible outputs require all declared properties, preserving
            nullable types. The supplied schema is not modified.
        schema_name: Provider-facing name for ``response_json_schema``.
        allow_web_search: Set ``False`` for a request that must use supplied
            evidence only, even when the configured task enables web tools.
            Does not mutate shared task settings or enable a disabled tool.

    Returns:
        An :class:`LLMResponse` containing generated text, provider error state,
        token usage, elapsed time, and any provider URL citations.

    Raises:
        ValueError: If ``task_id`` is not configured or its vendor is unsupported.
        OSError: If the configured vendor client is unavailable.
        LLMRateLimitError: If a retryable OpenAI-compatible rate limit outlasts
            the configured wait budget.
        openai.RateLimitError: If an OpenAI-compatible provider reports a
            non-retryable quota or billing limit.
        Exception: Provider SDK, authentication, network, and configuration
            failures are propagated to the caller.

    Notes:
        Task lookup is exact and case-sensitive. Vendor names are interpreted by
        :func:`ai_exec_prompt`. Retryable OpenAI-compatible rate limits use
        randomized waits no shorter than provider retry hints, within the
        configured elapsed-time budget and any shorter caller deadline.
        A peer request can extend recovery waiting for the same configured model.
    """
    task_cfg = config.settings_llm_task.tasks.get(task_id)
    if not task_cfg:
        raise ValueError(f"LLM task configuration for task_id '{task_id}' not found.")
    if not allow_web_search:
        task_cfg = task_cfg.model_copy(update={"use_web_search": False})
    return await ai_exec_prompt(
        task_cfg,
        prompt,
        system_prompt=system_prompt,
        country=country,
        response_json_schema=response_json_schema,
        schema_name=schema_name,
    )


async def ai_exec_prompt(
    task_cfg: config.LLMTaskConfig,
    prompt: str,
    *,
    system_prompt: str | None = None,
    country: str = "",
    response_json_schema: Mapping[str, object] | None = None,
    schema_name: str = "json_responses",
) -> LLMResponse:
    """Execute a prompt using an explicit AI task configuration.

    Args:
        task_cfg: Vendor, tier, model, reasoning, and web-search settings for
            this request.
        prompt: Request text sent as user input. Without ``system_prompt``,
            existing callers may continue supplying a complete prompt.
        system_prompt: Optional trusted application instructions sent separately
            at system priority. Never include user-controlled, external, or
            model-generated data here. Empty instructions are omitted.
        country: Optional ISO country code used as approximate web-search context
            by providers that support it.
        response_json_schema: Optional JSON schema requested for structured output.
            OpenAI-compatible outputs require all declared properties, preserving
            nullable types. The supplied schema is not modified.
        schema_name: Provider-facing name for ``response_json_schema``.

    Returns:
        An :class:`LLMResponse` containing generated text, provider error state,
        token usage, elapsed time, and any provider URL citations.

    Raises:
        ValueError: If the configured vendor is unsupported.
        OSError: If the selected vendor client is not configured.
        LLMRateLimitError: If a retryable OpenAI-compatible rate limit outlasts
            the configured wait budget.
        openai.RateLimitError: If an OpenAI-compatible provider reports a
            non-retryable quota or billing limit.
        Exception: Provider SDK, authentication, network, and other configuration
            failures are propagated to the caller.

    Notes:
        Vendor matching is case-insensitive. Supported names are ``OPENAI`` and
        ``GEMINI``; ``AZUREOPENAI`` and ``OPENROUTER`` also accept space,
        underscore, or hyphen separators. OpenAI-compatible provider diagnostics
        omit response text by default. Azure guardrail diagnostics include bounded
        recognized filter categories, severity, boolean signals and source labels,
        but never matched content or custom-policy details. ``LLM_DEBUG_MODE``
        additionally logs bounded raw responses and prints prompts and completions,
        which may contain sensitive user data.
        Retryable OpenAI-compatible rate limits use randomized waits no shorter
        than provider retry hints, within the configured elapsed-time budget
        and any shorter caller deadline.
        A peer request can extend recovery waiting for the same configured model.
    """
    used_vendor = task_cfg.vendor.upper()
    match used_vendor:
        case "AZUREOPENAI" | "AZURE OPENAI" | "AZURE_OPENAI" | "AZURE-OPENAI":
            return await _exec_prompt_azure_openai(
                task_cfg,
                prompt,
                system_prompt=system_prompt,
                country=country,
                response_json_schema=response_json_schema,
                schema_name=schema_name,
            )
        case "OPENAI":
            return await _exec_prompt_openai(
                task_cfg,
                prompt,
                system_prompt=system_prompt,
                country=country,
                response_json_schema=response_json_schema,
                schema_name=schema_name,
            )
        case "OPENROUTER" | "OPEN ROUTER" | "OPEN_ROUTER" | "OPEN-ROUTER":
            return await _exec_prompt_openrouter(
                task_cfg,
                prompt,
                system_prompt=system_prompt,
                country=country,
                response_json_schema=response_json_schema,
                schema_name=schema_name,
            )
        case "GEMINI":
            return await _exec_prompt_gemini(
                task_cfg,
                prompt,
                system_prompt=system_prompt,
                response_json_schema=response_json_schema,
            )
        case _:
            raise ValueError(f"Unsupported LLM vendor: {task_cfg.vendor}")


async def _exec_prompt_azure_openai(
    task_cfg: config.LLMTaskConfig,
    prompt: str,
    *,
    system_prompt: str | None = None,
    country: str = "",
    response_json_schema: Mapping[str, object] | None = None,
    schema_name: str,
) -> LLMResponse:
    """
    Execute a prompt using Azure OpenAI and return the response.
    """
    client = config.settings_llm_vendor.get_llm_client("AZURE_OPENAI", task_cfg.tier)
    if client is None:
        raise OSError(f"Azure OpenAI client for tier '{task_cfg.tier}' is not configured.")
    return await _exec_prompt_openai_client(
        client,
        task_cfg,
        prompt,
        system_prompt=system_prompt,
        country=country,
        response_json_schema=response_json_schema,
        schema_name=schema_name,
    )


async def _exec_prompt_openrouter(
    task_cfg: config.LLMTaskConfig,
    prompt: str,
    *,
    system_prompt: str | None = None,
    country: str = "",
    response_json_schema: Mapping[str, object] | None = None,
    schema_name: str,
) -> LLMResponse:
    """
    Execute a prompt using OpenRouter and return the response.
    """
    client = config.settings_llm_vendor.get_llm_client("OPEN_ROUTER", task_cfg.tier)
    if client is None:
        raise OSError(f"OpenRouter client for tier '{task_cfg.tier}' is not configured.")
    return await _exec_prompt_openai_client(
        client,
        task_cfg,
        prompt,
        system_prompt=system_prompt,
        is_openrouter=True,
        country=country,
        response_json_schema=response_json_schema,
        schema_name=schema_name,
    )


async def _exec_prompt_openai(
    task_cfg: config.LLMTaskConfig,
    prompt: str,
    *,
    system_prompt: str | None = None,
    country: str = "",
    response_json_schema: Mapping[str, object] | None = None,
    schema_name: str,
) -> LLMResponse:
    """
    Execute a prompt using OpenAI and return the response.
    """
    client = config.settings_llm_vendor.get_llm_client("OPENAI", task_cfg.tier)
    if client is None:
        raise OSError(f"OpenAI client for tier '{task_cfg.tier}' is not configured.")
    return await _exec_prompt_openai_client(
        client,
        task_cfg,
        prompt,
        system_prompt=system_prompt,
        country=country,
        response_json_schema=response_json_schema,
        schema_name=schema_name,
    )


_MAX_TOOL_CALLS_BY_REASONING: dict[config.ReasoningEffort | None, int] = {
    None: 7,
    "Low": 4,
    "Medium": 7,
    "High": 13,
    "XHigh": 25,
    "Max": 40,
}

_SEARCH_CONTEXT_SIZE_BY_REASONING: dict[config.ReasoningEffort | None, str] = {
    None: "medium",
    "Low": "low",
    "Medium": "medium",
    "High": "high",
    "XHigh": "high",
    "Max": "high",
}

_NON_RETRYABLE_RATE_LIMIT_CODES = frozenset(
    {
        "billing_hard_limit_reached",
        "insufficient_quota",
        "quota_exceeded",
    }
)
_OPENAI_LIMITERS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[tuple[str, str, str], asyncio.Semaphore],
] = weakref.WeakKeyDictionary()
_OPENAI_COOLDOWNS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[tuple[str, str, str], float],
] = weakref.WeakKeyDictionary()


def _openai_provider_name(vendor: str) -> str:
    normalized = vendor.upper().replace("-", "").replace("_", "").replace(" ", "")
    if normalized == "AZUREOPENAI":
        return "AZURE_OPENAI"
    if normalized == "OPENROUTER":
        return "OPEN_ROUTER"
    return normalized


def _openai_execution_key(task_cfg: config.LLMTaskConfig) -> tuple[str, str, str]:
    """Identify the configured provider, service tier and model sharing admission limits."""
    return (
        _openai_provider_name(task_cfg.vendor),
        task_cfg.tier.strip().upper(),
        task_cfg.model,
    )


def _openai_limiter(task_cfg: config.LLMTaskConfig) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    loop_limiters = _OPENAI_LIMITERS.setdefault(loop, {})
    key = _openai_execution_key(task_cfg)
    limiter = loop_limiters.get(key)
    if limiter is None:
        limiter = asyncio.Semaphore(config.settings_openai_execution.max_concurrent_requests)
        loop_limiters[key] = limiter
    return limiter


async def _wait_for_openai_cooldown(task_cfg: config.LLMTaskConfig, started_at: float) -> None:
    """Delay admission while a peer's rate-limit recovery window remains active.

    Args:
        task_cfg: Provider, tier and model of the new or retrying request.
        started_at: Monotonic start of the logical request, including queueing.

    Raises:
        LLMRateLimitError: If the shared wait cannot fit the remaining elapsed
            retry budget, or that budget expired after a group rate limit.
            A shorter caller deadline can cancel the wait.

    Notes:
        Peers can extend the window while this request waits. Other configured
        provider/tier/model groups remain independent, and no provider minimum
        is shortened to force an HTTP attempt.
    """
    cooldowns = _OPENAI_COOLDOWNS.setdefault(asyncio.get_running_loop(), {})
    key = _openai_execution_key(task_cfg)
    while True:
        now = time.monotonic()
        recovery_deadline = cooldowns.get(key, 0)
        delay = recovery_deadline - now
        remaining = config.settings_openai_execution.rate_limit_max_wait_seconds - (now - started_at)
        if (recovery_deadline > started_at and remaining <= 0) or delay > remaining:
            raise LLMRateLimitError(
                f"{_openai_provider_name(task_cfg.vendor)} model '{task_cfg.model}' "
                "cannot recover from the shared rate limit within its retry window."
            )
        if delay <= 0:
            return
        await asyncio.sleep(delay)


def _rate_limit_error_code(exc: openai.RateLimitError) -> str | None:
    if not isinstance(exc.body, Mapping):
        return None
    error = exc.body.get("error")
    if isinstance(error, Mapping):
        code = error.get("code") or error.get("type")
    else:
        code = exc.body.get("code") or exc.body.get("type")
    return code.lower() if isinstance(code, str) else None


def _is_retryable_rate_limit(exc: openai.RateLimitError) -> bool:
    return _rate_limit_error_code(exc) not in _NON_RETRYABLE_RATE_LIMIT_CODES


def _parse_retry_after(value: str) -> float | None:
    try:
        seconds = float(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except TypeError, ValueError:
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        seconds = (retry_at - datetime.now(UTC)).total_seconds()
    return max(0.0, seconds) if math.isfinite(seconds) else None


def _provider_retry_delay(exc: openai.RateLimitError) -> float | None:
    headers = exc.response.headers
    delays: list[float] = []
    for header_name in ("retry-after-ms", "x-ms-retry-after-ms"):
        value = headers.get(header_name)
        if value is None:
            continue
        try:
            delay = float(value) / 1000
            if math.isfinite(delay):
                delays.append(max(0.0, delay))
        except ValueError:
            continue
    retry_after = headers.get("retry-after")
    if retry_after is not None:
        delay = _parse_retry_after(retry_after)
        if delay is not None:
            delays.append(delay)
    return max(delays, default=None)


def _fallback_retry_delay(retry_count: int) -> float:
    """Return a randomized wait from the first, second, or subsequent retry band."""
    settings = config.settings_openai_execution
    band = min(retry_count, 2) + 1
    lower_bound = min(
        settings.rate_limit_max_backoff_seconds,
        settings.rate_limit_initial_backoff_seconds * band,
    )
    upper_bound = min(
        settings.rate_limit_max_backoff_seconds,
        settings.rate_limit_initial_backoff_seconds * (band + 1),
    )
    return random.uniform(lower_bound, upper_bound)


async def _defer_sdk_rate_limit_retry(response: httpx2.Response) -> None:
    """Keep HTTP 429 retry timing in the application without changing other SDK retries."""
    if response.status_code == 429:
        response.headers["x-should-retry"] = "false"


async def _execute_openai_request(
    client: openai.AsyncOpenAI,
    task_cfg: config.LLMTaskConfig,
    request_kwargs: dict[str, object],
    *,
    is_openrouter: bool,
) -> object:
    started_at = time.monotonic()
    retry_count = 0
    http_client = getattr(client, "_client", None)
    if isinstance(http_client, httpx2.AsyncClient):
        response_hooks = http_client.event_hooks["response"]
        if _defer_sdk_rate_limit_retry not in response_hooks:
            response_hooks.append(_defer_sdk_rate_limit_retry)

    while True:
        try:
            async with _openai_limiter(task_cfg):
                await _wait_for_openai_cooldown(task_cfg, started_at)
                if is_openrouter:
                    return await client.chat.completions.create(**request_kwargs)
                return await client.responses.create(**request_kwargs)
        except openai.RateLimitError as exc:
            if not _is_retryable_rate_limit(exc):
                raise

            elapsed = time.monotonic() - started_at
            remaining = config.settings_openai_execution.rate_limit_max_wait_seconds - elapsed
            delay = _fallback_retry_delay(retry_count)
            provider_delay = _provider_retry_delay(exc)
            if provider_delay is not None:
                delay = max(delay, provider_delay)
            cooldowns = _OPENAI_COOLDOWNS.setdefault(asyncio.get_running_loop(), {})
            key = _openai_execution_key(task_cfg)
            cooldowns[key] = max(cooldowns.get(key, 0), time.monotonic() + delay)
            if remaining <= 0 or delay > remaining:
                raise LLMRateLimitError(
                    f"{_openai_provider_name(task_cfg.vendor)} model '{task_cfg.model}' "
                    f"remained rate limited for {elapsed:.1f} seconds."
                ) from exc

            retry_count += 1
            logging.warning(
                "_exec_prompt_openai_client('%s') - Rate limited by {%s - %s - %s}; "
                "retrying in %.2f seconds (retry %d).",
                task_cfg.task_name,
                task_cfg.vendor,
                task_cfg.tier,
                task_cfg.model,
                delay,
                retry_count,
            )
            await asyncio.sleep(delay)


async def _exec_prompt_openai_client(
    client: openai.AsyncOpenAI,
    task_cfg: config.LLMTaskConfig,
    prompt: str,
    *,
    system_prompt: str | None = None,
    is_openrouter: bool = False,
    country: str = "",
    response_json_schema: Mapping[str, object] | None = None,
    schema_name: str,
) -> LLMResponse:
    """
    Execute a prompt using OpenAI client and return the response.
    """
    model = task_cfg.model
    reasoning_effort = task_cfg.reasoning_effort
    if is_openrouter and reasoning_effort in {"XHigh", "Max"}:
        raise ValueError("XHigh and Max reasoning require native OpenAI/Azure Responses support.")
    use_web_search = task_cfg.use_web_search
    max_tool_calls = (
        task_cfg.max_tool_calls if task_cfg.max_tool_calls > 0 else _MAX_TOOL_CALLS_BY_REASONING[reasoning_effort]
    )
    search_context_size = task_cfg.web_search_context_size or _SEARCH_CONTEXT_SIZE_BY_REASONING[reasoning_effort]
    timer_start = time.perf_counter()
    logging.info(
        "_exec_prompt_openai_client('%s') - Using {%s - %s - %s} | Web search: %s | Search context: %s "
        "| Reasoning: %s | Max tool calls: %d | Prompt:",
        task_cfg.task_name,
        task_cfg.vendor,
        task_cfg.tier,
        task_cfg.model,
        task_cfg.use_web_search,
        search_context_size if use_web_search and not is_openrouter else None,
        task_cfg.reasoning_effort,
        max_tool_calls,
    )
    if system_prompt and _is_debug_mode():
        print(system_prompt)
    print(prompt if _is_debug_mode() else "<prompt omitted>")

    openai_json_schema = (
        _openai_compatible_json_schema(response_json_schema) if response_json_schema is not None else None
    )

    messages = [{"role": "user", "content": prompt}]
    if system_prompt:
        messages.insert(0, {"role": "system", "content": system_prompt})
    if is_openrouter:
        request_kwargs: dict[str, object] = {
            "model": model,
            "messages": messages,
        }
        extra_body: dict[str, object] = {}
        if use_web_search:
            extra_body["plugins"] = [{"id": "web"}]
        if reasoning_effort is not None:
            extra_body["reasoning"] = {"effort": reasoning_effort.lower()}
        if extra_body:
            request_kwargs["extra_body"] = extra_body
        if openai_json_schema is not None:
            request_kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": openai_json_schema,
                },
            }
    else:
        request_kwargs: dict[str, object] = {
            "model": model,
            "input": messages if system_prompt else prompt,
        }
        if use_web_search:
            request_kwargs["max_tool_calls"] = max_tool_calls
            request_kwargs["tools"] = [
                {
                    "type": "web_search",
                    "search_context_size": search_context_size,
                    "user_location": {
                        "type": "approximate",
                        "country": country,
                    }
                    if country
                    else None,
                }
            ]
        if reasoning_effort is not None:
            request_kwargs["reasoning"] = {"effort": reasoning_effort.lower()}
        if openai_json_schema is not None:
            request_kwargs["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "strict": True,
                    "schema": openai_json_schema,
                }
            }
    if task_cfg.request_timeout_seconds is not None:
        request_kwargs["timeout"] = task_cfg.request_timeout_seconds
    try:
        ai_resp = await _execute_openai_request(
            client,
            task_cfg,
            request_kwargs,
            is_openrouter=is_openrouter,
        )
    except openai.APIStatusError as exc:
        _log_openai_http_error_diagnostics(task_cfg, exc)
        raise

    timer_end = time.perf_counter()
    token_usage_input = 0
    token_usage_output = 0
    token_usage_thought = 0
    token_usage_tool = 0
    token_usage_cache = 0
    token_usage_total = 0
    completion = ""
    citation_urls: list[str] = []

    if is_openrouter:
        from openai.types.chat import ChatCompletion

        chat_resp: ChatCompletion = ai_resp
        is_error = (not chat_resp.choices) or (not chat_resp.choices[0].message)
        if chat_resp.choices and chat_resp.choices[0].message:
            completion = chat_resp.choices[0].message.content or ""
        if chat_resp.usage:
            token_usage_input = chat_resp.usage.prompt_tokens or 0
            token_usage_output = chat_resp.usage.completion_tokens or 0
            token_usage_thought = (
                chat_resp.usage.completion_tokens_details.reasoning_tokens or 0
                if chat_resp.usage.completion_tokens_details
                else 0
            )
            token_usage_cache = (
                chat_resp.usage.prompt_tokens_details.cached_tokens or 0 if chat_resp.usage.prompt_tokens_details else 0
            )
            token_usage_total = chat_resp.usage.total_tokens or 0
    else:
        from openai.types.responses import Response

        response_resp: Response = ai_resp
        is_error = str(response_resp.status).lower() != "completed"
        completion = response_resp.output_text or ""
        citation_urls = _extract_url_citations(response_resp)
        if response_resp.usage:
            token_usage_input = response_resp.usage.input_tokens or 0
            token_usage_output = response_resp.usage.output_tokens or 0
            token_usage_thought = (
                response_resp.usage.output_tokens_details.reasoning_tokens or 0
                if response_resp.usage.output_tokens_details
                else 0
            )
            token_usage_cache = (
                response_resp.usage.input_tokens_details.cached_tokens or 0
                if response_resp.usage.input_tokens_details
                else 0
            )
            token_usage_total = response_resp.usage.total_tokens or 0

    result = LLMResponse(
        is_error=is_error,
        completion=completion,
        time_taken_ms=int((timer_end - timer_start) * 1000),
        tokens_prompt=token_usage_input,
        tokens_completion=token_usage_output,
        tokens_thought=token_usage_thought,
        tokens_tool=token_usage_tool,
        tokens_cache=token_usage_cache,
        tokens_total=token_usage_total,
        citation_urls=citation_urls,
    )

    logging.info(
        "_exec_prompt_openai_client('%s') - Time taken: %d ms | Tokens used: {prompt: %d, completion: %d, thought: %d, tool: %d, cache: %d, total: %d} | Is error: %s | Response:",
        task_cfg.task_name,
        result.time_taken_ms,
        result.tokens_prompt,
        result.tokens_completion,
        result.tokens_thought,
        result.tokens_tool,
        result.tokens_cache,
        result.tokens_total,
        result.is_error,
    )
    if result.is_error:
        result.error_msg = result.completion or None
    _log_openai_response_diagnostics(task_cfg, ai_resp, is_error=result.is_error)
    print(result.completion if _is_debug_mode() else "<response omitted>")

    return result


async def _exec_prompt_gemini(
    task_cfg: config.LLMTaskConfig,
    prompt: str,
    *,
    system_prompt: str | None = None,
    response_json_schema: Mapping[str, object] | None = None,
) -> LLMResponse:
    """
    Execute a prompt using Google Gemini and return the response.
    """
    if task_cfg.reasoning_effort in {"XHigh", "Max"}:
        raise ValueError("XHigh and Max reasoning require native OpenAI/Azure Responses support.")
    timer_start = time.perf_counter()
    client = config.settings_llm_vendor.get_llm_client("GEMINI", task_cfg.tier)
    if client is None:
        raise OSError(f"Gemini client for tier '{task_cfg.tier}' is not configured.")
    logging.info(
        "_exec_prompt_gemini('%s') - Using {%s - %s - %s} | Web search: %s | Reasoning: %s | Prompt:",
        task_cfg.task_name,
        task_cfg.vendor,
        task_cfg.tier,
        task_cfg.model,
        task_cfg.use_web_search,
        task_cfg.reasoning_effort,
    )
    if system_prompt and _is_debug_mode():
        print(system_prompt)
    print(prompt if _is_debug_mode() else "<prompt omitted>")

    """Execute prompt using Google Gemini client with grounding (web search)."""
    from google.genai.types import GenerateContentConfig, GoogleSearch, ThinkingConfig, ThinkingLevel, Tool

    model = task_cfg.model
    config_kwargs: dict[str, object] = {}
    if system_prompt:
        config_kwargs["system_instruction"] = system_prompt
    if task_cfg.use_web_search:
        config_kwargs["tools"] = [Tool(google_search=GoogleSearch())]
    if task_cfg.reasoning_effort is not None:
        model_name = model.rsplit("/", maxsplit=1)[-1].lower()
        if model_name.startswith("gemini-2.5-"):
            max_budget = 32768 if model_name.startswith("gemini-2.5-pro") else 24576
            config_kwargs["thinking_config"] = ThinkingConfig(
                thinking_budget={
                    "low": 1024,
                    "medium": 8192,
                    "high": max_budget,
                }[task_cfg.reasoning_effort.lower()]
            )
        else:
            config_kwargs["thinking_config"] = ThinkingConfig(
                thinking_level={
                    "low": ThinkingLevel.LOW,
                    "medium": ThinkingLevel.MEDIUM,
                    "high": ThinkingLevel.HIGH,
                }[task_cfg.reasoning_effort.lower()]
            )
    if response_json_schema is not None:
        config_kwargs["response_mime_type"] = "application/json"
        config_kwargs["response_json_schema"] = dict(response_json_schema)
    gemini_cfg = GenerateContentConfig(**config_kwargs)

    ai_resp = await client.aio.models.generate_content(
        model=model,
        contents=prompt,
        config=gemini_cfg,
    )

    timer_end = time.perf_counter()
    token_usage_input = 0
    token_usage_output = 0
    token_usage_thought = 0
    token_usage_tool = 0
    token_usage_cache = 0
    token_usage_total = 0
    if ai_resp.usage_metadata:
        token_usage_input = ai_resp.usage_metadata.prompt_token_count or 0
        token_usage_output = ai_resp.usage_metadata.candidates_token_count or 0
        token_usage_thought = ai_resp.usage_metadata.thoughts_token_count or 0
        token_usage_tool = ai_resp.usage_metadata.tool_use_prompt_token_count or 0
        token_usage_cache = ai_resp.usage_metadata.cached_content_token_count or 0
        token_usage_total = ai_resp.usage_metadata.total_token_count or 0

    result = LLMResponse(
        completion=ai_resp.text or "",
        time_taken_ms=int((timer_end - timer_start) * 1000),
        tokens_prompt=token_usage_input,
        tokens_completion=token_usage_output,
        tokens_thought=token_usage_thought,
        tokens_tool=token_usage_tool,
        tokens_cache=token_usage_cache,
        tokens_total=token_usage_total,
        is_error=(
            (ai_resp.prompt_feedback is not None and ai_resp.prompt_feedback.block_reason is not None)
            or len(ai_resp.candidates or []) == 0
        ),
    )

    logging.info(
        "_exec_prompt_gemini('%s') - Time taken: %d ms | Tokens used: {prompt: %d, completion: %d, thought: %d, tool: %d, cache: %d, total: %d} | Is error: %s | Response:",
        task_cfg.task_name,
        result.time_taken_ms,
        result.tokens_prompt,
        result.tokens_completion,
        result.tokens_thought,
        result.tokens_tool,
        result.tokens_cache,
        result.tokens_total,
        result.is_error,
    )
    if result.is_error:
        result.error_msg = result.completion or None
    print(result.completion if _is_debug_mode() else "<response omitted>")

    return result

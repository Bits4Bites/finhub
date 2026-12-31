"""Configuration and native-provider boundary cases for explicit search context."""

import asyncio
import os

import pydantic
import pytest

from app import config
from app.services import ai_helper
from tests import test_services_ai_helper as helper_cases


@pytest.fixture(autouse=True)
def isolated_task_environment(monkeypatch):
    field_names = set(config.LLMTaskConfig.model_fields)
    for name in tuple(os.environ):
        if name.casefold() in field_names:
            monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("raw_context", "expected"),
    [
        (" LOW ", "low"),
        ("mEdium", "medium"),
        ("HIGH", "high"),
        ("", None),
        ("  ", None),
        (None, None),
    ],
)
def test_search_context_normalizes_isolated_configuration(raw_context, expected):
    task = config.LLMTaskConfig(web_search_context_size=raw_context, _env_file=None)

    assert task.web_search_context_size == expected


def test_search_context_rejects_an_unsupported_size():
    with pytest.raises(pydantic.ValidationError):
        config.LLMTaskConfig(web_search_context_size="unbounded", _env_file=None)


@pytest.mark.parametrize(
    ("context", "expected"),
    [("low", "low"), ("medium", "medium"), ("high", "high")],
)
def test_explicit_search_context_does_not_lower_high_reasoning(monkeypatch, context, expected):
    client = helper_cases._provider_client("responses")
    monkeypatch.setattr(config.LLMVendorSettings, "get_llm_client", lambda self, vendor, tier: client)
    task = config.LLMTaskConfig(
        task_name="offline-source-context",
        vendor="OPENAI",
        tier="offline",
        model="offline-model",
        reasoning_effort="High",
        use_web_search=True,
        max_tool_calls=12,
        web_search_context_size=context,
        _env_file=None,
    )

    result = asyncio.run(ai_helper.ai_exec_prompt(task, "Offline source question.", country="US"))

    request = client.responses.create.call_args.kwargs
    assert result.is_error is False
    assert request["tools"][0]["search_context_size"] == expected
    assert request["reasoning"] == {"effort": "high"}
    assert request["max_tool_calls"] == 12


@pytest.mark.parametrize("context", ["", "  ", None])
def test_blank_context_preserves_the_omitted_native_search_default(monkeypatch, context):
    client = helper_cases._provider_client("responses")
    monkeypatch.setattr(config.LLMVendorSettings, "get_llm_client", lambda self, vendor, tier: client)
    options = {
        "task_name": "offline-default-context",
        "vendor": "OPENAI",
        "tier": "offline",
        "model": "offline-model",
        "reasoning_effort": "High",
        "use_web_search": True,
        "max_tool_calls": 12,
        "_env_file": None,
    }

    async def invoke():
        for extra in ({}, {"web_search_context_size": context}):
            task = config.LLMTaskConfig(**options, **extra)
            await ai_helper.ai_exec_prompt(task, "Offline source question.", country="US")

    asyncio.run(invoke())

    requests = [call.kwargs for call in client.responses.create.call_args_list]
    assert requests[0]["tools"] == requests[1]["tools"]
    assert requests[0]["reasoning"] == requests[1]["reasoning"]

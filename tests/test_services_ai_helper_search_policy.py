"""Request-local source-verification policy must override configurable web tools."""

import asyncio
from unittest import mock

from app import config
from app.services import ai_helper
from tests import test_services_ai_helper as helper_cases


def test_disabling_web_search_is_request_local_and_does_not_replace_other_task_settings(monkeypatch):
    task = config.LLMTaskConfig(
        task_name="offline-check",
        vendor="OPENAI",
        tier="offline",
        model="offline-model",
        reasoning_effort="High",
        use_web_search=True,
        max_tool_calls=20,
        request_timeout_seconds=45,
        _env_file=None,
    )
    monkeypatch.setattr(config.settings_llm_task, "tasks", {"OFFLINE_CHECK": task})
    executor = mock.AsyncMock(return_value=ai_helper.LLMResponse(completion="{}"))
    monkeypatch.setattr(ai_helper, "ai_exec_prompt", executor)

    async def invoke():
        await ai_helper.ai_exec_task("OFFLINE_CHECK", "Captured evidence only.", allow_web_search=False)
        await ai_helper.ai_exec_task("OFFLINE_CHECK", "Normal configured request.")

    asyncio.run(invoke())

    checked, normal = [call.args[0] for call in executor.call_args_list]
    assert checked.use_web_search is False
    assert normal.use_web_search is task.use_web_search is True
    assert checked.model == normal.model == "offline-model"
    assert checked.reasoning_effort == "High"
    assert checked.request_timeout_seconds == 45


def test_no_web_policy_reaches_the_native_provider_request(monkeypatch):
    client = helper_cases._provider_client("responses")
    task = config.LLMTaskConfig(
        task_name="offline-check",
        vendor="OPENAI",
        tier="offline",
        model="offline-model",
        reasoning_effort="High",
        use_web_search=True,
        _env_file=None,
    )
    monkeypatch.setattr(config.settings_llm_task, "tasks", {"OFFLINE_CHECK": task})
    monkeypatch.setattr(config.LLMVendorSettings, "get_llm_client", lambda self, vendor, tier: client)

    result = asyncio.run(ai_helper.ai_exec_task("OFFLINE_CHECK", "Captured evidence only.", allow_web_search=False))

    request = client.responses.create.call_args.kwargs
    assert result.is_error is False
    assert not request.get("tools")
    assert task.use_web_search is True

"""Public HTTP-boundary cases for shared provider cooldowns and caller deadlines."""

import asyncio
import json
import types

import httpx2
import openai
import pytest

from app import config
from app.services import ai_helper


class _Clock:
    def __init__(self):
        self.elapsed = 0.0
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.delays = []

    def now(self):
        return self.elapsed

    async def sleep(self, delay):
        if delay > 0:
            self.delays.append(delay)
            self.waiting.set()
            await self.release.wait()
        else:
            await asyncio.sleep(0)


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(
        config,
        "settings_openai_execution",
        config.OpenAIExecutionSettings(
            max_concurrent_requests=2,
            rate_limit_max_wait_seconds=600,
            rate_limit_initial_backoff_seconds=10,
            rate_limit_max_backoff_seconds=40,
            _env_file=None,
        ),
    )

    async def run(
        first_vendor,
        second_vendor,
        *,
        other_model=False,
        caller_timeout=False,
        retry_headers=None,
        release_at=45,
    ):
        clock = _Clock()
        run.delays = clock.delays
        requests = []
        run.requests = requests
        monkeypatch.setattr(ai_helper, "time", types.SimpleNamespace(monotonic=clock.now, perf_counter=clock.now))
        monkeypatch.setattr(ai_helper, "asyncio", types.SimpleNamespace(**(vars(asyncio) | {"sleep": clock.sleep})))

        def respond(request):
            body = json.loads(request.content)
            model = body["model"]
            requests.append((model, clock.elapsed))
            if len(requests) == 1:
                return httpx2.Response(
                    429,
                    headers=retry_headers if retry_headers is not None else {"retry-after": "45"},
                    json={"error": {"message": "offline rate limit", "code": "rate_limit_exceeded"}},
                )
            return httpx2.Response(
                200,
                json={
                    "id": f"resp-{len(requests)}",
                    "object": "response",
                    "created_at": 0,
                    "model": model,
                    "status": "completed",
                    "output": [
                        {
                            "id": f"msg-{len(requests)}",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "offline response", "annotations": []}],
                        }
                    ],
                },
            )

        async with openai.AsyncOpenAI(
            api_key="offline-key",
            base_url="https://provider.invalid/v1",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        ) as client:
            monkeypatch.setattr(config.LLMVendorSettings, "get_llm_client", lambda self, vendor, tier: client)
            first_task = config.LLMTaskConfig(
                task_name="first",
                vendor=first_vendor,
                tier="offline",
                model="limited-model",
                _env_file=None,
            )
            second_task = config.LLMTaskConfig(
                task_name="second",
                vendor=second_vendor,
                tier="OFFLINE",
                model="other-model" if other_model else "limited-model",
                _env_file=None,
            )
            first = asyncio.create_task(ai_helper.ai_exec_prompt(first_task, "First offline request."))
            second = None
            try:
                await asyncio.wait_for(clock.waiting.wait(), timeout=2)
                clock.waiting.clear()
                second = asyncio.create_task(ai_helper.ai_exec_prompt(second_task, "Second offline request."))
                if caller_timeout:
                    with pytest.raises(TimeoutError):
                        await asyncio.wait_for(second, timeout=0.05)
                    assert requests == [("limited-model", 0)]
                elif other_model:
                    result = await asyncio.wait_for(second, timeout=2)
                    assert result.completion == "offline response"
                    assert requests == [("limited-model", 0), ("other-model", 0)]
                else:
                    await asyncio.wait_for(clock.waiting.wait(), timeout=2)
                    assert requests == [("limited-model", 0)]
                clock.elapsed = release_at
                clock.release.set()
                result = await asyncio.wait_for(first, timeout=2)
                assert result.completion == "offline response"
                if not caller_timeout:
                    result = await asyncio.wait_for(second, timeout=2)
                    assert result.completion == "offline response"
            finally:
                clock.release.set()
                tasks = [task for task in (first, second) if task is not None]
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        return requests

    return run


@pytest.mark.parametrize(
    ("first_vendor", "second_vendor"),
    [("OPENAI", "OPENAI"), ("Azure OpenAI", "AZURE_OPENAI")],
)
def test_a_successful_sibling_honors_the_shared_provider_minimum(provider, first_vendor, second_vendor):
    requests = asyncio.run(provider(first_vendor, second_vendor))

    assert len(requests) == 3
    assert all(when >= 45 for _, when in requests[1:])


def test_an_unrelated_model_does_not_inherit_the_shared_cooldown(provider):
    requests = asyncio.run(provider("OPENAI", "OPENAI", other_model=True))

    assert requests == [("limited-model", 0), ("other-model", 0), ("limited-model", 45)]


def test_a_shorter_caller_deadline_cancels_cooldown_waiting_without_a_request(provider):
    requests = asyncio.run(provider("OPENAI", "OPENAI", caller_timeout=True))

    assert requests == [("limited-model", 0), ("limited-model", 45)]


def test_expired_shared_recovery_does_not_allow_requests_after_the_elapsed_retry_budget(provider):
    with pytest.raises(ai_helper.LLMRateLimitError):
        asyncio.run(provider("OPENAI", "OPENAI", release_at=601))

    assert provider.requests == [("limited-model", 0)]


@pytest.mark.parametrize(
    "headers",
    [
        {"retry-after": "inf"},
        {"retry-after": "nan"},
        {"retry-after-ms": "inf"},
        {"x-ms-retry-after-ms": "inf"},
    ],
)
def test_nonfinite_provider_hints_do_not_poison_shared_recovery(provider, headers):
    requests = asyncio.run(provider("OPENAI", "OPENAI", retry_headers=headers, release_at=20))

    assert requests == [("limited-model", 0), ("limited-model", 20), ("limited-model", 20)]
    assert provider.delays
    assert all(10 <= delay <= 20 for delay in provider.delays)


def test_shared_cooldown_does_not_start_a_queued_request_after_its_retry_budget(monkeypatch):
    async def run():
        clock = _Clock()
        started = asyncio.Event()
        finish = asyncio.Event()
        requests = []
        monkeypatch.setattr(
            config,
            "settings_openai_execution",
            config.OpenAIExecutionSettings(
                max_concurrent_requests=1,
                rate_limit_max_wait_seconds=30,
                rate_limit_initial_backoff_seconds=10,
                rate_limit_max_backoff_seconds=40,
                _env_file=None,
            ),
        )
        monkeypatch.setattr(ai_helper, "time", types.SimpleNamespace(monotonic=clock.now, perf_counter=clock.now))
        monkeypatch.setattr(ai_helper, "asyncio", types.SimpleNamespace(**(vars(asyncio) | {"sleep": clock.sleep})))

        async def respond(request):
            requests.append(clock.elapsed)
            started.set()
            await finish.wait()
            clock.elapsed = 31
            return httpx2.Response(
                429,
                headers={"retry-after": "20"},
                json={"error": {"message": "offline rate limit", "code": "rate_limit_exceeded"}},
            )

        async with openai.AsyncOpenAI(
            api_key="offline-key",
            base_url="https://provider.invalid/v1",
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
        ) as client:
            monkeypatch.setattr(config.LLMVendorSettings, "get_llm_client", lambda self, vendor, tier: client)
            task = config.LLMTaskConfig(
                task_name="queued-budget",
                vendor="OPENAI",
                tier="offline",
                model="offline-model",
                _env_file=None,
            )
            first = asyncio.create_task(ai_helper.ai_exec_prompt(task, "First offline request."))
            await asyncio.wait_for(started.wait(), timeout=2)
            second = asyncio.create_task(ai_helper.ai_exec_prompt(task, "Queued offline request."))
            await asyncio.sleep(0)
            finish.set()
            results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), timeout=2)
        assert all(isinstance(result, ai_helper.LLMRateLimitError) for result in results)
        assert requests == [0]
        assert clock.delays == []

    asyncio.run(run())

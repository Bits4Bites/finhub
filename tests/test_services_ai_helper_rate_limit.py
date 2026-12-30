"""HTTP-boundary cases for the requested 429 waits and provider minimum delays."""

import asyncio
import collections
import datetime
import email.utils
import types

import httpx2
import openai
import pytest

from app import config
from app.services import ai_helper


class _Clock:
    def __init__(self):
        self.elapsed = 0.0
        self.sleeps = []
        self.request_times = []
        self.response_statuses = []
        self.actual_sleep = asyncio.sleep

    def now(self):
        return self.elapsed

    async def sleep(self, delay):
        if delay > 0:
            self.sleeps.append(delay)
            self.elapsed += delay
        await self.actual_sleep(0)


def _success_payload(request):
    if request.url.path.endswith("/chat/completions"):
        return {
            "id": "chat-offline",
            "object": "chat.completion",
            "created": 0,
            "model": "offline-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "offline response"},
                    "finish_reason": "stop",
                }
            ],
        }
    return {
        "id": "resp-offline",
        "object": "response",
        "created_at": 0,
        "model": "offline-model",
        "status": "completed",
        "output": [
            {
                "id": "msg-offline",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "offline response", "annotations": []}],
            }
        ],
    }


@pytest.fixture
def provider(monkeypatch):
    clock = _Clock()
    wall_time = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    monkeypatch.setattr(ai_helper, "time", types.SimpleNamespace(monotonic=clock.now, perf_counter=clock.now))
    monkeypatch.setattr(
        ai_helper,
        "datetime",
        types.SimpleNamespace(now=lambda tz: wall_time + datetime.timedelta(seconds=clock.elapsed)),
    )
    monkeypatch.setattr(ai_helper, "asyncio", types.SimpleNamespace(**(vars(asyncio) | {"sleep": clock.sleep})))

    def run(
        steps,
        *,
        vendor="OPENAI",
        max_wait=600,
        processing_seconds=0,
        calls=1,
        initial_backoff=10,
        max_backoff=40,
    ):
        responses = collections.deque(steps)
        settings = config.OpenAIExecutionSettings(
            max_concurrent_requests=2,
            rate_limit_max_wait_seconds=max_wait,
            rate_limit_initial_backoff_seconds=initial_backoff,
            rate_limit_max_backoff_seconds=max_backoff,
            _env_file=None,
        )
        monkeypatch.setattr(config, "settings_openai_execution", settings)

        def respond(request):
            clock.request_times.append(clock.elapsed)
            clock.elapsed += processing_seconds
            status, headers = responses.popleft()
            if status == "read-timeout":
                raise httpx2.ReadTimeout("offline request timed out", request=request)
            if headers == "http-date":
                retry_at = wall_time + datetime.timedelta(seconds=clock.elapsed + 80)
                headers = {"retry-after": email.utils.format_datetime(retry_at, usegmt=True)}
            if status == 200:
                body = _success_payload(request)
            else:
                body = {
                    "error": {
                        "message": "offline provider failure",
                        "type": "rate_limit_error" if status == 429 else "server_error",
                        "code": headers.get("test-error-code", "rate_limit_exceeded"),
                    }
                }
            return httpx2.Response(status, headers=headers, json=body)

        async def observe(response):
            clock.response_statuses.append(response.status_code)

        async def invoke():
            async with openai.AsyncOpenAI(
                api_key="offline-key",
                base_url="https://provider.invalid/v1",
                http_client=httpx2.AsyncClient(
                    transport=httpx2.MockTransport(respond),
                    event_hooks={"response": [observe]},
                ),
            ) as client:
                monkeypatch.setattr(
                    config.LLMVendorSettings,
                    "get_llm_client",
                    lambda self, vendor, tier: client,
                )
                task = config.LLMTaskConfig(
                    task_name="retry-policy",
                    vendor=vendor,
                    tier="offline",
                    model="offline-model",
                    _env_file=None,
                )
                results = [await ai_helper.ai_exec_prompt(task, "Offline retry timing.") for _ in range(calls)]
                return results[-1]

        return asyncio.run(invoke())

    run.clock = clock
    return run


@pytest.mark.parametrize("vendor", ["OPENAI", "AZURE_OPENAI", "OPENROUTER"])
def test_every_429_retry_uses_the_requested_wait_band(provider, vendor):
    headers = {"retry-after": "0", "x-should-retry": "true"}
    result = provider([(429, headers)] * 5 + [(200, {})], vendor=vendor)

    assert result.completion == "offline response"
    intervals = [
        later - earlier for earlier, later in zip(provider.clock.request_times, provider.clock.request_times[1:])
    ]
    assert len(intervals) == 5
    assert 10 <= intervals[0] <= 20
    assert 20 <= intervals[1] <= 30
    assert all(30 <= delay <= 40 for delay in intervals[2:])
    assert provider.clock.response_statuses == [429] * 5 + [200]


@pytest.mark.parametrize(
    ("headers", "minimum", "maximum"),
    [
        ({}, 10, 20),
        ({"retry-after": "0"}, 10, 20),
        ({"retry-after": "5"}, 10, 20),
        ({"retry-after": "65"}, 65, 65),
        ({"retry-after-ms": "45000"}, 45, 45),
        ({"x-ms-retry-after-ms": "50000"}, 50, 50),
        ({"retry-after-ms": "5000", "x-ms-retry-after-ms": "45000", "retry-after": "75"}, 75, 75),
        ({"retry-after": "invalid", "retry-after-ms": "invalid"}, 10, 20),
        ("http-date", 80, 80),
    ],
)
def test_retry_delay_honors_the_longest_valid_provider_minimum(provider, headers, minimum, maximum):
    result = provider([(429, headers), (200, {})])

    assert result.is_error is False
    assert len(provider.clock.sleeps) == 1
    assert minimum <= provider.clock.sleeps[0] <= maximum


def test_retry_wait_must_fit_the_remaining_elapsed_budget(provider):
    with pytest.raises(ai_helper.LLMRateLimitError):
        provider(
            [(429, {"retry-after": "35"})] * 2,
            max_wait=60,
            processing_seconds=10,
        )

    assert provider.clock.request_times == [0, 45]
    assert provider.clock.sleeps == [35]
    assert provider.clock.elapsed == 55


def test_provider_minimum_larger_than_the_budget_is_not_shortened(provider):
    with pytest.raises(ai_helper.LLMRateLimitError):
        provider([(429, {"retry-after": "70"})], max_wait=60)

    assert provider.clock.request_times == [0]
    assert provider.clock.sleeps == []


@pytest.mark.parametrize("failure", [500, "read-timeout"])
def test_other_sdk_retry_handling_is_preserved(provider, failure):
    result = provider([(failure, {})] * 2 + [(200, {})])

    assert result.completion == "offline response"
    assert len(provider.clock.request_times) == 3
    assert provider.clock.sleeps == []


@pytest.mark.parametrize("code", ["insufficient_quota", "quota_exceeded", "billing_hard_limit_reached"])
def test_non_retryable_quota_errors_are_propagated_without_another_http_attempt(provider, code):
    with pytest.raises(openai.RateLimitError):
        provider([(429, {"test-error-code": code})])

    assert provider.clock.request_times == [0]
    assert provider.clock.sleeps == []


def test_retry_bands_restart_for_each_logical_request(provider):
    result = provider([(429, {}), (200, {})] * 2, calls=2)

    assert result.completion == "offline response"
    assert len(provider.clock.sleeps) == 2
    assert all(10 <= delay <= 20 for delay in provider.clock.sleeps)


def test_retry_bands_respect_explicit_execution_settings(provider):
    provider([(429, {})] * 4 + [(200, {})], initial_backoff=2, max_backoff=8)

    assert len(provider.clock.sleeps) == 4
    assert 2 <= provider.clock.sleeps[0] <= 4
    assert 4 <= provider.clock.sleeps[1] <= 6
    assert all(6 <= delay <= 8 for delay in provider.clock.sleeps[2:])


def test_non_429_retries_do_not_advance_the_rate_limit_band(provider):
    result = provider([(429, {}), (500, {}), (429, {}), (200, {})])

    assert result.completion == "offline response"
    assert len(provider.clock.request_times) == 4
    assert len(provider.clock.sleeps) == 2
    assert 10 <= provider.clock.sleeps[0] <= 20
    assert 20 <= provider.clock.sleeps[1] <= 30

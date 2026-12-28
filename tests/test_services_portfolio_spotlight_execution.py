"""Cases for documented higher-effort and timeout configuration."""

import pydantic
import pytest

from app import config


@pytest.mark.parametrize(("raw", "expected"), [(" xHIGH ", "XHigh"), (" MAX ", "Max")])
def test_native_reasoning_configuration_accepts_documented_higher_efforts(raw, expected):
    task = config.LLMTaskConfig(reasoning_effort=raw, _env_file=None)
    assert task.reasoning_effort == expected


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf")])
def test_task_timeout_requires_a_finite_positive_value(timeout):
    with pytest.raises(pydantic.ValidationError):
        config.LLMTaskConfig(request_timeout_seconds=timeout, _env_file=None)

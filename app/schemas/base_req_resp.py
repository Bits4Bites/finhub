from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

ResponseDataT = TypeVar("ResponseDataT")


class BaseRequest(BaseModel):
    """Base request contract for API payloads."""

    model_config = {"arbitrary_types_allowed": True}


class BaseResponse(BaseModel, Generic[ResponseDataT]):  # noqa: UP046
    """Generic API response envelope shared by synchronous endpoints.

    Unavailable ``data`` and ``extra`` fields may be omitted.
    """

    status: int = Field(description="Application status code for the response.")
    message: str = Field(description="Human-readable response summary.")
    data: ResponseDataT | None = Field(
        default=None,
        description="Optional endpoint result payload; may be omitted when unavailable.",
    )
    extra: Any | None = Field(
        default=None,
        description="Optional endpoint-specific metadata; may be omitted when unavailable.",
    )
    model_config = {"arbitrary_types_allowed": True}

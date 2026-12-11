from __future__ import annotations

import time
from http.client import INTERNAL_SERVER_ERROR
from typing import Any, Literal, Self

from playwright.sync_api import Cookie
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

from src import consts

MS_PER_SECOND = 1000


class LinkRequest(BaseModel):
    model_config = {"populate_by_name": True}

    cmd: Literal["request.get", "request.post"] = "request.get"
    url: str = Field(pattern=r"^https?://")
    post_data: str | None = Field(default=None, alias="postData", description="URL-encoded form body for request.post.")
    max_timeout: int = Field(
        default=60,
        alias="maxTimeout",
        gt=0,
        description=(
            "Maximum timeout for resolving the anti-bot challenge. Values below 1000 "
            "are treated as seconds; values of 1000 or more as milliseconds, matching "
            "FlareSolverr's maxTimeout parameter."
        ),
    )
    block_media: bool = Field(
        default=consts.BLOCK_MEDIA,
        alias="blockMedia",
        description="Block image, media, and font resources from loading.",
    )
    wait_for: str | None = Field(
        default=None,
        max_length=8192,
        description=(
            "JS predicate awaited in the solved page before evaluate runs. "
            "Defaults to the Cloudflare Turnstile contract (pass as soon as the widget "
            "token exists, or immediately when the page has no widget) when evaluate is set."
        ),
    )
    evaluate: str | None = Field(
        default=None,
        max_length=65536,
        description=(
            "Optional JS run once in the solved page; its result goes to solution.evaluated. "
            "Receives one object: {turnstile: token|null, args: [...]}."
        ),
    )
    args: list[Any] = Field(
        default=[],
        description="Positional arguments for evaluate, inside the {turnstile, args} envelope.",
    )
    return_only_cookies: bool = Field(
        default=consts.RETURN_ONLY_COOKIES,
        alias="returnOnlyCookies",
        description="Return only cookies, skip the page HTML content in the response.",
    )

    @field_validator("max_timeout")
    @classmethod
    def normalize_max_timeout(cls, value: int) -> int:
        """Normalize FlareSolverr-style millisecond values to seconds."""
        if value >= MS_PER_SECOND:
            return value // MS_PER_SECOND
        return value

    @model_validator(mode="after")
    def check_form(self) -> Self:
        """Reject a form body that a GET would silently discard."""
        if self.cmd == "request.get" and self.post_data:
            message = "postData is only valid with request.post"
            raise ValueError(message)
        return self


class HealthcheckResponse(BaseModel):
    model_config = {"alias_generator": to_camel, "populate_by_name": True}
    msg: str = "Byparr is working!"
    version: str = consts.VERSION
    user_agent: str


class Solution(BaseModel):
    model_config = {"alias_generator": to_camel, "populate_by_name": True}
    url: str
    status: int
    cookies: list[Cookie] = []
    user_agent: str = ""
    headers: dict[str, Any] = {}
    response: str = ""
    content_type: str = Field(default="text/html", alias="contentType")
    evaluated: Any | None = None


class LinkResponse(BaseModel):
    model_config = {"alias_generator": to_camel, "populate_by_name": True}
    status: str = "ok"
    message: str
    solution: Solution
    start_timestamp: int
    end_timestamp: int = Field(default_factory=lambda: int(time.time() * 1000))
    version: str = consts.VERSION

    @classmethod
    def invalid(cls, url: str) -> LinkResponse:
        """
        Return an invalid LinkResponse with default error values.

        This method is used to generate a response indicating an invalid request.
        """
        return cls(
            status="error",
            message="Invalid request",
            solution=Solution(url=url, status=INTERNAL_SERVER_ERROR),
            start_timestamp=int(time.time() * 1000),
        )

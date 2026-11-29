"""HTTP helpers shared by the client and the credentials."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import aiohttp

from .constants import AUTH0_TOKEN_URL
from .exceptions import CalmAPIError, CalmAuthError, CalmConnectionError, CalmRateLimitError
from .logging import logger

if TYPE_CHECKING:
    from collections.abc import Mapping


def retry_after(headers: Mapping[str, str]) -> float | None:
    """Return the ``Retry-After`` wait in seconds, or None when absent or not a number."""
    try:
        return max(0.0, float(headers["Retry-After"]))
    except (KeyError, ValueError):
        return None


async def request_token(
    session: aiohttp.ClientSession,
    payload: Mapping[str, str],
    *,
    operation: str,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """Exchange credentials with Auth0, keeping outages distinct from rejections.

    Args:
        session: The aiohttp session to send the request with.
        payload: The JSON body for Auth0's token endpoint.
        operation: What is being attempted, to start error messages with.
        user_agent: A User-Agent for this request; None keeps the session's own.

    Returns:
        The JSON object Auth0 answered with.

    Raises:
        CalmAuthError: On HTTP 400, 401 or 403.
        CalmRateLimitError: On HTTP 429.
        CalmAPIError: On any other status but 200.
        CalmConnectionError: When Auth0 cannot be reached or answers 200 without a JSON object.
    """
    headers = {"Content-Type": "application/json"}
    if user_agent is not None:
        headers["User-Agent"] = user_agent

    logger.debug("http_request", method="POST", url=AUTH0_TOKEN_URL)
    try:
        async with session.post(AUTH0_TOKEN_URL, json=payload, headers=headers) as response:
            status = response.status
            text = await response.text()
            wait = retry_after(response.headers)
    except (aiohttp.ClientError, TimeoutError) as e:
        raise CalmConnectionError(f"Network error during {operation}: {e}") from e
    logger.debug("http_response", method="POST", url=AUTH0_TOKEN_URL, status=status)

    if status == 429:
        raise CalmRateLimitError(f"{operation} rate limited: HTTP {status}", retry_after=wait)

    try:
        data = json.loads(text)
    except ValueError:
        data = None

    if status == 200:
        if isinstance(data, dict):
            return data
        raise CalmConnectionError(f"Invalid JSON during {operation}", status=status)
    if status in (400, 401, 403):
        detail = data.get("error_description", data.get("error")) if isinstance(data, dict) else None
        raise CalmAuthError(f"{operation} failed: {detail or f'HTTP {status}'}")
    raise CalmAPIError(f"{operation} failed: HTTP {status}", status=status)

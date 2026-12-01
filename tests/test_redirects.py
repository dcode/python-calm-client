"""Redirect handling, against real local servers so aiohttp's own behaviour is in play."""

from __future__ import annotations

from typing import TYPE_CHECKING

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

from calm_client import CalmClient, CalmConnectionError, Credentials

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.asyncio

SECRETS = ("Authorization", "Cookie", "x-session-token", "x-device-id", "x-calm-platform")


class Origin:
    """A local server that redirects ``/start`` and records every request it receives."""

    def __init__(self) -> None:
        """Start with a bare 302 and no ``Location``."""
        self.status = 302
        self.location: str | None = None
        self.requests: list[tuple[web.Request, bytes]] = []
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self._handle)
        self.server = TestServer(app)

    async def _handle(self, request: web.Request) -> web.Response:
        self.requests.append((request, await request.read()))
        if request.path == "/start":
            headers = {} if self.location is None else {"Location": self.location}
            return web.json_response({"from": "start"}, status=self.status, headers=headers)
        return web.json_response({"from": request.path})

    def url(self, path: str) -> str:
        return str(self.server.make_url(path))


@pytest_asyncio.fixture
async def origins() -> AsyncIterator[tuple[Origin, Origin]]:
    """Two servers on different ports, so two different origins."""
    first, second = Origin(), Origin()
    await first.server.start_server()
    await second.server.start_server()
    yield first, second
    await first.server.close()
    await second.server.close()


def _client(origin: Origin, session: aiohttp.ClientSession | None = None) -> CalmClient:
    credentials = Credentials(token="jwt", session_token="session", device_id="device")
    client = CalmClient(credentials, session=session, user_agent="test-agent")
    client.BASE_URL = origin.url("").rstrip("/")
    return client


async def test_cross_origin_redirect_drops_credentials(origins: tuple[Origin, Origin]) -> None:
    first, second = origins
    first.location = second.url("/final")
    async with _client(first) as client:
        data = await client._request(
            "GET", "start", headers={"Authorization": "Bearer jwt", "X-Extra": "1"}, cookies={"c": "1"}
        )

    assert data == {"from": "/final"}
    sent = first.requests[0][0].headers
    assert all(name in sent for name in SECRETS)
    received = second.requests[0][0].headers
    assert not any(name in received for name in (*SECRETS, "X-Extra"))
    assert received["User-Agent"] == "test-agent"


async def test_same_origin_redirect_keeps_headers(origins: tuple[Origin, Origin]) -> None:
    first, _ = origins
    first.location = "/final?page=2"
    async with _client(first) as client:
        data = await client._request("GET", "start", params={"q": "rain"})

    assert data == {"from": "/final"}
    redirected = first.requests[1][0]
    assert redirected.headers["x-session-token"] == "session"
    assert redirected.headers["Cookie"] == "calm-user-token=session"
    assert dict(redirected.query) == {"page": "2"}


async def test_credentials_stay_dropped_after_redirecting_back(origins: tuple[Origin, Origin]) -> None:
    first, second = origins
    first.location = second.url("/start")
    second.location = first.url("/final")
    async with _client(first) as client:
        await client._request("GET", "start")

    assert "x-session-token" not in first.requests[1][0].headers


async def test_cross_origin_redirect_blanks_session_default_credentials(origins: tuple[Origin, Origin]) -> None:
    first, second = origins
    first.location = second.url("/final")
    async with aiohttp.ClientSession(headers={"Authorization": "Bearer app"}) as session:
        await _client(first, session)._request("GET", "start")

    assert second.requests[0][0].headers["Authorization"] == ""


@pytest.mark.parametrize(
    ("status", "method", "expected_method", "expected_body"),
    [
        (301, "POST", "GET", b""),
        (302, "POST", "GET", b""),
        (303, "DELETE", "GET", b""),
        (302, "DELETE", "DELETE", b'{"id": "1"}'),
        (307, "POST", "POST", b'{"id": "1"}'),
        (308, "POST", "POST", b'{"id": "1"}'),
    ],
)
async def test_redirect_method_and_body(
    origins: tuple[Origin, Origin], status: int, method: str, expected_method: str, expected_body: bytes
) -> None:
    first, _ = origins
    first.status = status
    first.location = "/final"
    async with _client(first) as client:
        await client._request(method, "start", json={"id": "1"})

    request, body = first.requests[1]
    assert (request.method, body) == (expected_method, expected_body)


async def test_redirect_without_location_is_the_final_response(origins: tuple[Origin, Origin]) -> None:
    first, _ = origins
    async with _client(first) as client:
        assert await client._request("GET", "start") == {"from": "start"}


@pytest.mark.parametrize("location", ["/start", "http://[invalid", "mailto:someone@example.com"])
async def test_unusable_redirects_raise_connection_error(origins: tuple[Origin, Origin], location: str) -> None:
    first, _ = origins
    first.location = location
    async with _client(first) as client:
        with pytest.raises(CalmConnectionError):
            await client._request("GET", "start")

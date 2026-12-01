"""Tests for library logging: silent by default, routed through stdlib, never leaks credentials."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import pytest

from calm_client import CalmAPIError, CalmClient
from calm_client.logging import REDACTED, redact_sensitive

if TYPE_CHECKING:
    from tests.conftest import HttpMock


def test_redacts_headers_and_body_fields() -> None:
    event = {
        "event": "http_request",
        "headers": {"Cookie": "calm-user-token=secret", "x-session-token": "s", "x-calm-platform": "web"},
        "body": {"username": "me@example.com", "password": "pw", "nested": {"refresh_token": "r"}},
    }
    assert redact_sensitive(None, "debug", event) == {
        "event": "http_request",
        "headers": {"Cookie": REDACTED, "x-session-token": REDACTED, "x-calm-platform": "web"},
        "body": {"username": "me@example.com", "password": REDACTED, "nested": {"refresh_token": REDACTED}},
    }


def test_redacts_raw_json_bodies_with_tokens() -> None:
    event = {"event": "http_response", "body": '{"token": "abc", "user": {}}'}
    assert redact_sensitive(None, "debug", event)["body"] == REDACTED
    harmless = {"event": "http_response", "body": '{"feed": {"id": "sleep"}}'}
    assert redact_sensitive(None, "debug", harmless)["body"] == '{"feed": {"id": "sleep"}}'


@pytest.mark.asyncio
async def test_library_logs_via_stdlib_without_secrets(
    http_mock: HttpMock, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    http_mock.post("https://oneid.calm.com/oauth/token", status=403, payload={"error": "denied"})
    caplog.set_level(logging.DEBUG, logger="calm_client")

    async with CalmClient("secret-token") as client:
        with pytest.raises(Exception, match="login failed"):
            await client.login("me@example.com", "hunter2")

    records = [r for r in caplog.records if r.name == "calm_client"]
    assert records, "expected calm_client log records through the stdlib logger"
    text = "\n".join(r.getMessage() for r in records)
    assert "hunter2" not in text
    assert "secret-token" not in text
    # nothing is printed by the library itself
    assert capsys.readouterr().out == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 503])
async def test_api_response_bodies_stay_out_of_logs(
    http_mock: HttpMock, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    stream_url = "https://example.com/signed-audio.mp4"
    http_mock.get(
        "https://www.calm.com/webapi/authproxy/packs/feeds/sleep",
        status=status,
        payload={"feed": {}, "assets": [{"url": stream_url}]},
    )
    caplog.set_level(logging.DEBUG, logger="calm_client")

    async with CalmClient("token") as client:
        if status == 200:
            await client.get_feed("sleep")
        else:
            with pytest.raises(CalmAPIError, match="503"):
                await client.get_feed("sleep")

    records = [record.getMessage() for record in caplog.records if record.name == "calm_client"]
    assert any("http_response" in message for message in records)
    assert all(stream_url not in message for message in records)


@pytest.fixture
def restore_logging(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """Run in a temp dir (configure_logging writes app.log there) and undo global logging config."""
    import structlog

    monkeypatch.chdir(tmp_path)
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield tmp_path
    for handler in root.handlers:
        handler.close()
    root.handlers, root.level = handlers, level
    structlog.reset_defaults()


def test_redacts_lists_of_payloads() -> None:
    event = {"event": "x", "body": [{"password": "pw"}, {"ok": 1}]}
    assert redact_sensitive(None, "debug", event)["body"] == [{"password": REDACTED}, {"ok": 1}]


def test_configure_logging_writes_redacted_json_log(restore_logging: Any) -> None:
    from calm_client.logging import configure_logging, logger

    configure_logging(level=logging.INFO)
    logger.info("http_request", headers={"Cookie": "calm-user-token=secret"}, body={"password": "pw"})
    for handler in logging.getLogger().handlers:
        handler.flush()

    log_text = (restore_logging / "app.log").read_text()
    assert "http_request" in log_text
    assert "secret" not in log_text
    assert '"pw"' not in log_text


def test_library_logger_needs_no_structlog(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    import sys

    from calm_client.logging import _resolve_logger, _stdlib_logger, logger

    # a None entry makes `import structlog` fail, as on an install without the cli extra
    monkeypatch.setitem(sys.modules, "structlog", None)
    assert _resolve_logger() is _stdlib_logger
    caplog.set_level(logging.DEBUG, logger="calm_client")
    logger.debug("http_request", method="GET", headers={"Cookie": "calm-user-token=secret"})
    logger.info("get_feed", category="sleep")
    logger.warning("odd")
    logger.error("bad", status=500)

    messages = [r.getMessage() for r in caplog.records if r.name == "calm_client"]
    assert messages == [
        f"event='http_request' method='GET' headers={{'Cookie': '{REDACTED}'}}",
        "event='get_feed' category='sleep'",
        "event='odd'",
        "event='bad' status=500",
    ]


def test_library_logger_skips_disabled_levels(caplog: pytest.LogCaptureFixture) -> None:
    from calm_client.logging import _stdlib_logger

    caplog.set_level(logging.WARNING, logger="calm_client")
    _stdlib_logger.debug("quiet", value=object())
    _stdlib_logger.error("loud", exc_info=False)
    assert [r.getMessage() for r in caplog.records if r.name == "calm_client"] == ["event='loud'"]

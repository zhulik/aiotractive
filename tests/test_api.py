"""Tests for the API client."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterator
from email.utils import formatdate
from http import HTTPStatus
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from aiohttp.client_exceptions import ClientResponseError
from aiointercept import aiointercept
from yarl import URL

from aiotractive import Tractive
from aiotractive.api import API, TokenBucket
from aiotractive.exceptions import (
    BadRequestError,
    ForbiddenError,
    NotFoundError,
    TractiveError,
    UnauthorizedError,
)

API_URL = str(API.API_URL)
APS_API_URL = str(API.APS_API_URL)


@pytest.fixture
def fake_time() -> Iterator[tuple[list[float], AsyncMock]]:
    """Patch monotonic time and asyncio.sleep; sleeping advances the clock."""
    now = [1000.0]
    real_sleep = asyncio.sleep

    async def advance(delay: float) -> None:
        now[0] += delay
        # Yield so a loop that only sleeps cannot block the event loop forever.
        await real_sleep(0)

    with (
        patch(
            "aiotractive.api.time",
            MagicMock(monotonic=lambda: now[0], time=time.time),
        ),
        patch("aiotractive.api.asyncio.sleep", AsyncMock(side_effect=advance)) as sleep,
    ):
        yield now, sleep


def mock_auth(mock: aiointercept, auth_response: dict[str, Any]) -> None:
    """Add authentication endpoint mock to aiointercept."""
    mock.post(f"{API_URL}auth/token", payload=auth_response)


async def test_auth_success(
    auth_response: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Test successful authentication returns user_id and access_token."""
    async with aiointercept(mock_external_urls=True) as mock:
        mock_auth(mock, auth_response)

        async with Tractive("test@example.com", "password") as client:
            with caplog.at_level(logging.DEBUG, logger="aiotractive.api"):
                creds = await client._api.authenticate()

    assert creds is not None

    assert creds["user_id"] == "test_user_123"
    assert creds["access_token"] == "test_access_token_xyz"  # noqa: S105
    assert "test_access_token_xyz" not in caplog.text


@pytest.mark.parametrize(
    ("kwargs", "logged"),
    [
        ({"payload": {"pet": "rex"}}, ["Response {url}: {{'pet': 'rex'}}"]),
        ({"body": b"secret-bytes", "content_type": "application/octet-stream"}, []),
    ],
)
async def test_request_logs_response_body(
    auth_response: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    kwargs: dict[str, Any],
    logged: list[str],
) -> None:
    """Test that request() logs JSON bodies and nothing of other bodies."""
    uri = f"user/{auth_response['user_id']}/trackers"
    url = f"{API_URL}{uri}"
    async with aiointercept(mock_external_urls=True) as mock:
        mock_auth(mock, auth_response)
        mock.get(url, **kwargs)

        api = API("test@example.com", "password")
        with caplog.at_level(logging.DEBUG, logger="aiotractive.api"):
            await api.request(uri)
        await api.close()

    responses = [m for m in caplog.messages if m.startswith(f"Response {url}")]
    assert responses == [m.format(url=url) for m in logged]
    assert "test_access_token_xyz" not in caplog.text


@pytest.mark.usefixtures("fake_time")
async def test_request_retries_429_and_preserves_client_error_cause(
    auth_response: dict[str, Any],
) -> None:
    """Test that request() preserves ClientResponseError as TractiveError.__cause__."""
    async with aiointercept(mock_external_urls=True) as mock:
        mock_auth(mock, auth_response)
        url = f"{API_URL}user/{auth_response['user_id']}/trackers"
        mock.get(url, status=HTTPStatus.TOO_MANY_REQUESTS, repeat=True)

        api = API(
            "test@example.com",
            "password",
            retry_count=2,
            retry_delay=lambda _attempt: 0,
        )
        with pytest.raises(TractiveError) as exc_info:
            await api.request(f"user/{auth_response['user_id']}/trackers")

        await api.close()

    cause = exc_info.value.__cause__
    assert isinstance(cause, ClientResponseError)
    assert cause.status == HTTPStatus.TOO_MANY_REQUESTS


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (HTTPStatus.UNAUTHORIZED, UnauthorizedError),
        (HTTPStatus.FORBIDDEN, ForbiddenError),
        (HTTPStatus.NOT_FOUND, NotFoundError),
        (HTTPStatus.BAD_REQUEST, BadRequestError),
        (HTTPStatus.INTERNAL_SERVER_ERROR, TractiveError),
    ],
)
async def test_request_maps_http_status_to_exception(
    auth_response: dict[str, Any], status: HTTPStatus, expected: type[TractiveError]
) -> None:
    """Test that request() maps HTTP error statuses to the library exceptions."""
    async with aiointercept(mock_external_urls=True) as mock:
        mock_auth(mock, auth_response)
        uri = f"user/{auth_response['user_id']}/trackers"
        mock.get(f"{API_URL}{uri}", status=status)

        api = API("test@example.com", "password")
        with pytest.raises(expected) as exc_info:
            await api.request(uri)
        await api.close()

    assert type(exc_info.value) is expected
    cause = exc_info.value.__cause__
    assert isinstance(cause, ClientResponseError)
    assert cause.status == status


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (HTTPStatus.FORBIDDEN, UnauthorizedError),
        (HTTPStatus.UNAUTHORIZED, UnauthorizedError),
        (HTTPStatus.INTERNAL_SERVER_ERROR, TractiveError),
    ],
)
async def test_authenticate_maps_http_status_to_exception(
    status: HTTPStatus, expected: type[TractiveError]
) -> None:
    """Test authenticate() and request() map HTTP error statuses, caching nothing."""
    async with aiointercept(mock_external_urls=True) as mock:
        mock.post(f"{API_URL}auth/token", status=status, repeat=True)

        api = API("test@example.com", "password")
        with pytest.raises(expected) as exc_info:
            await api.authenticate()
        with pytest.raises(expected):
            await api.request("user/x/trackers")
        await api.close()

    assert type(exc_info.value) is expected
    cause = exc_info.value.__cause__
    assert isinstance(cause, ClientResponseError)
    assert cause.status == status
    assert api._user_credentials is None
    assert api._auth_headers is None


@pytest.mark.parametrize(
    ("headers", "fallback", "expected"),
    [
        ({"Retry-After": "5"}, 7.0, 5.0),
        ({"Retry-After": "0"}, 7.0, 0.0),
        ({"Retry-After": "120"}, 7.0, 60.0),
        ({"Retry-After": "soon"}, 7.0, 7.0),
        ({"Retry-After": "-3"}, 7.0, 7.0),
        ({}, 7.0, 7.0),
        ({}, 100.0, 60.0),
    ],
)
async def test_request_429_retry_delay(
    fake_time: tuple[list[float], AsyncMock],
    auth_response: dict[str, Any],
    headers: dict[str, str],
    fallback: float,
    expected: float,
) -> None:
    """Test the retry delay honours Retry-After, else retry_delay, capped at 60 s."""
    _, sleep = fake_time
    uri = f"user/{auth_response['user_id']}/trackers"
    async with aiointercept(mock_external_urls=True) as mock:
        mock_auth(mock, auth_response)
        mock.get(f"{API_URL}{uri}", status=429, headers=headers)
        mock.get(f"{API_URL}{uri}", payload={"ok": True})

        api = API(
            "test@example.com",
            "password",
            retry_delay=lambda _attempt: fallback,
            rate_limit_burst=0,
        )
        assert await api.request(uri) == {"ok": True}
        assert sleep.await_args_list == [call(expected)]
        await api.close()


@pytest.mark.parametrize("usegmt", [True, False])
async def test_request_429_retry_after_http_date(
    fake_time: tuple[list[float], AsyncMock],
    auth_response: dict[str, Any],
    usegmt: bool,
) -> None:
    """Test Retry-After given as an HTTP date, with and without a timezone."""
    _, sleep = fake_time
    uri = f"user/{auth_response['user_id']}/trackers"
    async with aiointercept(mock_external_urls=True) as mock:
        mock_auth(mock, auth_response)
        retry_after = formatdate(time.time() + 30, usegmt=usegmt)
        mock.get(f"{API_URL}{uri}", status=429, headers={"Retry-After": retry_after})
        mock.get(f"{API_URL}{uri}", payload={})

        api = API("test@example.com", "password", rate_limit_burst=0)
        await api.request(uri)
        # The date has whole-second resolution.
        assert sleep.await_args_list == [call(pytest.approx(29.5, abs=1))]
        await api.close()


@pytest.mark.usefixtures("fake_time")
async def test_request_429_logs_rate_limit_headers(
    auth_response: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Test a 429 logs only Retry-After and X-RateLimit-* headers."""
    uri = f"user/{auth_response['user_id']}/trackers"
    headers = {
        "Retry-After": "1",
        "X-RateLimit-Limit": "10",
        "x-ratelimit-remaining": "0",
        "Server": "nginx",
    }
    async with aiointercept(mock_external_urls=True) as mock:
        mock_auth(mock, auth_response)
        mock.get(f"{API_URL}{uri}", status=429, headers=headers, body=b"secret-body")
        mock.get(f"{API_URL}{uri}", payload={})

        api = API("test@example.com", "password")
        with caplog.at_level(logging.DEBUG, logger="aiotractive.api"):
            await api.request(uri)
        await api.close()

    assert (
        f"Rate limit headers {API_URL}{uri}: {{'Retry-After': '1', "
        "'X-RateLimit-Limit': '10', 'X-RateLimit-Remaining': '0'}"
    ) in caplog.messages
    assert "nginx" not in caplog.text
    assert "secret-body" not in caplog.text
    assert "test_access_token_xyz" not in caplog.text


@pytest.mark.parametrize(
    ("base_url", "sleeps"),
    [(API_URL, [call(0), call(6.0)]), (APS_API_URL, [call(0)])],
)
async def test_request_429_drains_graph_bucket_only(
    fake_time: tuple[list[float], AsyncMock],
    auth_response: dict[str, Any],
    base_url: str,
    sleeps: list[Any],
) -> None:
    """Test a graph 429 drains the limiter, so the retry waits for a token."""
    _, sleep = fake_time
    async with aiointercept(mock_external_urls=True) as mock:
        mock_auth(mock, auth_response)
        mock.get(f"{base_url}x", status=429)
        mock.get(f"{base_url}x", payload={})

        api = API("test@example.com", "password", retry_delay=lambda _attempt: 0)
        await api.request("x", base_url=URL(base_url))
        assert sleep.await_args_list == sleeps
        await api.close()


async def test_request_rate_limits_graph_requests(
    fake_time: tuple[list[float], AsyncMock], auth_response: dict[str, Any]
) -> None:
    """Test graph requests and the token request take tokens, aps-api ones do not."""
    _, sleep = fake_time
    async with aiointercept(mock_external_urls=True) as mock:
        mock_auth(mock, auth_response)
        mock.get(f"{API_URL}x", payload={}, repeat=True)
        mock.get(f"{APS_API_URL}x", payload={}, repeat=True)

        api = API("test@example.com", "password", rate_limit_burst=2)
        await api.request("x")
        for _ in range(5):
            await api.request("x", base_url=API.APS_API_URL)
        sleep.assert_not_awaited()
        await api.request("x")
        assert sleep.await_args_list == [call(6.0)]
        await api.close()


async def test_request_rate_limit_disabled(
    fake_time: tuple[list[float], AsyncMock], auth_response: dict[str, Any]
) -> None:
    """Test rate_limit_burst=0 never waits."""
    _, sleep = fake_time
    async with aiointercept(mock_external_urls=True) as mock:
        mock_auth(mock, auth_response)
        mock.get(f"{API_URL}x", payload={}, repeat=True)

        api = API("test@example.com", "password", rate_limit_burst=0)
        for _ in range(30):
            await api.request("x")
        sleep.assert_not_awaited()
        await api.close()


async def test_authenticate_429_drains_bucket(
    fake_time: tuple[list[float], AsyncMock],
) -> None:
    """Test a 429 on the token request drains the limiter and raises TractiveError."""
    _, sleep = fake_time
    async with aiointercept(mock_external_urls=True) as mock:
        mock.post(f"{API_URL}auth/token", status=429, repeat=True)

        api = API("test@example.com", "password")
        with pytest.raises(TractiveError):
            await api.authenticate()
        with pytest.raises(TractiveError):
            await api.authenticate()
        assert sleep.await_args_list == [call(6.0)]
        await api.close()


@pytest.mark.parametrize(
    ("elapsed", "free", "wait"),
    [(0.0, 0, 6.0), (6.0, 1, 6.0), (13.0, 2, 5.0), (600.0, 3, 6.0)],
)
async def test_bucket_refills_up_to_burst(
    fake_time: tuple[list[float], AsyncMock], elapsed: float, free: int, wait: float
) -> None:
    """Test tokens refill one per interval and never exceed the burst."""
    now, sleep = fake_time
    bucket = TokenBucket(3, 6.0)
    for _ in range(3):
        await bucket.acquire()
    now[0] += elapsed
    for _ in range(free):
        await bucket.acquire()
    sleep.assert_not_awaited()
    await bucket.acquire()
    assert sleep.await_args_list == [call(pytest.approx(wait))]


async def test_bucket_drain_forces_wait(
    fake_time: tuple[list[float], AsyncMock],
) -> None:
    """Test drain() empties a full bucket."""
    now, _ = fake_time
    bucket = TokenBucket(3, 6.0)
    bucket.drain()
    await bucket.acquire()
    assert now[0] == 1006.0


@pytest.mark.parametrize(
    ("burst", "interval"), [(0, 6.0), (-1, 6.0), (3, 0.0), (3, -6.0), (0, 0.0)]
)
async def test_bucket_disabled(
    fake_time: tuple[list[float], AsyncMock], burst: int, interval: float
) -> None:
    """Test a non-positive burst or interval never waits, even after drain()."""
    _, sleep = fake_time
    bucket = TokenBucket(burst, interval)
    bucket.drain()
    for _ in range(100):
        await bucket.acquire()
    sleep.assert_not_awaited()


async def test_bucket_concurrent_acquire(
    fake_time: tuple[list[float], AsyncMock],
) -> None:
    """Test concurrent waiters each get their own token."""
    now, sleep = fake_time
    bucket = TokenBucket(1, 6.0)
    await asyncio.gather(*(bucket.acquire() for _ in range(4)))
    assert sleep.await_count == 3
    assert now[0] == 1018.0
    assert bucket.tokens < 1


@pytest.mark.parametrize(
    ("attempt", "pick", "expected"),
    [
        (1, max, 12.0),
        (2, max, 36.0),
        (3, max, 60.0),
        (1, min, 12.0),
        (2, min, 12.0),
        (3, min, 12.0),
    ],
)
async def test_default_retry_delay_bounds(
    attempt: int, pick: Callable[[float, float], float], expected: float
) -> None:
    """Test the default backoff is at least 12 s, grows, and is capped at 60 s."""
    api = API("test@example.com", "password")
    with patch("aiotractive.api.random.uniform", side_effect=pick):
        assert api.retry_delay(attempt) == expected
    await api.close()

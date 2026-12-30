"""Low level client for the Tractive REST API."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import aiohttp
from aiohttp.client_exceptions import ClientResponseError
from yarl import URL

from .exceptions import (
    BadRequestError,
    ForbiddenError,
    NotFoundError,
    TractiveError,
    UnauthorizedError,
)

CLIENT_ID = "625e533dc3c3b41c28a669f0"

_LOGGER = logging.getLogger(__name__)

MAX_RETRY_DELAY = 60.0


def _default_retry_delay(attempt: int) -> float:
    """Return a randomized exponential backoff delay for the attempt."""
    # 12 s refills two tokens of the server's bucket (1 per 6 s), so one is
    # still left for the request after the retry.
    return min(MAX_RETRY_DELAY, random.uniform(12.0, 12.0 * (2**attempt - 1)))  # noqa: S311


def _parse_retry_after(value: str | None) -> float | None:
    """Return the Retry-After delay in seconds, None if absent or invalid."""
    if value is None:
        return None
    try:
        delay = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        delay = (date - datetime.now(UTC)).total_seconds()
    return delay if delay >= 0 else None


class TokenBucket:
    """Client-side token bucket; a non-positive burst or interval disables it."""

    def __init__(self, burst: int, interval: float) -> None:
        """Initialize."""
        self.burst = burst
        self.interval = interval
        self.tokens = float(burst)
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    def _refill(self) -> None:
        """Add the tokens accrued since the last update."""
        now = time.monotonic()
        self.tokens = min(
            self.burst, self.tokens + (now - self._updated) / self.interval
        )
        self._updated = now

    async def acquire(self) -> None:
        """Wait until a token is available and consume it."""
        if self.burst <= 0 or self.interval <= 0:
            return
        # Holding the lock while sleeping serves waiters in order.
        async with self._lock:
            while True:
                self._refill()
                # Tolerate float rounding so waking a hair early cannot spin.
                if self.tokens > 1 - 1e-9:
                    self.tokens -= 1
                    return
                await asyncio.sleep((1 - self.tokens) * self.interval)

    def drain(self) -> None:
        """Drop all tokens, e.g. after the server rejected a request."""
        self.tokens = 0.0
        self._updated = time.monotonic()


class API:
    """Client for the API handling auth, requests, retries, and error mapping."""

    API_URL = URL("https://graph.tractive.com/4/")
    APS_API_URL = URL("https://aps-api.tractive.com/api/1/")

    DEFAULT_TIMEOUT = 10

    TOKEN_URI = "auth/token"  # noqa: S105

    def __init__(
        self,
        login: str,
        password: str,
        client_id: str = CLIENT_ID,
        timeout: int = DEFAULT_TIMEOUT,
        session: aiohttp.ClientSession | None = None,
        retry_count: int = 3,
        retry_delay: Callable[[int], float] = _default_retry_delay,
        rate_limit_burst: int = 10,
        rate_limit_interval: float = 6.0,
    ) -> None:
        """Initialize."""
        self._login = login
        self._password = password
        self._client_id = client_id
        self._timeout = timeout

        self.session: aiohttp.ClientSession | None = session
        self._close_session: bool = False

        if self.session is None:
            self.session = aiohttp.ClientSession()
            self._close_session = True

        self._user_credentials: dict[str, Any] | None = None
        self._auth_headers: dict[str, str] | None = None

        self.retry_count = retry_count
        self.retry_delay = retry_delay
        self.rate_limiter = TokenBucket(rate_limit_burst, rate_limit_interval)

    async def user_id(self) -> str:
        """Get user ID."""
        await self.authenticate()
        if TYPE_CHECKING:
            assert self._user_credentials is not None
        user_id: str = self._user_credentials["user_id"]
        return user_id

    async def auth_headers(self) -> dict[str, str]:
        """Get authentication headers."""
        await self.authenticate()
        if TYPE_CHECKING:
            assert self._auth_headers is not None
        return {**self.base_headers(), **self._auth_headers}

    async def request(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        """Perform request with error wrapping."""
        try:
            return await self.raw_request(*args, **kwargs)
        except ClientResponseError as error:
            if error.status == HTTPStatus.UNAUTHORIZED:
                raise UnauthorizedError from error
            if error.status == HTTPStatus.FORBIDDEN:
                raise ForbiddenError from error
            if error.status == HTTPStatus.NOT_FOUND:
                raise NotFoundError from error
            if error.status == HTTPStatus.BAD_REQUEST:
                raise BadRequestError from error
            raise TractiveError from error
        except TractiveError:
            raise
        except Exception as error:
            raise TractiveError from error

    async def raw_request(
        self,
        uri: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        method: str = "GET",
        attempt: int = 1,
        base_url: URL = API_URL,
    ) -> Any:  # noqa: ANN401
        """Perform request."""
        if TYPE_CHECKING:
            assert self.session is not None
        # Only the graph host was observed to rate limit; aps-api never did.
        limited = base_url.host == self.API_URL.host
        while True:
            # Resolve auth first: the token request takes a token of its own.
            headers = await self.auth_headers()
            if limited:
                await self.rate_limiter.acquire()
            async with self.session.request(
                method,
                base_url.join(URL(uri)).update_query(params),
                json=data,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=self._timeout),
            ) as response:
                _LOGGER.debug("Request %s, status: %s", response.url, response.status)

                if response.status != HTTPStatus.TOO_MANY_REQUESTS:
                    response.raise_for_status()
                    if (
                        "Content-Type" in response.headers
                        and "application/json" in response.headers["Content-Type"]
                    ):
                        body = await response.json()
                        _LOGGER.debug("Response %s: %s", response.url, body)
                        return body
                    return await response.read()

                self._too_many_requests(response, drain=limited)
                if attempt > self.retry_count:
                    response.raise_for_status()
                retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            delay = min(
                MAX_RETRY_DELAY,
                self.retry_delay(attempt) if retry_after is None else retry_after,
            )
            _LOGGER.info("Request limit exceeded, retrying in %s second", delay)
            await asyncio.sleep(delay)
            attempt += 1

    def _too_many_requests(
        self, response: aiohttp.ClientResponse, *, drain: bool
    ) -> None:
        """Log the rate limit headers of a 429 and drain the limiter."""
        _LOGGER.debug(
            "Rate limit headers %s: %s",
            response.url,
            {
                key: value
                for key, value in response.headers.items()
                if key.lower() == "retry-after"
                or key.lower().startswith("x-ratelimit-")
            },
        )
        if drain:
            self.rate_limiter.drain()

    async def authenticate(self) -> dict[str, Any] | None:
        """Perform authentication."""
        if (
            self._user_credentials is not None
            and self._user_credentials["expires_at"] - time.time() < 3600  # noqa: PLR2004
        ):
            self._user_credentials = None
            self._auth_headers = None

        if self._user_credentials is not None:
            return self._user_credentials

        if TYPE_CHECKING:
            assert self.session is not None
        try:
            await self.rate_limiter.acquire()
            async with self.session.request(
                "POST",
                self.API_URL.join(URL(self.TOKEN_URI)),
                json={
                    "platform_email": self._login,
                    "platform_token": self._password,
                    "grant_type": "tractive",
                },
                headers=self.base_headers(),
                timeout=aiohttp.ClientTimeout(total=self._timeout),
            ) as response:
                if response.status == HTTPStatus.TOO_MANY_REQUESTS:
                    self._too_many_requests(response, drain=True)
                response.raise_for_status()
                if (
                    "Content-Type" in response.headers
                    and "application/json" in response.headers["Content-Type"]
                ):
                    self._user_credentials = await response.json()
                    self._auth_headers = {
                        "x-tractive-user": self._user_credentials["user_id"],
                        "authorization": (
                            f"Bearer {self._user_credentials['access_token']}"
                        ),
                    }
                    return self._user_credentials
        except ClientResponseError as error:
            if error.status in [HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN]:
                raise UnauthorizedError from error
            raise TractiveError from error
        except Exception as error:
            raise TractiveError from error

        return None

    async def close(self) -> None:
        """Close the session."""
        if self.session and self._close_session:
            await self.session.close()

    def base_headers(self) -> dict[str, str]:
        """Get base headers."""
        return {
            "x-tractive-client": self._client_id,
            "content-type": "application/json;charset=UTF-8",
            "accept": "application/json, text/plain, */*",
        }

"""Use an application-owned login on the same host as the MCP server."""

from __future__ import annotations

import os
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from .endpoints import DEFAULT_BASE_URL
from .errors import LavkaConfigError

if TYPE_CHECKING:
    from playwright.async_api import APIRequestContext

_ORIGIN = httpx.URL(DEFAULT_BASE_URL)
_HEADERS = {
    "accept", "content-type", "origin", "referer", "user-agent",
    "x-requested-with", "x-lavka-web-locale", "x-lavka-web-city",
    "x-captcha-service", "x-captcha-language", "x-csrf-token",
    "x-csrf-token-bff", "x-grocery-trusted-user",
}


class BrowserTransport(httpx.AsyncBaseTransport):
    """Leave login state with Playwright, and retries with LavkaClient."""

    def __init__(self, api: APIRequestContext) -> None:
        self.api = api

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (url.scheme, url.host, url.port) != (_ORIGIN.scheme, _ORIGIN.host, _ORIGIN.port) or url.userinfo:
            raise LavkaConfigError("Server login is restricted to the Lavka HTTPS origin.")
        headers = {k: v for k, v in request.headers.items() if k in _HEADERS}
        try:
            response = await self.api.fetch(
                str(url), method=request.method, headers=headers, data=request.content or None,
                max_redirects=0, max_retries=0, timeout=20_000,
            )
            try:
                return httpx.Response(response.status, content=await response.body())
            finally:
                await response.dispose()
        except Exception:
            # Playwright errors can include complete request headers.
            raise httpx.TransportError("Lavka browser request failed.") from None


def check_private(path: Path, *, directory: bool = False) -> None:
    """Reject missing, shared and symlinked session storage before opening it."""
    try:
        info = path.lstat()
    except OSError:
        raise LavkaConfigError("Missing private Lavka login storage.") from None
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if not kind(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise LavkaConfigError("Lavka login storage must be private to the service account.")


@asynccontextmanager
async def open_session(directory: Path):
    """Bind one verified login to this server process for its whole lifetime."""
    check_private(directory, directory=True)
    state = directory / "state.json"
    check_private(state)
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise LavkaConfigError("Install the server-login extra to use browser sessions.") from None

    async with async_playwright() as driver:
        try:
            api = await driver.request.new_context(storage_state=state)
        except Exception:
            raise LavkaConfigError("Could not open the saved Lavka login.") from None
        try:
            yield BrowserTransport(api)
        finally:
            await api.dispose()

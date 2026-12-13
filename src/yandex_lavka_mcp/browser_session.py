"""Use an application-owned login on the same host as the MCP server."""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from .client import _PROXY_COOKIE
from .endpoints import DEFAULT_BASE_URL
from .errors import LavkaConfigError

if TYPE_CHECKING:
    from playwright.async_api import APIRequest, APIRequestContext

_ORIGIN = httpx.URL(DEFAULT_BASE_URL)
_HEADERS = {
    "accept", "content-type", "origin", "referer", "user-agent",
    "x-requested-with", "x-lavka-web-locale", "x-lavka-web-city",
    "x-captcha-service", "x-captcha-language", "x-csrf-token",
    "x-csrf-token-bff", "x-grocery-trusted-user",
}


class BrowserTransport(httpx.AsyncBaseTransport):
    """Leave login state with Playwright, and retries with LavkaClient."""

    def __init__(self, api: APIRequestContext, factory: APIRequest) -> None:
        self.api = api
        self._factory = factory
        self._proxy: str | None = None
        self._lock = asyncio.Lock()

    async def _sync_proxy(self, token: str) -> None:
        # A standalone APIRequestContext has no add_cookies. Keep the browser's
        # state intact except for the one cookie set by the website's JS.
        state = await self.api.storage_state()
        state["cookies"] = [c for c in state["cookies"] if c["name"] != _PROXY_COOKIE]
        state["cookies"].append({
            "name": _PROXY_COOKIE, "value": token, "domain": _ORIGIN.host, "path": "/",
            "expires": -1, "httpOnly": False, "secure": True, "sameSite": "Lax",
        })
        previous = self.api
        self.api = await self._factory.new_context(storage_state=state)
        self._proxy = token
        await previous.dispose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (url.scheme, url.host, url.port) != (_ORIGIN.scheme, _ORIGIN.host, _ORIGIN.port) or url.userinfo:
            raise LavkaConfigError("Server login is restricted to the Lavka HTTPS origin.")
        headers = {k: v for k, v in request.headers.items() if k in _HEADERS}
        # A parallel request cannot dispose the context while another is in flight.
        async with self._lock:
            try:
                token = headers.get("x-csrf-token")
                if token and token != self._proxy:
                    await self._sync_proxy(token)
                response = await self.api.fetch(
                    str(url), method=request.method, headers=headers, data=request.content or None,
                    max_redirects=0, max_retries=0, timeout=20_000,
                )
                try:
                    reply = httpx.Response(response.status, content=await response.body())
                    if url.path == "/":
                        state = await self.api.storage_state()
                        self._proxy = next(
                            (c["value"] for c in state["cookies"] if c["name"] == _PROXY_COOKIE), None
                        )
                        if self._proxy and re.fullmatch(r"[!-~]+", self._proxy):
                            reply.headers["set-cookie"] = f"{_PROXY_COOKIE}={self._proxy}; Path=/; Secure"
                    return reply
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
        saved = json.loads(state.read_bytes())
        if not any(
            c.get("name") in {"Session_id", "Session_id2"} and c.get("value")
            and c.get("domain", "").lstrip(".") in {"yandex.ru", _ORIGIN.host}
            and (c.get("expires") == -1 or c["expires"] > time.time())
            for c in saved["cookies"]
        ):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise LavkaConfigError("An authenticated Lavka server login is required.") from None
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise LavkaConfigError("Install the server-login extra to use browser sessions.") from None

    async with async_playwright() as driver:
        try:
            api = await driver.request.new_context(storage_state=saved)
        except Exception:
            raise LavkaConfigError("Could not open the saved Lavka login.") from None
        transport = BrowserTransport(api, driver.request)
        try:
            yield transport
        finally:
            await transport.api.dispose()

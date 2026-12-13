"""Operator-only, one-shot sign-in on the host that runs Lavka MCP."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import stat
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .browser_session import check_private, open_session
from .client import LavkaClient
from .config import Config
from .endpoints import DEFAULT_BASE_URL
from .errors import LavkaApiError, LavkaAuthError, LavkaConfigError

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext


@contextmanager
def exclusive_login(directory: Path):
    """Serialize sign-ins even if two operators start a task together."""
    import fcntl

    check_private(directory, directory=True)
    with (directory / "login.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LavkaConfigError("Another Lavka login is already running.") from None
        yield


async def save_verified_session(context: BrowserContext, directory: Path) -> None:
    """Test a new, independent request context before committing the login."""
    check_private(directory, directory=True)
    with tempfile.TemporaryDirectory(dir=directory) as candidate:
        staged = Path(candidate) / "state.json"
        await context.storage_state(path=staged)
        staged.chmod(0o600)
        async with open_session(Path(candidate)) as transport:
            async with LavkaClient(Config(), transport=transport) as client:
                await client.order_history(limit=1)
        os.replace(staged, directory / "state.json")


@asynccontextmanager
async def desktop(directory: Path):
    """Expose the display only on a private Unix socket during sign-in."""
    check_private(directory, directory=True)
    socket = directory / "login.sock"
    if socket.is_socket():
        socket.unlink()
    display = await asyncio.create_subprocess_exec(
        "timeout", "--kill-after=5s", "17m", "Xtigervnc", ":61", "-geometry", "1360x880", "-depth", "24",
        "-nolisten", "tcp", "-rfbport", "-1", "-rfbunixpath", str(socket),
        "-SecurityTypes", "None", "-NeverShared",
        "-DisconnectClients=0", "-AcceptCutText=0", "-SendCutText=0",
        "-desktop", "Lavka sign-in",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        async with asyncio.timeout(15):
            while not socket.is_socket():
                if display.returncode is not None:
                    raise LavkaConfigError("Could not start the private login display.")
                await asyncio.sleep(0.1)
        if stat.S_IMODE(socket.lstat().st_mode) != 0o600:
            raise LavkaConfigError("Viewer socket must be private.")
        yield
    finally:
        if display.returncode is None:
            display.terminate()
            await display.wait()
        if socket.is_socket():
            socket.unlink()


async def sign_in(directory: Path, viewer: Path) -> None:
    from playwright.async_api import async_playwright

    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)
    with exclusive_login(directory), tempfile.TemporaryDirectory() as home:
        # The browser has no need for the service's environment or its old login.
        env = {k: os.environ[k] for k in ("PATH", "PLAYWRIGHT_BROWSERS_PATH") if k in os.environ}
        os.environ.clear()
        os.environ.update(env, HOME=home, DISPLAY=":61", LANG="C.UTF-8", XDG_RUNTIME_DIR=home)
        async with desktop(viewer), async_playwright() as driver:
            browser = await driver.firefox.launch(headless=False)
            try:
                context = await browser.new_context(locale="ru-RU", no_viewport=True, accept_downloads=False)
                page = await context.new_page()
                await page.goto(DEFAULT_BASE_URL, wait_until="domcontentloaded", timeout=60_000)
                print("Sign in on the private display, then open My orders.", flush=True)
                async with asyncio.timeout(900):
                    while context.pages:
                        for tab in context.pages:
                            url = urlsplit(tab.url)
                            if f"{url.scheme}://{url.netloc}" == DEFAULT_BASE_URL and url.path.rstrip("/") == "/history":
                                await save_verified_session(context, directory)
                                return
                        await asyncio.sleep(1)
                raise LavkaConfigError("Browser closed before sign-in completed.")
            finally:
                await browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--viewer-dir", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        asyncio.run(sign_in(args.state_dir, args.viewer_dir))
    except asyncio.CancelledError:
        raise SystemExit("Private login cancelled.") from None
    except (TimeoutError, LavkaConfigError, LavkaAuthError, LavkaApiError) as exc:
        raise SystemExit(str(exc) or "Private login timed out.") from None
    except Exception as exc:
        # Browser diagnostics can contain private URLs, tokens or profile paths.
        raise SystemExit(f"Server login failed ({type(exc).__name__}).") from None
    print("Verified server login saved. Restart the service to activate it.")


if __name__ == "__main__":
    main()

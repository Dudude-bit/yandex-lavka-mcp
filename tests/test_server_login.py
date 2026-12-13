"""Only simulated browser interactions. Never start a desktop on test machines."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from fakes import HOMEPAGE_HTML
from yandex_lavka_mcp.errors import LavkaAuthError, LavkaConfigError


class Context:
    async def storage_state(self, *, path):
        Path(path).write_text('{"origins": [], "cookies": []}')


def mock_verification(monkeypatch, status):
    from yandex_lavka_mcp import login
    from yandex_lavka_mcp.browser_session import BrowserTransport

    api = AsyncMock()

    @asynccontextmanager
    async def saved_login(directory):
        candidate = directory / "state.json"
        assert candidate.is_file() and candidate.stat().st_mode & 0o077 == 0

        async def fetch(url, **kwargs):
            r = AsyncMock()
            r.status = 200 if url.endswith("/") else status
            r.body.return_value = HOMEPAGE_HTML.encode() if url.endswith("/") else b'{"orders": []}'
            return r

        api.fetch.side_effect = fetch
        api.storage_state.return_value = {"cookies": []}
        factory = AsyncMock()
        factory.new_context.return_value = api
        yield BrowserTransport(api, factory)

    monkeypatch.setattr(login, "open_session", saved_login)
    return api


async def test_only_replace_saved_login_after_clean_history_request(tmp_path, monkeypatch):
    from yandex_lavka_mcp import login

    old = tmp_path / "state.json"
    old.write_text("previous")
    api = mock_verification(monkeypatch, 200)
    await login.save_verified_session(Context(), tmp_path)
    assert old.read_text() == '{"origins": [], "cookies": []}'
    assert old.stat().st_mode & 0o077 == 0
    assert api.fetch.call_args.args[0].endswith("/order-log/v1/retrieve")


async def test_failed_verification_keeps_previous_login(tmp_path, monkeypatch):
    from yandex_lavka_mcp import login

    old = tmp_path / "state.json"
    old.write_text("previous")
    mock_verification(monkeypatch, 401)
    with pytest.raises(LavkaAuthError):
        await login.save_verified_session(Context(), tmp_path)
    assert old.read_text() == "previous"
    assert list(tmp_path.iterdir()) == [old]


async def test_aborted_sign_in_preserves_working_state(tmp_path):
    from yandex_lavka_mcp import login

    old = tmp_path / "state.json"
    old.write_text("previous")
    browser = AsyncMock()
    browser.storage_state.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await login.save_verified_session(browser, tmp_path)
    assert old.read_text() == "previous"
    assert list(tmp_path.iterdir()) == [old]


async def test_public_profile_directory_rejected_before_entering_credentials(tmp_path):
    from yandex_lavka_mcp import login

    tmp_path.chmod(0o755)
    with pytest.raises(LavkaConfigError):
        await login.save_verified_session(Context(), tmp_path)
    assert not list(tmp_path.iterdir())


def test_login_task_has_one_owner(tmp_path):
    from yandex_lavka_mcp import login

    with login.exclusive_login(tmp_path):
        with pytest.raises(LavkaConfigError):
            with login.exclusive_login(tmp_path):
                pytest.fail("two login windows would share the desktop")
    with login.exclusive_login(tmp_path):
        pass


async def test_stalled_display_has_its_own_deadline_and_is_reaped(monkeypatch, tmp_path):
    from unittest.mock import Mock

    from yandex_lavka_mcp import login

    # No real display or process. Exercise cancellation during X startup.
    started = asyncio.Event()
    display = Mock(returncode=None)
    display.wait = AsyncMock(return_value=0)

    async def start(*args, **kwargs):
        started.set()
        return display

    create = AsyncMock(side_effect=start)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", create)

    async def opening():
        async with login.desktop(tmp_path):
            pytest.fail("no display socket exists")

    task = asyncio.create_task(opening())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    display.terminate.assert_called_once()
    display.wait.assert_awaited_once()
    assert create.call_args.args[0] == "timeout"
    assert create.call_args.kwargs["start_new_session"] is True

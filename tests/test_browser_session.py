"""Server-only Lavka login and tool behavior, without launching a browser."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from fakes import HOMEPAGE_HTML, config
from yandex_lavka_mcp import server
from yandex_lavka_mcp.client import LavkaClient
from yandex_lavka_mcp.errors import LavkaApiError, LavkaConfigError


def transport_for(api):
    from yandex_lavka_mcp.browser_session import BrowserTransport

    api.storage_state.return_value = {"cookies": []}
    factory = AsyncMock()
    factory.new_context.return_value = api
    return BrowserTransport(api, factory)


def response(body, status=200):
    result = AsyncMock()
    result.status = status
    result.body.return_value = (body if isinstance(body, str) else json.dumps(body)).encode()
    return result


async def test_plugin_identifies_reads_without_labeling_mutations_as_safe():
    tools = await server.mcp.list_tools()
    reads = {t.name for t in tools if t.annotations and t.annotations.readOnlyHint}
    assert {"search_products", "order_history", "get_order", "get_product", "lavka_status"} <= reads
    assert not reads.intersection({"confirm_order", "cancel_order", "add_to_cart", "set_payment_method"})


async def test_browser_session_uses_project_client_without_legacy_secrets(monkeypatch):

    home = response(HOMEPAGE_HTML)
    data = response({"orders": [{"orderId": "right", "calculation": {"items": []}}]})
    api = AsyncMock()
    api.fetch.side_effect = [home, data]
    cfg = config()
    cfg.headers.update({"Authorization": "old", "cookie": "old", "X-Private": "old"})
    monkeypatch.setattr(server, "_load", lambda: cfg)
    monkeypatch.setattr(server, "_browser_transport", transport_for(api))
    result = await server.order_history(limit=1)
    assert result["ok"] and result["orders"][0]["order_id"] == "right"
    fetch = api.fetch.call_args
    assert fetch.args == ("https://lavka.yandex.ru/api/v1/providers/order-log/v1/retrieve",)
    assert json.loads(fetch.kwargs["data"])["range"] == {"count": 2}
    assert fetch.kwargs["max_redirects"] == fetch.kwargs["max_retries"] == 0
    assert fetch.kwargs["headers"]["x-csrf-token"] == "tok-123"
    for call in api.fetch.call_args_list:
        assert not {"cookie", "authorization", "x-private"}.intersection(call.kwargs["headers"])
    home.dispose.assert_awaited_once()
    data.dispose.assert_awaited_once()


async def test_browser_status_does_not_assume_old_cookies_are_valid(monkeypatch):

    api = AsyncMock()
    api.fetch.side_effect = [
        response(HOMEPAGE_HTML), response({"orders": []}),
        response('{"passportInfo":{"status":"INVALID"}}'), response({}, 404),
    ]
    cfg = config()
    cfg.cookies.clear()
    monkeypatch.setattr(server, "_load", lambda: cfg)
    monkeypatch.setattr(server, "_browser_transport", transport_for(api))
    assert (await server.lavka_status())["authenticated"] is True
    assert (await server.lavka_status())["authenticated"] is False


async def test_server_login_refuses_a_different_origin_or_untrusted_url():

    api = AsyncMock()
    async with httpx.AsyncClient(transport=transport_for(api)) as client:
        for url in ("https://other.example/", "http://lavka.yandex.ru/", "https://lavka.yandex.ru:8080/"):
            with pytest.raises(LavkaConfigError):
                await client.get(url)
    api.fetch.assert_not_awaited()


async def test_browser_submit_errors_are_private_and_never_replayed():

    api = AsyncMock()
    api.fetch.side_effect = [response(HOMEPAGE_HTML), RuntimeError("private content")]
    async with LavkaClient(config(), transport=transport_for(api)) as client:
        with pytest.raises(LavkaApiError, match="Network error") as exc:
            await client._call("order_create", {}, retry=False)
    assert api.fetch.await_count == 2
    assert "private" not in str(exc.value)


def test_hosted_login_requires_oauth_allowlist(monkeypatch, tmp_path):
    monkeypatch.setenv("YANDEX_LAVKA_MCP_BROWSER_DIR", str(tmp_path))
    monkeypatch.setenv("YANDEX_LAVKA_MCP_TRANSPORT", "streamable-http")
    monkeypatch.setenv("YANDEX_LAVKA_MCP_ALLOW_INSECURE", "1")
    monkeypatch.setattr(server, "_verifier", None)
    monkeypatch.setattr(server.mcp, "run", lambda **kwargs: None)
    with pytest.raises(SystemExit, match="OAUTH_SUBJECTS"):
        server.run()


async def test_missing_or_public_state_cannot_fall_back_to_old_credentials(tmp_path):
    from yandex_lavka_mcp.browser_session import open_session

    for state in (None, "{}"):
        if state:
            (tmp_path / "state.json").write_text(state)
            (tmp_path / "state.json").chmod(0o644)
        with pytest.raises(LavkaConfigError):
            async with open_session(tmp_path):
                pytest.fail("unexpected fallback")


@pytest.mark.parametrize("value", ["", " "])
def test_empty_directory_setting_does_not_silently_use_legacy_login(monkeypatch, value):
    monkeypatch.setenv("YANDEX_LAVKA_MCP_BROWSER_DIR", value)
    monkeypatch.setattr(server.mcp, "run", lambda **kwargs: None)
    with pytest.raises(SystemExit, match="directory"):
        server.run()


async def test_empty_state_fails_closed_before_serving(tmp_path):
    from yandex_lavka_mcp.browser_session import open_session

    state = tmp_path / "state.json"
    state.write_text('{"cookies":[],"origins":[]}')
    state.chmod(0o600)
    with pytest.raises(LavkaConfigError, match="authenticated"):
        async with open_session(tmp_path):
            pytest.fail("empty state accepted")


async def test_browser_proxy_cookie_rotation_and_html_precedence():
    from yandex_lavka_mcp.browser_session import BrowserTransport

    api = AsyncMock()
    api.fetch.side_effect = [
        response(HOMEPAGE_HTML),
        response({}, 401),
        response('{"csrfToken":"new-bff"}'),
        response({"orders": []}),
    ]
    # Only the proxy cookie is modeled. The request context manages the account.
    api.storage_state.side_effect = [
        {"cookies": [{"name": "lavka__auth-proxy-ct", "value": "old"}]},
        {"cookies": [{"name": "lavka__auth-proxy-ct", "value": "old"}]},
        {"cookies": [{"name": "lavka__auth-proxy-ct", "value": "rotated"}]},
    ]
    factory = AsyncMock()
    factory.new_context.return_value = api
    transport = BrowserTransport(api, factory)
    async with LavkaClient(config(), transport=transport) as client:
        await client.order_history()
    sent = [call.kwargs["headers"]["x-csrf-token"] for call in api.fetch.call_args_list if call.kwargs["method"] == "POST"]
    assert sent == ["tok-123", "rotated"]
    state = factory.new_context.call_args_list[0].kwargs["storage_state"]
    assert [c["value"] for c in state["cookies"] if c["name"] == "lavka__auth-proxy-ct"] == ["tok-123"]

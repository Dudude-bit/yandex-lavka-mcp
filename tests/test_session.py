"""Exercise the headers and retry behavior Lavka sees, with a fake session."""

import httpx
import pytest
import respx

from fakes import HOMEPAGE_HTML, config, mock_homepage
from yandex_lavka_mcp.client import LavkaClient
from yandex_lavka_mcp.errors import LavkaApiError, LavkaAuthError

HOME = "https://lavka.yandex.ru/"
SEARCH = HOME + "api/v1/providers/search/v3/lavka"
TOKEN = HOME + "api/v2/csrf_token"


@respx.mock
async def test_refresh_uses_rotated_cookie_when_page_omits_proxy_token():
    cfg = config()
    cfg.cookies["lavka__auth-proxy-ct"] = "old"
    respx.get(HOME).mock(side_effect=[
        httpx.Response(200, text=HOMEPAGE_HTML),
        httpx.Response(200, text='{"csrfToken":"second","trustedUser":false}',
                       headers={"Set-Cookie": "lavka__auth-proxy-ct=rotated; Path=/; Secure"}),
    ])
    api = respx.post(SEARCH).mock(side_effect=[
        httpx.Response(401), httpx.Response(200, json={"cacheProducts": []}),
    ])
    async with LavkaClient(cfg) as client:
        await client.search("milk")
    initial, refreshed = [call.request.headers for call in api.calls]
    assert initial["x-csrf-token"] == "tok-123"
    assert refreshed["x-csrf-token"] == "rotated"
    assert refreshed["x-csrf-token-bff"] == "second"
    assert refreshed["x-grocery-trusted-user"] == "false"
    assert refreshed["cookie"].count("lavka__auth-proxy-ct=") == 1
    assert "lavka__auth-proxy-ct=rotated" in refreshed["cookie"]


@respx.mock
async def test_refresh_does_not_keep_flags_or_bff_from_previous_page():
    respx.get(HOME).mock(side_effect=[
        httpx.Response(200, text=HOMEPAGE_HTML),
        httpx.Response(200, text='{"authProxyCsrfToken":"second"}'),
    ])
    api = respx.post(SEARCH).mock(side_effect=[httpx.Response(403), httpx.Response(200, json={})])
    async with LavkaClient(config()) as client:
        await client.search("milk")
    refreshed = api.calls.last.request.headers
    assert "x-grocery-trusted-user" not in refreshed
    assert "x-csrf-token-bff" not in refreshed


@respx.mock
async def test_invalid_proxy_token_refreshed_once():
    mock_homepage()
    token = respx.get(TOKEN).mock(return_value=httpx.Response(200, json={"sk": "renewed"}))
    api = respx.post(SEARCH).mock(return_value=httpx.Response(401, json={"code": "INVALID_CSRF_TOKEN"}))
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaAuthError):
            await client.search("milk")
    assert token.call_count == 1
    assert api.calls.last.request.headers["x-csrf-token"] == "renewed"
    assert api.call_count == 2


@respx.mock
@pytest.mark.parametrize(("status", "payload", "reason"), [
    (503, {}, "503"), (200, {"type": "captcha"}, "captcha"), (200, {}, "Invalid CSRF"),
])
async def test_refresh_failures_are_not_reported_as_expired_login(status, payload, reason):
    mock_homepage()
    respx.get(TOKEN).mock(return_value=httpx.Response(status, json=payload))
    respx.post(SEARCH).mock(return_value=httpx.Response(401, json={"code": "INVALID_CSRF_TOKEN"}))
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaApiError, match=reason):
            await client.search("milk")


@respx.mock
async def test_submit_is_never_replayed_after_rejection_or_redirect():
    mock_homepage()
    url = HOME + "api/v1/orders/submit"
    submit = respx.post(url).mock(return_value=httpx.Response(401))
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaAuthError):
            await client._call("order_create", {}, retry=False)
        assert submit.call_count == 1
        submit.mock(return_value=httpx.Response(307, headers={"location": url}))
        with pytest.raises(LavkaApiError, match="307"):
            await client._call("order_create", {}, retry=False)
        assert submit.call_count == 2


@respx.mock
async def test_invalid_session_explains_history_404():
    respx.get(HOME).mock(return_value=httpx.Response(
        200, text='{"pageData":{"passportInfo":{"status":"INVALID"}}}',
    ))
    respx.post(HOME + "api/v1/providers/order-log/v1/retrieve").mock(
        return_value=httpx.Response(404, json={"data": {"statusCode": 404}}),
    )
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaAuthError, match="not authorized"):
            await client.order_history()


@respx.mock
async def test_network_failure_while_refreshing_is_an_api_error():
    mock_homepage()
    respx.get(TOKEN).mock(side_effect=httpx.ReadTimeout("timeout"))
    respx.post(SEARCH).mock(return_value=httpx.Response(401, json={"code": "INVALID_CSRF_TOKEN"}))
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaApiError, match="Network"):
            await client.search("milk")


@respx.mock
async def test_managed_headers_do_not_fall_back_to_stale_config():
    cfg = config()
    cfg.headers.update({
        "x-CsRf-ToKeN-bff": "old", "X-Grocery-Trusted-User": "true",
        "coOkie": "Session_id=expired; lavka__auth-proxy-ct=old", "X-Other": "keep",
    })
    respx.get(HOME).mock(return_value=httpx.Response(200, text='{"authProxyCsrfToken":"current"}'))
    api = respx.post(SEARCH).mock(return_value=httpx.Response(200, json={}))
    async with LavkaClient(cfg) as client:
        await client.search("milk")
    headers = api.calls.last.request.headers
    assert "x-csrf-token-bff" not in headers and "x-grocery-trusted-user" not in headers
    assert headers["x-other"] == "keep"
    assert "Session_id=fake" in headers["cookie"]
    assert "lavka__auth-proxy-ct=current" in headers["cookie"]
    assert "expired" not in headers["cookie"]


@respx.mock
@pytest.mark.parametrize("stage", ["homepage", "api", "refresh"])
async def test_captcha_precedes_session_errors_and_stops_retries(stage):
    captcha = httpx.Response(200 if stage == "homepage" else 403, json={"type": "captcha"})
    if stage == "homepage":
        respx.get(HOME).mock(return_value=captcha)
    else:
        mock_homepage()
        if stage == "refresh":
            respx.post(SEARCH).mock(return_value=httpx.Response(401, json={"code": "INVALID_CSRF_TOKEN"}))
            respx.get(TOKEN).mock(return_value=captcha)
        else:
            respx.post(SEARCH).mock(return_value=captcha)
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaApiError, match="captcha"):
            await client.search("milk")
    assert len(respx.calls) == {"homepage": 1, "api": 2, "refresh": 3}[stage]


@respx.mock
async def test_transport_error_does_not_echo_header_values():
    mock_homepage()
    respx.post(HOME + "api/v1/orders/submit").mock(
        side_effect=httpx.LocalProtocolError("Illegal header value: synthetic-private-value")
    )
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaApiError) as failure:
            await client._call("order_create", {}, retry=False)
    assert "synthetic-private-value" not in str(failure.value)


@respx.mock
async def test_bad_proxy_token_cannot_become_a_request_header():
    mock_homepage()
    submit = respx.post(SEARCH).mock(return_value=httpx.Response(401, json={"code": "INVALID_CSRF_TOKEN"}))
    respx.get(TOKEN).mock(return_value=httpx.Response(200, json={"sk": " invalid"}))
    async with LavkaClient(config()) as client:
        with pytest.raises(LavkaApiError, match="Invalid CSRF"):
            await client.search("milk")
    assert submit.call_count == 1


@respx.mock
async def test_new_client_context_starts_with_new_session_headers():
    respx.get(HOME).mock(side_effect=[
        httpx.Response(200, text=HOMEPAGE_HTML),
        httpx.Response(200, text=HOMEPAGE_HTML.replace("tok-123", "new-session")),
    ])
    api = respx.post(SEARCH).mock(return_value=httpx.Response(200, json={}))
    client = LavkaClient(config())
    async with client:
        await client.search("milk")
    async with client:
        await client.search("milk")
    assert api.calls.last.request.headers["x-csrf-token"] == "new-session"

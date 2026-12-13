"""History as seen by the MCP caller, including legacy endpoint overrides."""

import json

import httpx
import pytest
import respx

from fakes import config, mock_homepage
from yandex_lavka_mcp import server
from yandex_lavka_mcp.client import LavkaClient
from yandex_lavka_mcp.errors import LavkaApiError

LOG = "https://lavka.yandex.ru/api/v1/providers/order-log/v1/retrieve"


@respx.mock
async def test_history_cursor_uses_last_visible_order_and_stops_on_full_last_page(monkeypatch):
    monkeypatch.setattr(server, "_load", config)
    mock_homepage()
    orders = [{"orderId": f"order-{i}"} for i in range(4)]
    route = respx.post(LOG).mock(side_effect=[
        httpx.Response(200, json={"orders": orders[:3]}),
        httpx.Response(200, json={"orders": orders[2:]}),
        httpx.Response(200, json={"orders": []}),
    ])
    first = await server.order_history(limit=2)
    assert [o["order_id"] for o in first["orders"]] == ["order-0", "order-1"]
    assert first["next_cursor"] == "order-1"
    last = await server.order_history(limit=2, last_order_id=first["next_cursor"])
    assert [o["order_id"] for o in last["orders"]] == ["order-2", "order-3"]
    assert last["next_cursor"] is None
    assert json.loads(route.calls[0].request.content)["range"] == {"count": 3}
    assert json.loads(route.calls[1].request.content)["range"] == {"count": 3, "olderThan": "order-1"}
    empty = await server.order_history(limit=2)
    assert empty == {"ok": True, "orders": [], "next_cursor": None}


@respx.mock
@pytest.mark.parametrize("limit", [0, -1])
async def test_history_requires_a_positive_limit(monkeypatch, limit):
    monkeypatch.setattr(server, "_load", config)
    response = await server.order_history(limit=limit)
    assert not response["ok"] and "limit" in response["error"]
    assert not respx.calls


@respx.mock
@pytest.mark.parametrize("data", [{"orders": []}, {"orders": [{"orderId": "other"}]}, {"orders": {}}, {}])
async def test_missing_order_is_an_error_not_an_empty_or_unrelated_purchase(monkeypatch, data):
    monkeypatch.setattr(server, "_load", config)
    mock_homepage()
    respx.post(LOG).mock(return_value=httpx.Response(200, json=data))
    result = await server.get_order("requested")
    assert result["ok"] is False and "order" in result["error"].lower()
    assert "other" not in str(result)


@respx.mock
async def test_history_rejects_an_invalid_page_instead_of_reporting_the_end():
    mock_homepage()
    respx.post(LOG).mock(side_effect=[
        httpx.Response(200, json=payload) for payload in ({}, {"orders": "bad"}, {"orders": [{}]})
    ])
    async with LavkaClient(config()) as client:
        for _ in range(3):
            with pytest.raises(LavkaApiError, match="order"):
                await client.order_history()


@respx.mock
async def test_get_order_matches_id_and_computes_line_totals_only_if_missing():
    mock_homepage()
    respx.post(LOG).mock(return_value=httpx.Response(200, json={"orders": [
        {"orderId": "other"},
        {"orderId": "right", "status": "canceled", "calculation": {"items": [
            {"productId": "milk", "count": 3, "cost": "99,90", "fullPrice": "115"},
            {"positionId": "fruit", "count": "0.25", "cost": "450"},
            {"id": "gift", "quantity": 2, "cost": "100", "totalPrice": "0"},
        ]}},
    ]}))
    async with LavkaClient(config()) as client:
        order = await client.get_order("right")
    assert order["order_id"] == "right" and order["is_canceled"] is True
    assert [(p["id"], p["price"], p["total"]) for p in order["items"]] == [
        ("milk", 99.9, 299.7), ("fruit", 450.0, 112.5), ("gift", 100.0, 0.0),
    ]


@respx.mock
async def test_configured_get_endpoints_keep_query_path_and_legacy_fields():
    cfg = config()
    cfg.endpoints = {
        "order_history": {"method": "GET", "path": "/history/list"},
        "order_detail": {"method": "GET", "path": "/history/{orderId}"},
    }
    mock_homepage()
    legacy = {
        "deliveryInfo": {"orderId": "ord/1", "isFailed": True, "status": "failed"},
        "calculation": {"finalCost": "478", "currencyCode": "RUB"},
        "positions": [{"id": "p1", "title": "Milk", "count": 2, "price": "239", "totalPrice": "478"}],
    }
    page = respx.get("https://lavka.yandex.ru/history/list").mock(
        return_value=httpx.Response(200, json={"data": {"orders": [legacy]}}),
    )
    respx.get("https://lavka.yandex.ru/history/ord%2F1").mock(
        return_value=httpx.Response(200, json={"data": legacy}),
    )
    async with LavkaClient(cfg) as client:
        orders = await client.order_history(limit=2, last_order_id="previous")
        assert dict(page.calls.last.request.url.params) == {"count": "2", "lastOrderId": "previous"}
        order = await client.get_order("ord/1")
    assert order["is_failed"] is orders[0]["is_failed"] is True
    assert order["items_count"] == 1 and order["items"][0]["total"] == 478.0
    assert order["order_id"] == "ord/1" and order["currency"] == "RUB"

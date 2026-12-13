"""Tests for the two-step checkout safety guard — no network."""

from __future__ import annotations

import time

import pytest

from yandex_lavka_mcp import server


def _fresh(**kw):
    """A preview dict that passes the freshness (TTL) check."""
    return {"_ts": time.time(), "preview_id": "preview-a", "cart_id": "cart",
            "payment_method": {"id": "card"}, **kw}


def _call(tool):
    """FastMCP may wrap the function; unwrap to the raw coroutine fn."""
    return getattr(tool, "fn", tool)


@pytest.fixture(autouse=True)
def _isolate_checkout(monkeypatch, tmp_path):
    # Never let a guard test read or mutate the developer's real cart.
    monkeypatch.setenv("YANDEX_LAVKA_MCP_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("YANDEX_LAVKA_MCP_CONFIG_JSON", raising=False)
    server._LAST_PREVIEW.clear()
    yield
    server._LAST_PREVIEW.clear()


async def test_confirm_refused_without_preview():
    result = await _call(server.confirm_order)(preview_id="preview-a", confirmed_total=100.0)
    assert result["ok"] is False
    assert "preview" in result["error"].lower()


async def test_confirm_refused_on_total_mismatch():
    server._LAST_PREVIEW.update(_fresh(total=178.0))
    result = await _call(server.confirm_order)(preview_id="preview-a", confirmed_total=999.0)
    assert result["ok"] is False
    assert "does not match" in result["error"]


async def test_confirm_refused_when_preview_has_no_total():
    server._LAST_PREVIEW.update(_fresh(total=None))
    result = await _call(server.confirm_order)(preview_id="preview-a", confirmed_total=178.0)
    assert result["ok"] is False
    assert "no total" in result["error"].lower()


async def test_confirm_refused_when_preview_stale():
    # A preview older than the TTL must not be confirmable.
    server._LAST_PREVIEW.update(_fresh(total=178.0, _ts=time.time() - server._PREVIEW_TTL_SECONDS - 1))
    result = await _call(server.confirm_order)(preview_id="preview-a", confirmed_total=178.0)
    assert result["ok"] is False
    assert "stale" in result["error"].lower()


async def test_cart_change_invalidates_preview():
    server._LAST_PREVIEW.update(_fresh(total=178.0))
    # add_to_cart clears the preview before doing any network work; it will then
    # fail on missing config, but the preview must already be cleared.
    result = await _call(server.add_to_cart)("some-id", 1)
    assert not result["ok"] and "Not signed in" in result["error"]
    assert server._LAST_PREVIEW == {}


async def test_set_location_clears_preview():
    server._LAST_PREVIEW.update(_fresh(total=500.0))
    await _call(server.set_location)(lat=55.0, lon=37.0, label="B")
    assert server._LAST_PREVIEW == {}


async def test_only_one_confirm_can_claim_a_preview(monkeypatch):
    import asyncio

    claimed = []

    async def in_flight(_fn):
        claimed.append(1)
        await asyncio.sleep(0)
        return {"order_id": "fake", "payment_status": "paid"}

    monkeypatch.setattr(server, "_with_client", in_flight)
    server._LAST_PREVIEW.update(_fresh(total=178.0, cart_version=1))
    results = await asyncio.gather(server.confirm_order(178.0, "preview-a"), server.confirm_order(178.0, "preview-a"))
    assert len(claimed) == 1
    assert sorted(r["ok"] for r in results) == [False, True]


async def test_unknown_payment_outcome_consumes_preview(monkeypatch):
    async def timed_out(_fn):
        raise server.LavkaError("Network error calling order_create.")

    monkeypatch.setattr(server, "_with_client", timed_out)
    server._LAST_PREVIEW.update(_fresh(total=178.0, cart_version=1))
    result = await server.confirm_order(178.0, "preview-a")
    assert not result["ok"] and "history" in result["error"]
    again = await server.confirm_order(178.0, "preview-a")
    assert not again["ok"] and "No fresh" in again["error"]


@pytest.mark.parametrize("amount", [float("nan"), float("inf")])
async def test_confirm_refuses_non_finite_totals(amount):
    server._LAST_PREVIEW.update(_fresh(total=amount, cart_version=1))
    result = await server.confirm_order(amount, "preview-a")
    assert not result["ok"] and "total" in result["error"]

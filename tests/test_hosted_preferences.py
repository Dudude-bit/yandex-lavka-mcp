"""Exercise MCP settings with synthetic accounts and no browser or real store."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from yandex_lavka_mcp import server
from yandex_lavka_mcp.client import LavkaClient
from yandex_lavka_mcp.errors import LavkaConfigError

HOME = {
    "address_id": "home-1", "label": "Дом", "city": "Тест", "street": "Первая",
    "house": "7", "flat": "5", "lat": 54.0, "lon": 45.0, "place_id": "place-one",
}


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    monkeypatch.delenv("YANDEX_LAVKA_MCP_BROWSER_DIR", raising=False)
    monkeypatch.setenv("YANDEX_LAVKA_MCP_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("YANDEX_LAVKA_MCP_CONFIG_JSON", json.dumps({
        "cookies": {"Session_id": "synthetic-only"},
        "headers": {"X-Test": "header-never-saved"},
        "location": {"lat": 55.0, "lon": 36.0},
        "context": {"additionalData": {"street": "Старая"}, "placeId": "old",
                    "paymentMethodId": "original", "webCity": "test-region"},
    }))
    monkeypatch.setattr(LavkaClient, "list_addresses", AsyncMock(return_value=[HOME]))
    monkeypatch.setattr(LavkaClient, "list_payment_methods", AsyncMock(return_value={
        "methods": [{"id": "sample-card", "available": True}, {"id": "disabled", "available": False}],
    }))
    server._LAST_PREVIEW.clear()
    yield tmp_path
    server._LAST_PREVIEW.clear()


async def test_inline_choices_survive_independent_calls_without_copying_the_account(hosted):
    assert server._load().location.lat == 55
    assert not list(hosted.iterdir())
    assert (await server.set_payment_method("sample-card"))["ok"]
    assert server._load().context["paymentMethodId"] == "sample-card"
    assert (await server.use_address("Дом", comment="домофон"))["ok"]
    cfg = server._load()
    assert cfg.location.lat == 54 and cfg.location.lon == 45
    assert cfg.context["placeId"] == "place-one"
    assert cfg.context["additionalData"]["comment"] == "домофон"
    assert cfg.context["paymentMethodId"] == "sample-card"
    assert cfg.context["webCity"] == "test-region"
    assert (await server.set_payment_method(""))["ok"]
    assert server._load().context["paymentMethodId"] == ""
    assert server._load().context["additionalData"]["flat"] == "5"
    prefs, = hosted.iterdir()
    assert prefs.stat().st_mode & 0o077 == 0
    for value in ("cookies", "synthetic-only", "header-never-saved", "test-region", "original"):
        assert value not in prefs.read_text()


async def test_profile_restart_then_another_verified_login(hosted, monkeypatch):
    from yandex_lavka_mcp.preferences import Preferences

    profile = hosted / "login"
    profile.mkdir(mode=0o700)
    state = profile / "state.json"
    state.write_text("synthetic login")
    state.chmod(0o600)
    monkeypatch.setattr(server, "_browser_preferences", Preferences.for_login(profile))
    assert (await server.use_address("Дом"))["ok"]
    assert (await server.set_payment_method("sample-card"))["ok"]
    monkeypatch.setattr(server, "_browser_preferences", Preferences.for_login(profile))
    cfg = server._load()
    assert cfg.location.lat == 54 and cfg.context["paymentMethodId"] == "sample-card"
    assert list(hosted.iterdir()) == [profile]
    assert state.read_text() == "synthetic login"

    replacement = profile / "new"
    replacement.write_text("a different synthetic login")
    replacement.chmod(0o600)
    replacement.replace(state)
    with pytest.raises(LavkaConfigError, match="restart"):
        server._load()
    monkeypatch.setattr(server, "_browser_preferences", Preferences.for_login(profile))
    assert server._load().location.lat == 55
    assert server._load().context["paymentMethodId"] == "original"


async def test_new_inline_account_does_not_inherit_the_previous_selection(hosted, monkeypatch):
    await server.use_address("Дом")
    await server.set_payment_method("sample-card")
    monkeypatch.setenv("YANDEX_LAVKA_MCP_CONFIG_JSON", '{"location":{"lat":52,"lon":41}}')
    cfg = server._load()
    assert cfg.location.lat == 52 and cfg.context["paymentMethodId"] == ""


async def test_corrupt_or_public_preferences_fail_closed(hosted):
    await server.use_address("Дом")
    path, = hosted.iterdir()
    path.chmod(0o644)
    with pytest.raises(LavkaConfigError):
        server._load()
    path.chmod(0o600)
    path.write_text('{"private":"do not print"')
    with pytest.raises(LavkaConfigError) as exc:
        server._load()
    assert "do not print" not in str(exc.value)


async def test_failed_save_leaves_last_working_selection(hosted, monkeypatch):
    import os

    await server.use_address("Дом")
    original, = hosted.iterdir()

    def fail(*args):
        raise OSError("private diagnostic")

    monkeypatch.setattr(os, "replace", fail)
    result = await server.set_payment_method("sample-card")
    assert result["ok"] is False and "private diagnostic" not in result["error"]
    assert list(hosted.iterdir()) == [original]
    assert server._load().location.lat == 54
    assert server._load().context["paymentMethodId"] == "original"


async def test_resolve_saved_id_and_drop_old_address_when_coordinates_change(hosted):
    result = await server.set_location(address_id="home-1")
    assert result["ok"] and result["location"]["address_id"] == "home-1"
    cfg = server._load()
    assert cfg.location.lat == 54 and cfg.context["additionalData"]["street"] == "Первая"
    assert not (await server.set_location(address_id="unknown"))["ok"]
    assert server._load().location.lat == 54
    assert (await server.set_location(lat=54.2, lon=45.2))["ok"]
    assert not server._load().context["additionalData"]
    assert not server._load().context["placeId"]


async def test_payment_switch_and_reset_expire_previews(hosted):
    for choice in ("sample-card", ""):
        server._LAST_PREVIEW.update(total=100)
        assert (await server.set_payment_method(choice))["ok"]
        assert not server._LAST_PREVIEW
    assert not (await server.set_payment_method("disabled"))["ok"]
    assert server._load().context["paymentMethodId"] == ""


async def test_preview_in_flight_cannot_restore_an_old_delivery_choice(hosted, monkeypatch):
    started, resume = asyncio.Event(), asyncio.Event()

    async def preview(self):
        started.set()
        await resume.wait()
        return {"total": 100, "payment_method": {"id": "sample-card"}}

    monkeypatch.setattr(LavkaClient, "checkout_preview", preview)
    task = asyncio.create_task(server.checkout_preview())
    await asyncio.wait_for(started.wait(), 2)
    assert (await server.use_address("Дом"))["ok"]
    resume.set()
    assert not (await task)["ok"]
    assert not server._LAST_PREVIEW


async def test_ambiguous_or_incomplete_addresses_do_not_replace_working_address(hosted, monkeypatch):
    monkeypatch.setattr(LavkaClient, "list_addresses", AsyncMock(return_value=[
        HOME, {**HOME, "label": "Дом загородный", "lat": 56}, {**HOME, "label": "Офис", "lat": None},
    ]))
    assert not (await server.use_address("До"))["ok"]
    assert not (await server.use_address("   "))["ok"]
    assert (await server.use_address("Дом"))["ok"]
    assert not (await server.use_address("Офис"))["ok"]
    assert server._load().location.lat == 54


async def test_free_text_address_preserves_card_and_selected_fields(hosted, monkeypatch):
    monkeypatch.setattr(LavkaClient, "resolve_address", AsyncMock(return_value={**HOME, "text": "Тестовая улица"}))
    assert (await server.set_payment_method("sample-card"))["ok"]
    result = await server.set_delivery_address("Тест", flat="2", entrance="1")
    assert result["ok"] and result["location"]["label"] == "Тестовая улица"
    cfg = server._load()
    assert cfg.context["paymentMethodId"] == "sample-card"
    assert cfg.context["additionalData"]["flat"] == "2"
    assert cfg.context["additionalData"]["entrance"] == "1"


async def test_same_total_from_another_chat_cannot_confirm_a_different_preview(hosted, monkeypatch):
    async def preview(self):
        return {"total": 140, "cart_id": "c1", "cart_version": 3, "payment_method": {"id": "sample-card"}}

    place = AsyncMock(return_value={"payment_status": "paid"})
    monkeypatch.setattr(LavkaClient, "checkout_preview", preview)
    monkeypatch.setattr(LavkaClient, "place_order", place)
    first = await server.checkout_preview()
    assert (await server.use_address("Дом"))["ok"]
    second = await server.checkout_preview()
    assert first["preview_id"] != second["preview_id"]
    for wrong in ("", first["preview_id"]):
        assert not (await server.confirm_order(140, preview_id=wrong))["ok"]
    place.assert_not_awaited()
    assert (await server.confirm_order(140, preview_id=second["preview_id"]))["ok"]
    assert place.await_count == 1
    assert place.call_args.kwargs["expected_payment_id"] == "sample-card"
    assert place.call_args.kwargs["expected_cart_id"] == "c1"


async def test_cannot_change_preferences_during_confirmation(hosted, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def submit(self, **kwargs):
        entered.set()
        await release.wait()
        raise OSError("simulated network failure")

    monkeypatch.setattr(LavkaClient, "place_order", submit)
    monkeypatch.setattr(LavkaClient, "checkout_preview", AsyncMock(return_value={
        "total": 140, "cart_id": "cart", "cart_version": 3, "payment_method": {"id": "original"}
    }))
    quote = await server.checkout_preview()
    task = asyncio.create_task(server.confirm_order(140, preview_id=quote["preview_id"]))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        address = await server.use_address("Дом")
        payment = await server.set_payment_method("")
        assert not address["ok"] and "confirmation" in address["error"]
        assert not payment["ok"] and "confirmation" in payment["error"]
        assert not (await server.checkout_preview())["ok"]
        assert server._load().location.lat == 55
        assert server._load().context["paymentMethodId"] == "original"
    finally:
        release.set()
        await task
    assert (await server.use_address("Дом"))["ok"]
    reset = await server.set_payment_method("")
    assert reset["ok"] and "automatic" in reset["chosen"]


async def test_failed_new_preview_retires_the_previous_one(hosted, monkeypatch):
    monkeypatch.setattr(LavkaClient, "checkout_preview", AsyncMock(side_effect=[
        {"total": 140, "cart_id": "cart", "cart_version": 3, "payment_method": {"id": "original"}},
        LavkaConfigError("unavailable"),
    ]))
    assert (await server.checkout_preview())["ok"]
    assert not (await server.checkout_preview())["ok"]
    assert not server._LAST_PREVIEW

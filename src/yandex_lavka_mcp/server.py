"""FastMCP server exposing Lavka tools to Claude.

Money safety: placing an order is split into two tools. ``checkout_preview``
returns the full summary and charges nothing. ``confirm_order`` performs the
real charge and refuses unless the caller passes back the exact total from a
recent preview AND the live cart still matches that preview (same version and
total) at submit time — so the card is never charged an amount or a cart the
user did not approve. The "user said yes" step is a convention the model is
told to honour; the hard, enforced guarantee is the preview/cart match.
"""

from __future__ import annotations

import asyncio
import math
import os
import time
import uuid
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from .auth import build_token_verifier
from .browser_session import BrowserTransport, open_session
from .client import LavkaClient
from .config import Config, Location, load_config, save_config
from .errors import LavkaAuthError, LavkaConfigError, LavkaError
from .preferences import Preferences

# Host/port only matter for the HTTP transports; harmless for stdio.
_HOST = os.environ.get("YANDEX_LAVKA_MCP_HOST", "127.0.0.1")
_PORT = int(os.environ.get("YANDEX_LAVKA_MCP_PORT", "8000"))
_verifier = build_token_verifier()
_browser_transport: BrowserTransport | None = None
_browser_preferences: Preferences | None = None
_READ_ONLY = ToolAnnotations(readOnlyHint=True)

mcp = FastMCP(
    "yandex-lavka",
    host=_HOST,
    port=_PORT,
    stateless_http=True,
    token_verifier=_verifier,
    auth=_verifier.auth_settings() if _verifier else None,
)

# In-process record of the last checkout preview. confirm_order checks against
# it so the model cannot place an order it never previewed, and cannot place one
# for a total different from what the user approved.
_LAST_PREVIEW: dict[str, Any] = {}
_checkout_lock = asyncio.Lock()
_checkout_version = 0

_PRICE_TOLERANCE = 0.01
_PREVIEW_TTL_SECONDS = 180  # a confirm must follow its preview within this window


def _load() -> Config:
    config = load_config()
    if prefs := _browser_preferences or Preferences.for_inline():
        prefs.apply(config)
    return config


def _invalidate_preview() -> None:
    global _checkout_version
    _checkout_version += 1
    _LAST_PREVIEW.clear()


def _ensure_idle() -> None:
    if _checkout_lock.locked():
        raise LavkaConfigError("Cart update or order confirmation in progress. Wait for it to finish.")


async def _cart_write(fn):
    _ensure_idle()
    async with _checkout_lock:
        _invalidate_preview()
        return await _with_client(fn)


def _save_choice(config: Config, *, payment: bool = False) -> None:
    _ensure_idle()
    if prefs := _browser_preferences or Preferences.for_inline():
        prefs.save(config, payment=payment)
    else:
        save_config(config)
    _invalidate_preview()


def _err(exc: Exception) -> dict[str, Any]:
    return {"ok": False, "error": str(exc)}


async def _with_client(fn, *, require_location: bool = True):
    config = _load()
    if _browser_transport is None and not config.is_authenticated():
        raise LavkaError(
            "Not signed in. Run the one-time cookie capture (see README) and set "
            "your session with the setup tooling first."
        )
    if require_location and not config.location.is_set():
        raise LavkaError(
            "No delivery location set. Use set_delivery_address(\"город, улица, дом\"), "
            "use_address(name), or set_location(lat, lon) first."
        )
    async with LavkaClient(config, transport=_browser_transport) as client:
        return await fn(client)


# -- setup / status --------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
async def lavka_status() -> dict[str, Any]:
    """Check sign-in and the delivery location. Read-only.

    A history lookup verifies access without returning any orders.
    authenticated is null if a captcha or network issue prevents verification.
    """
    config = _load()
    configured = _browser_transport is not None or config.is_authenticated()
    result = {
        "session_configured": configured,
        "authenticated": False,
        "location_set": config.location.is_set(),
        "location": config.location.to_dict() if config.location.is_set() else None,
        "base_url": config.base_url or "default",
    }
    if configured:
        try:
            async with LavkaClient(config, transport=_browser_transport) as client:
                await client.order_history(limit=1)
            result["authenticated"] = True
        except LavkaAuthError as exc:
            result["error"] = str(exc)
        except LavkaError as exc:
            result.update(authenticated=None, error=str(exc))
    return result


@mcp.tool()
async def set_location(
    lat: float | None = None,
    lon: float | None = None,
    address_id: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Set the delivery location (required before catalog/cart calls).

    Provide either lat+lon coordinates or a saved address_id. Persists to config.
    """
    if address_id:
        if lat is not None or lon is not None:
            return _err(ValueError("Provide coordinates or an address_id, not both."))
        try:
            addresses = await _with_client(lambda c: c.list_addresses(), require_location=False)
        except Exception as exc:
            return _err(exc)
        matches = [a for a in addresses if a.get("address_id") == address_id]
        if len(matches) != 1:
            return _err(ValueError("Unknown or ambiguous saved address. Check list_addresses."))
        source = matches[0]
    else:
        source = {"lat": lat, "lon": lon}
    return _save_address(source, label=label)


def _save_address(
    source: dict[str, Any], *, label: str | None = None,
    flat: str | None = None, entrance: str | None = None, comment: str | None = None,
) -> dict[str, Any]:
    lat, lon = source.get("lat"), source.get("lon")
    if not (isinstance(lat, (int, float)) and -90 <= lat <= 90
            and isinstance(lon, (int, float)) and -180 <= lon <= 180):
        return _err(ValueError("Provide valid lat+lon or a saved address with coordinates."))
    try:
        config = _load()
        config.location = Location(
            lat=lat, lon=lon, address_id=source.get("address_id"),
            label=label or source.get("label") or source.get("text"),
        )
        fields = ("city", "street", "house", "flat", "entrance", "floor", "comment")
        address = {k: str(source[k]) for k in fields if source.get(k) not in (None, "")}
        for key, value in (("flat", flat), ("entrance", entrance), ("comment", comment)):
            if value is not None:
                address[key] = value
        config.context.update(
            additionalData=address, placeId=source.get("place_id") or "", country=source.get("country") or "Россия",
        )
        _save_choice(config)
    except LavkaConfigError as exc:
        return _err(exc)
    return {"ok": True, "location": config.location.to_dict(), "address": address}


@mcp.tool(annotations=_READ_ONLY)
async def list_addresses() -> dict[str, Any]:
    """List your saved Lavka delivery addresses (by name). Read-only.

    Use a returned `label` with use_address to switch delivery to that place.
    """
    try:
        addresses = await _with_client(lambda c: c.list_addresses(), require_location=False)
        return {"ok": True, "addresses": addresses}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def use_address(
    name: str, flat: str | None = None, entrance: str | None = None, comment: str | None = None
) -> dict[str, Any]:
    """Switch delivery to one of your saved addresses, matched by name.

    Catalog, cart and prices are location-scoped, so this re-points everything.
    A saved address carries city/street/house; pass flat/entrance/comment if the
    order needs them.
    """
    key = name.strip().casefold()
    if not key:
        return _err(ValueError("Provide a saved address name."))
    try:
        addresses = await _with_client(lambda c: c.list_addresses(), require_location=False)
    except Exception as exc:
        return _err(exc)
    candidates = [(a, [(a.get(k) or "").casefold() for k in ("label", "full_address")]) for a in addresses]
    matches = [a for a, names in candidates if key in names]
    if not matches:
        matches = [a for a, names in candidates if any(key in n for n in names)]
    if len(matches) != 1:
        return _err(ValueError("Choose a unique saved address. Check list_addresses or use set_location with address_id."))
    return _save_address(matches[0], flat=flat, entrance=entrance, comment=comment)


@mcp.tool()
async def set_delivery_address(
    query: str, flat: str | None = None, entrance: str | None = None, comment: str | None = None
) -> dict[str, Any]:
    """Set delivery to ANY address by free text — works for a new city.

    Resolves the address to coordinates + city/street/house via Lavka's own geo
    search. Example: set_delivery_address("Казань, улица Баумана, 1", flat="12").
    """
    try:
        resolved = await _with_client(lambda c: c.resolve_address(query), require_location=False)
    except Exception as exc:
        return _err(exc)
    result = _save_address(resolved, label=resolved.get("text"), flat=flat, entrance=entrance, comment=comment)
    if result["ok"]:
        result["resolved"] = resolved.get("text")
    return result


# -- catalog ---------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
async def search_products(query: str, limit: int = 20) -> dict[str, Any]:
    """Search the Lavka catalog at the current delivery location. Read-only.

    Each result has an `id` (use it with add_to_cart) and a `slug`; get_product
    takes either.
    """
    try:
        results = await _with_client(lambda c: c.search(query, limit=limit))
        return {"ok": True, "query": query, "products": results}
    except Exception as exc:  # noqa: BLE001 - surface as tool result
        return _err(exc)


@mcp.tool(annotations=_READ_ONLY)
async def get_product(product: str) -> dict[str, Any]:
    """Get price, size, stock, nutrition, ingredients and allergens. Read-only.

    `product` is an `id` or `slug` from a search result, or a Lavka link (a
    lavka.yandex.ru/good/... page or a shared ...?item=<id> link).

    `composition_source` identifies the `composition` as the full ingredient list
    ("full"), a shortened AI summary ("ai_summary"), or null if unavailable.
    `description_blocks` includes shelf life and producer when supplied. `allergens`
    lists Lavka's tags or is null if unknown. Never infer allergen safety from
    missing tags or a summary.

    `nutrition` is the КБЖУ block exactly as the product card shows it, numbers
    as Lavka gives them (nothing recomputed), or null when the card has none
    (non-food items):
    - `per_100g`: {kcal, protein, fat, carbs} per 100 g, or null.
    - `per_portion`: the same per the card's other tab, with its `label`
      ("Всё блюдо", "На упаковку", "На 50 г", ...), or null if the card has
      only one tab.
    - `default_basis`: the only tab ("per_100g" / "per_portion") when the card
      has one; null when it has both (Lavka doesn't say which one opens).
    - `portion_grams`: the portion's weight when the card states it (from the
      label, or the item's weight for a whole dish/pack), else null.
    - `warning`: null, or a note that per_portion doesn't follow from per_100g
      for that weight — Lavka's own data is wrong then; don't log it blindly.
    """
    try:
        product_info = await _with_client(lambda c: c.get_product(product))
        return {"ok": True, "product": product_info}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool(annotations=_READ_ONLY)
async def list_categories(layout_slug: str = "grocery") -> dict[str, Any]:
    """Browse the Lavka catalog menu: category groups with their categories.

    Returns every `group` (id, title) and its `categories` (id, title) — use a
    category id with get_category_products. `layout_slug` picks the storefront:
    "grocery" (default) is the main food catalog; hubs like "pharmacy" (Аптека)
    and "pet_store" (Зоотовары) have their own. Read-only.
    """
    try:
        tree = await _with_client(lambda c: c.get_category_tree(layout_slug=layout_slug))
        return {"ok": True, **tree}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool(annotations=_READ_ONLY)
async def get_category_group(
    group_id: str, layout_slug: str = "grocery"
) -> dict[str, Any]:
    """List the categories inside one catalog group, by group id.

    Group ids come from list_categories (each group carries an id). Read-only.
    """
    try:
        group = await _with_client(
            lambda c: c.get_category_group(group_id, layout_slug=layout_slug)
        )
        return {"ok": True, **group}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool(annotations=_READ_ONLY)
async def get_category_products(
    category_id: str,
    subcategory: str | None = None,
    limit: int = 50,
    group_id: str | None = None,
    layout_slug: str = "grocery",
) -> dict[str, Any]:
    """List products in a catalog category. Read-only.

    Get `category_id` from list_categories or get_category_group. Returns the
    category's `subcategories` (id, title, product_count) plus up to `limit`
    products sorted as Lavka shows them — raise the limit to page further using
    `total_products`. Each result's `id` works with add_to_cart and its `slug`
    with get_product.

    Pass `subcategory` (an id or title from the result) to see only that shelf.
    `group_id`/`layout_slug` are only needed for non-grocery storefronts; without
    group_id the parent group is resolved via one extra lookup.
    """
    try:
        result = await _with_client(
            lambda c: c.get_category(
                category_id,
                group_id=group_id,
                subcategory=subcategory,
                limit=limit,
                layout_slug=layout_slug,
            )
        )
        return {"ok": True, **result}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# -- cart ------------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
async def view_cart() -> dict[str, Any]:
    """Show the current cart contents and running total. Read-only.

    The cart also reports order-readiness. Watch these:
    - `warning`: a plain-language problem to fix (or null). If set, act on it.
    - each item's `unavailable_on_depot`: true = it's in the cart but CANNOT be
      ordered from the current store (only in «Большая Лавка», or sold out here).
    - `available_for_checkout`: false = the order can't be placed as-is.
    Remove/replace flagged items with update_cart_item(product_id, 0) before
    checkout.
    """
    try:
        cart = await _with_client(lambda c: c.get_cart())
        return {"ok": True, "cart": cart}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def add_to_cart(
    product_id: str, quantity: int = 1, price: float | None = None
) -> dict[str, Any]:
    """Add a product to the cart (increments if already present). No charge.

    `product_id` is the `id` from a search result. Pass `price` from the same
    search result when available (Lavka validates it on cart writes).

    IMPORTANT: search can return items that are only stocked in «Большая Лавка»
    (a different store) — they add fine but can't be ordered from the current
    one. After adding, check the returned cart's `warning` and each item's
    `unavailable_on_depot`; drop any flagged item with update_cart_item(id, 0).
    """
    try:
        cart = await _cart_write(lambda c: c.add_to_cart(product_id, quantity, price=price))
        return {"ok": True, "cart": cart}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def update_cart_item(product_id: str, quantity: int) -> dict[str, Any]:
    """Set the exact quantity of a cart item. quantity=0 removes it. No charge."""
    try:
        cart = await _cart_write(lambda c: c.set_cart_item(product_id, quantity))
        return {"ok": True, "cart": cart}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def clear_cart() -> dict[str, Any]:
    """Remove everything from the cart. No charge."""
    try:
        cart = await _cart_write(lambda c: c.clear_cart())
        return {"ok": True, "cart": cart}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


# -- checkout (two-step) ---------------------------------------------------


@mcp.tool()
async def checkout_preview() -> dict[str, Any]:
    """Preview the order: items, delivery fee, ETA, address, payment, TOTAL.

    Charges NOTHING. Show the returned total to the user and ask them to confirm
    it out loud before calling confirm_order. Always run this before confirming.

    If the summary has a `warning`, or `available_for_checkout` is false, or any
    item has `unavailable_on_depot: true`, the order will be REFUSED — fix the
    cart (remove/replace those items) and preview again before confirming.
    """
    try:
        _ensure_idle()
        _invalidate_preview()
        version = _checkout_version
        summary = await _with_client(lambda c: c.checkout_preview())
        if version != _checkout_version:
            return _err(LavkaError("Checkout changed. Re-run checkout_preview."))
        preview_id = uuid.uuid4().hex
        _LAST_PREVIEW.update(summary, _ts=time.time(), preview_id=preview_id)
        return {
            "ok": True,
            "summary": summary,
            "preview_id": preview_id,
            "next_step": (
                "Show the address, card and total to the user and get an explicit yes. "
                "Pass this preview_id and the exact confirmed_total to confirm_order."
            ),
        }
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def confirm_order(confirmed_total: float, preview_id: str) -> dict[str, Any]:
    """Place the order and CHARGE the card. Irreversible — real money.

    Call ONLY after checkout_preview was run and the user explicitly said yes to
    the previewed total. Pass the preview_id from that exact preview and its
    total as confirmed_total. Never substitute a different preview. The order is
    refused unless: a preview was run recently, confirmed_total matches it, and —
    critically — the live cart still matches the previewed cart at submit time
    (same version and total). If anything drifted, nothing is charged and you
    must preview + confirm again.

    Returns the order id and payment_status. "wait_user_action" means the bank
    requires 3-D Secure — give the user redirect_url to finish paying.
    cancel_order cancels.
    """
    if not _LAST_PREVIEW:
        return _err(
            LavkaError(
                "No fresh checkout preview. Run checkout_preview first, show the "
                "user the total, and confirm before ordering."
            )
        )
    if not preview_id or preview_id != _LAST_PREVIEW.get("preview_id"):
        return _err(LavkaError("This checkout preview is no longer current. Preview and confirm again."))
    age = time.time() - float(_LAST_PREVIEW.get("_ts") or 0)
    if age > _PREVIEW_TTL_SECONDS:
        _LAST_PREVIEW.clear()
        return _err(
            LavkaError(
                "The checkout preview is stale (older than "
                f"{_PREVIEW_TTL_SECONDS}s). Re-run checkout_preview and confirm again."
            )
        )
    preview_total = _LAST_PREVIEW.get("total")
    if preview_total is None:
        return _err(LavkaError("Preview had no total; re-run checkout_preview."))
    if not math.isfinite(confirmed_total) or not math.isfinite(preview_total):
        return _err(LavkaError("Invalid total. Re-run checkout_preview."))
    if abs(float(confirmed_total) - float(preview_total)) > _PRICE_TOLERANCE:
        return _err(
            LavkaError(
                f"Confirmed total {confirmed_total} does not match the previewed "
                f"total {preview_total}. Re-run checkout_preview and confirm the "
                "current amount."
            )
        )
    expected_version = _LAST_PREVIEW.get("cart_version")
    expected_payment = (_LAST_PREVIEW.get("payment_method") or {}).get("id") or ""
    expected_cart = _LAST_PREVIEW.get("cart_id")
    if not expected_cart or expected_version is None or not expected_payment:
        return _err(LavkaError("Incomplete cart or payment information. Re-run checkout_preview."))
    try:
        result = await _cart_write(
            lambda c: c.place_order(
                confirmed_total=float(confirmed_total), expected_cart_version=expected_version,
                expected_payment_id=expected_payment, expected_cart_id=expected_cart,
            )
        )
        status = result.get("payment_status")
        note = None
        if status == "wait_user_action" and result.get("redirect_url"):
            note = (
                "Order created but the bank requires 3-D Secure. Open redirect_url "
                "to finish paying, or cancel_order to cancel."
            )
        elif status not in ("success", "paid", "hold"):
            note = (
                f"Order created (payment status: {status}). Payment may not be "
                "complete — check the Lavka app; cancel_order can cancel."
            )
        return {"ok": True, "order": result, "note": note}
    except Exception as exc:  # noqa: BLE001
        return _err(LavkaError(f"{exc} Check order_history before trying again with a new preview."))


@mcp.tool()
async def cancel_order(order_id: str) -> dict[str, Any]:
    """Cancel an order by id (e.g. one returned by confirm_order/active_orders)."""
    try:
        result = await _with_client(lambda c: c.cancel_order(order_id), require_location=False)
        return {"ok": bool(result.get("cancelled")), "result": result}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool(annotations=_READ_ONLY)
async def list_payment_methods() -> dict[str, Any]:
    """List the user's saved cards and which is the default. Read-only.

    Use a returned `id` with set_payment_method to choose which card an order
    charges. Check checkout_preview for the actual payment method.
    """
    try:
        info = await _with_client(lambda c: c.list_payment_methods())
        return {"ok": True, **info}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool()
async def set_payment_method(card_id: str) -> dict[str, Any]:
    """Choose which saved card orders will charge (persists). Pass an `id` from
    list_payment_methods. An empty string clears the override. Check the card
    selected automatically by Lavka in checkout_preview before confirming.
    """
    try:
        chosen = None
        if card_id:
            methods = (await _with_client(lambda c: c.list_payment_methods())).get("methods") or []
            chosen = next((m for m in methods if m.get("id") == card_id), None)
            if not chosen or not chosen.get("available"):
                return _err(ValueError("Unknown or unavailable card. Check list_payment_methods."))
        config = _load()
        config.context["paymentMethodId"] = card_id
        _save_choice(config, payment=True)
    except Exception as exc:
        return _err(exc)
    return {"ok": True, "chosen": chosen or "automatic (check checkout_preview)"}


# -- orders ----------------------------------------------------------------


@mcp.tool(annotations=_READ_ONLY)
async def active_orders() -> dict[str, Any]:
    """Currently tracked orders with status and ETA. Read-only.

    Covers in-progress orders (Lavka's order-tracking feed); past orders are in
    order_history.
    """
    try:
        orders = await _with_client(lambda c: c.tracked_orders())
        return {"ok": True, "orders": orders}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool(annotations=_READ_ONLY)
async def order_history(limit: int = 20, last_order_id: str | None = None) -> dict[str, Any]:
    """List past orders with items, totals, dates and statuses, newest first. Read-only.

    Request a positive limit. Pass next_cursor as last_order_id to fetch the next
    page. A null cursor means the end. is_failed is null when Lavka omits it.
    """
    if limit < 1:
        return {"ok": False, "error": "limit must be positive."}
    try:
        orders = await _with_client(
            lambda c: c.order_history(limit=limit + 1, last_order_id=last_order_id),
            require_location=False,
        )
        cursor = orders[limit - 1]["order_id"] if len(orders) > limit else None
        return {"ok": True, "orders": orders[:limit], "next_cursor": cursor}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


@mcp.tool(annotations=_READ_ONLY)
async def get_order(order_id: str) -> dict[str, Any]:
    """Get one order with items, totals, currency, address and status. Read-only.

    Pass an order_id from order_history or active_orders.
    """
    try:
        order = await _with_client(
            lambda c: c.get_order(order_id), require_location=False
        )
        return {"ok": True, "order": order}
    except Exception as exc:  # noqa: BLE001
        return _err(exc)


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", ""}


async def _run_with_login(directory: Path) -> None:
    """Keep the account fixed across tool calls, including preview and submit."""
    global _browser_transport, _browser_preferences
    preferences = Preferences.for_login(directory)
    async with open_session(directory) as transport:
        _browser_preferences = preferences
        _browser_transport = transport
        try:
            await mcp.run_streamable_http_async()
        finally:
            _browser_transport = None
            _browser_preferences = None
            _invalidate_preview()


def run() -> None:
    # stdio for local clients; streamable-http for a remote (phone/claude.ai) deploy.
    transport = os.environ.get("YANDEX_LAVKA_MCP_TRANSPORT", "stdio")
    # Fail closed: a network-exposed HTTP transport that can spend real money MUST
    # be authenticated. Refuse to start otherwise (override only with an explicit
    # opt-out if you front it with your own auth).
    exposed = transport != "stdio" and _HOST not in _LOOPBACK_HOSTS
    opted_out = os.environ.get("YANDEX_LAVKA_MCP_ALLOW_INSECURE") == "1"
    if exposed and _verifier is None and not opted_out:
        raise SystemExit(
            "Refusing to start: transport is network-exposed HTTP but no OAuth is "
            "configured (this endpoint places real orders). Set "
            "YANDEX_LAVKA_MCP_OAUTH_ISSUER (see README 'Remote deploy'), or set "
            "YANDEX_LAVKA_MCP_ALLOW_INSECURE=1 if it's fronted by your own auth."
        )
    directory = os.environ.get("YANDEX_LAVKA_MCP_BROWSER_DIR")
    if directory is not None:
        if not directory.strip():
            raise SystemExit("The server login directory cannot be empty.")
        if transport != "streamable-http" or not _verifier or not _verifier.allowed_subjects:
            raise SystemExit("Server login requires streamable HTTP, OAuth and YANDEX_LAVKA_MCP_OAUTH_SUBJECTS.")
        try:
            asyncio.run(_run_with_login(Path(directory)))
        except LavkaConfigError as exc:
            raise SystemExit(str(exc)) from None
    else:
        mcp.run(transport=transport)

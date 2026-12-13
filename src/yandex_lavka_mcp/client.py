"""Low-level async client for the Lavka internal web API.

Request bodies and response shapes below were captured live from
``lavka.yandex.ru`` (logged-in session, 2026-07-19). Every public method returns
a small trimmed dict — never the raw Lavka payload, which is large.

Key facts baked in:
- Location is ``[lon, lat]`` (note the order).
- Search returns products under ``cacheProducts``; each product's ``id`` is the
  hash used to add it to the cart, and ``deepLink`` is its slug. The
  product-detail call takes either.
- Cart writes need the current ``cartId`` + ``cartVersion`` (read them from the
  cart first) plus a fresh ``idempotencyToken``.
- Order totals live in the cart response (``totalItemsPrice`` /
  ``totalPriceValue``), not in a dedicated checkout endpoint.
"""

from __future__ import annotations

import asyncio
import html
import math
import re
import uuid
from typing import Any
from urllib.parse import quote, unquote

import httpx

from .config import Config
from .endpoints import resolve_base_url, resolve_endpoint
from .errors import LavkaApiError, LavkaAuthError, LavkaConfigError

_DEFAULT_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    ),
    "Origin": "https://lavka.yandex.ru",
    "Referer": "https://lavka.yandex.ru/",
    "X-Requested-With": "XMLHttpRequest",
}

_MAX_RETRIES = 2
_RETRY_BACKOFF_SECONDS = 0.5
_PRICE_TOLERANCE = 0.01  # RUB; drift beyond this between preview and submit aborts the order
_CART_CONFLICT_RETRIES = 3  # re-read + retry on cartVersion 409 (shared-cart concurrency)

# The Lavka cart is ONE shared server-side resource per account. Serialize this
# process's own cart writes so parallel tool calls don't self-collide on the
# optimistic-concurrency version; cross-process collisions are handled by the
# 409 re-read/retry in _cart_mutate.
_CART_WRITE_LOCK = asyncio.Lock()

# Lavka uses separate anti-CSRF tokens for the auth proxy and the web backend.
_CSRF_BFF_RE = re.compile(r'"csrfToken"\s*:\s*"([^"]+)"')
_CSRF_AUTH_PROXY_RE = re.compile(r'"authProxyCsrfToken"\s*:\s*"([^"]+)"')
_TRUSTED_USER_RE = re.compile(r'"trustedUser"\s*:\s*(true|false)')
_INVALID_SESSION_RE = re.compile(r'"passportInfo"\s*:\s*\{\s*"status"\s*:\s*"INVALID"')
_PROXY_COOKIE = "lavka__auth-proxy-ct"
_SESSION_HEADERS = {"cookie", "x-csrf-token", "x-csrf-token-bff", "x-grocery-trusted-user"}


def _pick(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def _dig(data: Any, *keys: str) -> Any:
    """Recursively dive into nested dicts by keys; returns None on any miss."""
    cur = data
    for k in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def _clean_text(text: Any) -> str:
    """Lavka marks up titles for the browser: soft hyphens, <notr>…</notr>, &laquo;."""
    return html.unescape(re.sub(r"</?notr>", "", str(text or "").replace("\xad", "")))


def _to_amount(value: Any) -> float | None:
    """Normalize a Lavka price value (str/int/float/None) to a float."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(" ", "").replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return None


_PFC_FIELDS = {"calories": "kcal", "protein": "protein", "fat": "fat", "carbohydrate": "carbs"}
_WEIGHT_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(кг|г)\b", re.IGNORECASE)


def _grams(text: Any) -> float | None:
    """A weight written as "50 г" / "1,2 кг", in grams; None for anything else."""
    m = _WEIGHT_RE.search(str(text or ""))
    if not m:
        return None
    value = float(m.group(1).replace(",", "."))
    return value * 1000 if m.group(2).lower() == "кг" else value


def _product_ref(ref: str) -> str:
    """A product id, slug or Lavka link -> what the product API takes (id or slug)."""
    text = unquote(ref.strip())
    # Share links: .../external?service=grocery&href=?item=<id>:st-md...
    m = re.search(r"[?&]item=([0-9A-Za-z]+)", text)
    if m:
        return m.group(1)
    m = re.search(r"/good/([^/?#]+)", text)
    return m.group(1) if m else text


def _new_idempotency_token() -> str:
    return uuid.uuid4().hex


class LavkaClient:
    """Async client. Use as an async context manager."""

    def __init__(self, config: Config, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._config = config
        self._transport = transport
        self._base_url = resolve_base_url(config.base_url)
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "LavkaClient":
        self._csrf_token: str | None = None
        self._csrf_bff: str | None = None
        self._trusted_user: str | None = None
        self._session_invalid = False
        headers = dict(_DEFAULT_HEADERS)
        if self._transport is None:
            headers.update((k, v) for k, v in self._config.headers.items() if k.lower() not in _SESSION_HEADERS)
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            cookies=self._config.cookies if self._transport is None else None,
            transport=self._transport,
            timeout=httpx.Timeout(20.0),
            follow_redirects=False,  # Never forward credentials or replay a submit on 307/308.
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # -- context / request plumbing ---------------------------------------

    def _position(self) -> dict[str, Any]:
        loc = self._config.location
        if loc.lat is not None and loc.lon is not None:
            return {"location": [loc.lon, loc.lat]}  # [lon, lat]
        return {}

    def _ctx(self, key: str, default: Any = None) -> Any:
        return self._config.context.get(key, default)

    def _base_body(self) -> dict[str, Any]:
        """Fields Lavka wants on nearly every call."""
        body: dict[str, Any] = {
            "depotType": self._ctx("depotType", "regular"),
            "currencySign": self._ctx("currencySign", "₽"),
        }
        pos = self._position()
        if pos:
            body["position"] = pos
        ad = self._ctx("additionalData")
        if ad:
            body["additionalData"] = ad
        return body

    def _lavka_headers(self) -> dict[str, str]:
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "X-Lavka-Web-Locale": str(self._ctx("locale", "ru-RU")),
            "X-Lavka-Web-City": str(self._ctx("webCity", "213")),
            "X-Captcha-Service": "lavka",
            "X-Captcha-Language": "ru",
        }
        if self._csrf_token:
            headers["X-CSRF-Token"] = self._csrf_token
        if self._csrf_bff:
            headers["X-CSRF-Token-Bff"] = self._csrf_bff
        if self._trusted_user:
            headers["X-Grocery-Trusted-User"] = self._trusted_user
        return headers

    def _set_proxy_token(self, token: str | None) -> None:
        """Keep the header and the browser's proxy cookie in sync."""
        assert self._client is not None
        cookies = self._client.cookies
        if not token:
            # A host-scoped Set-Cookie can coexist with the unscoped config copy.
            for cookie in cookies.jar:
                if cookie.name == _PROXY_COOKIE and not cookie.is_expired():
                    token = cookie.value
        if token and not re.fullmatch(r"[!-~]+", token):
            raise LavkaApiError("Invalid CSRF token response.")
        self._csrf_token = token
        if token:
            cookies.delete(_PROXY_COOKIE)
            cookies.set(_PROXY_COOKIE, token, domain=self._client.base_url.host)

    async def _auth_get(self, path: str) -> Any:
        """Fetch a session prerequisite without entering the API retry loop."""
        assert self._client is not None
        try:
            resp = await self._client.get(path, headers=self._lavka_headers() if path != "/" else {})
        except httpx.HTTPError as exc:
            raise LavkaApiError("Network error refreshing the Lavka session.") from exc
        data = None
        if path != "/" or resp.content.lstrip().startswith(b"{"):
            data = self._json_response(resp, path)
        self._check_status(resp, path)
        return resp.text if path == "/" else data

    async def _ensure_csrf(self, *, force: bool = False) -> None:
        """Read both tokens and the trusted-user flag from the same page load."""
        if self._csrf_token and self._csrf_bff and not force:
            return
        page = await self._auth_get("/")
        proxy = _CSRF_AUTH_PROXY_RE.search(page)
        bff = _CSRF_BFF_RE.search(page)
        trusted = _TRUSTED_USER_RE.search(page)
        self._set_proxy_token(proxy.group(1) if proxy else None)
        self._csrf_bff = bff.group(1) if bff else None
        self._trusted_user = trusted.group(1) if trusted else None
        self._session_invalid = bool(_INVALID_SESSION_RE.search(page))

    async def _refresh_auth_proxy_token(self) -> None:
        """Refresh the proxy token only when Lavka explicitly rejects it."""
        sk = _dig(await self._auth_get("/api/v2/csrf_token"), "sk")
        if not isinstance(sk, str) or not sk:
            raise LavkaApiError("Invalid CSRF token response.")
        self._set_proxy_token(sk)

    def _check_status(self, resp: httpx.Response, name: str) -> None:
        """Report a signed-out history page as such, even though it returns 404."""
        if resp.status_code in (401, 403) or (
            resp.status_code == 404 and self._session_invalid and name in ("order_history", "order_detail")
        ):
            raise LavkaAuthError(
                f"Lavka session is not authorized (HTTP {resp.status_code}). "
                + ("Renew the server login." if self._transport else "Re-capture your Yandex cookies.")
            )
        if not resp.is_success:
            raise LavkaApiError(
                f"Lavka API error on {name}: HTTP {resp.status_code}", status=resp.status_code
            )

    @staticmethod
    def _json_response(resp: httpx.Response, name: str) -> Any:
        """Keep upstream bodies private and distinguish captcha pages from data."""
        try:
            data = resp.json()
        except ValueError as exc:
            if not resp.is_success:
                return None  # Let the HTTP status determine retries and errors.
            raise LavkaApiError(f"Non-JSON response from {name}.") from exc
        if _dig(data, "type") == "captcha":
            raise LavkaApiError(
                f"Yandex anti-bot returned a captcha instead of data on {name}. "
                "Complete the captcha on the server's network (see README)."
            )
        return data

    async def _call(
        self,
        name: str,
        payload: dict[str, Any] | None = None,
        *,
        retry: bool = True,
        params: dict[str, Any] | None = None,
        path_params: dict[str, Any] | None = None,
    ) -> Any:
        if self._client is None:
            raise LavkaConfigError("Client used outside of an async context.")
        spec = resolve_endpoint(name, self._config.endpoints)
        method = spec["method"].upper()
        # Resolve path placeholders and query params once, before the retry
        # loop, so retries reuse the same values.
        path = spec["path"]
        if path_params:
            path = path.format(
                **{k: quote(str(v), safe="") for k, v in path_params.items()}
            )
        kwargs: dict[str, Any] = {}
        if payload is not None and method != "GET":
            kwargs["json"] = payload
        if params is not None:
            kwargs["params"] = params

        # Non-idempotent writes (placing an order) must NOT be retried: a lost
        # response on a retried request could submit the order twice.
        max_retries = _MAX_RETRIES if retry else 0
        await self._ensure_csrf()
        csrf_refreshed = False
        attempt = 0
        while True:
            try:
                resp = await self._client.request(
                    method, path, headers=self._lavka_headers(), **kwargs
                )
            except httpx.HTTPError as exc:
                if attempt < max_retries:
                    attempt += 1
                    await asyncio.sleep(_RETRY_BACKOFF_SECONDS * attempt)
                    continue
                raise LavkaApiError(f"Network error calling {name}.") from exc

            data = self._json_response(resp, name)
            if resp.status_code in (401, 403) and not csrf_refreshed and name != "order_create":
                csrf_refreshed = True
                if (
                    _dig(data, "code") == "INVALID_CSRF_TOKEN"
                    or _dig(data, "data", "code") == "INVALID_CSRF_TOKEN"
                    or _dig(data, "data", "message") == "[Csrf] Invalid token"
                ):
                    await self._refresh_auth_proxy_token()
                else:
                    await self._ensure_csrf(force=True)
                continue
            if resp.status_code >= 500 and attempt < max_retries:
                attempt += 1
                await asyncio.sleep(_RETRY_BACKOFF_SECONDS * attempt)
                continue
            self._check_status(resp, name)
            return data

    # -- trimming ----------------------------------------------------------

    @staticmethod
    def _trim_product(item: dict[str, Any]) -> dict[str, Any]:
        return {
            # `id` (a hash) is what add_to_cart needs; get_product takes it or the
            # `slug` (deepLink, the product page's path).
            "id": _pick(item, "id", "product_id"),
            "slug": _pick(item, "deepLink", "slug", "productId"),
            "title": _clean_text(_pick(item, "title", "name")),
            "price": _to_amount(_pick(item, "currentPrice", "price", "pricePerItem")),
            "old_price": _to_amount(_pick(item, "oldPrice", "old_price")),
            "quantity_label": _pick(item, "amount", "quantity", "weight", default=""),
            "in_stock": _pick(item, "available", "in_stock", "inStock", default=True),
        }

    @staticmethod
    def _trim_category(info: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": _pick(info, "id"),
            "title": _clean_text(info.get("title")),
            "slug": _pick(info, "deepLink"),
            "available": bool(_pick(info, "available", default=True)),
        }

    @staticmethod
    def _trim_cart_item(item: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": _pick(item, "id", "product_id"),
            "title": _clean_text(_pick(item, "title", "name")),
            "quantity": _pick(item, "quantity", "count", "qty", default=1),
            "price": _to_amount(_pick(item, "currentPrice", "price")),
            "quantity_label": _pick(item, "amount", "weight", default=""),
            # True = in the cart but NOT orderable from the current depot (it's
            # only stocked in "Большая Лавка"/supermarket, or sold out here).
            "unavailable_on_depot": bool(_pick(item, "isUnavailableOnDepot", default=False)),
        }

    def _normalize_cart(self, raw: Any) -> dict[str, Any]:
        data = raw.get("cart") if isinstance(raw, dict) and "cart" in raw else raw
        data = data if isinstance(data, dict) else {}
        items = data.get("items") if isinstance(data.get("items"), list) else []
        items = [i for i in items if isinstance(i, dict)]
        if not items:
            return {
                "cart_id": _pick(data, "cartId"),
                "cart_version": _pick(data, "cartVersion"),
                "items": [],
                "item_count": 0,
                "subtotal": 0.0,
                "discount": 0.0,
                "delivery_fee": 0.0,
                "total": 0.0,
                "eta": None,
                "available_for_checkout": None,
                "checkout_blocked_reason": None,
                "unavailable_items": [],
                "warning": None,
            }
        # Real breakdown from explicit cart fields (not inferred):
        #   total = subtotal - discount + delivery
        subtotal = _to_amount(_pick(data, "totalItemsPrice", "totalItemsPriceValue"))
        total = _to_amount(_pick(data, "totalPriceValue", "totalPrice"))
        discount = _to_amount(_pick(data, "totalDiscountValue")) or 0.0
        order_conditions = data.get("orderConditions") if isinstance(data.get("orderConditions"), dict) else {}
        delivery = _to_amount(_pick(order_conditions, "deliveryCost", "fullDeliveryCost"))
        if delivery is None and subtotal is not None and total is not None:
            # Fallback if the explicit field is missing.
            delivery = max(0.0, round(total - subtotal + discount, 2))
        trimmed = [self._trim_cart_item(it) for it in items]
        unavailable = [i["title"] for i in trimmed if i.get("unavailable_on_depot")]
        available_for_checkout = _pick(data, "availableForCheckout")
        blocked_reason = _pick(data, "checkoutUnavailableReason")
        # A plain-language warning the model reads and acts on (not just a flag).
        warning = None
        if unavailable:
            warning = (
                "These items are in the cart but CANNOT be ordered from the current "
                "store — they exist only in «Большая Лавка» (the big store) or are "
                f"sold out here: {', '.join(unavailable)}. Remove or replace them "
                "(update_cart_item(..., 0)) before checkout, or the order will fail."
            )
        elif available_for_checkout is False:
            warning = (
                "The cart cannot be checked out right now"
                + (f" (reason: {blocked_reason})" if blocked_reason else "")
                + ". Fix the flagged items before ordering."
            )
        return {
            "cart_id": _pick(data, "cartId"),
            "cart_version": _pick(data, "cartVersion"),
            "items": trimmed,
            "item_count": _pick(data, "totalItemsCount", default=len(items)),
            "subtotal": subtotal,
            "discount": discount,
            "delivery_fee": delivery,
            "total": total,
            "eta": _pick(order_conditions, "eta"),
            # Ordering-readiness: available_for_checkout False => don't try to order.
            "available_for_checkout": available_for_checkout,
            "checkout_blocked_reason": blocked_reason,
            "unavailable_items": unavailable,
            "warning": warning,
        }

    @staticmethod
    def _payment_method(raw: dict[str, Any]) -> dict[str, Any] | None:
        pm = raw.get("paymentMethod") if isinstance(raw.get("paymentMethod"), dict) else None
        if not pm:
            return None
        card = _dig(pm, "meta", "card") or {}
        return {
            "type": pm.get("type"),
            "id": pm.get("id"),
            "system": card.get("system"),
            "bank": card.get("cardBank"),
        }

    # -- catalog -----------------------------------------------------------

    async def search(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        body = {
            **self._base_body(),
            "text": query,
            "productsLimit": limit,
            "subcategoriesLimit": 0,
            "useRetail": self._ctx("useRetail", True),
            "source": "manual_input",
        }
        raw = await self._call("search", body)
        products = raw.get("cacheProducts") if isinstance(raw, dict) else None
        products = products if isinstance(products, list) else []
        return [self._trim_product(p) for p in products if isinstance(p, dict)][:limit]

    @staticmethod
    def _nutrition(product: dict[str, Any]) -> dict[str, Any] | None:
        """КБЖУ as the product card shows it: numbers passed through, never recomputed.

        The portion tab exists only when some value has a portion figure (as on
        the web card). Lavka sends no "selected tab" flag: its website opens the
        first of pfcSettings.orderPfcBlocks and the app often opens the other one,
        so with two tabs the default is unknown (None). `warning` flags a portion
        that doesn't follow from per_100g; the numbers themselves stay as sent.
        """
        pfc = _dig(product, "options", "ingredients") or {}
        traits = [t for t in pfc.get("pfcTraits") or [] if isinstance(t, dict) and t.get("id") in _PFC_FIELDS]
        settings = pfc.get("pfcSettings") or {}

        def block(measure: str) -> dict[str, Any] | None:
            values: dict[str, Any] = dict.fromkeys(_PFC_FIELDS.values())
            for t in traits:
                values[_PFC_FIELDS[t["id"]]] = _to_amount(_dig(t, "measures", measure))
            return values if any(v is not None for v in values.values()) else None

        tabs = {"per100g": block("per100g"), "per_portion": block("perPortion")}
        if not any(tabs.values()):
            return None  # not food, or no data on the card
        portion_grams = None
        if tabs["per_portion"]:
            label = settings.get("perPortionTitle")
            tabs["per_portion"]["label"] = label
            # "На 50 г" names its weight; "Всё блюдо" / "На упаковку" is the whole item.
            portion_grams = _grams(label)
            if portion_grams is None and re.search(r"упаковк|блюдо", str(label or ""), re.IGNORECASE):
                portion_grams = _grams(product.get("amount"))
        present = [b for b in tabs if tabs[b]]
        default = None if len(present) > 1 else ("per_100g" if present[0] == "per100g" else "per_portion")
        warning = None
        per_100g, per_portion = tabs["per100g"], tabs["per_portion"]
        if per_100g and per_portion and portion_grams:
            # Lavka's portion is per_100g × grams / 100 truncated to 0.1; allow that
            # plus per_100g's own rounding. Seen beyond it: 30 g values under "На 300 г".
            tolerance = 0.1 + 0.05 * portion_grams / 100 + 1e-9
            if any(
                abs(per_100g[k] * portion_grams / 100 - per_portion[k]) > tolerance
                for k in _PFC_FIELDS.values()
                if per_100g[k] is not None and per_portion[k] is not None
            ):
                warning = (
                    f"Lavka's data disagrees with itself: per_portion ({per_portion['label']}) is not "
                    f"per_100g scaled to {portion_grams:g} g, so one of them is wrong in Lavka's "
                    "catalog (its card shows the same). Don't log per_portion as is: ask the user, "
                    "or use per_100g with the weight actually eaten."
                )
        return {
            "per_100g": per_100g,
            "per_portion": per_portion,
            "default_basis": default,
            "portion_grams": portion_grams,
            "warning": warning,
        }

    @staticmethod
    def _product_details(product: dict[str, Any]) -> dict[str, Any]:
        """Keep full ingredients distinct from Lavka's generated summary."""
        full = short = ""
        descriptions = {}
        blocks = product.get("descriptionBlocks")
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "aiIngredients":
                items = block.get("items")
                for item in items if isinstance(items, list) else []:
                    text = _dig(item, "text")
                    if isinstance(text, str) and (clean := _clean_text(text).strip()):
                        short = clean
                        break
                continue
            title = _clean_text(block.get("title")).strip()
            value = block.get("value")
            if not isinstance(value, str) or not (value := _clean_text(value).strip()):
                continue
            attrs = block.get("attributes")
            if title == "Полный состав" or (isinstance(attrs, list) and "ingredientsLoc" in attrs):
                full = value
            elif title and block.get("type") == "text":
                descriptions[title] = value
        allergens = _dig(product, "options", "attributes", "mainAllergens")
        return {
            "composition": full or short,
            "composition_source": "full" if full else "ai_summary" if short else None,
            "description_blocks": descriptions,
            "allergens": allergens if isinstance(allergens, list) else None,
        }

    async def get_product(self, ref: str) -> dict[str, Any]:
        body = {
            **self._base_body(),
            "productId": _product_ref(ref),
            "needCatalogPaths": True,
            "isEcomboReward": False,
            "rewardPriceTemplate": "",
            "enableUnavailable": True,
        }
        raw = await self._call("product", body)
        product = raw.get("product") if isinstance(raw, dict) else None
        product = product if isinstance(product, dict) else {}
        detail = self._trim_product(product)
        detail["description"] = _pick(product, "description", "longTitle", default="")
        detail["brand"] = _pick(product, "brand", default="")
        detail.update(self._product_details(product))
        detail["nutrition"] = self._nutrition(product)
        return detail

    # -- categories ---------------------------------------------------------

    async def get_category_tree(self, *, layout_slug: str = "grocery") -> dict[str, Any]:
        """The full category menu of a storefront: groups with their categories.

        ``layout_slug`` picks the storefront: "grocery" is the main food catalog;
        hubs like "pharmacy" (Аптека) and "pet_store" (Зоотовары) have their own.
        Group ids feed get_category_group; category ids feed get_category.
        """
        body = {**self._base_body(), "layoutSlug": layout_slug}
        raw = await self._call("category_tree", body)
        raw = raw if isinstance(raw, dict) else {}
        groups = []
        for section in raw.get("sections") or []:
            if not isinstance(section, dict):
                continue
            group_info = _dig(section, "categoryGroup", "categoryGroupInfo")
            group_info = group_info if isinstance(group_info, dict) else {}
            categories = [
                self._trim_category(c["categoryInfo"])
                for c in section.get("categories") or []
                if isinstance(c, dict) and isinstance(c.get("categoryInfo"), dict)
            ]
            groups.append(
                {
                    "id": group_info.get("id"),
                    "title": _clean_text(group_info.get("title")),
                    "slug": group_info.get("deepLink"),
                    "categories": categories,
                }
            )
        return {
            "layout_slug": layout_slug,
            "groups": groups,
            "group_count": len(groups),
            "category_count": sum(len(g["categories"]) for g in groups),
        }

    async def _find_group_for_category(
        self, category_id: str, *, layout_slug: str
    ) -> tuple[str | None, str | None]:
        """Locate which group contains ``category_id`` by walking the tree."""
        tree = await self.get_category_tree(layout_slug=layout_slug)
        titles: list[str] = []
        for group in tree["groups"]:
            titles.append(f"{group['title']} ({group['id']})")
            for cat in group["categories"]:
                if cat.get("id") == category_id or cat.get("slug") == category_id:
                    return group["id"], group["title"]
        raise LavkaApiError(
            f"Category {category_id!r} not found in the {layout_slug!r} catalog. "
            f"Known groups: {titles}"
        )

    async def get_category_group(
        self, group_id: str, *, layout_slug: str = "grocery"
    ) -> dict[str, Any]:
        """The categories inside one catalog group, by its group id."""
        body = {**self._base_body(), "layoutSlug": layout_slug, "groupId": group_id}
        raw = await self._call("category_group", body)
        raw = raw if isinstance(raw, dict) else {}
        # The response's `products` array holds tile metadata: one entry typed
        # "category_group" (the group itself) and its categories typed "category".
        group: dict[str, Any] = {"id": group_id, "title": ""}
        categories: list[dict[str, Any]] = []
        for entry in raw.get("products") or []:
            if not isinstance(entry, dict):
                continue
            etype = entry.get("type")
            if etype == "category_group":
                group = {"id": entry.get("id"), "title": _clean_text(entry.get("title"))}
            elif etype == "category":
                categories.append(self._trim_category(entry))
        return {"layout_slug": layout_slug, "group": group, "categories": categories}

    async def get_category(
        self,
        category_id: str,
        *,
        group_id: str | None = None,
        subcategory: str | None = None,
        limit: int = 50,
        layout_slug: str = "grocery",
    ) -> dict[str, Any]:
        """Products in a category + its subcategory tree.

        Lavka serves whole categories here (not subcategories directly), so all
        products of the category come back at once — pass ``subcategory`` (an id
        or title from the result) to narrow them. Without ``group_id`` the parent
        group is resolved via an extra tree lookup.
        """
        gid = group_id
        group_title: str | None = None
        if not gid:
            gid, group_title = await self._find_group_for_category(
                category_id, layout_slug=layout_slug
            )
            if not gid:
                raise LavkaApiError(
                    f"No parent group found for category {category_id!r}; pass "
                    "group_id explicitly."
                )
        body = {
            **self._base_body(),
            "modes": ["grocery"],
            "categoryId": category_id,
            "categorySlugPath": {"layoutSlug": layout_slug, "groupId": gid},
        }
        raw = await self._call("category", body)
        raw = raw if isinstance(raw, dict) else {}

        cg = raw.get("categoryGroup") if isinstance(raw.get("categoryGroup"), dict) else {}
        category_meta: dict[str, Any] = {}
        subcategories: dict[str, dict[str, Any]] = {}
        top_good_ids: list[str] = []

        def walk(nodes: Any, current_sub: str | None) -> None:
            for node in nodes if isinstance(nodes, list) else []:
                if not isinstance(node, dict):
                    continue
                value = node.get("value") if isinstance(node.get("value"), dict) else {}
                vtype = value.get("type")
                vid = value.get("id")
                if vtype == "category":
                    if not category_meta:
                        category_meta.update(self._trim_category(value))
                    walk(node.get("items"), current_sub)
                elif vtype == "subcategory":
                    subcategories[vid] = {"id": vid, "title": _clean_text(value.get("title")), "product_ids": []}
                    walk(node.get("items"), vid)
                elif vtype == "good" and vid:
                    top_good_ids.append(vid)
                    if current_sub:
                        subcategories[current_sub]["product_ids"].append(vid)

        walk(raw.get("categories"), None)

        products_raw = [p for p in raw.get("products") or [] if isinstance(p, dict)]
        by_id = {_pick(p, "id"): p for p in products_raw}

        chosen_ids: list[str] | None = None
        if subcategory:
            key = str(subcategory).strip().lower()
            match = next(
                (
                    s
                    for s in subcategories.values()
                    if s["id"] == subcategory or s["title"].strip().lower() == key
                ),
                None,
            ) or next(
                (s for s in subcategories.values() if key in s["title"].strip().lower()),
                None,
            )
            if not match:
                names = [s["title"] for s in subcategories.values()]
                raise LavkaApiError(
                    f"Subcategory {subcategory!r} not found in this category. "
                    f"Available: {names}"
                )
            chosen_ids = match["product_ids"]

        if chosen_ids is None:
            # The layout tree references only the first page of goods per node,
            # so append anything the flat list has beyond it (keeps order).
            tree_ids = list(dict.fromkeys(top_good_ids))
            rest = [pid for pid in by_id if pid not in set(tree_ids)]
            pool = tree_ids + rest
        else:
            pool = chosen_ids
        seen: set[Any] = set()
        ordered: list[dict[str, Any]] = []
        total = 0
        for pid in pool:
            if pid in seen:
                continue
            seen.add(pid)
            p = by_id.get(pid)
            if p is None:
                continue
            total += 1
            if len(ordered) < max(0, limit):
                ordered.append(self._trim_product(p))

        subs_out = [
            {"id": s["id"], "title": s["title"], "product_count": len(s["product_ids"])}
            for s in subcategories.values()
        ]
        return {
            "layout_slug": layout_slug,
            "category": category_meta or {"id": category_id},
            "group": {"id": gid, "title": group_title or _pick(cg, "title", default="")},
            "subcategories": subs_out,
            "products": ordered,
            "total_products": total,
        }

    # -- cart --------------------------------------------------------------

    async def _get_cart_raw(self) -> dict[str, Any]:
        raw = await self._call("cart_get", self._base_body())
        data = raw.get("cart") if isinstance(raw, dict) and "cart" in raw else raw
        return data if isinstance(data, dict) else {}

    async def get_cart(self) -> dict[str, Any]:
        return self._normalize_cart(await self._get_cart_raw())

    def _cart_write_body(self, items: list[dict[str, Any]], cart: dict[str, Any]) -> dict[str, Any]:
        return {
            "items": items,
            "deliveryTimeInfo": self._ctx("deliveryTimeInfo"),
            "deliveryType": self._ctx("deliveryType"),
            "position": self._position(),
            "additionalData": self._ctx("additionalData") or {},
            "cartId": cart.get("cartId"),
            "cartVersion": cart.get("cartVersion"),
            "idempotencyToken": _new_idempotency_token(),
            "isUserOrderEdit": False,
            "depotType": self._ctx("depotType", "regular"),
        }

    @staticmethod
    def _item_id(it: dict[str, Any]) -> Any:
        return _pick(it, "id", "product_id")

    @classmethod
    def _current_qty(cls, cart: dict[str, Any], product_id: str) -> int:
        for it in cart.get("items") or []:
            if isinstance(it, dict) and cls._item_id(it) == product_id:
                try:
                    return int(float(it.get("quantity") or it.get("count") or 0))
                except (TypeError, ValueError):
                    return 0
        return 0

    @classmethod
    def _price_of(cls, cart: dict[str, Any], product_id: str) -> Any:
        """Lavka validates a numeric `price` on every cart write, including
        removals — reuse the price already in the cart for this item."""
        for it in cart.get("items") or []:
            if isinstance(it, dict) and cls._item_id(it) == product_id:
                return _pick(it, "price", "currentPrice")
        return None

    def _cart_item_body(self, product_id: str, quantity: int, price: Any) -> dict[str, Any]:
        return {
            "id": product_id,
            "quantity": str(quantity),
            "pricePerCount": "1",
            "quantityType": "unit",
            "price": ("" if price is None else str(price)),
            "title": "",
            "currency": "RUB",
        }

    async def _cart_mutate(self, build_items) -> dict[str, Any]:
        """Read-modify-write a cart update, robust to the cart being a single
        shared server-side resource under optimistic concurrency.

        The cart is guarded by `cartVersion`; a concurrent writer (parallel tool
        calls, a second session, or the Lavka app) makes our write 409. We
        serialize our own writes with a process lock, and on a 409 re-read the
        fresh cart and rebuild the update — so concurrent adds queue up instead
        of erroring. ``build_items(cart_raw)`` returns the item bodies to send,
        recomputed from the just-read cart each attempt (None/[] = nothing to do).
        """
        async with _CART_WRITE_LOCK:
            for attempt in range(_CART_CONFLICT_RETRIES + 1):
                cart = await self._get_cart_raw()
                items = build_items(cart)
                if not items:
                    return self._normalize_cart(cart)
                try:
                    raw = await self._call("cart_update", self._cart_write_body(items, cart))
                    return self._normalize_cart(raw)
                except LavkaApiError as exc:
                    if exc.status == 409 and attempt < _CART_CONFLICT_RETRIES:
                        await asyncio.sleep(_RETRY_BACKOFF_SECONDS * (attempt + 1))
                        continue
                    raise
        raise LavkaApiError("cart update failed after conflict retries", status=409)

    async def add_to_cart(
        self, product_id: str, quantity: int = 1, *, price: float | None = None
    ) -> dict[str, Any]:
        # cart_update sets an ABSOLUTE quantity, so add = current + delta.
        def build(cart: dict[str, Any]) -> list[dict[str, Any]]:
            target = self._current_qty(cart, product_id) + quantity
            p = price if price is not None else self._price_of(cart, product_id)
            return [self._cart_item_body(product_id, target, p)]

        result = await self._cart_mutate(build)
        # Verify the item actually landed. Lavka silently drops items that turn
        # out to be unavailable at the current store — the caller must know.
        if not any(i.get("id") == product_id for i in result.get("items") or []):
            note = (
                "This item did NOT end up in the cart — Lavka dropped it (sold out "
                "at the current store, or only in «Большая Лавка»). Re-add to retry, "
                "or pick an in-stock alternative; do not assume it was added."
            )
            result["warning"] = f"{result['warning']} {note}".strip() if result.get("warning") else note
        return result

    async def set_cart_item(self, product_id: str, quantity: int) -> dict[str, Any]:
        def build(cart: dict[str, Any]) -> list[dict[str, Any]]:
            return [self._cart_item_body(product_id, quantity, self._price_of(cart, product_id))]

        return await self._cart_mutate(build)

    async def clear_cart(self) -> dict[str, Any]:
        def build(cart: dict[str, Any]) -> list[dict[str, Any]]:
            return [
                self._cart_item_body(self._item_id(it), 0, _pick(it, "price", "currentPrice"))
                for it in (cart.get("items") or [])
                if isinstance(it, dict) and self._item_id(it)
            ]

        return await self._cart_mutate(build)

    # -- checkout / orders -------------------------------------------------

    async def list_payment_methods(self) -> dict[str, Any]:
        """The user's payment methods (cards) + which is the account default."""
        loc = self._position().get("location") or []
        raw = await self._call(
            "payment_methods", {"location": loc, "countryIso3": self._ctx("countryIso3", "RUS")}
        )
        raw = raw if isinstance(raw, dict) else {}
        default = raw.get("defaultMethod") if isinstance(raw.get("defaultMethod"), dict) else {}
        default_id = default.get("id")
        out = []
        for m in raw.get("methods") or []:
            # Lavka also lists every SBP bank (`sbp_bind_token`); checkout pays by card only.
            if not isinstance(m, dict) or m.get("type") != "card":
                continue
            out.append(
                {
                    "id": m.get("id"),
                    "type": m.get("type"),
                    "label": " ".join(m.get("displayName") or []) or m.get("name"),
                    "bank": m.get("cardBank"),
                    "available": bool((m.get("availability") or {}).get("available", True)),
                    "is_default": m.get("id") == default_id,
                }
            )
        return {"methods": out, "default_id": default_id}

    async def _resolve_payment(self, cart: dict[str, Any]) -> dict[str, Any]:
        """Pick the card to charge: an explicit config choice, else what's on the
        cart, else the account default / first available card. The cart's own
        paymentMethod is null until set, so we must resolve it ourselves."""
        chosen = self._ctx("paymentMethodId")
        if chosen:
            for m in (await self.list_payment_methods()).get("methods") or []:
                if m.get("id") == chosen and m.get("available"):
                    return {"id": chosen, "type": m.get("type") or "card", "label": m.get("label"), "bank": m.get("bank")}
            raise LavkaApiError("The selected card is unavailable. Choose another payment method.")
        on_cart = self._payment_method(cart)
        if on_cart and on_cart.get("id"):
            return on_cart
        info = await self.list_payment_methods()
        methods = info.get("methods") or []
        pick = next((m for m in methods if m.get("available") and m.get("id") == info.get("default_id")), None)
        pick = pick or next((m for m in methods if m.get("available")), None)
        if pick:
            return {"id": pick["id"], "type": pick.get("type") or "card", "label": pick.get("label"), "bank": pick.get("bank")}
        return {}

    async def checkout_preview(self) -> dict[str, Any]:
        """Order summary. Charges nothing — totals come straight from the cart."""
        cart = await self._get_cart_raw()
        summary = self._normalize_cart(cart)
        summary["address"] = self._ctx("additionalData") or None
        # Resolve the card that will actually be charged (cart.paymentMethod is
        # null until set), so the preview never shows an empty payment method.
        summary["payment_method"] = await self._resolve_payment(cart) or None
        cashback = cart.get("cashback") if isinstance(cart.get("cashback"), dict) else {}
        summary["cashback_available"] = cashback.get("availableForPayment")
        return summary

    async def _service_info_depot_id(self) -> str | None:
        """Resolve the numeric depot id for the current position (needed by submit)."""
        pos = self._position().get("location")
        if not pos:
            return None
        params = {
            "position[location][0]": pos[0],
            "position[location][1]": pos[1],
            "fallbackCurrencySign": self._ctx("currencySign", "₽"),
            "depotType": self._ctx("depotType", "regular"),
        }
        data = await self._call("service_info", params=params)
        return _dig(data, "depotId")

    def _submit_position(self, depot_id: str | None) -> dict[str, Any]:
        ad = self._ctx("additionalData") or {}
        loc = self._position().get("location") or []
        return {
            "city": ad.get("city", ""),
            "street": ad.get("street", ""),
            "house": str(ad.get("house", "")),
            "flat": str(ad.get("flat", "")),
            "entrance": str(ad.get("entrance", "")),
            "floor": str(ad.get("floor", "")),
            "comment": ad.get("comment", ""),
            "doorcode": ad.get("doorcode", ""),
            "doorbellName": ad.get("doorbellName", ""),
            "buildingName": "",
            "country": self._ctx("country", "Россия"),
            "placeId": self._ctx("placeId", ""),
            "depotId": depot_id or "",
            "location": loc,
            "leftAtDoor": False,
            "meetOutside": False,
            "noDoorCall": False,
        }

    async def place_order(
        self,
        *,
        confirmed_total: float | None = None,
        expected_cart_version: int | None = None,
        expected_payment_id: str | None = None,
        expected_cart_id: str | None = None,
        poll: int = 6,
    ) -> dict[str, Any]:
        """Submit the order (real charge on the on-file card) and poll payment.

        Re-reads the cart at submit time and ABORTS if it drifted from what was
        previewed/confirmed — so the card is never charged a total (or a cart
        version) the user did not approve. Returns the order id and payment
        status; on 3-D Secure the status is ``wait_user_action`` with a
        ``redirect_url`` to finish paying. Body shape captured live 2026-07-19.
        """
        cart = await self._get_cart_raw()
        summary = self._normalize_cart(cart)
        live_version = cart.get("cartVersion")
        live_total = summary.get("total")

        # Fail closed on any drift between preview/confirm and now.
        if expected_cart_id is not None and cart.get("cartId") != expected_cart_id:
            raise LavkaApiError("Cart changed since the preview. Re-run checkout_preview.")
        if expected_cart_version is not None and live_version != expected_cart_version:
            raise LavkaApiError(
                "Cart changed since the preview (version "
                f"{expected_cart_version} → {live_version}). Re-run checkout_preview "
                "and confirm the new total before ordering."
            )
        if confirmed_total is not None and (
            live_total is None or not math.isfinite(live_total) or not math.isfinite(confirmed_total)
            or abs(float(live_total) - float(confirmed_total)) > _PRICE_TOLERANCE
        ):
            raise LavkaApiError(
                f"Cart total changed since you confirmed ({confirmed_total} → {live_total}). "
                "Re-run checkout_preview and confirm the new total before ordering."
            )
        # Don't charge for a cart Lavka won't check out (e.g. items only in
        # «Большая Лавка», sold out, or over a quantity limit).
        if cart.get("availableForCheckout") is False:
            reason = summary.get("checkout_blocked_reason") or "unknown"
            bad = summary.get("unavailable_items") or []
            detail = f" Unavailable items: {', '.join(bad)}." if bad else ""
            raise LavkaApiError(
                f"Cart is not available for checkout (reason: {reason}).{detail} "
                "Fix the cart (remove/replace those items) and preview again."
            )

        payment = await self._resolve_payment(cart)
        if expected_payment_id is not None and payment.get("id") != expected_payment_id:
            raise LavkaApiError("Payment method changed since the preview. Re-run checkout_preview.")
        if not payment.get("id"):
            raise LavkaApiError(
                "No payment method available. Add a card in the Lavka app, or pick "
                "one with set_payment_method(card_id) (see list_payment_methods)."
            )
        cashback = cart.get("cashback") if isinstance(cart.get("cashback"), dict) else {}
        depot_id = await self._service_info_depot_id()
        body = {
            "cartId": cart.get("cartId"),
            "cartVersion": live_version,
            "flowVersion": _pick(cart, "orderFlowVersion", default="grocery_flow_v1"),
            "position": self._submit_position(depot_id),
            "paymentMethodType": payment.get("type") or "card",
            "paymentMethodId": payment.get("id"),
            "cashback": {"walletId": cashback.get("walletId")} if cashback.get("walletId") else {},
            "useRover": False,
            "depotOrderContext": {
                "depotType": self._ctx("depotType", "regular"),
                "position": self._position().get("location") or [],
            },
        }
        # Never retry the submit — a lost response could place a second order.
        raw = await self._call("order_create", body, retry=False)
        data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
        order_id = _pick(data or {}, "orderId", "order_id", "id")
        if not order_id:
            raise LavkaApiError(
                "Order submit returned no order id — the order may not have been "
                "placed. Check the Lavka app before retrying."
            )
        result: dict[str, Any] = {"order_id": order_id, "payment_status": None, "redirect_url": None}
        if poll:
            payment_state = await self._poll_payment(order_id, attempts=poll)
            result["payment_status"] = payment_state.get("status")
            result["redirect_url"] = payment_state.get("redirect_url")
        return result

    async def _poll_payment(self, order_id: str, *, attempts: int = 6) -> dict[str, Any]:
        """Poll payment status; stop on a terminal/actionable state."""
        status = None
        redirect = None
        for i in range(attempts):
            raw = await self._call("payment_status", {"orderId": order_id, "paymentType": "card"})
            data = raw if isinstance(raw, dict) else {}
            status = _pick(data, "status")
            payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
            redirect = payload.get("redirectUrl")
            if status in ("success", "paid", "hold", "wait_user_action", "failed", "rejected"):
                break
            if i < attempts - 1:
                await asyncio.sleep(_RETRY_BACKOFF_SECONDS * 2)
        return {"status": status, "redirect_url": redirect}

    async def cancel_order(self, order_id: str) -> dict[str, Any]:
        """Cancel an order by id. Not retried: a cancel is a write."""
        await self._call("cancel_order", {}, retry=False, path_params={"orderId": order_id})
        return {"order_id": order_id, "cancelled": True}

    # -- addresses / geo ---------------------------------------------------

    async def list_addresses(self) -> list[dict[str, Any]]:
        """The user's saved Lavka delivery addresses."""
        raw = await self._call("favorite_addresses", {})
        arr = raw if isinstance(raw, list) else (
            list(raw.values()) if isinstance(raw, dict) else []
        )
        out = []
        for a in arr:
            if not isinstance(a, dict):
                continue
            ad = a.get("address") or {}
            loc = ad.get("location") or []
            lon, lat = (loc[0], loc[1]) if isinstance(loc, list) and len(loc) >= 2 else (None, None)
            out.append(
                {
                    "address_id": a.get("addressId"),
                    "label": _pick(ad, "label", "shortAddress", "fullAddress"),
                    "city": ad.get("city"),
                    "street": ad.get("street"),
                    "house": ad.get("house"),
                    "short_address": ad.get("shortAddress"),
                    "full_address": ad.get("fullAddress"),
                    "place_id": ad.get("placeId"),
                    "country": ad.get("country"),
                    "flat": ad.get("flat"),
                    "entrance": ad.get("entrance"),
                    "floor": ad.get("floor"),
                    "comment": ad.get("comment"),
                    "lat": lat,
                    "lon": lon,
                }
            )
        return out

    async def resolve_address(self, query: str) -> dict[str, Any]:
        """Resolve free-text address → coords + structured city/street/house.

        Works for any city: geo-suggest picks the best match, reverse-geocode
        fills in the structured fields.
        """
        sbody: dict[str, Any] = {"query": query, "action": "user_input", "lang": "ru"}
        pos = self._position()
        if pos.get("location"):
            lon, lat = pos["location"][0], pos["location"][1]
            sbody["location"] = {"lat": lat, "lon": lon}
        sres = await self._call("geo_suggest", sbody)
        suggestions = sres if isinstance(sres, list) else next(
            (v for v in (sres.values() if isinstance(sres, dict) else []) if isinstance(v, list)),
            [],
        )
        first = next(
            (s for s in suggestions if isinstance(s, dict) and isinstance(s.get("position"), list)),
            None,
        )
        if not first:
            raise LavkaApiError(f"No address match for {query!r}.")
        lon, lat = first["position"][0], first["position"][1]
        gres = await self._call(
            "geo_geocode",
            {"point": {"lon": lon, "lat": lat}, "lang": "ru", "suppressError": True, "action": "pin_drop"},
        )
        g = gres if isinstance(gres, dict) else {}
        return {
            "lat": _to_amount(_pick(g, "lat")) or lat,
            "lon": _to_amount(_pick(g, "lon")) or lon,
            "city": g.get("city"),
            "street": g.get("street"),
            "house": g.get("house"),
            "entrance": g.get("entrance"),
            "place_id": _pick(g, "uri") or _pick(first, "uri"),
            "country": g.get("country"),
            "text": _pick(g, "text") or _pick(first, "full", "label", "title"),
        }

    async def tracked_orders(self) -> list[dict[str, Any]]:
        raw = await self._call("tracked_orders")
        orders = raw.get("orders") if isinstance(raw, dict) else raw
        orders = orders if isinstance(orders, list) else []
        trimmed = []
        for o in orders:
            if not isinstance(o, dict):
                continue
            trimmed.append(
                {
                    "order_id": _pick(o, "orderId", "order_id", "id", "shortOrderId"),
                    "status": _pick(o, "status", "state"),
                    "eta_minutes": _pick(o, "eta", "etaMinutes"),
                    "title": _pick(o, "title", "statusTitle"),
                    "total": _to_amount(_pick(o, "totalPriceValue", "total", "totalPrice")),
                    "items_count": _pick(o, "itemsCount", "totalItemsCount"),
                    "created_at": _pick(o, "createdAt", "created_at", "date"),
                }
            )
        return trimmed

    @staticmethod
    def _trim_order_item(p: dict[str, Any]) -> dict[str, Any]:
        """One order line in the shape shared by order_history and get_order."""
        quantity = _pick(p, "count", "quantity", default=1)
        price = _to_amount(_pick(p, "cost", "price", "fullPrice"))
        total = _to_amount(p.get("totalPrice"))
        count = _to_amount(quantity)
        if total is None and price is not None and count is not None:
            total = round(price * count, 2)
        return {
            "id": _pick(p, "productId", "positionId", "id"),
            "title": _clean_text(_pick(p, "name", "title")),
            "quantity": quantity,
            "price": price,
            "total": total,
            "type": _pick(p, "type"),
        }

    @staticmethod
    def _trim_order(order: dict[str, Any], *, detail: bool = False) -> dict[str, Any]:
        """Normalize both flat order-log entries and legacy deliveryInfo/positions."""
        info = _dig(order, "deliveryInfo") or order
        calc = _dig(order, "calculation") or _dig(info, "calculation") or {}
        if not isinstance(info, dict) or not isinstance(calc, dict):
            raise LavkaApiError("Invalid order details from Lavka.")
        order_id = _pick(info, "orderId", "id")
        if not isinstance(order_id, str) or not order_id.strip():
            raise LavkaApiError("Missing order id in the Lavka response.")
        status = _pick(info, "status", "state")
        created_at = _pick(info, "createdAt", "created_at", "date")
        date = _pick(info, "date")
        if date is None and isinstance(created_at, str):
            date = created_at[:10]
        address = _pick(info, "address")
        if address is None:
            dests = _dig(order, "destinations") or _dig(info, "destinations") or []
            if isinstance(dests, list) and dests and isinstance(dests[0], dict):
                address = _pick(dests[0], "shortText", "shortAddress")
        raw_items = _dig(calc, "items")
        if raw_items is None:
            raw_items = _dig(order, "positions") or _dig(info, "positions") or []
        if not isinstance(raw_items, list) or not all(isinstance(p, dict) for p in raw_items):
            raise LavkaApiError("Invalid order items from Lavka.")
        items = [LavkaClient._trim_order_item(p) for p in raw_items]
        total = _to_amount(_pick(calc, "finalCost", "total", "totalPrice"))
        if total is None:
            total = _to_amount(_pick(order, "cartTotalPrice", "totalPriceValue", "total"))
        delivery_cost = _to_amount(_pick(calc, "deliveryCost"))
        if delivery_cost is None:
            delivery_cost = _to_amount(_pick(order, "deliveryCost"))
        result = {
            "order_id": order_id,
            "short_order_id": _pick(info, "shortOrderId"),
            "status": status,
            "status_text": _pick(info, "statusText"),
            "is_failed": info.get("isFailed", True if status == "failed" else None),
            "is_canceled": bool(_pick(info, "isCanceled", default=False))
            or (isinstance(status, str) and status.lower() in ("canceled", "cancelled")),
            "date": date,
            "created_at": created_at,
            "closed_at": _pick(info, "closedAt", "closed_at"),
            "address": address,
            "items_count": len(items),
            "items": items,
            "total": total,
            "products_price": _to_amount(_pick(order, "productsPrice")),
            "delivery_cost": delivery_cost,
            "discount": _to_amount(_pick(calc, "discount")),
        }
        if detail:
            result["products_price_initial"] = _to_amount(order.get("productsPriceInitial"))
            result["currency"] = calc.get("currencyCode")
        return result

    async def _order_log(self, name: str, request_range: dict[str, Any]) -> list[dict[str, Any]]:
        """Use order-log by default, retaining the GET format for configured legacy endpoints."""
        detail = name == "order_detail"
        params = None
        if not detail and resolve_endpoint(name, self._config.endpoints)["method"].upper() == "GET":
            params = {"count": request_range["count"]}
            if "olderThan" in request_range:
                params["lastOrderId"] = request_range["olderThan"]
        data = await self._call(
            name,
            {"range": request_range, "includeServiceMetadata": False},
            params=params,
            path_params=request_range if detail else None,
        )
        if isinstance(data, dict) and "orders" not in data and "data" in data:
            data = data["data"]
        if not isinstance(data, dict):
            raise LavkaApiError("Invalid order response from Lavka.")
        orders = data.get("orders", [data] if detail else None)
        if not isinstance(orders, list) or not all(isinstance(o, dict) for o in orders):
            raise LavkaApiError("Invalid order list from Lavka.")
        return [self._trim_order(o, detail=detail) for o in orders]

    async def order_history(self, limit: int = 20, last_order_id: str | None = None) -> list[dict[str, Any]]:
        """Past orders, newest first, optionally starting after last_order_id."""
        if limit < 1:
            raise LavkaApiError("limit must be positive.")
        request_range: dict[str, Any] = {"count": limit}
        if last_order_id:
            request_range["olderThan"] = last_order_id
        orders = await self._order_log("order_history", request_range)
        return orders[:limit]

    async def get_order(self, order_id: str) -> dict[str, Any]:
        """Return only the requested order, with its items and money details."""
        if not order_id.strip():
            raise LavkaApiError("order_id is required.")
        orders = await self._order_log("order_detail", {"orderId": order_id})
        for order in orders:
            if order["order_id"] == order_id:
                return order
        raise LavkaApiError("Requested order not found in Lavka.", status=404)

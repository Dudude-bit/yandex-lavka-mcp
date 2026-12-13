<!-- mcp-name: io.github.Dudude-bit/yandex-lavka-mcp -->

# yandex-lavka-mcp

[![PyPI](https://img.shields.io/pypi/v/yandex-lavka-mcp.svg)](https://pypi.org/project/yandex-lavka-mcp/)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-server-black.svg)](https://modelcontextprotocol.io)

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant order
groceries from **Yandex Lavka** — search products, build a cart, and place a real
order — with an explicit human confirmation before any money is charged.

> [!WARNING]
> **Unofficial.** Yandex Lavka has no public API. This project talks to the same
> private web API that `lavka.yandex.ru` uses, authenticated with **your own**
> Yandex session cookies. It automates your own account, for your own shopping.
>
> - Not affiliated with or endorsed by Yandex. Using it may violate Yandex's
>   Terms of Service, and the private API can change or be blocked at any time.
> - `confirm_order` spends **real money** on your card. Use at your own risk.
> - Provided **as is**, without warranty (see [LICENSE](LICENSE)).

## What it does

| Tool | Charges? | What it does |
|------|:---:|------|
| `lavka_status` | — | Verify sign-in with a history lookup and check the delivery location. |
| `list_addresses` | — | Your saved Lavka addresses, by name. |
| `use_address` | — | Switch delivery to a saved address by name. |
| `set_delivery_address` | — | Set delivery to any address by text (any city). |
| `set_location` | — | Set delivery point by raw lat/lon. |
| `search_products` | — | Search the catalog at the current location. |
| `get_product` | — | Product detail by id, slug or Lavka link: nutrition (КБЖУ per 100 g / per portion, as the card shows it), composition, shelf life / producer blocks, allergens. |
| `list_categories` | — | Catalog menu: category groups with their categories (per storefront). |
| `get_category_group` | — | Categories inside one catalog group, by group id. |
| `get_category_products` | — | Products in a category + its subcategory shelf counts; optional subcategory filter. |
| `view_cart` | — | Show cart + total. |
| `add_to_cart` | — | Add an item. |
| `update_cart_item` | — | Set exact quantity (0 removes). |
| `clear_cart` | — | Empty the cart. |
| `checkout_preview` | **no** | Full summary: items, subtotal, discount, delivery, ETA, payment, total. |
| `list_payment_methods` | — | Your saved cards and which is the default. |
| `set_payment_method` | — | Choose which card orders charge. |
| `confirm_order` | **YES** | Places the order using the card shown in the confirmed preview. |
| `cancel_order` | — | Cancel an order by id. |
| `active_orders` | — | Currently tracked orders with status/ETA. |
| `order_history` | — | Past orders with items, totals, dates and statuses, paged. |
| `get_order` | — | One order in full: items, totals, address, status. |

**Order history.** Pass `next_cursor` from `order_history` as the next call's
`last_order_id`. A null cursor marks the last page. Use an `order_id` from
the list with `get_order`. Both tools return line items and totals.
`is_failed` is null when Lavka does not report it.

**Product labels.** `get_product` returns the full ingredient list when available
(`composition_source: "full"`). A fallback marked `"ai_summary"` can omit
ingredients. `allergens` contains Lavka's tags or null if unavailable. Missing
tags do not establish that a product is safe for someone with an allergy.

**Money safety.** `checkout_preview` returns a summary and a single-use
`preview_id`. It charges nothing. Show the address, card and total to the user.
Only after explicit confirmation, call `confirm_order(confirmed_total, preview_id)`
with the exact amount and ID from that same preview. A new preview or a change
to the cart, delivery or payment selection invalidates the previous one.
Confirmation also checks the live cart ID, version, total and card.
If the outcome is uncertain, check order history before trying again.

**3-D Secure.** `confirm_order` submits the order and charges the on-file card,
then polls payment status. If your bank requires 3-D Secure, `payment_status`
comes back `wait_user_action` and a `redirect_url` is returned — open it to
finish paying (a headless charge cannot complete 3DS). `cancel_order(order_id)`
cancels.

**Multiple locations / cities.** Catalog, prices and cart are location-scoped.
`use_address("Дача")` switches to a saved address; `set_delivery_address("Казань,
улица Баумана, 1", flat="12")` works for any address in any city (it geocodes via
Lavka's own address search).

## How it's built

- Python 3.12+ · [FastMCP](https://github.com/modelcontextprotocol/python-sdk) · `httpx`.
- `client.py` — the async API client (session auth, CSRF, request building, trims huge payloads).
- `endpoints.py` — every API path in one place (overridable from config, no code change).
- `server.py` — the MCP tools the assistant sees.

The API sits under `https://lavka.yandex.ru/api/v1/providers/*` (plus
`/api/v1/orders/submit` for placing orders). Requests need the CSRF token from
the homepage HTML plus `X-Lavka-Web-*` headers — the client handles this.

## Setup

### 1. Install

```bash
uv venv && uv pip install -e .
```

### 2. Provide your Yandex session (one time)

Log into Lavka in your browser first, then get the session cookies into
`~/.config/yandex-lavka-mcp/config.json`.

**macOS — pull cookies straight from Chrome** (one Keychain prompt → Allow):

```bash
uv pip install -e '.[browser]'
python scripts/extract_chrome_cookies.py          # auto-detects your profile
```

**Any OS — paste the Cookie header** from DevTools (Network → any
`lavka.yandex.ru` request → Request Headers → Cookie):

```bash
python scripts/import_cookies.py --header "Session_id=...; yandexuid=...; L=..."
```

Keep session values in the `cookies` section of the config. The client manages
`Cookie`, both CSRF headers and `X-Grocery-Trusted-User` on each session,
ignoring stale copies in `headers`.

Session cookies expire — re-run when calls start failing with "Lavka session is
not authorized".

### 3. Set a delivery location

Copy `config.example.json` to `~/.config/yandex-lavka-mcp/config.json` and edit,
or set it from the assistant with `use_address` / `set_delivery_address`. The
catalog only works once a location is set. Smoke-test:

```bash
python scripts/smoke.py "молоко"
```

### 4. Register with your assistant

Claude Code:

```bash
claude mcp add yandex-lavka -- uv run --directory /path/to/yandex-lavka-mcp yandex-lavka-mcp
```

Claude Desktop (`mcpServers`):

```json
{
  "yandex-lavka": {
    "command": "uv",
    "args": ["run", "--directory", "/path/to/yandex-lavka-mcp", "yandex-lavka-mcp"]
  }
}
```

## Remote deploy (order from your phone)

By default the server speaks **stdio** (local clients). Set
`YANDEX_LAVKA_MCP_TRANSPORT=streamable-http` to expose it over HTTP so a hosted
instance can back a [claude.ai custom connector](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)
(phone / web).

A prebuilt [`Dockerfile`](Dockerfile) is included. Secrets are injected at
runtime — never baked into the image:

```bash
docker build -t yandex-lavka-mcp .
docker run -p 8000:8000 \
  -e YANDEX_LAVKA_MCP_TRANSPORT=streamable-http \
  -e YANDEX_LAVKA_MCP_CONFIG_JSON="$(cat ~/.config/yandex-lavka-mcp/config.json)" \
  yandex-lavka-mcp
```

(The image defaults to stdio; the `TRANSPORT` env above switches it to HTTP.)

### Environment variables

| Var | Purpose |
|-----|---------|
| `YANDEX_LAVKA_MCP_TRANSPORT` | `stdio` (default) or `streamable-http`. |
| `YANDEX_LAVKA_MCP_HOST` / `_PORT` | Bind address for HTTP (default `0.0.0.0:8000` in Docker). |
| `YANDEX_LAVKA_MCP_CONFIG_JSON` | The whole `config.json` as one secret (instead of a file). |
| `YANDEX_LAVKA_MCP_SPRAVKA` | Captcha pass for the server's IP, if Yandex demands one (see [Captcha](#captcha-from-a-server)). |

### Authentication (any OIDC provider)

A public endpoint spends real money, so **protect it**. `claude.ai`'s custom
connector UI only supports **OAuth** (no static bearer / custom header — that
works only in Claude Code/Desktop). This server is a provider-agnostic OAuth 2.1
resource server: point it at *any* OpenID-Connect provider (Zitadel, Keycloak,
Auth0, Google, …) and it validates JWT access tokens against that provider's
JWKS and advertises it via OAuth protected-resource metadata.

Enable it by installing the `server` extra (`pip install '.[server]'`, already in
the Docker image) and setting:

| Var | Purpose |
|-----|---------|
| `YANDEX_LAVKA_MCP_OAUTH_ISSUER` | Your provider's issuer URL (enables OAuth). |
| `YANDEX_LAVKA_MCP_SERVER_URL` | Public URL of this MCP server (the resource). |
| `YANDEX_LAVKA_MCP_OAUTH_AUDIENCE` | Expected token audience (optional but recommended). |
| `YANDEX_LAVKA_MCP_OAUTH_SCOPES` | Space-separated required scopes (optional). |
| `YANDEX_LAVKA_MCP_OAUTH_SUBJECTS` | Allow-list of token `sub`s that may call the server (optional; strongest lock — every request spends *your* Lavka session). |
| `YANDEX_LAVKA_MCP_OAUTH_JWKS_URL` | Override JWKS URL (optional; else discovered). |

A network-exposed HTTP transport **refuses to start** unless OAuth is configured
(it spends real money). Set `YANDEX_LAVKA_MCP_ALLOW_INSECURE=1` only if you front
it with your own auth. Leaving OAuth unset is allowed for loopback/local use.

> Session cookies expire; when calls start failing, re-capture them and update
> the `YANDEX_LAVKA_MCP_CONFIG_JSON` secret. There is no headless Yandex login.
> The captcha pass (below) is a separate secret, so it survives this.

### Sign in on the server

For a personal Linux deployment, build the image with `SERVER_LOGIN=1`.
This adds Firefox, Playwright and TigerVNC. The desktop only runs when the
operator starts a login. The existing installation and stdio setup do not
require browser dependencies.

1. Keep the delivery settings in `YANDEX_LAVKA_MCP_CONFIG_JSON`. Configure
   streamable HTTP with OAuth and limit `YANDEX_LAVKA_MCP_OAUTH_SUBJECTS` to
   the intended owner. Use a single replica. Mount a private persistent
   directory at `/var/lib/lavka/session` and a separate private host directory
   at `/run/lavka-viewer`. Both must belong to the service user (UID 10001)
   with mode 0700.
2. Run the following command as the service user inside the deployed app.
   Leave `YANDEX_LAVKA_MCP_BROWSER_DIR` unset until the first successful login.

   ```bash
   python -m yandex_lavka_mcp.login --state-dir /var/lib/lavka/session --viewer-dir /run/lavka-viewer
   ```

3. From a trusted device, forward a loopback port to the host directory's
   `login.sock` over SSH. For example, if the host directory is
   `/srv/lavka-viewer`, use `ssh -N -L 127.0.0.1:15900:/srv/lavka-viewer/login.sock your-host`.
   Open `vnc://127.0.0.1:15900` in a local VNC viewer. The desktop relies on
   SSH and file permissions for access. Never expose the viewer to the network.
4. Sign in at Lavka, complete any challenge and open **Мои заказы**.
   After an independent history request succeeds, the task saves the new
   login atomically and closes the desktop. Stop the SSH forward. If sign-in
   fails or times out after 15 minutes, the old state stays intact.
5. Set `YANDEX_LAVKA_MCP_BROWSER_DIR=/var/lib/lavka/session` and restart the
   service. Run `lavka_status` to verify access. A missing state file blocks
   startup in this mode. Browser sessions use their own authentication and
   ignore cookies and extra headers from the old configuration. Repeat steps
   2–4 and restart to renew access.

Treat the private state directory as a credential. It never belongs in the
repository, logs, a support message or a public mount. The login command
is deliberately unavailable through MCP.

### Hosted delivery and payment preferences

The delivery tools and `set_payment_method` remember your selections between
calls and restarts. Passing an empty card ID clears the choice. Check the
actual payment method in `checkout_preview` before confirming.

In browser mode the server saves a private `preferences.json` next to the
verified login. A fresh sign-in starts from the deployment defaults.
For deployments using only `YANDEX_LAVKA_MCP_CONFIG_JSON`, mount a private
persistent `YANDEX_LAVKA_MCP_CONFIG_DIR` (mode 0700). Replacing the inline
configuration resets those overrides. The file can contain an address and
a saved payment method ID. Keep it private and use one replica per account.

## Captcha from a server

Yandex may start answering a hosted instance with a captcha — decided by the
server's IP, not the session (the same cookies keep working from home). Tools then
fail with *"Yandex anti-bot returned a captcha"*. Solve it once through that IP:

```bash
ssh -f -N -D 1080 <your-server>     # SOCKS proxy out of the server's IP
uv run --with playwright python scripts/solve_captcha.py --proxy socks5://127.0.0.1:1080
```

A throwaway Chrome window opens on the captcha; solve it. The script prints the
`spravka` cookie to stdout — set it as the `YANDEX_LAVKA_MCP_SPRAVKA` secret
(pipe it straight in) and restart. It lasts about 30 days; repeat when the
captcha error comes back.

## Develop

```bash
uv pip install -e ".[dev]"
pytest
```

## One account = one cart

Lavka keeps a single server-side cart per account, guarded by an optimistic
`cartVersion`. This server serializes its own cart writes and retries on version
conflicts, so parallel tool calls in one session are safe. But **don't drive the
same Yandex account from two places at once** (e.g. this server *and* a second
MCP session, *and* the Lavka app): they all write the one shared cart, and you'll
see items from the other writer appear in yours. Use a single client at a time.

## Security & privacy

- Cookies and address live only in `~/.config/yandex-lavka-mcp/config.json`
  (chmod 600), git-ignored. Never commit them.
- The server never adds payment methods or changes account settings.
- Ordering always requires an explicit confirmed total.

## License

[MIT](LICENSE). Unofficial project, not affiliated with Yandex.

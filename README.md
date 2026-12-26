# 🛒 Rohlik MCP Server

> ## 🛑 Password login no longer works (December 2026)
>
> Due to a change on Rohlik's side, **this server can no longer log in with an
> e-mail and password**. The shops now require a browser security check
> (Cloudflare Turnstile) at login, which apps cannot complete. This is confirmed
> on Rohlik.cz and Knuspr.de; assume the other shops are affected too.
>
> As an experimental alternative, version 0.8.0 can use
> [a session from your browser](#-browser-session-experimental). Follow
> [HA-RohlikCZ issue #125](https://github.com/dvejsada/HA-RohlikCZ/issues/125)
> for updates.

**Do your Rohlik.cz grocery shopping by just talking to your AI assistant.**
Works with the sister shops too: Knuspr.de, Gurkerl.at, Kifli.hu and Sezamo.ro.

[![Python](https://img.shields.io/badge/python-3.13%2B-blue.svg)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/docker-georgx22%2Frohlik--mcp-2496ED.svg?logo=docker&logoColor=white)](https://hub.docker.com/r/georgx22/rohlik-mcp)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

This is a [Model Context Protocol](https://modelcontextprotocol.io/) (MCP) server
that connects [Rohlik.cz](https://www.rohlik.cz) to AI assistants like Claude
Desktop, your IDE, and any other MCP-compatible app. Search products, build your
cart, plan meals from recipes, and check your orders and deliveries — all in
plain language.

Under the hood it's a thin wrapper around the
[`rohlik-api`](https://pypi.org/project/rohlik-api/) package, built with
[FastMCP](https://gofastmcp.com/) and served over the **Streamable HTTP**
transport.

---

## 💬 What you can ask

Once it's connected, talk to your assistant naturally:

> *"Search Rohlik for oat milk and add the cheapest one to my cart."*

> *"What's in my cart right now, and what's the total?"*

> *"Find a pasta recipe and add all its ingredients to my basket."*

> *"When's my next delivery, and what was in my last order?"*

> *"Show me the nutrition and allergens for this product."*

> *"Put my usual favourites in the cart, the same amounts as last time."*

> *"When can you deliver on Saturday, and how much is the delivery?"*

---

## 🚀 Quick start (Docker)

The server holds **no credentials of its own** — each client sends its own
shop login with every request, so one server can serve several people:

```bash
docker run --rm -p 8000:8000 georgx22/rohlik-mcp
```

Your server is now live at **`http://localhost:8000/mcp/`**. That's it. 🎉

> 🔒 **Your credentials never leave your machine.** They travel from your MCP
> client to your own container, and from there straight to the shop. Nothing is
> stored on disk.

---

## 🔌 Connect your MCP client

Point any client that speaks Streamable HTTP at the endpoint, and send your
Rohlik.cz login as two headers (for another shop, see [Other shops](#-other-shops)):

```json
{
  "mcpServers": {
    "rohlik": {
      "url": "http://localhost:8000/mcp/",
      "headers": {
        "X-Rohlik-Username": "your_email@example.com",
        "X-Rohlik-Password": "your_password"
      }
    }
  }
}
```

Using a stdio-only client (like some Claude Desktop setups)? Bridge to it with
[`mcp-remote`](https://www.npmjs.com/package/mcp-remote), passing the headers the
way that tool documents:

```json
{
  "mcpServers": {
    "rohlik": {
      "command": "npx",
      "args": [
        "mcp-remote", "http://localhost:8000/mcp/",
        "--header", "X-Rohlik-Username:your_email@example.com",
        "--header", "X-Rohlik-Password:your_password"
      ]
    }
  }
}
```

### 🍪 Browser session (experimental)

Instead of the e-mail and password, a client can send the session cookie of a
login you made yourself in a browser, in the **`X-Rohlik-Session`** header:

```json
"headers": {
  "X-Rohlik-Session": "value_of_the_session_cookie"
}
```

1. Log in to the shop in a **private window**.
2. Open the developer tools (F12) → *Application* (Chrome, Edge) or *Storage*
   (Firefox) → *Cookies*, and copy the value of the shop's session cookie:

   | Shop | Cookie name |
   | ---- | ----------- |
   | Rohlík.cz, Gurkerl.at, Sezamo.ro | `PHPSESSION` |
   | Knuspr.de | `PHPSESSION_de-production` |
   | Kifli.hu | `PHPSESSION_prod` |

3. Close the window **without logging out**; logging out ends the session.

Good to know:

- 🔒 **The cookie gives full access to your account.** Treat it like a password
  and never post it anywhere.
- The server never logs this session out. How long a session lasts is not known
  yet. When it ends, the tools say so, and you need to copy a new cookie.
- If a request has both a session and an e-mail with password, the session is used.
- For another shop, add `X-Rohlik-Site` as described below.

### 🌍 Other shops

The same server works with every Rohlík Group shop. Add an **`X-Rohlik-Site`**
header with the shop's code to use your account there:

| Code | Shop | Currency |
| ---- | ---- | -------- |
| `cz` | [Rohlík.cz](https://www.rohlik.cz) (default) | CZK |
| `de` | [Knuspr.de](https://www.knuspr.de) | EUR |
| `at` | [Gurkerl.at](https://www.gurkerl.at) | EUR |
| `hu` | [Kifli.hu](https://www.kifli.hu) | HUF |
| `ro` | [Sezamo.ro](https://www.sezamo.ro) | RON |

```json
"headers": {
  "X-Rohlik-Username": "your_email@example.com",
  "X-Rohlik-Password": "your_password",
  "X-Rohlik-Site": "de"
}
```

Without the header the server uses its default shop, `ROHLIK_SITE` (Rohlík.cz
unless changed). An account on one shop is not an account on another, so the
same e-mail on two shops gets two separate sessions. `get_account_overview`
starts with the shop the call went to and its currency.

The server logs in once per account and reuses that session for every following
tool call, so a conversation costs one login rather than one per call. A session
left unused for 15 minutes is logged out and discarded; the next call simply logs
in again. (A [browser session](#-browser-session-experimental) is never logged out,
only checked again.)

### 🧑‍🤝‍🧑 LibreChat (per-user credentials)

Because credentials arrive per request, LibreChat's
[`customUserVars`](https://www.librechat.ai/docs/features/mcp) let **each user
supply their own Rohlik.cz login** from the MCP settings panel — nothing is baked
into the config. In `librechat.yaml`:

```yaml
mcpServers:
  rohlik:
    type: streamable-http
    url: "http://rohlik-mcp:8000/mcp/"   # Docker service name, shared network
    headers:
      X-Rohlik-Username: "{{ROHLIK_USERNAME}}"
      X-Rohlik-Password: "{{ROHLIK_PASSWORD}}"
      Authorization: "Bearer ${ROHLIK_MCP_AUTH_TOKEN}"
    customUserVars:
      ROHLIK_USERNAME:
        title: "Rohlik.cz e-mail"
        description: "The e-mail you sign in to rohlik.cz with."
      ROHLIK_PASSWORD:
        title: "Rohlik.cz password"
        description: "Your rohlik.cz password. LibreChat stores it encrypted."
    timeout: 60000
```

Servers declaring `customUserVars` are excluded from LibreChat's app-level
connections automatically, so it won't try to connect before a user has filled
theirs in. LibreChat re-resolves the headers before each tool call, so changing
your password takes effect on the next message.

To offer the [browser session](#-browser-session-experimental) too, add a third
variable and mark all of them `optional: true`, so each user fills in only what
they use. LibreChat leaves out the header of an optional variable that is empty:

```yaml
    headers:
      X-Rohlik-Session: "{{ROHLIK_SESSION}}"
      # ... the headers above
    customUserVars:
      ROHLIK_SESSION:
        title: "Rohlik.cz browser session"
        description: "Value of the PHPSESSION cookie, instead of e-mail and password."
        optional: true
      # ... the variables above, each with optional: true
```

### 🔑 Authentication (optional)

The credential headers say *which account* to act on; they don't say who may
reach the server at all. By default the endpoint is **open** — anything that can
reach it can drive the tools with any credentials it likes. Set
**`ROHLIK_MCP_AUTH_TOKEN`** to a long random string and clients must also present
it as `Authorization: Bearer <token>`, as in the LibreChat example above.

> Worth setting whenever the server is reachable by anything other than your own
> MCP client — including other containers on a shared Docker network.

### 🐳 Alongside LibreChat on one Docker network

`docker-compose.yml` in this repo attaches the server to an external network and
**does not publish a port**: LibreChat reaches it as `http://rohlik-mcp:8000/`
by service name, and passwords stay on the Docker bridge rather than on
`localhost:8000` where anything on the host could reach them. Publish the port
only if you need a client outside Docker, and set `ROHLIK_MCP_AUTH_TOKEN` if you
do.

---

## 🧰 What it can do

**30 tools**, grouped by what they touch. Lookups that take an ID accept a
**list** of IDs and run in one call — fewer round-trips, same result. Most by-ID
lookups return a map of **ID → result** (the IDs are JSON object keys, so always
strings, e.g. `"123"`; an ID is `null` when nothing was found for it). The
exception is `get_product_cards`, which returns a **list** of product cards.

Products, cart lines, order lines and recipes carry an **`image`** URL to the
shop's picture, which chat clients that render Markdown can show inline (turn it
off with `ROHLIK_INCLUDE_IMAGES=false` to save tokens).

### 🥑 Products
| Tool | What it does |
| ---- | ------------ |
| `search_products` | Search the catalogue by name (optionally favourites only) |
| `get_product_cards` | Name, price, sale and stock for several products — the go-to for pricing |
| `get_product_composition` | Nutrition, ingredients and allergens (one or more products) |
| `get_product_ai_summary` | AI-generated product summary (one or more products) |
| `get_product_detail` | Trimmed product detail (one or more products) |
| `get_product_categories` | Category breadcrumb (one or more products) |
| `get_weekly_sales` | This week's deals ("Akce týdne"), enriched |
| `get_favourite_products` | Your favourite products ("Oblíbené") with price, stock and picture |

### 🛒 Cart
| Tool | What it does |
| ---- | ------------ |
| `get_cart` | Current cart contents and total, plus how much is still needed to reach the shop's minimum order |
| `add_to_cart` | Add one or more products in one call; returns the new total and the amount still needed for the minimum order |
| `remove_from_cart` | Remove one or more items in one call |

### 👩‍🍳 Recipes (Rohlík Chef)
| Tool | What it does |
| ---- | ------------ |
| `search_recipes` | Search recipes by name |
| `get_recipe_detail` | Full recipe(s) with ingredients and directions |
| `get_ingredient_products` | Shoppable products for a recipe's ingredients |

### 📦 Orders
| Tool | What it does |
| ---- | ------------ |
| `get_next_order` | Your upcoming orders, soonest first: slot, total, item count (compact; use `get_order_items` for line items) |
| `get_last_order` | Your most recent delivered order |
| `get_delivered_orders` | Your order history |
| `get_order_items` | Compact line items of one or more orders (product ID, name, quantity, prices, picture) — ready to reorder with `add_to_cart` |
| `get_order_detail` | Full raw detail of one or more orders by ID |

### 🚚 Delivery
| Tool | What it does |
| ---- | ------------ |
| `get_delivery_info` | First-delivery information |
| `get_delivery_addresses` | Saved delivery addresses |
| `get_next_delivery_slots` | Bookable delivery windows, soonest first, in the shop's local time, with price and capacity; filter by day, include booked-out or 15-minute windows |
| `get_timeslot_reservation` | Your currently reserved slot |
| `track_delivery` | Live tracking: status, courier ETA, stops before yours, courier distance and first name (times in the shop's timezone; coordinates are never returned) |
| `get_delivery_announcements` | Delivery announcements incl. the live delivery-time ETA |

### 👤 Account
| Tool | What it does |
| ---- | ------------ |
| `get_shopping_list` | One or more saved shopping lists by ID |
| `get_account_overview` | Trimmed one-call snapshot: shop, cart, upcoming orders, next delivery's live ETA & more |
| `get_premium_profile` | Premium (membership) profile |
| `get_bags_info` | Reusable shopping bags |
| `get_announcements` | Account announcements |

> ⚠️ **`add_to_cart` and `remove_from_cart` change your real shop cart.**
> Everything else is read-only.

### ⬆️ Upgrading to 0.8.0

Built on rohlik-api 0.7.0. Nothing changes for clients that send an e-mail and
password, and no tool changed its name or parameters.

- New `X-Rohlik-Session` header: sign in with a
  [browser session](#-browser-session-experimental).
- When the shop blocks a password login, the error now says that the password may
  be right and what to do instead.
- **`remove_from_cart`** stops and adds an `error` when the account is no longer
  signed in.

### ⬆️ Upgrading to 0.7.0

Built on rohlik-api 0.6.0. Tool names are unchanged and two tools are new
(`get_favourite_products`, `get_order_items`). `get_favourite_products` reads
only as many pages of favourites as its `limit` needs, so its `total` is `null`
(with `has_more` true) unless the whole list was read. Results that changed
shape:

- **`get_next_delivery_slots`** returns compact typed windows instead of the
  shop's raw timeslot response: `{timezone, currency, total_matching, slots}`,
  each slot with `since`/`till` (shop's local time), `window`, `minutes`,
  `available`, `free_percent`, `price`, `premium`, `eco`, `reservable`. By
  default only bookable one-hour windows are listed; see its parameters.
- **`get_account_overview`**: `next_delivery_slot` is now the soonest one-hour
  window the account can book, in the same form (or `null`), not the raw
  timeslot response. Members-only windows count only for premium members; the
  new `premium_member` field (also in `get_next_delivery_slots`) says whether
  the account has membership, read from the login response (`null` if unknown).
- A shop answer that is not JSON (e.g. a maintenance page) is now an
  `{"error": ...}` result in every tool instead of a failed tool call.
- **`get_product_detail`** keeps the product's first picture as `image`.
- Products, cart lines, recipes and ingredients gain an `image` URL (see
  `ROHLIK_INCLUDE_IMAGES`).

### ⬆️ Upgrading to 0.6.0

Tool names are unchanged, but some results changed shape. Update any prompts or
automations that read these fields:

- **`get_next_order`** returns a **list** of compact upcoming orders (0.5.0
  passed the shop's raw response through), soonest first: `id`,
  `slot_since`/`slot_till`, `order_time`, `items_count`, `total_price`,
  `currency`. The raw shop fields (`deliverySlot`, `priceComposition`, the
  address, …) are gone; use `get_order_detail` for full detail. With no upcoming
  order it returns the sentence "There is no upcoming order.", and a failure is
  an `{"error": ...}` result.
- **`get_account_overview`**: `next_order` is now `upcoming_orders`, in the same
  compact form. `delivery_announcements` is removed; the new `next_delivery`
  section has the live status and arrival estimate instead (as from
  `track_delivery`). A `shop` section comes first.
- **`get_cart`** and the overview's `cart` add `remaining_to_minimum`, and an
  empty cart's `currency` is the shop's instead of empty;
  **`add_to_cart`** adds a `cart` summary.
- **`ROHLIK_BASE_URL`** set to another address than a shop's own now pins the
  server to its `ROHLIK_SITE` shop (see [Configuration](#️-configuration)).

---

## ⚙️ Configuration

Shop credentials are **not** configured here — they come from each request's
`X-Rohlik-Username` / `X-Rohlik-Password` headers (or `X-Rohlik-Session`), with an
optional `X-Rohlik-Site` header choosing the shop. Everything else is environment
variables:

| Variable | Default | Description |
| -------- | ------- | ----------- |
| `ROHLIK_MCP_AUTH_TOKEN` | — | Bearer token clients must present; auth is disabled when unset |
| `ROHLIK_SITE` | `cz` | Default shop when a request has no `X-Rohlik-Site` header: `cz`, `de`, `at`, `hu` or `ro`. An unknown code stops the server at startup |
| `ROHLIK_BASE_URL` | — | Advanced: sends every request to this URL (e.g. a proxy) instead of the shop's own. The server then serves only its `ROHLIK_SITE` shop, and a request asking for another is refused. A shop's own address (e.g. `https://www.knuspr.de`, the old way to pick a shop) is read as `ROHLIK_SITE` for that shop instead, with no pin. Image links are derived from this URL too (`www.` becomes `cdn.`), as rohlik-api does |
| `ROHLIK_TIMEOUT` | `30` | Request timeout (seconds) |
| `ROHLIK_MCP_HOST` | `0.0.0.0` | HTTP bind host |
| `ROHLIK_MCP_PORT` | `8000` | HTTP bind port |
| `ROHLIK_MCP_PATH` | `/mcp/` | HTTP endpoint path |
| `ROHLIK_CLIENT_TTL` | `900` | Seconds an unused account session is kept before logging out (min 60) |
| `ROHLIK_MAX_CLIENTS` | `50` | Most account sessions held at once; the least recently used is dropped first |
| `ROHLIK_INCLUDE_IMAGES` | `true` | Return product/recipe `image` URLs in tool results; `false` leaves them out to save tokens. Anything other than true/false (`1`/`0`, `yes`/`no`, `on`/`off`) stops the server at startup |

---

## 🛠️ Running from source

Prefer Python over Docker? You'll need **Python 3.13+** and an account on Rohlik.cz or one of its sister shops.

```bash
git clone https://github.com/dvejsada/rohlik-mcp
cd rohlik-mcp
pip install -e ".[dev]"

rohlik-mcp          # or: python -m rohlik_mcp
```

No credentials to export — the server takes them from each request.

You can also build the Docker image yourself:

```bash
docker build -t rohlik-mcp .
```

---

## 🧪 Development

```bash
pip install -e ".[dev]"
pytest                 # run the test suite
ruff check .           # lint
black --check .        # formatting
mypy rohlik_mcp        # type checks
```

---

## 📄 License & disclaimer

Released under the [MIT License](LICENSE).

> **Unofficial project.** It uses the non-public Rohlík Group API and is not
> affiliated with, authorised by, or endorsed by Rohlík Group or its shops. Use at your own
> discretion.

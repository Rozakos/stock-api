# Stock API Service — Design Notes

Self-hosted replacement for the RapidAPI / Yahoo Finance dependency used by
the ESP8266 stock ticker. Hosted on rozakos.eu. Python + FastAPI + yfinance,
with a Postgres-backed 1-minute history archive on the LAN.

For end-user setup and API reference, see `README.md`. This file is the
design rationale and the build/operations log for future-me.

---

## Why this exists

The ESP8266 firmware used to call `yahoo-finance15.p.rapidapi.com` with a
RapidAPI key. The free tier has a monthly call cap that we kept blowing
through. The fix: run our own thin proxy on rozakos.eu so the device calls
**our** endpoint. yfinance scrapes Yahoo Finance directly from the server,
so no third-party key is required.

---

## Tech stack

| Layer | Choice | Reason |
|---|---|---|
| Language | Python 3.11+ | yfinance is Python-native |
| Framework | FastAPI 0.115 | async, automatic OpenAPI docs, tiny footprint |
| Data source | yfinance 0.2.x | stable Yahoo Finance scraper, no key needed |
| Server | uvicorn (ASGI) | pairs with FastAPI, low memory |
| History store | Postgres (unraid LAN box) | tiny table, persistent across restarts |
| DB driver | psycopg 3 + psycopg_pool | sync + simple |
| Edge | Cloudflare Tunnel (`cloudflared`) | already in front of rozakos.eu |
| TLS | Cloudflare | nothing to do on our side |
| Process manager | systemd | survives reboots |
| Python env | venv | no Docker needed |

Caddy is also installed on the box (historical reverse proxy). Cloudflare
Tunnel now routes paths directly to localhost ports, so Caddy is no longer
in the request path for this service. `nginx.conf.snippet` is kept for
posterity in case the edge ever changes.

---

## Project layout

```
/home/rozakos/stock-api/
├── README.md            ← user-facing setup + API ref
├── AGENTS.md            ← this file (design notes)
├── main.py              ← FastAPI app
├── icons.py             ← which icon, how it looks, website icons
├── fund_issuers.json    ← fund company name prefix → collection ticker / domain
├── logo_sources.json    ← hand-made icon overrides
├── scripts/             ← update_icons.py (collection), fetch_logos.py
├── test_client.py       ← mimics what the ESP8266 does (sparkline mode too)
├── requirements.txt
├── .env                 ← API_SECRET, DATABASE_URL, ...  (never commit)
├── .env.example
├── .gitignore
├── stock-api.service    ← systemd unit (copy to /etc/systemd/system/)
├── nginx.conf.snippet   ← legacy / reference only
├── requirements-dev.txt ← pytest + requests
├── tests/               ← pytest smoke tests against the live service
├── data/icons, data/logos  ← icon collection and fetched icons (gitignored)
└── symbols.cache.json   ← universe with names and ETF flags (gitignored)
```

Flat layout — the service is small enough not to need subdirectories.

---

## API design

Base URL: `https://rozakos.eu/stocks/api/v1`.

### `GET /stock/{symbol}` — live quote

The endpoint the ESP8266 hits every poll. Bearer auth. Returns 5 most recent
daily closes plus pre-computed deltas so the device does no arithmetic.

Response shape and error codes are documented in `README.md`. Two non-obvious
behaviors worth knowing:

- **Stale fallback** — if yfinance throws (network blip, Yahoo rate limit)
  and we have a previous response cached for this symbol, we return it with
  `"stale": true` rather than 502. The device displays the last known price
  instead of blanking out.
- **Allowlist validation** — unknown symbols 400 *before* yfinance is
  touched, so a leaked token can't be used to spam Yahoo with garbage
  tickers and grow the in-memory cache without bound.

### `GET /stocks?symbols=…` — batch quotes

One request for a whole watchlist instead of one `/stock/{symbol}` call per
symbol. Built for the STM32 ticker: fanning out N calls per refresh tied up
its single keep-alive connection, so history taps queued behind quote
fetches. `GET /stocks?symbols=AMD,NVDA,AAPL` →
`{"quotes": [{"symbol","last","change_pct","closes"}, …]}`.

- Entries carry the field names/types of `/stock/{symbol}` (`symbol`, `last`,
  `change_pct`, 5-point `closes`, extended hours) plus `logo` (see Icons) and
  nothing else — the
  firmware's cJSON parser reads them verbatim, and dropping `prev`/`change`/
  `cached`/`stale` keeps the response inside the device's 24 KB buffer
  (~1.5 KB for 16 symbols, compact `JSONResponse` with `Content-Length`).
- **Omission, not failure** — unknown/allowlist-rejected symbols and ones
  with no data are dropped from `quotes`; one bad ticker never fails the
  whole request. The client must key results by each entry's `symbol`, not
  by request index (order is preserved, but entries can be missing).
- Capped at 16 (`STOCKS_MAX_SYMBOLS`); more → 400, empty → 400.
- Shares the quote cache + poller below; every requested symbol is marked
  active, and cache misses are resolved in **one** `_fetch_batch` Yahoo
  round-trip, not N.

### Live-quote cache & background poller

Distinct from the Postgres minute-bar history further down. Live quotes sit
in an in-memory dict `_cache[symbol] = {ts, data}` with a 10-min TTL
(`CACHE_TTL_SECONDS`); on a miss the single endpoint fetches one symbol and
the batch endpoint fetches all misses in one `_fetch_batch` call. A
background task (`_quote_poll_loop`) refreshes the **active working set** —
every symbol requested via `/stock` or `/stocks` within `QUOTE_ACTIVE_WINDOW`
(15 min), capped at `QUOTE_MAX_ACTIVE` — every `QUOTE_POLL_SECONDS` in
batches of `QUOTE_BATCH_SIZE`. Fast cadence runs through the **extended
session** (`_is_extended_open()`, 04:00–20:00 ET pre+regular+post), dropping
to `QUOTE_POLL_CLOSED_SECONDS` overnight/weekends. Net effect: upstream Yahoo
load scales with the number of *distinct symbols*, not with the number of
devices or requests, so adding clients on the same watchlist is free.

**Extended-hours fields.** Every quote (both endpoints) also carries
`market_state` ∈ {PRE, REGULAR, POST, CLOSED} (coarse, from `_market_state()`
on the US-market clock — no holiday/half-day awareness) plus `pre_market` /
`post_market` and their `*_change_pct` vs the regular close (`last`).
`last`/`change_pct`/`closes` stay regular-session values; the extended price
is the close of the last bar from a batched prepost intraday pull
(`_extended_prices`), attached by `_attach_extended`. Populated only off-hours
(`pre_market` during PRE; `post_market` during POST/CLOSED); during REGULAR
both are null and the upstream prepost call is skipped entirely.

### Crypto (CoinGecko branch)

Symbols ending in `-USD` (`BTC-USD`, `ETH-USD`, …) are crypto and route to
**CoinGecko** instead of yfinance, across quotes, history, and logos. The
suffix is the router (`_is_crypto`) — no US equity/ETF uses it — and crypto
bypasses the NASDAQ allowlist (`_is_allowed` returns True for `-USD`;
CoinGecko validates downstream, unknown coin → no data). Response/route
shapes are identical to equities, so the firmware is unchanged.

- **Quotes**: `_fetch_crypto_batch` → one `/coins/markets?symbols=…` call →
  price, rolling-24h `change_pct`, 5-point `closes` from the sparkline, logo
  URL. Always `market_state: REGULAR`, pre/post null (24/7). Shared symbols
  disambiguated by lowest market-cap rank. `_fetch`/`_fetch_batch` split the
  request: equities → yfinance, crypto → here.
- **History**: `_fetch_crypto_range` → `/coins/{id}/market_chart`. No session
  bounds. **Free/Demo tier caps history at 365 days** (error 10012 beyond),
  so `CRYPTO_RANGE_DAYS` clamps `5y`/`max` to 365.
- **Icons**: `_coingecko_logo_image` (transparent ~250px); override still
  wins, miss → letter icon.
- **Key**: `COINGECKO_API_KEY` (optional Demo key, `x-cg-demo-api-key`
  header). Works keyless but the public tier is tightly rate-limited; all
  CoinGecko calls are best-effort and degrade gracefully (omit/empty/letter,
  never 5xx). `_crypto_ids` caches symbol→coin-id.

### `GET /history/{symbol}` — two modes

The endpoint serves two distinct data sources behind one URL. The decision
is which query parameter the caller passes.

**`?range=…`** — served live from yfinance per request and cached
server-side per `(symbol, range)`. Required for windows longer than the
30-day archive (`1y`, `max`) and the natural client-facing surface going
forward. Each range maps to a fixed `(period, interval)` pair (see
`RANGE_MAP` in `main.py`) chosen to balance resolution against payload
size. Response carries:
- `ts` as **epoch seconds** (compact on the wire, trivial to parse on
  embedded clients).
- `interval` ∈ {`intraday`, `daily`} so the client knows whether to label
  the X axis with times or dates without re-deriving from the range.
- `range` echoed back for debugging.
- `1d` only: `session_open` / `session_close` — the day's **regular**
  session bounds (epoch seconds) from yfinance chart metadata, so half-days
  and holidays use the exchange's real session rather than a hardcoded 16:00.
  Omitted when they can't be determined.

**`&prepost=1`** (equities `1d` only) — opts the `1d` chart into the full
extended-hours window (04:00–20:00 ET) via yfinance `prepost=True`
(`includePrePost`). `points` then span pre-market + regular + after-hours as
elapsed. Adds `window_open` / `window_close` (fixed 04:00/20:00 ET epoch
bounds, so a progressive chart has a stable x-axis; `_extended_window_for`),
`market_state`, and `prev_close` (previous regular close from
`chartPreviousClose` metadata; `_prev_close_from_meta`). `session_*` stay the
regular bounds so clients can style the pre/post segments and place a divider
at the open. Ignored for crypto and every non-`1d` range. Omitting `prepost`
leaves the response byte-identical to the regular-session `1d`.

Per-range TTLs (`RANGE_TTL`): 60 s for `1d`, 5 min for short intraday
(`1w`), 1 h for daily/weekly ranges. A live `1d` prepost payload
(`market_state != CLOSED`) drops to `LIVE_RANGE_TTL` (20 s) so progressive
charts track the session; `_effective_ttl` keys off `market_state`, which only
prepost payloads carry, so default TTLs are untouched. Cache key is
`(symbol, range, prepost)`, which also means range-mode responses are de-duped
across clients.

**`?days=N`** — legacy minute-bar query from the Postgres archive. Only
useful for symbols currently in the hot LRU. `ts` stays ISO 8601, the top-
level key stays `days`, and the response shape is byte-identical to what
it was before `range=` existed — so the in-field firmware keeps working
until it migrates. 503 if `DATABASE_URL` is not configured.

The two modes intentionally diverge on `ts` shape — same endpoint, different
contract per mode. Less ideal than a unified schema, but the alternative
was either breaking the in-field firmware or shipping a new endpoint just
for the new format. The asymmetry will disappear when the firmware moves
to `range=` and `days=N` is removed.

### Icons: `GET /logo/{symbol}`, `GET /logos`, `logo` in `/stocks`

Contract with the firmware (user-facing details in README):

- `/stocks` quotes carry `logo`: 8 hex digits or `null` (first lookup still to
  come). Computing it is names plus a few `stat()` calls, never network or
  image work; an error there yields `null`, not a failed request.
- `format=rgb565a8`: `size*size*2` bytes RGB565 LE, then `size*size` alpha.
  No margin. Sizes 32/36/48/64. `X-Logo-Version` header on every icon.
- The version is `sha256(RENDER_VERSION + source bytes)[:8]` (letter icons:
  text and colour). **Raise `icons.RENDER_VERSION` whenever rendering changes**,
  or devices keep their old pictures.

Where the picture comes from is `_picture()` in `main.py` and
`Catalog.choose()` in `icons.py`: override → collection (own ticker, same
company, fund company) → CoinGecko → company website → letter. Matching rules
that exist for a reason, each with a test:

- Company match needs the identical company part of the security name, and two
  plain common stocks under one name are treated as two companies (FBP / FBNC).
- Funds don't take their own-ticker file (reused tickers) unless in
  `etf_exact`. New entries there must be checked by eye, like issuer pairs.
- Fund company rules apply only to ETFs and names containing Fund/ETF/ETN
  (Fidelity National Financial is not a Fidelity fund).
- Dotless class files (BRKA) only for `.A/.B/.K/.V` suffixes.

Known collection errors are overridden in `logo_sources.json` (BNY, HIG, MS,
CPA). Rendering is done per request from the source and cached in memory
(`_rendered`); nothing rendered is written to disk.

**Filler loop** (`_icon_loop` → `_icon_step`): one thread of its own, so it
never takes the quote poller's threads. Asked-for icons first (about one a
second), then one unknown ticker every `ICON_FILL_SECONDS` while no request is
being served and the poller is idle. A refusal (429/403), or five lookups in a
row with no answer, pauses that service for 15 min, doubling to 6 h. Results
are files in `LOGO_CACHE_DIR` (`{SYM}.web.png`, `_site_{domain}.web.png`, or
`{stem}.miss.json` with `retry_at`: 30 days, shorter after a failure), so a
restart resumes. It logs one `[icons]` line per 100 lookups or per hour.

The collection is replaced by `scripts/update_icons.py` through a symlink
swap (`data/icons` → `data/icons.d/…`). Its licence is unclear (see README),
so never commit files from it.

### `GET /health`

No auth. Exposes:
- `universe_size`, `universe_refreshed_at` — symbol allowlist state
- `cached_symbols` — what's currently in the live-quote cache
- `history_enabled`, `hot_symbols`, `hot_max`, `tick_seconds` — Postgres
  minute-bar history state
- `active_symbols`, `quote_poll_seconds`, `quote_poll_at`, `quote_poll_ok`
  — live-quote poller state (working-set size + last run)
- `market_open` — am I currently in US RTH?
- `icons` — `{"ready", "letters", "left"}` over all known tickers (cached 60 s)

### `POST /tokens`, `GET /tokens`, `DELETE /tokens/{id}` — device keys

Per-device bearer keys, minted from the rozakos.eu stock-api page (the
`TokenManager` client component in the vat-calculator repo) and pasted into each
device's web UI. Table `api_tokens` (auto-created in `_init_db`) stores only the
**sha256** of each key plus a non-secret `token_prefix`; the plaintext `sk_…` is
returned once at creation and never again.

- `_auth()` accepts the master `API_SECRET` **or** any live (non-revoked) key —
  each authenticated call stamps `last_used_at`. Master key stays valid so
  existing devices are unaffected.
- `POST /tokens` is **open** (no bearer) so the public page can mint a key, but
  bounded: `TOKEN_MAX_ACTIVE` total live keys + `TOKEN_CREATE_PER_IP_HOURLY` per
  IP (in-memory, single uvicorn worker). Both return 429 when exceeded.
- `GET`/`DELETE /tokens` require the master key (`_require_master`) so nobody can
  enumerate or revoke devices. `DELETE` soft-revokes via `revoked_at`.
- Needs `DATABASE_URL`; without a pool the endpoints return 503.

### `GET /docs`

FastAPI auto-generated UI. Reachable on 127.0.0.1 only. Cloudflare Tunnel
returns 404 for `^/stocks/api/v1/(docs|openapi\.json|redoc).*` externally.

---

## Caching strategy

### Live-quote cache (in-memory)

Process-local dict, `{ "AMD": {"ts": datetime, "data": {...}} }`, TTL 10 min.

```
request in
    │
    ├─ cache hit + fresh?  → return cached (cached=true)
    ├─ yfinance fetch OK?  → store + return (cached=false)
    └─ yfinance failed?
          ├─ stale entry exists? → return stale (cached=true, stale=true)
          └─ no entry at all?   → 502
```

No Redis, no SQLite for this layer. Three home tickers + 8 hot symbols ×
tiny dicts = negligible RAM.

### Symbol universe allowlist

On startup, load the last fetched universe from `symbols.cache.json`. A
background task refreshes every 24 h from:

- `https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt`
- `https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt`

These are pipe-delimited files with a "Test Issue" column — we filter those
out. Combined set is ~12.6 k tickers. A `set[str]` of that size is ~1–2 MB
of RAM; trivial.

Failure mode: if both fetch *and* the disk cache fail (cold start, network
down), we **fail open** and accept any symbol. Otherwise we enforce against
the in-memory set even if it's a few days stale. The threat model is a
leaked bearer being used to spam unknown tickers, not a 30-minute
NASDAQ Trader outage; staleness is fine.

`EXTRA_SYMBOLS` env var unions in tickers that aren't in those files —
currently `BTC-USD`. When we add a proper crypto/indices source later, this
list shrinks.

### History store (Postgres)

Schema:

```sql
CREATE TABLE prices (
  symbol TEXT NOT NULL,
  ts     TIMESTAMPTZ NOT NULL,
  last   DOUBLE PRECISION NOT NULL,
  PRIMARY KEY (symbol, ts)
);
CREATE INDEX prices_symbol_ts_idx ON prices (symbol, ts DESC);
```

Hot symbols are tracked in-memory as an LRU `OrderedDict` capped at 8
(`HISTORY_MAX_HOT`). Each `/stock/{X}` hit moves `X` to the front; the
oldest entry is evicted when the cap is exceeded. On startup the LRU is
seeded from `SELECT symbol FROM prices GROUP BY symbol ORDER BY MAX(ts)
ASC LIMIT 8` so a restart preserves the most-recently-active tickers.

A background task ticks every 60 s. If `_is_market_open()` returns true
(US weekday + 09:30 ≤ ET < 16:00), it fetches
`yf.Ticker(sym).history(period="1d", interval="1m")` for each hot symbol
and bulk-inserts the resulting bars with `ON CONFLICT DO NOTHING`. The
same tick prunes rows older than 30 days.

Why fetch a full day on every tick instead of just the latest bar:
- Idempotent — a missed tick (service restart, transient network blip)
  is self-healing on the next fire.
- Aligned timestamps — we store Yahoo's actual minute-bar timestamps
  rather than "whenever the cron fired", so the series is regular even
  across tick jitter.
- Tiny — ~400 rows in a payload yfinance is already returning, dedup'd
  at the PK; the wasted bandwidth is negligible at home scale.

Yahoo load: 8 calls/min during RTH = ~0.13 req/s. Well under any anecdotal
yfinance rate-limit threshold.

### Why Postgres on the LAN and not local SQLite

The unraid box already runs Postgres and is the natural place to put
persistent data on this network. If the LAN box is unreachable at startup,
history simply disables itself (`_pool = None`) and the live quote endpoint
runs untouched. `/history` returns 503 in that mode.

A database that is down at start is retried every 30 s (`_db_loop`) until it
answers; once open, the pool reconnects by itself. A request waits at most
5 s for a connection.

---

## Edge routing

Cloudflare → cloudflared tunnel → `127.0.0.1:8001`. Tunnel config at
`/etc/cloudflared/config.yml`:

```yaml
ingress:
  - hostname: rozakos.eu
    path: ^/stocks/api/v1/(docs|openapi\.json|redoc).*
    service: http_status:404
  - hostname: rozakos.eu
    path: ^/stocks/api/.*
    service: http://127.0.0.1:8001
  - hostname: rozakos.eu
    service: http://127.0.0.1:3000   # the existing Next.js app on rozakos.eu
  - service: http_status:404
```

`www.rozakos.eu` has the same rule set (duplicated in the actual config).

Cloudflare's default bot-fight mode 403s requests with no/default User-Agent.
Any non-empty UA passes; the firmware and `test_client.py` both set
`User-Agent: stock-ticker/1.0` for this reason.

---

## ESP8266 firmware changes

Only `fetchHistoricalPrices()` (or wherever the current RapidAPI call lives)
needs to change. Summary for the firmware patch:

1. Host: `rozakos.eu`. Path: `/stocks/api/v1/stock/<SYMBOL>`.
2. Drop the `x-rapidapi-key` and `x-rapidapi-host` headers.
3. Add `Authorization: Bearer <token>`.
4. Add `http.setUserAgent("stock-ticker/1.0")` — without this, Cloudflare
   bot-fight returns 403. The default `ESP8266HTTPClient` UA gets blocked.
5. JSON parsing simplifies: `doc["closes"]` is a flat array, no multi-schema
   guessing required.
6. `doc["change"]` and `doc["change_pct"]` come pre-computed — remove
   the on-device calculation so the screen value matches the server.
7. `SETTINGS_FILE` grows a `bearerToken` field so it can be set via the web
   UI the same way `apiKey` was.

Optional: the `/history/{symbol}?days=N` endpoint is available behind the
same bearer if we want to render a sparkline on the OLED. Up to 30 days,
minute-resolution.

The firmware can cycle through any number of symbols, but only the 8
most-recently-requested get their 1-minute history recorded. That's a
non-issue at 3-ish tickers.

---

## Operations cheat sheet

```bash
# logs
journalctl -u stock-api -f

# state
curl https://rozakos.eu/stocks/api/v1/health | jq

# restart
sudo systemctl restart stock-api

# rotate token
python3 -c "import secrets; print(secrets.token_hex(24))"
# update .env, then restart, then update LittleFS on the device

# inspect history
psql "$DATABASE_URL" -c "SELECT symbol, count(*), min(ts), max(ts) FROM prices GROUP BY symbol"

# force a one-shot tick for testing
.venv/bin/python -c "import main; from psycopg_pool import ConnectionPool; \
  main._pool = ConnectionPool(main.DATABASE_URL, open=True); \
  main._mark_hot('AMD'); main._tick_history_sync()"

# run the smoke tests (service must be up)
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -v
```

---

## What's intentionally not built

- **App-layer rate limiting.** The 10-min cache caps real upstream load to
  1 call per symbol per 10 min, and the allowlist caps the symbol space.
  At home scale this is enough. Reach for `slowapi` if it ever opens up.
- **Holiday calendar.** The history tick fires Mon–Fri 09:30–16:00 ET. On
  US market holidays we'll record bars yfinance returns from a closed
  market (usually flat / nulls). Few rows; not worth `pandas_market_calendars`.
- **Crypto / indices / FX in the universe.** `EXTRA_SYMBOLS` covers what
  we need today. Adding CoinGecko-style sources is straightforward when we
  want them.
- **Per-client auth.** One shared bearer. Treat it as rotatable, not secret.

---

## Status

Deployed. ESP8266 firmware patch pending in the separate firmware repo.

import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlparse
from urllib.request import url2pathname
from zoneinfo import ZoneInfo

import yfinance as yf
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel
from PIL import Image, ImageDraw
from psycopg_pool import ConnectionPool
from yfinance.exceptions import YFRateLimitError

import icons

load_dotenv()

API_SECRET = os.getenv("API_SECRET", "")
CACHE_TTL = int(os.getenv("CACHE_TTL_SECONDS", "600"))
DATABASE_URL = os.getenv("DATABASE_URL", "")
EXTRA_SYMBOLS = {
    s.strip().upper()
    for s in os.getenv("EXTRA_SYMBOLS", "").split(",")
    if s.strip()
}

SYMBOL_SOURCES = [
    "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
    "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt",
]
SYMBOL_CACHE_FILE = Path(__file__).parent / "symbols.cache.json"
SYMBOL_REFRESH_INTERVAL = 24 * 60 * 60  # 24h

HISTORY_TICK_SECONDS = int(os.getenv("HISTORY_TICK_SECONDS", "60"))
HISTORY_RETENTION_DAYS = int(os.getenv("HISTORY_RETENTION_DAYS", "30"))
HISTORY_MAX_HOT = int(os.getenv("HISTORY_MAX_HOT", "8"))
MARKET_TZ = ZoneInfo("America/New_York")
RANGE_CACHE_MAX = 300           # chart answers kept, a few hundred points each
DB_RETRY_SECONDS = 30
DB_WAIT_SECONDS = 5             # longest a request waits for a connection

# Background quote poller: refreshes the *active working set* (symbols any
# device asked for recently) in batches, so upstream Yahoo load is bounded by
# the number of distinct symbols, not by the number of devices. Device
# requests then serve from the in-memory cache the poller fills.
QUOTE_POLL_SECONDS = int(os.getenv("QUOTE_POLL_SECONDS", "60"))
QUOTE_POLL_CLOSED_SECONDS = int(os.getenv("QUOTE_POLL_CLOSED_SECONDS", "300"))
QUOTE_ACTIVE_WINDOW = int(os.getenv("QUOTE_ACTIVE_WINDOW_SECONDS", "900"))
QUOTE_MAX_ACTIVE = int(os.getenv("QUOTE_MAX_ACTIVE", "1000"))
QUOTE_BATCH_SIZE = int(os.getenv("QUOTE_BATCH_SIZE", "100"))

LOGO_CACHE_DIR = Path(
    os.getenv("LOGO_CACHE_DIR", str(Path(__file__).parent / "data" / "logos"))
)
LOGO_OVERRIDES_FILE = Path(
    os.getenv("LOGO_OVERRIDES_FILE", str(Path(__file__).parent / "logo_sources.json"))
)
ICON_DIR = Path(os.getenv("ICON_DIR", str(Path(__file__).parent / "data" / "icons")))
ISSUERS_FILE = Path(__file__).parent / "fund_issuers.json"
ICON_FILL_SECONDS = float(os.getenv("ICON_FILL_SECONDS", "30"))  # 0 = off
ICON_BACKOFF_MIN = 15 * 60
ICON_BACKOFF_MAX = 6 * 3600
ICON_WANTED_MAX = 2000
LETTER_RETRY = 30 * 24 * 3600   # a letter icon looks for a real one again
LOGO_SIZE = 64                  # default served size (route contract)
LOGO_CONTENT_RATIO = 0.94       # fraction of the PNG square the icon fills
LOGO_RENDER_CACHE = 2000
LOGO_USER_AGENT = icons.USER_AGENT
icons.MIN_NATIVE = int(os.getenv("LOGO_MIN_NATIVE", "32"))  # smaller sources are ignored
SYMBOL_PATTERN = re.compile(r"[A-Z0-9^][A-Z0-9.$=^\-]{0,23}")

# Device-key minting is open (no master key needed to create one), so abuse is
# bounded by two limits instead: a hard cap on how many keys can be live at once,
# and a per-IP hourly rate limit on creation. Listing and revoking still require
# the master API_SECRET, so nobody can enumerate or kill your devices' keys.
TOKEN_MAX_ACTIVE = int(os.getenv("TOKEN_MAX_ACTIVE", "10"))
TOKEN_CREATE_PER_IP_HOURLY = int(os.getenv("TOKEN_CREATE_PER_IP_HOURLY", "3"))
RangeKey = Literal["1d", "1w", "1mo", "6mo", "1y", "5y", "max"]

# range → (yfinance period, yfinance interval)
RANGE_MAP: dict[str, tuple[str, str]] = {
    "1d":  ("1d",  "5m"),
    "1w":  ("7d",  "1h"),
    "1mo": ("1mo", "1d"),
    "6mo": ("6mo", "1d"),
    "1y":  ("1y",  "1d"),
    "5y":  ("5y",  "1wk"),
    "max": ("max", "1wk"),
}

# server-side cache TTL per range (seconds)
RANGE_TTL: dict[str, int] = {
    "1d":  60,
    "1w":  300,
    "1mo": 3600,
    "6mo": 3600,
    "1y":  3600,
    "5y":  3600,
    "max": 3600,
}

# While a session is live (market_state != CLOSED) a 1d prepost payload grows
# with every new print, so it's cached more briefly than the regular 60 s so
# progressive charts stay close to real time. Only prepost 1d payloads carry a
# market_state, so this never shortens the default (prepost-omitted) TTL.
LIVE_RANGE_TTL = 20

# yfinance interval strings considered intraday (anything finer than 1d)
_INTRADAY_INTERVALS = {"1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h"}

# { "AMD": {"ts": datetime, "data": {...}} }
_cache: dict = {}
_symbols: set[str] = set()
_names: dict[str, tuple[str, bool]] = {}   # symbol -> (security name, is ETF)
_symbols_refreshed_at: datetime | None = None
_hot: "OrderedDict[str, None]" = OrderedDict()
_pool: ConnectionPool | None = None
# { ("AMD","1d",False): (fetched_at, payload) } — prepost flag keeps the
# extended-hours 1d payload from colliding with the regular-session one.
_range_cache: dict[tuple[str, str, bool], tuple[datetime, dict]] = {}
_range_lock = threading.Lock()

# { "AMD": last_requested_at } — the quote poller's working set.
_active: dict[str, datetime] = {}
_quote_poll_at: datetime | None = None
_quote_poll_ok: bool = False

_logo_overrides: dict[str, str] = {}


def _mark_hot(symbol: str) -> None:
    if symbol in _hot:
        _hot.move_to_end(symbol)
    else:
        _hot[symbol] = None
        while len(_hot) > HISTORY_MAX_HOT:
            _hot.popitem(last=False)


def _parse_nasdaq_file(text: str) -> dict[str, tuple[str, bool]]:
    """{symbol: (security name, is ETF)} from one Nasdaq directory file."""
    out: dict[str, tuple[str, bool]] = {}
    lines = text.splitlines()
    if not lines:
        return out
    header = lines[0].split("|")
    sym_idx = 0
    for candidate in ("ACT Symbol", "Symbol"):
        if candidate in header:
            sym_idx = header.index(candidate)
            break
    test_idx = header.index("Test Issue") if "Test Issue" in header else None
    name_idx = header.index("Security Name") if "Security Name" in header else None
    etf_idx = header.index("ETF") if "ETF" in header else None
    for line in lines[1:]:
        if line.startswith("File Creation Time"):
            continue
        parts = line.split("|")
        if len(parts) <= sym_idx:
            continue
        sym = parts[sym_idx].strip().upper()
        if not sym:
            continue
        if test_idx is not None and len(parts) > test_idx and parts[test_idx] == "Y":
            continue
        name = parts[name_idx].strip() if name_idx is not None and len(parts) > name_idx else ""
        etf = etf_idx is not None and len(parts) > etf_idx and parts[etf_idx] == "Y"
        out[sym] = (name, etf)
    return out


def _fetch_symbol_universe() -> dict[str, tuple[str, bool]]:
    new: dict[str, tuple[str, bool]] = {}
    for url in SYMBOL_SOURCES:
        req = urllib.request.Request(url, headers={"User-Agent": "stock-api/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            new |= _parse_nasdaq_file(resp.read().decode())
    return new


def _load_cached_symbols() -> dict[str, tuple[str, bool]]:
    """{symbol: (name, is ETF)}. The older cache file was a plain list."""
    try:
        raw = json.loads(SYMBOL_CACHE_FILE.read_text())
        if isinstance(raw, list):
            return {s: ("", False) for s in raw}
        return {s: (str(v[0]), bool(v[1])) for s, v in raw.items()}
    except Exception:
        return {}


def _save_cached_symbols(syms: dict[str, tuple[str, bool]]) -> None:
    # An object keyed by symbol: an older release reading it still gets the
    # symbol set.
    SYMBOL_CACHE_FILE.write_text(json.dumps(
        {s: [name, int(etf)] for s, (name, etf) in sorted(syms.items())}
    ))


async def _refresh_loop() -> None:
    global _symbols, _names, _symbols_refreshed_at
    while True:
        try:
            new = await asyncio.to_thread(_fetch_symbol_universe)
            if new:
                _names = new
                _symbols = set(new)
                _symbols_refreshed_at = datetime.utcnow()
                await asyncio.to_thread(_save_cached_symbols, new)
                await asyncio.to_thread(_catalog)  # not on a request's time
        except Exception:
            pass
        await asyncio.sleep(SYMBOL_REFRESH_INTERVAL)


def _is_market_open(now_utc: datetime | None = None) -> bool:
    now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(MARKET_TZ)
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return 9 * 60 + 30 <= minutes < 16 * 60


def _market_state(now_utc: datetime | None = None) -> str:
    """Coarse US-equities session label from the wall clock: PRE (04:00–09:30
    ET), REGULAR (09:30–16:00), POST (16:00–20:00), else CLOSED. Approximate —
    it doesn't know holidays/half-days, so it's used only to label quotes and
    decide whether to look for an extended-hours price, never to gate data."""
    now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(MARKET_TZ)
    if now.weekday() >= 5:
        return "CLOSED"
    minutes = now.hour * 60 + now.minute
    if minutes < 4 * 60:
        return "CLOSED"
    if minutes < 9 * 60 + 30:
        return "PRE"
    if minutes < 16 * 60:
        return "REGULAR"
    if minutes < 20 * 60:
        return "POST"
    return "CLOSED"


def _is_extended_open(now_utc: datetime | None = None) -> bool:
    """True during the whole extended session (pre + regular + post,
    04:00–20:00 ET on weekdays) — when prices still move and the poller should
    keep refreshing at the fast cadence."""
    return _market_state(now_utc) in ("PRE", "REGULAR", "POST")


def _init_db(pool: ConnectionPool) -> None:
    with pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS prices (
                symbol TEXT        NOT NULL,
                ts     TIMESTAMPTZ NOT NULL,
                last   DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (symbol, ts)
            )
            """
        )
        cur.execute(
            "CREATE INDEX IF NOT EXISTS prices_symbol_ts_idx ON prices (symbol, ts DESC)"
        )
        # Per-device API tokens. Only the sha256 of each token is stored; the
        # plaintext is shown once at creation and is not recoverable. token_prefix
        # keeps a non-secret hint (e.g. "sk_1a2b3c4d") for identifying rows in the
        # UI. The master API_SECRET is not stored here — it stays in .env and is
        # always accepted in addition to these tokens.
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS api_tokens (
                id            SERIAL PRIMARY KEY,
                token_sha256  TEXT        NOT NULL UNIQUE,
                token_prefix  TEXT        NOT NULL,
                label         TEXT        NOT NULL DEFAULT '',
                created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
                last_used_at  TIMESTAMPTZ,
                revoked_at    TIMESTAMPTZ
            )
            """
        )


def _yahoo_symbol(symbol: str) -> str:
    """Listing form to Yahoo form: BRK.B -> BRK-B, BAC$K -> BAC-PK."""
    if symbol in EXTRA_SYMBOLS:  # already in Yahoo's form, e.g. OPAP.AT
        return symbol
    if "$" in symbol:
        return symbol.replace("$", "-P")
    if symbol.endswith((".U", ".W")):
        return symbol[:-2] + ("-UN" if symbol.endswith(".U") else "-WT")
    return symbol.replace(".", "-")


def _load_hot_from_db() -> "OrderedDict[str, None]":
    if _pool is None:
        return OrderedDict()
    cutoff = datetime.now(tz=timezone.utc) - timedelta(days=HISTORY_RETENTION_DAYS)
    with _pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT symbol
            FROM prices
            WHERE ts > %s
            GROUP BY symbol
            ORDER BY MAX(ts) DESC
            LIMIT %s
            """,
            (cutoff, HISTORY_MAX_HOT),
        )
        # Newest last: the LRU evicts from the front.
        return OrderedDict((r[0], None) for r in reversed(cur.fetchall()))


def _fetch_minute_bars(symbol: str) -> list[tuple[datetime, float]]:
    hist = yf.Ticker(_yahoo_symbol(symbol)).history(period="1d", interval="1m")
    if hist.empty:
        return []
    out: list[tuple[datetime, float]] = []
    for idx, row in hist.iterrows():
        v = row["Close"]
        if v is None or not math.isfinite(float(v)):
            continue
        ts = idx.to_pydatetime()
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        else:
            ts = ts.astimezone(timezone.utc)
        out.append((ts, float(v)))
    return out


def _tick_history_sync() -> None:
    if _pool is None:
        return
    rows: list[tuple[str, datetime, float]] = []
    for sym in list(_hot.keys()):
        try:
            bars = _fetch_minute_bars(sym)
        except Exception:
            continue
        rows.extend((sym, ts, last) for ts, last in bars)
    cutoff = datetime.now(tz=timezone.utc) - timedelta(days=HISTORY_RETENTION_DAYS)
    with _pool.connection() as conn, conn.cursor() as cur:
        if rows:
            cur.executemany(
                "INSERT INTO prices (symbol, ts, last) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                rows,
            )
        cur.execute("DELETE FROM prices WHERE ts < %s", (cutoff,))


async def _history_loop() -> None:
    while True:
        try:
            if _is_market_open():
                await asyncio.to_thread(_tick_history_sync)
        except Exception:
            pass
        await asyncio.sleep(HISTORY_TICK_SECONDS)


def _open_db() -> ConnectionPool:
    """A pool with the tables in place; raises when the database is not there."""
    pool = ConnectionPool(
        DATABASE_URL, min_size=1, max_size=4, timeout=DB_WAIT_SECONDS, open=False
    )
    try:
        pool.open(wait=True, timeout=10)
        _init_db(pool)
    except Exception:
        pool.close()
        raise
    return pool


def _connect_db() -> bool:
    global _pool, _hot
    try:
        _pool = _open_db()
    except Exception as exc:
        print(f"[db] unavailable: {type(exc).__name__}", flush=True)
        return False
    print("[db] connected", flush=True)
    try:
        _hot = _load_hot_from_db()
    except Exception:
        pass
    return True


async def _db_loop() -> None:
    """Keep trying until the database answers (it can be down at start). Once
    open, the pool reconnects by itself."""
    while _pool is None:
        await asyncio.sleep(DB_RETRY_SECONDS)
        await asyncio.to_thread(_connect_db)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _symbols, _names
    _names = _load_cached_symbols()
    _symbols = set(_names)

    if DATABASE_URL:
        await asyncio.to_thread(_connect_db)

    symbols_task = asyncio.create_task(_refresh_loop())
    history_task = asyncio.create_task(_history_loop())
    quotes_task = asyncio.create_task(_quote_poll_loop())
    icon_task = asyncio.create_task(_icon_loop())
    db_task = asyncio.create_task(_db_loop()) if DATABASE_URL else None
    try:
        yield
    finally:
        symbols_task.cancel()
        history_task.cancel()
        quotes_task.cancel()
        icon_task.cancel()
        if db_task is not None:
            db_task.cancel()
        if _pool is not None:
            _pool.close()


app = FastAPI(
    title="Stock API",
    docs_url="/stocks/api/v1/docs",
    redoc_url=None,
    lifespan=lifespan,
)


@app.middleware("http")
async def access_log(request, call_next):
    global _inflight
    start = time.perf_counter()
    _inflight += 1
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        ms = int((time.perf_counter() - start) * 1000)
        ip = request.headers.get("cf-connecting-ip") or (
            request.client.host if request.client else "-"
        )
        print(
            f"access {request.method} {request.url.path} -> 500 {ms}ms ip={ip} EXC",
            flush=True,
        )
        raise
    finally:
        _inflight -= 1
    ms = int((time.perf_counter() - start) * 1000)
    ip = request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "-"
    )
    ua = (request.headers.get("user-agent") or "-")[:60].replace('"', "'")
    q = f"?{request.url.query}" if request.url.query else ""
    print(
        f'access {request.method} {request.url.path}{q} -> {status} {ms}ms '
        f'ip={ip} ua="{ua}"',
        flush=True,
    )
    return response


def _bearer(authorization: str) -> str:
    """Extract the raw token from an `Authorization: Bearer <token>` header."""
    if authorization.startswith("Bearer "):
        return authorization[len("Bearer "):].strip()
    return ""


def _valid_db_token(token: str) -> bool:
    """True if `token` matches a live (non-revoked) row in api_tokens. Also
    stamps last_used_at so the UI can show when each device last polled. One
    UPDATE ... RETURNING both checks validity and records use."""
    if _pool is None or not token:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    try:
        with _pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE api_tokens SET last_used_at = now() "
                "WHERE token_sha256 = %s AND revoked_at IS NULL "
                "RETURNING id",
                (digest,),
            )
            return cur.fetchone() is not None
    except Exception:
        return False


def _auth(authorization: str):
    """Data-access auth. Accepts the master API_SECRET (unchanged, so existing
    devices keep working) or any live per-device token. When API_SECRET is
    unset, auth is disabled entirely (unchanged legacy behaviour)."""
    if not API_SECRET:
        return
    token = _bearer(authorization)
    if token and secrets.compare_digest(token, API_SECRET):
        return
    if _valid_db_token(token):
        return
    raise HTTPException(status_code=401, detail="Unauthorized")


def _require_master(authorization: str):
    """Admin auth for the token-management endpoints: master API_SECRET only.
    Per-device tokens can read stock data but cannot mint or revoke tokens."""
    token = _bearer(authorization)
    if not API_SECRET or not secrets.compare_digest(token, API_SECRET):
        raise HTTPException(status_code=401, detail="Unauthorized")


# --- CoinGecko: crypto quotes, history, and logos -------------------------
# Equities stay on yfinance; symbols with a Yahoo-style `-USD` suffix
# (BTC-USD, ETH-USD, …) route here. CoinGecko is crypto-native: one
# /coins/markets call yields price + true rolling-24h change + a sparkline +
# the coin's logo URL, and /coins/{id}/market_chart gives history — 24/7, and
# it's the one source that has crypto icons (Yahoo doesn't).
COINGECKO_BASE = os.getenv("COINGECKO_BASE", "https://api.coingecko.com/api/v3")
COINGECKO_API_KEY = os.getenv("COINGECKO_API_KEY", "")  # optional free Demo key
# CoinGecko's free/Demo tier caps market_chart history at 365 days (error
# 10012 beyond that), so 5y/max are clamped to a year — the most the tier
# allows. Equities (yfinance) are unaffected.
CRYPTO_RANGE_DAYS = {
    "1d": "1", "1w": "7", "1mo": "30", "6mo": "180",
    "1y": "365", "5y": "365", "max": "365",
}
_crypto_ids: dict[str, str] = {}  # coingecko symbol-base -> coin id (cached)


def _is_crypto(symbol: str) -> bool:
    """Route on the Yahoo-style crypto convention: a `-USD` suffix. No US
    equity/ETF ticker uses it, so it's a safe crypto router."""
    return symbol.endswith("-USD")


def _crypto_base(symbol: str) -> str:
    return symbol[:-4].lower()  # "BTC-USD" -> "btc"


def _coingecko_get(path: str):
    headers = {"User-Agent": LOGO_USER_AGENT}
    if COINGECKO_API_KEY:
        headers["x-cg-demo-api-key"] = COINGECKO_API_KEY
    req = urllib.request.Request(COINGECKO_BASE + path, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def _round_price(p) -> float:
    """Round, preserving precision for sub-dollar coins."""
    p = float(p)
    return round(p, 4) if abs(p) >= 1 else round(p, 8)


def _coingecko_markets(bases: list[str]) -> dict[str, dict]:
    """One batched /coins/markets call -> {symbol_base: best coin}. Shared
    symbols are disambiguated by lowest market-cap rank."""
    if not bases:
        return {}
    q = quote(",".join(sorted(set(bases))), safe=",")
    try:
        data = _coingecko_get(
            f"/coins/markets?vs_currency=usd&symbols={q}"
            f"&sparkline=true&price_change_percentage=24h"
        )
    except Exception:
        return {}
    best: dict[str, tuple[int, dict]] = {}
    for c in data if isinstance(data, list) else []:
        sym = (c.get("symbol") or "").lower()
        rank = c.get("market_cap_rank") or 10**9
        if sym and (sym not in best or rank < best[sym][0]):
            best[sym] = (rank, c)
    return {sym: c for sym, (_, c) in best.items()}


def _sample_closes(spark: list, last: float, n: int = 5) -> list:
    """Down-sample the 7d sparkline to an n-point oldest->newest mini series,
    mirroring the equity `closes` shape."""
    vals = [_round_price(p) for p in spark if p is not None]
    if len(vals) <= 1:
        return vals or [last]
    if len(vals) <= n:
        return vals
    step = (len(vals) - 1) / (n - 1)
    idx = sorted({round(i * step) for i in range(n)})
    return [vals[i] for i in idx]


def _build_crypto_quote(symbol: str, c: dict) -> dict | None:
    price = c.get("current_price")
    if price is None:
        return None
    pct = c.get("price_change_percentage_24h")
    pct = round(float(pct), 4) if pct is not None else 0.0
    last = _round_price(price)
    prev = _round_price(price / (1 + pct / 100)) if (1 + pct / 100) else last
    spark = (c.get("sparkline_in_7d") or {}).get("price") or []
    return {
        "symbol":     symbol,
        "closes":     _sample_closes(spark, last),
        "last":       last,
        "prev":       prev,
        "change":     _round_price(last - prev),
        "change_pct": pct,
        # crypto trades 24/7 — always "open", no pre/post session
        "market_state":          "REGULAR",
        "pre_market":            None,
        "pre_market_change_pct": None,
        "post_market":           None,
        "post_market_change_pct": None,
    }


def _fetch_crypto_batch(symbols: list[str]) -> dict[str, dict]:
    """Crypto quotes in one batched CoinGecko call. Same shape as the equity
    quote (incl. the extended-hours fields). Missing coins simply absent."""
    bases = {s: _crypto_base(s) for s in symbols}
    markets = _coingecko_markets(list(bases.values()))
    out: dict[str, dict] = {}
    for s, base in bases.items():
        c = markets.get(base)
        if not c:
            continue
        if c.get("id"):
            _crypto_ids.setdefault(base, c["id"])  # cache id for history/logo
        q = _build_crypto_quote(s, c)
        if q:
            out[s] = q
    return out


def _coingecko_id(symbol: str) -> str | None:
    base = _crypto_base(symbol)
    if base not in _crypto_ids:
        m = _coingecko_markets([base])
        if base in m and m[base].get("id"):
            _crypto_ids[base] = m[base]["id"]
    return _crypto_ids.get(base)


def _fetch_crypto_range(symbol: str, range_key: str) -> dict:
    """Crypto history via CoinGecko market_chart. No session bounds (24/7)."""
    cid = _coingecko_id(symbol)
    points: list[dict] = []
    if cid:
        try:
            data = _coingecko_get(
                f"/coins/{cid}/market_chart?vs_currency=usd"
                f"&days={CRYPTO_RANGE_DAYS[range_key]}"
            )
            for ms, price in data.get("prices", []):
                points.append({"ts": int(ms // 1000), "last": _round_price(price)})
        except Exception:
            pass
    kind = "intraday" if range_key in ("1d", "1w") else "daily"
    return {
        "symbol":   symbol,
        "range":    range_key,
        "interval": kind,
        "count":    len(points),
        "points":   points,
    }


def _is_allowed(symbol: str) -> bool:
    if _is_crypto(symbol):
        return True  # validated downstream by CoinGecko (unknown -> no data)
    if symbol in EXTRA_SYMBOLS:
        return True
    if not _symbols:
        return True  # fail-open: no universe loaded yet
    return symbol in _symbols


def _build_quote(symbol: str, raw_closes) -> dict:
    """Build the /stock payload from a raw Close series (list/Series). Shared
    by the single-symbol fetch and the batch poller so both produce the exact
    same shape."""
    closes = [
        round(float(v), 4)
        for v in raw_closes
        if v is not None and math.isfinite(float(v))
    ]
    if len(closes) < 2:
        raise ValueError(f"not enough data points for {symbol}")
    closes = closes[-5:]

    last = closes[-1]
    prev = closes[-2]
    change = round(last - prev, 4)
    change_pct = round((change / prev) * 100, 4) if prev else 0.0

    return {
        "symbol":     symbol,
        "closes":     closes,
        "last":       last,
        "prev":       prev,
        "change":     change,
        "change_pct": change_pct,
    }


def _fetch(symbol: str) -> dict:
    if _is_crypto(symbol):
        quote = _fetch_crypto_batch([symbol]).get(symbol)
        if quote is None:
            raise ValueError(f"no data returned for {symbol}")
        return quote
    hist = yf.Ticker(_yahoo_symbol(symbol)).history(period="5d", interval="1d")
    if hist.empty:
        raise ValueError(f"no data returned for {symbol}")
    quote = _build_quote(symbol, list(hist["Close"]))
    _attach_extended({symbol: quote})
    return quote


def _fetch_batch(symbols: list[str]) -> dict[str, dict]:
    """Fetch quotes for many symbols, routing equities to yfinance (one Yahoo
    round-trip) and crypto (`-USD`) to CoinGecko (one round-trip). Returns
    {symbol: payload}; missing/invalid symbols are simply absent."""
    if not symbols:
        return {}
    equity = [s for s in symbols if not _is_crypto(s)]
    crypto = [s for s in symbols if _is_crypto(s)]
    out: dict[str, dict] = {}
    if equity:
        yahoo = {s: _yahoo_symbol(s) for s in equity}
        df = yf.download(
            list(yahoo.values()),
            period="5d",
            interval="1d",
            group_by="ticker",
            auto_adjust=True,
            progress=False,
            threads=True,
        )
        eq: dict[str, dict] = {}
        for sym in equity:
            try:
                closes = list(df[yahoo[sym]]["Close"])
            except Exception:
                continue
            try:
                eq[sym] = _build_quote(sym, closes)
            except Exception:
                continue
        _attach_extended(eq)
        out.update(eq)
    if crypto:
        out.update(_fetch_crypto_batch(crypto))
    return out


# Extended-hours fields added to every quote. last/change_pct/closes stay the
# regular-session values; these are additive.
_EXTENDED_FIELDS = (
    "market_state", "pre_market", "pre_market_change_pct",
    "post_market", "post_market_change_pct",
)


def _extended_prices(symbols: list[str]) -> dict[str, float]:
    """Latest pre/post-market price per symbol = the close of the last bar
    from a single batched prepost intraday download. One Yahoo round-trip for
    the whole batch; best-effort (missing symbols simply absent)."""
    if not symbols:
        return {}
    yahoo = {s: _yahoo_symbol(s) for s in symbols}
    try:
        df = yf.download(
            list(yahoo.values()),
            period="1d",
            interval="5m",
            prepost=True,
            group_by="ticker",
            auto_adjust=True,
            progress=False,
            threads=True,
        )
    except Exception:
        return {}
    out: dict[str, float] = {}
    for sym in symbols:
        try:
            closes = df[yahoo[sym]]["Close"].dropna()
            if len(closes):
                out[sym] = round(float(closes.iloc[-1]), 4)
        except Exception:
            continue
    return out


def _attach_extended(quotes: dict[str, dict]) -> None:
    """Add market_state + pre/post-market last & change_pct to each quote
    (in place). During REGULAR hours there's no extended price to show, so we
    skip the upstream call entirely and just stamp the state. The extended
    price is compared against `last` (the most recent regular close)."""
    state = _market_state()
    for data in quotes.values():
        data["market_state"] = state
        data["pre_market"] = data["pre_market_change_pct"] = None
        data["post_market"] = data["post_market_change_pct"] = None
    if state == "REGULAR" or not quotes:
        return
    prices = _extended_prices(list(quotes))
    for sym, data in quotes.items():
        price = prices.get(sym)
        ref = data.get("last")
        if not price or not ref:
            continue
        pct = round((price - ref) / ref * 100, 4)
        if state == "PRE":
            data["pre_market"], data["pre_market_change_pct"] = price, pct
        else:  # POST / CLOSED -> last available post-market print
            data["post_market"], data["post_market_change_pct"] = price, pct


def _mark_active(symbol: str) -> None:
    _active[symbol] = datetime.utcnow()


def _active_symbols() -> list[str]:
    """Most-recently-requested symbols still inside the active window, capped
    at QUOTE_MAX_ACTIVE. Prunes stale entries as a side effect."""
    cutoff = datetime.utcnow() - timedelta(seconds=QUOTE_ACTIVE_WINDOW)
    # list() takes a snapshot: request threads add symbols while this runs.
    for sym in [s for s, t in list(_active.items()) if t < cutoff]:
        _active.pop(sym, None)
    ordered = sorted(list(_active.items()), key=lambda kv: kv[1], reverse=True)
    return [s for s, _ in ordered[:QUOTE_MAX_ACTIVE]]


def _poll_quotes_sync() -> None:
    """Refresh the active working set into the live-quote cache, in batches."""
    global _quote_poll_at, _quote_poll_ok
    symbols = _active_symbols()
    if not symbols:
        _quote_poll_at = datetime.utcnow()
        return
    fetched = 0
    for i in range(0, len(symbols), QUOTE_BATCH_SIZE):
        batch = symbols[i:i + QUOTE_BATCH_SIZE]
        try:
            quotes = _fetch_batch(batch)
        except Exception:
            quotes = {}
        now = datetime.utcnow()
        for sym, data in quotes.items():
            _cache[sym] = {"ts": now, "data": data}
            fetched += 1
    _quote_poll_at = datetime.utcnow()
    _quote_poll_ok = fetched > 0


async def _quote_poll_loop() -> None:
    global _polling
    while True:
        _polling = True
        try:
            await asyncio.to_thread(_poll_quotes_sync)
        except Exception:
            pass
        finally:
            _polling = False
        delay = QUOTE_POLL_SECONDS if _is_extended_open() else QUOTE_POLL_CLOSED_SECONDS
        await asyncio.sleep(delay)


def _get_cached(symbol: str) -> dict | None:
    entry = _cache.get(symbol)
    if not entry:
        return None
    age = (datetime.utcnow() - entry["ts"]).total_seconds()
    if age < CACHE_TTL:
        return entry["data"]
    return None  # expired but keep entry for stale fallback


def _load_logo_overrides() -> dict[str, str]:
    """logo_sources.json: TICKER -> "collection:OTHER", "site:domain", a URL or
    a repo-relative file."""
    if not LOGO_OVERRIDES_FILE.exists():
        return {}
    try:
        raw = json.loads(LOGO_OVERRIDES_FILE.read_text())
    except Exception:
        return {}
    base = Path(__file__).parent
    out: dict[str, str] = {}
    for k, v in raw.items():
        if not (isinstance(k, str) and isinstance(v, str) and v):
            continue
        # A plain path is a curated asset committed alongside the code.
        if not ("://" in v or v.startswith(("collection:", "site:"))):
            v = (base / v).resolve().as_uri()
        out[k.upper()] = v
    return out


_logo_overrides = _load_logo_overrides()
_issuers, _etf_exact = icons.load_issuers(ISSUERS_FILE)


# --- Which picture a ticker has right now ----------------------------------
# Order: override, the collection (own ticker, same company, fund company),
# CoinGecko for crypto, the company's website, a letter icon. Deciding it is
# names and a few stat() calls: no network and no image work.

@dataclass(frozen=True)
class Picture:
    path: Path | None = None        # None: draw the letter icon
    job: tuple | None = None        # (service, file stem, argument) to look up
    pending: bool = False           # never looked up yet


_catalog_state: tuple | None = None
_catalog_lock = threading.Lock()


def _catalog() -> icons.Catalog:
    """Rebuilt when the ticker names change or the collection is swapped."""
    global _catalog_state
    try:
        st = os.stat(ICON_DIR)
        stamp = (str(ICON_DIR), st.st_ino, st.st_mtime_ns)
    except OSError:
        stamp = (str(ICON_DIR), 0, 0)
    state = _catalog_state
    if state is None or state[0] is not _names or state[1] != stamp:
        with _catalog_lock:
            names = _names
            state = _catalog_state
            if state is None or state[0] is not names or state[1] != stamp:
                try:
                    files = {f[:-4] for f in os.listdir(ICON_DIR) if f.endswith(".png")}
                except OSError:
                    files = set()
                built = icons.Catalog(files, names, _issuers, _etf_exact)
                state = _catalog_state = (names, stamp, built)
    return state[2]


def _logo_files(stem: str) -> tuple[Path, Path]:
    return LOGO_CACHE_DIR / f"{stem}.web.png", LOGO_CACHE_DIR / f"{stem}.miss.json"


def _read_miss(miss: Path) -> dict | None:
    try:
        return json.loads(miss.read_text())
    except (OSError, ValueError):
        return None


def _looked_up(service: str, stem: str, arg: str) -> Picture:
    """A picture that has to be fetched: on disk, known to be missing, or not
    looked up yet."""
    img, miss = _logo_files(stem)
    if img.exists():
        return Picture(img)
    job = (service, stem, arg)
    noted = _read_miss(miss)
    if noted is None:
        return Picture(job=job, pending=True)
    due = time.time() >= noted.get("retry_at", 0)
    return Picture(job=job if due else None)


def _picture(symbol: str) -> Picture:
    spec = _logo_overrides.get(symbol)
    if spec:
        kind, _, value = spec.partition(":")
        if kind == "collection":
            path = ICON_DIR / f"{value}.png"
            if path.exists():
                return Picture(path)
        elif kind == "site":
            return _looked_up("web", f"_site_{value}", value)
        elif kind == "file":
            path = Path(url2pathname(urlparse(spec).path))
            if path.exists():
                return Picture(path)
        else:
            found = _looked_up("url", f"{symbol}.override", spec)
            if found.path or found.job:
                return found
    if _is_crypto(symbol):
        return _looked_up("coingecko", symbol, symbol)
    where, ref, _why = _catalog().choose(symbol)
    if where == "collection":
        return Picture(ICON_DIR / f"{ref}.png")
    if where == "domain":
        return _looked_up("web", f"_site_{ref}", ref)
    return _looked_up("yahoo", ref, ref)


# --- Versions and rendering -------------------------------------------------

_versions: dict[Path, tuple[tuple, str]] = {}
_rendered: "OrderedDict[tuple[str, int, str], bytes]" = OrderedDict()
_rendered_lock = threading.Lock()


def _file_version(path: Path) -> str:
    """The version comes from the bytes; the file's stat only says whether the
    bytes have to be read again."""
    st = path.stat()
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    known = _versions.get(path)
    if known is None or known[0] != stamp:
        known = _versions[path] = (stamp, icons.version_of(path.read_bytes()))
    return known[1]


def _letter_version(symbol: str) -> str:
    return icons.version_of(repr(("letter", *icons.letter_spec(symbol))).encode())


def _logo_version(symbol: str) -> str | None:
    """The "logo" field of /stocks. None while the first lookup is still to
    come; asking puts it at the front of the queue."""
    picture = _picture(symbol)
    if picture.job:
        _want(picture.job)
    if picture.pending:
        return None
    return _file_version(picture.path) if picture.path else _letter_version(symbol)


def _render_logo(symbol: str, size: int, fmt: str) -> tuple[str, bytes, Picture]:
    picture = _picture(symbol)
    raw = None
    if picture.path:
        try:
            raw = picture.path.read_bytes()
        except OSError:  # the collection was swapped just now
            picture = Picture()
    version = icons.version_of(raw) if raw is not None else _letter_version(symbol)
    key = (version, size, fmt)
    with _rendered_lock:
        data = _rendered.get(key)
        if data is not None:
            _rendered.move_to_end(key)
            return version, data, picture
    img = icons.decode_image(raw) if raw is not None else None
    if img is None:
        img = icons.letter_image(symbol)
    if fmt == "rgb565a8":
        data = icons.to_rgb565a8(icons.render(img, size, 1.0))
    else:
        data = icons.to_png(icons.render(img, size, LOGO_CONTENT_RATIO))
    with _rendered_lock:
        _rendered[key] = data
        while len(_rendered) > LOGO_RENDER_CACHE:
            _rendered.popitem(last=False)
    return version, data, picture


# --- Looking icons up -------------------------------------------------------

def _domain_from_website(website: str) -> str | None:
    if not website:
        return None
    parsed = urlparse(website if "://" in website else f"https://{website}")
    host = (parsed.netloc or parsed.path).strip()
    if host.startswith("www."):
        host = host[4:]
    host = host.split("/")[0]
    return host or None


def _ticker_domain(symbol: str) -> str | None:
    """The company's website domain, or None when Yahoo knows of none."""
    try:
        info = yf.Ticker(_yahoo_symbol(symbol)).info
    except YFRateLimitError:
        raise icons.Refused("yahoo")
    except Exception as exc:
        if re.search(r"\b(401|403|429)\b|Too Many Requests|Rate limit", str(exc)):
            raise icons.Refused("yahoo")
        raise icons.Transient("yahoo")
    # yfinance swallows many errors and hands back an empty answer.
    if not isinstance(info, dict) or not info.get("quoteType"):
        raise icons.Transient("yahoo")
    return _domain_from_website(info.get("website") or "")


def _http_get(url: str, timeout: int = 10) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": LOGO_USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(4_000_000)


def _get_or_classify(fn, *args):
    try:
        return fn(*args)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            raise icons.Refused(str(exc.code))
        raise icons.Transient(str(exc.code))
    except Exception as exc:
        raise icons.Transient(type(exc).__name__)


def _coingecko_logo_image(symbol: str):
    base = quote(_crypto_base(symbol))
    coins = _get_or_classify(
        _coingecko_get, f"/coins/markets?vs_currency=usd&symbols={base}"
    )
    coins = [c for c in coins if isinstance(c, dict) and c.get("image")] if isinstance(coins, list) else []
    if not coins:
        return None
    best = min(coins, key=lambda c: c.get("market_cap_rank") or 10**9)
    return icons.decode_image(_get_or_classify(_http_get, best["image"]))


def _lookup_image(service: str, arg: str):
    if service == "coingecko":
        img = _coingecko_logo_image(arg)
    elif service == "url":
        img = icons.decode_image(_get_or_classify(_http_get, arg))
    else:
        domain = arg if service == "web" else _ticker_domain(arg)
        return icons.fetch_site_icon(domain) if domain else None
    if img is not None and max(img.size) < icons.MIN_NATIVE:
        return None
    return img


def _write_file(path: Path, data: bytes) -> None:
    """Whole or not at all: readers never see half a picture."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


_stem_locks: dict[str, threading.Lock] = {}
_backoff: dict[str, tuple[float, float]] = {}    # service -> (until, delay)
_failures: dict[str, int] = {}                   # service -> unanswered in a row
_tally = {"looked": 0, "found": 0, "logged_at": time.time()}


def _backed_off(service: str, now: float | None = None) -> bool:
    return (now or time.time()) < _backoff.get(service, (0, 0))[0]


def _back_off(service: str) -> None:
    delay = _backoff.get(service, (0, 0))[1]
    delay = min(delay * 2, ICON_BACKOFF_MAX) if delay else ICON_BACKOFF_MIN
    _backoff[service] = (time.time() + delay, delay)
    print(f"[icons] {service} refuses or is silent; pausing {int(delay // 60)} min", flush=True)


def _run_job(job: tuple) -> str:
    """Look one icon up and keep the result on disk:
    "found", "none", "transient", "refused" or "done" (nothing left to do)."""
    service, stem, arg = job
    img_path, miss_path = _logo_files(stem)
    with _stem_locks.setdefault(stem, threading.Lock()):
        noted = _read_miss(miss_path)
        if img_path.exists() or (noted and time.time() < noted.get("retry_at", 0)):
            return "done"
        if _backed_off(service):
            return "refused"
        tries = 0
        try:
            img = _lookup_image(service, arg)
            outcome = "found" if img is not None else "none"
        except icons.Refused:
            _back_off(service)
            return "refused"
        except Exception:
            img, outcome = None, "transient"
            tries = (noted or {}).get("tries", 0) + 1
        if outcome == "transient":
            _failures[service] = _failures.get(service, 0) + 1
            if _failures[service] >= 5:
                _failures[service] = 0
                _back_off(service)
        else:
            _failures[service] = 0
            _backoff.pop(service, None)
        if img is not None:
            _write_file(img_path, icons.as_master(img))
            miss_path.unlink(missing_ok=True)
        else:
            wait = min(6 * 3600 * 4 ** (tries - 1), LETTER_RETRY) if tries else LETTER_RETRY
            _write_file(miss_path, json.dumps(
                {"ts": time.time(), "tries": tries, "retry_at": time.time() + wait}
            ).encode())
    _tally["looked"] += 1
    _tally["found"] += outcome == "found"
    return outcome


# --- The background filler --------------------------------------------------
# One thread of its own, so lookups never take a slot from the quote poller.
# Icons a device asked for go first; the rest, one every ICON_FILL_SECONDS.

_wanted: "OrderedDict[str, tuple]" = OrderedDict()
_wanted_lock = threading.Lock()
_fill_queue: list[tuple] = []
_fill_state = {"next": 0.0, "rebuild": 0.0, "names": None}
_counts: tuple[float, dict] | None = None
_inflight = 0       # requests being served
_polling = False    # the quote poller is mid-round


def _want(job: tuple) -> None:
    with _wanted_lock:
        if len(_wanted) < ICON_WANTED_MAX:
            _wanted.setdefault(job[1], job)


def _known_symbols() -> set[str]:
    return _symbols | EXTRA_SYMBOLS


def _fill_jobs() -> list[tuple]:
    """Everything still to look up. What is done is on disk, so a restart
    carries on where it stopped."""
    jobs = {}
    for symbol in _known_symbols():
        job = _picture(symbol).job
        if job:
            jobs[job[1]] = job
    # Fund companies first (one icon covers hundreds of funds), then a stable
    # shuffle, so a run of obscure warrants doesn't look like an outage.
    return sorted(
        jobs.values(),
        key=lambda j: (j[0] == "web", hashlib.sha256(j[1].encode()).digest()),
    )  # popped from the end


def _icon_counts(max_age: float = 60) -> dict:
    global _counts
    if _counts and time.time() - _counts[0] < max_age:
        return _counts[1]
    out = {"ready": 0, "letters": 0, "left": 0}
    for symbol in _known_symbols():
        picture = _picture(symbol)
        out["ready" if picture.path else "left" if picture.pending else "letters"] += 1
    _counts = (time.time(), out)
    return out


def _log_tally(now: float) -> None:
    if _tally["looked"] >= 100 or (_tally["looked"] and now - _tally["logged_at"] >= 3600):
        c = _icon_counts()
        print(
            f"[icons] looked up {_tally['looked']}, found {_tally['found']}; "
            f"ready {c['ready']}, letters {c['letters']}, left {c['left']}",
            flush=True,
        )
        _tally.update(looked=0, found=0, logged_at=now)


def _icon_step() -> float:
    """Do at most one lookup; return the seconds to wait before the next call."""
    now = time.time()
    _log_tally(now)
    while True:
        with _wanted_lock:
            if not _wanted:
                break
            job = _wanted.popitem(last=False)[1]
        # While a service is refusing, drop it: the next request asks again.
        if not _backed_off(job[0]) and _run_job(job) != "done":
            return 1.0
    # Without the security names, funds and same-company tickers can't be told
    # apart, and lookups would be spent on icons the collection already has.
    if ICON_FILL_SECONDS <= 0 or not any(name for name, _ in _names.values()):
        return 1.0
    if now < _fill_state["next"] or _inflight or _polling:
        return 1.0
    if _fill_state["names"] is not _names or (not _fill_queue and now >= _fill_state["rebuild"]):
        _fill_queue[:] = _fill_jobs()
        _fill_state.update(names=_names, rebuild=now + 600)
    while _fill_queue:
        job = _fill_queue.pop()
        if not _backed_off(job[0]) and _run_job(job) != "done":
            _fill_state["next"] = now + ICON_FILL_SECONDS
            break
    return 1.0


async def _icon_loop() -> None:
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="icons")
    loop = asyncio.get_running_loop()
    try:
        while True:
            try:
                delay = await loop.run_in_executor(executor, _icon_step)
            except Exception as exc:
                print(f"[icons] filler error: {type(exc).__name__}: {exc}", flush=True)
                delay = 60.0
            await asyncio.sleep(delay)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


@app.get("/stocks/api/v1/health")
def health():
    return {
        "status": "ok",
        "cached_symbols": list(_cache.keys()),
        "universe_size": len(_symbols),
        "universe_refreshed_at": _symbols_refreshed_at.isoformat() if _symbols_refreshed_at else None,
        "extra_symbols": sorted(EXTRA_SYMBOLS),
        "history_enabled": _pool is not None,
        "hot_symbols": list(_hot.keys()),
        "hot_max": HISTORY_MAX_HOT,
        "tick_seconds": HISTORY_TICK_SECONDS,
        "active_symbols": len(_active),
        "quote_poll_seconds": QUOTE_POLL_SECONDS,
        "quote_poll_at": _quote_poll_at.isoformat() if _quote_poll_at else None,
        "quote_poll_ok": _quote_poll_ok,
        "market_open": _is_market_open(),
        "icons": _icon_counts(),
    }


@app.get("/stocks/api/v1/stock/{symbol}")
def get_stock(symbol: str, authorization: str = Header(default="")):
    _auth(authorization)
    symbol = symbol.upper()

    if not _is_allowed(symbol):
        raise HTTPException(status_code=400, detail=f"unknown symbol: {symbol}")

    _mark_hot(symbol)
    _mark_active(symbol)

    fresh = _get_cached(symbol)
    if fresh:
        return {**fresh, "cached": True, "stale": False}

    try:
        data = _fetch(symbol)
        _cache[symbol] = {"ts": datetime.utcnow(), "data": data}
        return {**data, "cached": False, "stale": False}

    except Exception as exc:
        stale = _cache.get(symbol)
        if stale:
            return {**stale["data"], "cached": True, "stale": True}
        raise HTTPException(status_code=502, detail=str(exc))


STOCKS_MAX_SYMBOLS = 16


def _safe_logo_version(symbol: str) -> str | None:
    """An icon problem must never cost a device its quotes."""
    try:
        return _logo_version(symbol)
    except Exception:
        return None


@app.get("/stocks/api/v1/stocks")
def get_stocks(
    symbols: str = Query(..., description="Comma-separated tickers, max 16."),
    authorization: str = Header(default=""),
):
    """Batch quotes for an embedded client: one request instead of N. Each
    entry has the same field names/types as /stock/{symbol} (symbol, last,
    change_pct, closes). Served from the same cache/poller; every requested
    symbol joins the poller's active set. Unknown/failed symbols are omitted
    so one bad ticker never fails the whole request."""
    _auth(authorization)

    # Parse, uppercase, de-dupe while preserving request order.
    requested: list[str] = []
    seen: set[str] = set()
    for raw in symbols.split(","):
        s = raw.strip().upper()
        if s and s not in seen:
            seen.add(s)
            requested.append(s)
    if not requested:
        raise HTTPException(status_code=400, detail="no symbols provided")
    if len(requested) > STOCKS_MAX_SYMBOLS:
        raise HTTPException(
            status_code=400,
            detail=f"too many symbols (max {STOCKS_MAX_SYMBOLS}, got {len(requested)})",
        )

    by_symbol: dict[str, dict] = {}
    pending: list[str] = []
    for s in requested:
        if not _is_allowed(s):
            continue  # unknown symbol -> omitted from quotes
        _mark_hot(s)
        _mark_active(s)
        fresh = _get_cached(s)
        if fresh:
            by_symbol[s] = fresh
        else:
            pending.append(s)

    # One Yahoo round-trip for everything not already warm in the cache.
    if pending:
        try:
            fetched = _fetch_batch(pending)
        except Exception:
            fetched = {}
        now = datetime.utcnow()
        for s, data in fetched.items():
            _cache[s] = {"ts": now, "data": data}
            by_symbol[s] = data
        # Still missing? Fall back to stale cache if present, else omit.
        for s in pending:
            if s not in by_symbol and s in _cache:
                by_symbol[s] = _cache[s]["data"]

    quotes = [
        {
            "symbol":     s,
            "last":       by_symbol[s]["last"],
            "change_pct": by_symbol[s]["change_pct"],
            "closes":     by_symbol[s]["closes"],
            **{k: by_symbol[s].get(k) for k in _EXTENDED_FIELDS},
            "logo":       _safe_logo_version(s),
        }
        for s in requested
        if s in by_symbol
    ]
    return {"quotes": quotes}


# --- Token management -----------------------------------------------------
# Per-device bearer tokens minted from the rozakos.eu stock-api page. Creating a
# key is OPEN (no master key) but bounded by TOKEN_MAX_ACTIVE + a per-IP rate
# limit; listing and revoking require the master API_SECRET. The plaintext token
# is returned exactly once, at creation; thereafter only its sha256 and a
# non-secret prefix are kept, so a leak of this table can't recover a usable key.
class TokenCreate(BaseModel):
    label: str = ""


def _token_store_ready():
    if _pool is None:
        raise HTTPException(status_code=503, detail="token store unavailable")


def _client_ip(request: Request) -> str:
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "-"
    )


# In-memory per-IP creation timestamps (single uvicorn worker, so process-local
# state is enough). ip -> list[epoch_seconds] within the trailing hour.
_token_create_hits: dict[str, list[float]] = {}
_token_create_lock = threading.Lock()


def _rate_limit_create(ip: str):
    with _token_create_lock:
        _rate_limit_create_unlocked(ip)


def _rate_limit_create_unlocked(ip: str):
    now = time.time()
    for old in [k for k, h in _token_create_hits.items() if now - h[-1] >= 3600]:
        del _token_create_hits[old]
    hits = [t for t in _token_create_hits.get(ip, []) if now - t < 3600]
    if len(hits) >= TOKEN_CREATE_PER_IP_HOURLY:
        raise HTTPException(
            status_code=429,
            detail="too many keys created from your network; try again later",
        )
    hits.append(now)
    _token_create_hits[ip] = hits


@app.post("/stocks/api/v1/tokens")
def create_token(body: TokenCreate, request: Request):
    _token_store_ready()
    _rate_limit_create(_client_ip(request))
    token = "sk_" + secrets.token_hex(24)
    digest = hashlib.sha256(token.encode()).hexdigest()
    prefix = token[:11]  # "sk_" + 8 hex chars — enough to identify a row
    label = (body.label or "").strip()[:100]
    # SELECT + INSERT in one transaction so the cap is enforced atomically.
    with _pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('api_tokens_create'))")
        cur.execute("SELECT count(*) FROM api_tokens WHERE revoked_at IS NULL")
        if cur.fetchone()[0] >= TOKEN_MAX_ACTIVE:
            raise HTTPException(
                status_code=429,
                detail=f"key limit reached ({TOKEN_MAX_ACTIVE} active); "
                "revoke one from the manage panel first",
            )
        cur.execute(
            "INSERT INTO api_tokens (token_sha256, token_prefix, label) "
            "VALUES (%s, %s, %s) RETURNING id, created_at",
            (digest, prefix, label),
        )
        row = cur.fetchone()
    return {
        "id": row[0],
        "label": label,
        "prefix": prefix,
        "created_at": row[1].isoformat(),
        # Shown once. There is no endpoint that can return this again.
        "token": token,
    }


@app.get("/stocks/api/v1/tokens")
def list_tokens(authorization: str = Header(default="")):
    _require_master(authorization)
    _token_store_ready()
    with _pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, label, token_prefix, created_at, last_used_at, revoked_at "
            "FROM api_tokens ORDER BY created_at DESC"
        )
        rows = cur.fetchall()
    return {
        "tokens": [
            {
                "id": r[0],
                "label": r[1],
                "prefix": r[2],
                "created_at": r[3].isoformat() if r[3] else None,
                "last_used_at": r[4].isoformat() if r[4] else None,
                "revoked": r[5] is not None,
                "revoked_at": r[5].isoformat() if r[5] else None,
            }
            for r in rows
        ]
    }


@app.delete("/stocks/api/v1/tokens/{token_id}")
def revoke_token(token_id: int, authorization: str = Header(default="")):
    _require_master(authorization)
    _token_store_ready()
    with _pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            "UPDATE api_tokens SET revoked_at = now() "
            "WHERE id = %s AND revoked_at IS NULL RETURNING id",
            (token_id,),
        )
        found = cur.fetchone()
    if not found:
        raise HTTPException(status_code=404, detail="token not found")
    return {"id": token_id, "revoked": True}


def _to_utc_dt(value) -> datetime | None:
    """Coerce a yfinance metadata timestamp (epoch number, datetime, or
    pandas Timestamp) into a tz-aware UTC datetime. Returns None for NaT or
    anything unrecognized."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    # pandas NaT / float NaN are never equal to themselves; NaT also sneaks
    # past the datetime isinstance check below, so reject it up front.
    try:
        if value != value:
            return None
    except Exception:
        pass
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    to_py = getattr(value, "to_pydatetime", None)
    if callable(to_py):
        value = to_py()
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return None


def _trading_period_rows(periods) -> list[tuple[datetime | None, datetime | None]]:
    """Normalize history_metadata['tradingPeriods'] into (start, end) UTC
    datetime pairs, one per regular session. Handles both the pandas
    DataFrame form (one row per day) and the nested-list-of-dicts form."""
    if periods is None:
        return []
    if hasattr(periods, "columns") and hasattr(periods, "itertuples"):
        cols = list(periods.columns)
        if "start" in cols and "end" in cols:
            return [
                (_to_utc_dt(row.start), _to_utc_dt(row.end))
                for row in periods.itertuples(index=False)
            ]
        return []
    out: list[tuple[datetime | None, datetime | None]] = []
    if isinstance(periods, list):
        stack = list(periods)
        while stack:
            item = stack.pop(0)
            if isinstance(item, list):
                stack = item + stack
            elif isinstance(item, dict) and "start" in item and "end" in item:
                out.append((_to_utc_dt(item["start"]), _to_utc_dt(item["end"])))
    return out


def _session_bounds_for(ticker, points: list[dict]) -> tuple[int, int] | None:
    """Regular-session open/close (epoch seconds, UTC) for the trading day
    the intraday points cover. Sourced from yfinance chart metadata so
    half-days/holidays use the exchange's real session, never a hardcoded
    16:00. Returns None when the bounds can't be determined."""
    if not points:
        return None
    meta = getattr(ticker, "history_metadata", None) or {}

    tz_name = meta.get("exchangeTimezoneName")
    try:
        market_tz = ZoneInfo(tz_name) if tz_name else MARKET_TZ
    except Exception:
        market_tz = MARKET_TZ

    target_day = (
        datetime.fromtimestamp(points[-1]["ts"], tz=timezone.utc)
        .astimezone(market_tz)
        .date()
    )

    # Preferred source: the per-day regular session from tradingPeriods.
    for start, end in _trading_period_rows(meta.get("tradingPeriods")):
        if start is None or end is None:
            continue
        if start.astimezone(market_tz).date() == target_day:
            return int(start.timestamp()), int(end.timestamp())

    # Fallback: currentTradingPeriod.regular, only if it lands on the same day.
    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    start = _to_utc_dt(regular.get("start"))
    end = _to_utc_dt(regular.get("end"))
    if start is not None and end is not None:
        if start.astimezone(market_tz).date() == target_day:
            return int(start.timestamp()), int(end.timestamp())

    return None


def _market_tz_and_day(ticker, points: list[dict]) -> tuple[ZoneInfo, date]:
    """Exchange timezone and the trading day the intraday points cover. Falls
    back to the current trading period, then to today in the exchange tz, so a
    day is available even before the first pre-market print lands."""
    meta = getattr(ticker, "history_metadata", None) or {}
    tz_name = meta.get("exchangeTimezoneName")
    try:
        market_tz = ZoneInfo(tz_name) if tz_name else MARKET_TZ
    except Exception:
        market_tz = MARKET_TZ

    if points:
        day = (
            datetime.fromtimestamp(points[-1]["ts"], tz=timezone.utc)
            .astimezone(market_tz)
            .date()
        )
        return market_tz, day

    regular = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    start = _to_utc_dt(regular.get("start"))
    if start is not None:
        return market_tz, start.astimezone(market_tz).date()
    return market_tz, datetime.now(tz=timezone.utc).astimezone(market_tz).date()


def _extended_window_for(ticker, points: list[dict]) -> tuple[int, int]:
    """Full extended-hours window (04:00–20:00 ET) as (open, close) epoch
    seconds for the trading day the 1d points cover. Unlike the regular session
    these are fixed wall-clock bounds, so a progressive chart has a stable
    x-axis span even during pre-market when only a few prints exist."""
    market_tz, day = _market_tz_and_day(ticker, points)
    open_dt = datetime(day.year, day.month, day.day, 4, 0, tzinfo=market_tz)
    close_dt = datetime(day.year, day.month, day.day, 20, 0, tzinfo=market_tz)
    return int(open_dt.timestamp()), int(close_dt.timestamp())


def _prev_close_from_meta(ticker) -> float | None:
    """Previous regular session's close, from yfinance chart metadata — lets a
    1d client color the chart by day-change without a second request. For a 1d
    chart `chartPreviousClose` is exactly the prior session's close."""
    meta = getattr(ticker, "history_metadata", None) or {}
    for key in ("chartPreviousClose", "previousClose"):
        v = meta.get(key)
        if isinstance(v, (int, float)) and math.isfinite(float(v)):
            return round(float(v), 4)
    return None


def _fetch_range(symbol: str, range_key: str, prepost: bool = False) -> dict:
    if _is_crypto(symbol):
        return _fetch_crypto_range(symbol, range_key)
    period, interval = RANGE_MAP[range_key]
    # prepost is meaningful only for the intraday 1d chart; ignore it elsewhere.
    include_prepost = prepost and range_key == "1d"
    ticker = yf.Ticker(_yahoo_symbol(symbol))
    hist = ticker.history(period=period, interval=interval, prepost=include_prepost)
    points: list[dict] = []
    if not hist.empty:
        for idx, row in hist.iterrows():
            v = row["Close"]
            if v is None or not math.isfinite(float(v)):
                continue
            ts = idx.to_pydatetime()
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            else:
                ts = ts.astimezone(timezone.utc)
            points.append({"ts": int(ts.timestamp()), "last": round(float(v), 4)})
    kind = "intraday" if interval in _INTRADAY_INTERVALS else "daily"
    result = {
        "symbol":   symbol,
        "range":    range_key,
        "interval": kind,
        "count":    len(points),
        "points":   points,
    }
    # range=1d only: expose the day's regular-session window so the device can
    # render the whole session as a fixed X axis (Revolut-style). Omitted when
    # bounds are unavailable — the client then falls back to a 6.5h assumption.
    if range_key == "1d":
        bounds = _session_bounds_for(ticker, points)
        if bounds is not None:
            result["session_open"], result["session_close"] = bounds
        # Extended-hours extras — only when prepost was requested, so the
        # default 1d payload stays byte-identical. session_open/close above
        # stay the *regular* bounds; window_open/close below span pre+post so a
        # client can style the extended segments and place a divider at 09:30.
        if include_prepost:
            result["market_state"] = _market_state()
            result["window_open"], result["window_close"] = \
                _extended_window_for(ticker, points)
            prev_close = _prev_close_from_meta(ticker)
            if prev_close is not None:
                result["prev_close"] = prev_close
    return result


def _downsample(points: list, limit: int) -> list:
    """Uniformly sample `points` down to at most `limit` items, always
    keeping the first and last point so the displayed % change stays
    correct. Returns the list unchanged when it's already small enough."""
    n = len(points)
    if limit <= 0 or n <= limit:
        return points
    if limit == 1:
        return [points[-1]]
    step = (n - 1) / (limit - 1)
    indices = sorted({round(i * step) for i in range(limit)})
    return [points[i] for i in indices]


def _effective_ttl(range_key: str, data: dict) -> int:
    """Cache TTL for a range payload. A live 1d prepost payload (market_state
    present and != CLOSED) is refreshed more often so progressive charts track
    the session; everything else keeps its static per-range TTL. Default
    (prepost-omitted) payloads carry no market_state, so they're unaffected."""
    base = RANGE_TTL[range_key]
    state = data.get("market_state")
    if state is not None and state != "CLOSED":
        return min(base, LIVE_RANGE_TTL)
    return base


def _apply_limit(data: dict, limit: int | None) -> dict:
    """Return a copy of a range payload downsampled to <= limit points.
    Leaves the cached payload untouched and preserves every other field
    (interval, session bounds, …); `count` is updated to match."""
    if not limit:
        return data
    points = data["points"]
    if len(points) <= limit:
        return data
    sampled = _downsample(points, limit)
    return {**data, "count": len(sampled), "points": sampled}


@app.get(
    "/stocks/api/v1/history/{symbol}",
    summary="Historical price points by range (yfinance) or legacy days (archive).",
)
def get_history(
    symbol: str,
    range_: RangeKey | None = Query(None, alias="range",
                                    description="One of 1d, 1w, 1mo, 6mo, 1y, 5y, max."),
    limit: int | None = Query(None, ge=1,
                              description="Max points to return for range=… ; "
                                          "server downsamples uniformly, keeping "
                                          "the first and last point."),
    prepost: bool = Query(False,
                          description="range=1d only: include pre-market (from "
                                      "04:00 ET) and after-hours (until 20:00 ET) "
                                      "points, plus window_open/window_close, "
                                      "market_state and prev_close. Ignored for "
                                      "other ranges."),
    days: int = Query(7, ge=1, le=HISTORY_RETENTION_DAYS,
                      description="Legacy: minute bars over the last N days from the archive."),
    authorization: str = Header(default=""),
):
    _auth(authorization)
    symbol = symbol.upper()
    if not _is_allowed(symbol):
        raise HTTPException(status_code=400, detail=f"unknown symbol: {symbol}")

    if range_ is not None:
        # prepost matters only for the intraday 1d equities chart.
        use_prepost = prepost and range_ == "1d" and not _is_crypto(symbol)
        key = (symbol, range_, use_prepost)
        now = datetime.now(tz=timezone.utc)
        cached = _range_cache.get(key)
        if cached and (now - cached[0]).total_seconds() < _effective_ttl(range_, cached[1]):
            return _apply_limit(cached[1], limit)
        try:
            data = _fetch_range(symbol, range_, prepost=use_prepost)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        with _range_lock:
            _range_cache.pop(key, None)
            _range_cache[key] = (now, data)
            while len(_range_cache) > RANGE_CACHE_MAX:
                del _range_cache[next(iter(_range_cache))]  # the oldest answer
        return _apply_limit(data, limit)

    # Legacy ?days=N path — minute bars from the Postgres archive.
    if _pool is None:
        raise HTTPException(status_code=503, detail="history not available")

    cutoff = datetime.now(tz=timezone.utc) - timedelta(days=days)
    with _pool.connection() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT ts, last FROM prices WHERE symbol = %s AND ts > %s ORDER BY ts ASC",
            (symbol, cutoff),
        )
        rows = cur.fetchall()

    return {
        "symbol": symbol,
        "days":   days,
        "count":  len(rows),
        "points": [{"ts": ts.isoformat(), "last": last} for ts, last in rows],
    }


def _test_logo_png() -> bytes:
    img = Image.new("RGBA", (LOGO_SIZE, LOGO_SIZE), (255, 0, 0, 255))
    draw = ImageDraw.Draw(img)
    draw.line([(0, 0), (LOGO_SIZE - 1, LOGO_SIZE - 1)], fill=(0, 255, 0, 255), width=6)
    cx = cy = LOGO_SIZE // 2
    r = 8
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(0, 0, 255, 255))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


LOGO_ALLOWED_SIZES = {32, 36, 48, 64}
LOGO_FORMATS = {"png": "image/png", "rgb565a8": "application/octet-stream"}
# A device waiting on a first lookup holds a server thread: only a few may.
_inline_lookups = threading.BoundedSemaphore(3)


@app.get("/stocks/api/v1/logo/{symbol}")
def get_logo(
    symbol: str,
    test: int = 0,
    size: int = 64,
    fmt: str = Query("png", alias="format", description="png or rgb565a8."),
    authorization: str = Header(default=""),
):
    _auth(authorization)
    symbol = symbol.upper()
    if not SYMBOL_PATTERN.fullmatch(symbol) or not _is_allowed(symbol):
        raise HTTPException(status_code=400, detail=f"unknown symbol: {symbol}")
    if size not in LOGO_ALLOWED_SIZES:
        raise HTTPException(
            status_code=400,
            detail=f"size must be one of {sorted(LOGO_ALLOWED_SIZES)}",
        )
    if fmt not in LOGO_FORMATS:
        raise HTTPException(status_code=400, detail="format must be png or rgb565a8")
    if test or os.getenv("STOCK_API_LOGO_TEST") == "1":
        data = _test_logo_png()
        if fmt == "rgb565a8":
            img = Image.open(BytesIO(data)).resize((size, size))
            data = icons.to_rgb565a8(img)
        print(f"[logo] {symbol} test=1 bytes={len(data)}")
        return Response(
            content=data,
            media_type=LOGO_FORMATS[fmt],
            headers={"Cache-Control": "no-store"},
        )

    picture = _picture(symbol)
    if picture.pending and _inline_lookups.acquire(blocking=False):
        try:
            _run_job(picture.job)
        except Exception as exc:  # e.g. a full disk: serve the letter icon
            print(f"[icons] {symbol}: {type(exc).__name__}", flush=True)
        finally:
            _inline_lookups.release()
    elif picture.job:
        _want(picture.job)
    version, data, picture = _render_logo(symbol, size, fmt)
    if picture.pending:
        cache = "no-store"
    elif picture.path is None:
        cache = "public, max-age=86400"
    else:
        cache = "public, max-age=2592000"
    return Response(
        content=data,
        media_type=LOGO_FORMATS[fmt],
        headers={"Cache-Control": cache, "X-Logo-Version": version},
    )


@app.get("/stocks/api/v1/logos")
def get_logos_manifest(
    symbols: str = Query(..., description="Comma-separated tickers."),
    authorization: str = Header(default=""),
):
    _auth(authorization)
    out: dict[str, dict] = {}
    for raw in symbols.split(","):
        s = raw.strip().upper()
        if not s or s in out or not SYMBOL_PATTERN.fullmatch(s):
            continue
        out[s] = {
            "url": f"/stocks/api/v1/logo/{s}",
            "cached": not _picture(s).pending,
        }
    return {"logos": out}

"""Ticker icons: which picture belongs to a ticker, how it looks on a dark
screen, and how a company's own icon is fetched from its website.

No server state lives here; main.py holds the cache files, the routes and the
background filler.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import urljoin, urlparse

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageStat

# Part of every logo version. Raise it whenever rendering changes what a device
# would see, so devices fetch the new pictures.
RENDER_VERSION = 1

SCREEN = (0x16, 0x20, 0x2D)
CORNER_RATIO = 0.22
WHITE_TILE_MARGIN = 0.12
MASTER_SIZE = 256
MIN_NATIVE = 32
USER_AGENT = "stock-api-logo/1.0 (+https://rozakos.eu)"

try:
    _LANCZOS = Image.Resampling.LANCZOS
except AttributeError:
    _LANCZOS = Image.LANCZOS


def version_of(source: bytes) -> str:
    """8 hex digits from the source picture's bytes plus RENDER_VERSION."""
    return hashlib.sha256(b"%d\0" % RENDER_VERSION + source).hexdigest()[:8]


# --- Which picture ---------------------------------------------------------

# Where a security description starts inside a listing name. What comes before
# it is the company, and two tickers are the same company only when that part
# is identical.
_DESCRIPTOR = re.compile(
    r"\b(?:common (?:stock|shares?|units?)|new common|ordinary shares?|"
    r"capital stock|class [a-z]\b|series [a-z0-9]{1,3}\b|american depositary|"
    r"depositary|units?\b|warrants?\b|rights?\b|preferred (?:stock|shares?|units?)|"
    r"preference shares?|cumulative|non-cumulative|redeemable|perpetual|"
    r"subordinat\w*|senior notes|notes due|debentures|each (?:representing|consisting)|"
    r"shares of beneficial|beneficial interest|registered (?:ordinary )?shares)"
    r"|\d+(?:\.\d+)?\s*%"
)
_FUND = re.compile(r"\b(?:etfs?|etns?|etv|fund)\b", re.I)
# Anything but a plain common or ordinary share.
_SECONDARY = re.compile(
    r"\b(?:class [a-z]|series [a-z0-9]{1,3}|capital stock|depositary|units?|warrants?|"
    r"rights?|preferred|preference|notes|debentures|bonds|subordinat\w*)\b|%", re.I
)
_DOT_CLASS = re.compile(r"[A-Z]+\.[ABKV]")


def company_key(name: str) -> str:
    s = name.lower().replace("\xa0", " ").replace("(the)", " ")
    cut = _DESCRIPTOR.search(s)
    if cut:
        s = s[:cut.start()]
    s = " ".join(re.sub(r"[^a-z0-9&]+", " ", s).split())
    s = s.removeprefix("the ")
    return s if len(s) >= 3 else ""


class Catalog:
    """Decides, from names alone (no network, no image work), where a ticker's
    picture comes from. `names` is {symbol: (security name, is_etf)}."""

    def __init__(self, collection: set[str], names: dict, issuers: list, etf_exact: set[str]):
        self.collection = collection
        self.names = names
        self.etf_exact = etf_exact
        self.issuers = [
            (re.compile(("" if anywhere else "^") + r"\b" + re.escape(prefix) + r"(?![\w-])", re.I), target)
            for prefix, target, anywhere in (
                (row[0], row[1], len(row) > 2 and row[2] == "anywhere") for row in issuers
            )
        ]
        self._keys: dict[str, str] = {}
        groups: dict[str, list[str]] = {}
        for sym, (name, etf) in names.items():
            key = "" if etf else company_key(name)
            if key:
                self._keys[sym] = key
                groups.setdefault(key, []).append(sym)
        # The plain common-stock ticker first.
        for members in groups.values():
            members.sort(key=lambda s: ("$" in s or "." in s, len(s), s))
        self._groups = groups
        self._memo: dict[str, tuple[str, str, str]] = {}

    def is_etf(self, symbol: str) -> bool:
        return symbol in self.names and bool(self.names[symbol][1])

    def _own(self, symbol: str) -> str | None:
        """The collection file that is this very security's."""
        if symbol in self.collection:
            # A fund's ticker is very often a reused one: the collection still
            # holds the icon of the company that had it before. Funds only take
            # their own-ticker icon when it was checked by eye.
            if not self.is_etf(symbol) or symbol in self.etf_exact:
                return symbol
        if _DOT_CLASS.fullmatch(symbol) and not self.is_etf(symbol):
            joined = symbol.replace(".", "")  # BRK.B is BRKB.png
            if joined in self.collection and (
                joined not in self.names or self._keys.get(joined) == self._keys.get(symbol)
            ):
                return joined
        return None

    def _same_company(self, a: str, b: str) -> bool:
        """The names already match. Two plain common stocks under one name are
        two companies (First BanCorp FBP, First Bancorp FBNC): a company's two
        listed shares say which class they are."""
        base = lambda s: re.split(r"[.$]", s)[0]
        return base(a) == base(b) or any(_SECONDARY.search(self.names[s][0]) for s in (a, b))

    def issuer(self, symbol: str) -> str | None:
        """The fund company's collection ticker or website domain."""
        if symbol not in self.names:
            return None
        name, etf = self.names[symbol]
        if not (etf or _FUND.search(name)):
            return None
        for pattern, target in self.issuers:
            if pattern.search(name) and ("." in target or target in self.collection):
                return target
        return None

    def choose(self, symbol: str) -> tuple[str, str, str]:
        """(where, ref, why): ("collection", TICKER, "exact"|"company"|"fund"),
        ("domain", domain, "fund") or ("lookup", SYMBOL, "")."""
        found = self._memo.get(symbol)
        if found is None:
            found = self._choose(symbol)
            if symbol in self.names:  # only known tickers, so it stays bounded
                self._memo[symbol] = found
        return found

    def _choose(self, symbol: str) -> tuple[str, str, str]:
        own = self._own(symbol)
        if own:
            return "collection", own, "exact"
        siblings = [
            other for other in self._groups.get(self._keys.get(symbol, ""), [])
            if self._same_company(symbol, other)
        ]
        for other in siblings:
            if other != symbol and (file := self._own(other)):
                return "collection", file, "company"
        target = self.issuer(symbol)
        if target:
            return ("domain" if "." in target else "collection"), target, "fund"
        # One website lookup per company: units and warrants follow the stock.
        return "lookup", siblings[0] if siblings else symbol, ""


def load_issuers(path) -> tuple[list, set[str]]:
    try:
        data = json.loads(path.read_text())
        return data["issuers"], set(data["etf_exact"])
    except (OSError, ValueError, KeyError):
        return [], set()


# --- Looks -----------------------------------------------------------------

def decode_image(raw: bytes) -> Image.Image | None:
    """Bytes to RGBA, taking the largest frame of a multi-size ICO."""
    if not raw:
        return None
    try:
        img = Image.open(BytesIO(raw))
        if img.format == "ICO":
            sizes = img.ico.sizes()
            if sizes:
                img.size = max(sizes)
        if img.width * img.height > 4096 * 4096:
            return None
        return img.convert("RGBA")
    except Exception:
        return None


def resize_rgba(img: Image.Image, target: tuple[int, int]) -> Image.Image:
    """Resample with premultiplied alpha so edges don't bleed toward black."""
    if img.size == target:
        return img
    return img.convert("RGBa").resize(target, _LANCZOS).convert("RGBA")


def autocrop_alpha(img: Image.Image) -> Image.Image:
    bbox = img.getchannel("A").point(lambda a: 255 if a > 8 else 0).getbbox()
    return img.crop(bbox) if bbox else img


def _luminance(r: int, g: int, b: int) -> float:
    def lin(c: int) -> float:
        c /= 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def _contrast(ratio: float) -> float:
    """The luminance that has this contrast on the screen colour."""
    return ratio * (_luminance(*SCREEN) + 0.05) - 0.05


# What counts as too dark. Greys and thin marks fade first on a small panel; a
# large coloured mark stays readable with less.
_DARK = _contrast(2.4)
_DARK_FAINT = _contrast(3.0)
_THIN = 0.3                     # share of its square a mark covers


def _too_dark(r: int, g: int, b: int, thin: bool = False) -> bool:
    faint = thin or max(r, g, b) - min(r, g, b) < 40
    return _luminance(r, g, b) < (_DARK_FAINT if faint else _DARK)


def classify(img: Image.Image) -> str:
    """For an already cropped picture: "tile" (baked background), "white"
    (dark mark needing a white tile), "outline" (dark and white parts, so a
    white tile would hide the white ones) or "plain"."""
    w, h = img.size
    solid = sum(img.getchannel("A").histogram()[250:]) / (w * h)
    if 0.8 <= w / h <= 1.25 and solid >= 0.92:
        return "tile"
    scale = min(1.0, 64 / max(w, h))
    small = resize_rgba(img, (max(1, round(w * scale)), max(1, round(h * scale))))
    padded = Image.new("RGBA", (small.width + 4, small.height + 4), (0, 0, 0, 0))
    padded.paste(small, (2, 2))
    mask = padded.getchannel("A").point(lambda a: 255 if a >= 128 else 0)
    inner = mask.filter(ImageFilter.MinFilter(5))
    thin = mask.histogram()[255] < _THIN * max(small.size) ** 2
    visible = edge = dark = edge_dark = edge_white = 0
    for (r, g, b, _), m, i in zip(padded.getdata(), mask.getdata(), inner.getdata()):
        if not m:
            continue
        faded = _too_dark(r, g, b, thin)
        visible += 1
        dark += faded
        if not i:
            edge += 1
            edge_dark += faded
            edge_white += _luminance(r, g, b) > 0.75
    if not edge:
        return "plain"
    share = edge_dark / edge
    if share >= 0.25 or (share >= 0.15 and dark / visible >= 0.5):
        return "outline" if edge_white / edge >= 0.25 else "white"
    return "plain"


def _rounded_mask(size: int) -> Image.Image:
    big = Image.new("L", (size * 4, size * 4), 0)
    ImageDraw.Draw(big).rounded_rectangle(
        [0, 0, size * 4 - 1, size * 4 - 1], radius=round(size * 4 * CORNER_RATIO), fill=255
    )
    return big.resize((size, size), _LANCZOS)


def _squared(img: Image.Image) -> Image.Image:
    """Pad a nearly square opaque picture with its own border colour."""
    w, h = img.size
    if w == h:
        return img
    px = img.load()
    border = [px[x, y] for x in range(w) for y in (0, h - 1)]
    border += [px[x, y] for y in range(h) for x in (0, w - 1)]
    solid = [p for p in border if p[3] >= 250] or border
    fill = tuple(sorted(p[c] for p in solid)[len(solid) // 2] for c in range(3)) + (255,)
    side = max(w, h)
    out = Image.new("RGBA", (side, side), fill)
    out.alpha_composite(img, ((side - w) // 2, (side - h) // 2))
    return out


def _fitted(img: Image.Image, box: int) -> Image.Image:
    scale = min(box / img.width, box / img.height)
    return resize_rgba(
        img, (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
    )


def render(img: Image.Image, size: int, content_ratio: float) -> Image.Image:
    """The picture as a size x size RGBA square for a dark screen."""
    img = autocrop_alpha(img.convert("RGBA"))
    look = classify(img)
    content = max(1, round(size * content_ratio))
    offset = (size - content) // 2
    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    if look in ("tile", "white"):
        mask = _rounded_mask(content)
        if look == "tile":
            tile = resize_rgba(_squared(img), (content, content))
            tile.putalpha(ImageChops.multiply(tile.getchannel("A"), mask))
        else:
            tile = Image.new("RGBA", (content, content), (255, 255, 255, 255))
            # A wide mark stays clear of the round corners: give it more room.
            margin = WHITE_TILE_MARGIN / (2 if img.width > 2 * img.height else 1)
            mark = _fitted(img, max(1, round(content * (1 - 2 * margin))))
            tile.alpha_composite(mark, ((content - mark.width) // 2, (content - mark.height) // 2))
            tile.putalpha(mask)
        canvas.paste(tile, (offset, offset))
        return canvas
    rim = max(1, round(size / 28)) if look == "outline" else 0
    mark = _fitted(img, content - 2 * rim)
    at = ((size - mark.width) // 2, (size - mark.height) // 2)
    if rim:
        # A light rim behind the dark parts only (white text needs none): the
        # mark's colours and inner detail stay.
        alpha = Image.new("L", (size, size), 0)
        alpha.paste(mark.getchannel("A"), at)
        halo = Image.new("RGBA", (size, size), (240, 242, 245, 0))
        # Outside only: cut-out letters inside the mark must stay cut out.
        ground = Image.new("L", (size + 2, size + 2), 0)
        ground.paste(alpha.point(lambda v: 255 if v >= 128 else 0), (1, 1))
        ImageDraw.floodfill(ground, (0, 0), 128)
        outside = ground.crop((1, 1, size + 1, size + 1)).point(lambda v: 255 if v == 128 else 0)
        dark = Image.new("L", mark.size)
        dark.putdata([a if _too_dark(r, g, b) else 0 for r, g, b, a in mark.getdata()])
        shade = Image.new("L", (size, size), 0)
        shade.paste(dark, at)
        grown = shade.filter(ImageFilter.MaxFilter(2 * rim + 1))
        halo.putalpha(ImageChops.multiply(grown, outside))
        halo.alpha_composite(mark, at)
        return halo
    canvas.paste(mark, at)
    return canvas


def to_png(img: Image.Image) -> bytes:
    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def to_rgb565a8(img: Image.Image) -> bytes:
    """All pixels as little-endian RGB565, then all alpha bytes."""
    data = img.convert("RGBA").tobytes()
    out = bytearray()
    for i in range(0, len(data), 4):
        v = (data[i] >> 3) << 11 | (data[i + 1] >> 2) << 5 | data[i + 2] >> 3
        out += v.to_bytes(2, "little")
    out += data[3::4]
    return bytes(out)


_PALETTE = (
    (47, 111, 222), (217, 72, 15), (43, 138, 62), (156, 54, 181),
    (194, 37, 92), (11, 114, 133), (95, 61, 196), (245, 159, 0),
    (148, 216, 45), (102, 217, 232), (224, 49, 49), (255, 146, 43),
)


def letter_spec(symbol: str) -> tuple[str, tuple[int, int, int]]:
    """Text and colour of a letter icon: stable across restarts, and the same
    for all tickers that share the base (BAC, BAC$K)."""
    base = re.split(r"[.$\-^=]", symbol.lstrip("^"))[0] or symbol
    pick = int.from_bytes(hashlib.sha256(base.encode()).digest()[:4], "big")
    return base[:3], _PALETTE[pick % len(_PALETTE)]


def letter_image(symbol: str) -> Image.Image:
    text, fill = letter_spec(symbol)
    size = MASTER_SIZE
    ink = (16, 20, 28) if _luminance(*fill) > 0.3 else (255, 255, 255)
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([0, 0, size - 1, size - 1], radius=round(size * CORNER_RATIO), fill=(*fill, 255))
    px = {1: 180, 2: 150, 3: 126}[len(text)]
    while True:
        font = ImageFont.load_default(px)  # Pillow's own font: same everywhere
        stroke = max(1, px // 34)
        box = draw.textbbox((0, 0), text, font=font, stroke_width=stroke)
        if box[2] - box[0] <= size * 0.86 or px <= 20:
            break
        px -= 4
    draw.text(
        ((size - box[2] - box[0]) / 2, (size - box[3] - box[1]) / 2),
        text, font=font, fill=(*ink, 255), stroke_width=stroke, stroke_fill=(*ink, 255),
    )
    return img


# --- A company's own website icon -------------------------------------------

class Transient(Exception):
    """Nothing could be reached: try again later, record no verdict."""


class Refused(Exception):
    """The service told us to stop (rate limit, forbidden)."""


_GENERIC_URLS = (
    "parastorage.com", "s.w.org", "/wp-includes/images/", "default-favicon",
    "img1.wsimg.com/isteam/ip/static/pwa",
)
_PARKED_HOSTS = ("godaddy.com", "sedo.com", "hugedomains.com", "afternic.com", "dan.com")


def check_public(url: str) -> None:
    """The address comes from a third party's page: only public web servers."""
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("not a web address")
    for info in socket.getaddrinfo(parts.hostname, None):
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ValueError("not a public address")


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def web_get(url: str, limit: int = 2_000_000, timeout: int = 7) -> tuple[bytes, str]:
    """(body, final url) with a size limit and an overall deadline."""
    check_public(url)
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "text/html,image/*,*/*"}
    )
    deadline = time.monotonic() + 2 * timeout
    body = bytearray()
    # Cookies: some sites redirect in a loop until they can set one.
    opener = urllib.request.build_opener(_CheckedRedirect, urllib.request.HTTPCookieProcessor())
    with opener.open(req, timeout=timeout) as resp:
        while len(body) < limit:
            chunk = resp.read1(65536)
            if not chunk:
                break
            body += chunk
            if time.monotonic() > deadline:
                raise TimeoutError("too slow")
        return bytes(body[:limit]), resp.geturl()


class _Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.icons: list[tuple[str, int, str]] = []  # (kind, size, href)
        self.manifest = ""

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        a = {k: v or "" for k, v in attrs}
        rel, href = a.get("rel", "").lower(), a.get("href", "")
        if not href:
            return
        if "manifest" in rel:
            self.manifest = href
        elif "icon" in rel and "mask" not in rel:
            found = re.match(r"(\d+)", a.get("sizes", ""))
            kind = "touch" if "apple-touch" in rel else "favicon"
            self.icons.append((kind, int(found.group(1)) if found else 0, href))


def usable(img: Image.Image) -> bool:
    """False for tracking pixels, tiny, blank and single-colour pictures."""
    if min(img.size) < MIN_NATIVE:
        return False
    box = img.getchannel("A").point(lambda a: 255 if a > 8 else 0).getbbox()
    if not box:
        return False
    crop = img.crop(box)
    if max(crop.size) < MIN_NATIVE // 2 or min(crop.size) < 4:
        return False
    if sum(crop.getchannel("A").histogram()[250:]) / (crop.width * crop.height) > 0.98:
        if max(ImageStat.Stat(crop.convert("RGB")).stddev) < 4:
            return False
    return True


def fetch_site_icon(domain: str, get=None) -> Image.Image | None:
    """apple-touch-icon or manifest icon, else the largest favicon, else the
    DuckDuckGo / Google favicon services. None means there is none; Transient
    means nothing answered at all."""
    get = get or web_get
    reached = False

    def fetch(url: str, limit: int = 2_000_000):
        nonlocal reached
        try:
            found = get(url, limit)
        except urllib.error.HTTPError:
            reached = True
            return None
        except Exception:
            return None
        reached = True
        return found

    def best(urls: list[str]) -> Image.Image | None:
        chosen = None
        for url in list(dict.fromkeys(urls))[:5]:
            if url.startswith("data:") or url.split("?")[0].endswith(".svg"):
                continue
            found = fetch(url)
            if not found or any(g in found[1].lower() for g in _GENERIC_URLS):
                continue
            img = decode_image(found[0])
            if img is None or not usable(img):
                continue
            if chosen is None or min(img.size) > min(chosen.size):
                chosen = img
            if min(chosen.size) >= 128:
                break
        return chosen

    page = None
    for base in (f"https://www.{domain}/", f"https://{domain}/"):
        page = fetch(base, 1_000_000)
        if page:
            break
    if page and (urlparse(page[1]).hostname or "").removeprefix("www.") in _PARKED_HOSTS:
        return None
    if page:
        url = page[1]
        links = _Links()
        try:
            links.feed(page[0].decode("utf-8", "replace"))
        except Exception:
            pass
        ranked = sorted(links.icons, key=lambda i: -i[1])
        touch = [urljoin(url, h) for kind, _, h in ranked if kind == "touch"][:2]
        if links.manifest:
            found = fetch(urljoin(url, links.manifest), 200_000)
            if found:
                try:
                    listed = json.loads(found[0])["icons"]
                    listed.sort(key=lambda i: -int(re.match(r"\d*", i.get("sizes", "")).group() or 0))
                    touch += [urljoin(found[1], i["src"]) for i in listed[:2]]
                except Exception:
                    pass
        touch.append(urljoin(url, "/apple-touch-icon.png"))
        favicons = [urljoin(url, h) for kind, _, h in ranked if kind == "favicon"][:4]
        # /favicon.ico is often a framework's default: only when the page names
        # no usable icon of its own.
        img = best(touch) or best(favicons) or best([urljoin(url, "/favicon.ico")])
        if img is not None:
            return img
    img = best([
        f"https://icons.duckduckgo.com/ip3/{domain}.ico",
        f"https://www.google.com/s2/favicons?domain={domain}&sz=256",
    ])
    if img is None and not reached:
        raise Transient(domain)
    return img


def as_master(img: Image.Image) -> bytes:
    """What is kept on disk: trimmed, at most MASTER_SIZE, never enlarged."""
    img = autocrop_alpha(img)
    if max(img.size) > MASTER_SIZE:
        img = _fitted(img, MASTER_SIZE)
    return to_png(img)

"""Offline tests for the icons: the /logo, /logos and "logo" field contract,
which picture a ticker gets, how it is rendered, the background filler and the
collection download. Nothing here touches the network or yfinance; the
lifespan is not entered, so no background loops run.
"""
from __future__ import annotations

import io
import json
import struct
import sys
import tarfile
import urllib.error
from datetime import datetime
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

import icons
import main

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import update_icons  # noqa: E402

API = "/stocks/api/v1"


def png(img: Image.Image) -> bytes:
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def disc(colour, size=250) -> Image.Image:
    """A transparent mark."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse([20, 20, size - 20, size - 20], fill=colour)
    return img


def solid(colour, w=250, h=250) -> Image.Image:
    return Image.new("RGBA", (w, h), colour)


def collect(**files):
    """Put pictures into the collection."""
    main.ICON_DIR.mkdir(parents=True, exist_ok=True)
    for name, img in files.items():
        (main.ICON_DIR / f"{name}.png").write_bytes(png(img))


def listed(**names):
    """{ticker: name} or {ticker: (name, True)} for an ETF."""
    main._names = {
        s: v if isinstance(v, tuple) else (v, False) for s, v in names.items()
    }


def cached(stem, img=None):
    main.LOGO_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (main.LOGO_CACHE_DIR / f"{stem}.web.png").write_bytes(png(img or disc((0, 128, 255, 255))))


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "API_SECRET", "")
    monkeypatch.setattr(main, "_logo_overrides", {})
    monkeypatch.setattr(main, "_symbols", set())
    return TestClient(main.app)


@pytest.fixture
def quotes(monkeypatch):
    def put(*symbols):
        for s in symbols:
            main._cache[s] = {"ts": datetime.utcnow(), "data": {
                "symbol": s, "last": 1.0, "change_pct": 0.0, "closes": [1.0, 1.0]}}

    monkeypatch.setattr(main, "_cache", {})
    return put


def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used")

    monkeypatch.setattr(main, "_ticker_domain", boom)
    monkeypatch.setattr(main, "_http_get", boom)
    monkeypatch.setattr(main, "_coingecko_get", boom)
    monkeypatch.setattr(icons, "fetch_site_icon", boom)


# --- the contract -----------------------------------------------------------

def test_stocks_has_logo_field_without_network_or_image_work(client, quotes, monkeypatch):
    no_network(monkeypatch)
    monkeypatch.setattr(icons, "render", lambda *a: pytest.fail("image work"))
    monkeypatch.setattr(icons, "decode_image", lambda *a: pytest.fail("image work"))
    collect(AMD=disc((0, 200, 0, 255)))
    listed(AMD="Advanced Micro Devices, Inc. Common Stock", NEWCO="NewCo Inc. Common Stock")
    quotes("AMD", "NEWCO")

    got = {q["symbol"]: q["logo"] for q in
           client.get(f"{API}/stocks?symbols=AMD,NEWCO").json()["quotes"]}

    assert len(got["AMD"]) == 8 and set(got["AMD"]) <= set("0123456789abcdef")
    assert got["NEWCO"] is None
    assert list(main._wanted) == ["NEWCO"]  # queued for the background


def test_unknown_icon_has_a_version_on_a_later_call(client, quotes, monkeypatch):
    monkeypatch.setattr(main, "_ticker_domain", lambda s: "newco.test")
    monkeypatch.setattr(icons, "fetch_site_icon", lambda d: disc((9, 90, 200, 255)))
    quotes("NEWCO")
    assert client.get(f"{API}/stocks?symbols=NEWCO").json()["quotes"][0]["logo"] is None
    main._icon_step()
    version = client.get(f"{API}/stocks?symbols=NEWCO").json()["quotes"][0]["logo"]
    r = client.get(f"{API}/logo/NEWCO?size=36&format=rgb565a8")
    assert r.headers["x-logo-version"] == version


def test_logo_problem_never_costs_the_quotes(client, quotes, monkeypatch):
    monkeypatch.setattr(main, "_picture", lambda s: 1 / 0)
    quotes("AMD")
    q = client.get(f"{API}/stocks?symbols=AMD").json()["quotes"][0]
    assert q["logo"] is None and q["last"] == 1.0


def test_rgb565a8_byte_for_byte(client):
    collect(AAA=solid((0xFF, 0x80, 0x08, 255)))
    r = client.get(f"{API}/logo/aaa?size=36&format=rgb565a8&v=deadbeef")

    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-length"] == str(36 * 36 * 3) == str(len(r.content))
    assert r.headers["x-logo-version"] == main._logo_version("AAA")
    colour, alpha = r.content[: 36 * 36 * 2], r.content[36 * 36 * 2:]
    # middle pixel: RGB565 little-endian, fully opaque; no margin, so the
    # middle of every edge is opaque too and only the rounded corners are not
    assert struct.unpack_from("<H", colour, (18 * 36 + 18) * 2)[0] == (31 << 11) | (32 << 5) | 1
    assert alpha[0] == 0 and alpha[18] == alpha[18 * 36] == alpha[18 * 36 + 35] == 255


def test_rgb565_and_alpha_layout():
    img = Image.new("RGBA", (2, 2))
    img.putdata([(255, 0, 0, 10), (0, 255, 0, 20), (0, 0, 255, 30), (8, 4, 8, 40)])
    assert icons.to_rgb565a8(img) == bytes(
        [0x00, 0xF8, 0xE0, 0x07, 0x1F, 0x00, 0x21, 0x08, 10, 20, 30, 40])


def test_png_keeps_margin_and_all_sizes_are_served(client):
    collect(AAA=disc((0, 128, 255, 255)))
    for size in (32, 36, 48, 64):
        r = client.get(f"{API}/logo/AAA?size={size}")
        img = Image.open(BytesIO(r.content))
        assert img.size == (size, size) and img.mode == "RGBA"
        assert r.headers["x-logo-version"] == main._logo_version("AAA")
    assert img.getchannel("A").getbbox() == (2, 2, 62, 62)
    assert client.get(f"{API}/logo/AAA").content == r.content  # default 64 png
    assert "max-age=2592000" in r.headers["cache-control"]
    assert client.get(f"{API}/logo/AAA?size=96").status_code == 400
    assert client.get(f"{API}/logo/AAA?format=bmp").status_code == 400
    assert client.get(f"{API}/logo/A%20B").status_code == 400


def test_version_follows_the_picture_not_the_file_time(monkeypatch):
    collect(AAA=disc((0, 128, 255, 255)))
    path = main.ICON_DIR / "AAA.png"
    first = main._logo_version("AAA")
    path.write_bytes(path.read_bytes())            # touched, same bytes
    assert main._logo_version("AAA") == first
    path.write_bytes(png(disc((255, 0, 0, 255))))  # new picture
    second = main._logo_version("AAA")
    assert second != first
    monkeypatch.setattr(icons, "RENDER_VERSION", icons.RENDER_VERSION + 1)
    main._versions.clear()
    assert main._logo_version("AAA") != second


def test_version_is_cached_so_a_batch_costs_next_to_nothing(monkeypatch):
    collect(AAA=disc((0, 128, 255, 255)))
    first = main._logo_version("AAA")
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("read again"))
    assert main._logo_version("AAA") == first


def test_letter_icon_is_stable_across_restarts():
    # fixed values: hash() would differ on every start
    assert icons.letter_spec("BAC") == icons.letter_spec("BAC$K")
    assert icons.letter_spec("ZZZQ") == ("ZZZ", icons.letter_spec("ZZZQ")[1])
    import os, subprocess
    code = "import icons;print(icons.letter_spec('QWER'))"
    root = Path(__file__).resolve().parent.parent
    seen = {
        subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True,
                       env={**os.environ, "PYTHONHASHSEED": seed}).stdout
        for seed in ("1", "2")
    }
    assert len(seen) == 1 and "QWE" in seen.pop()


def test_every_ticker_gets_an_icon_and_a_letter_is_replaced_later(client, monkeypatch):
    monkeypatch.setattr(main, "_ticker_domain", lambda s: None)
    r = client.get(f"{API}/logo/NOPE")
    assert r.status_code == 200 and "max-age=86400" in r.headers["cache-control"]
    letter = main._logo_version("NOPE")
    assert r.headers["x-logo-version"] == letter
    assert main._picture("NOPE").job is None        # not asked again for 30 days

    miss = main.LOGO_CACHE_DIR / "NOPE.miss.json"
    note = json.loads(miss.read_text())
    assert note["retry_at"] - note["ts"] == pytest.approx(30 * 86400)
    miss.write_text(json.dumps({**note, "retry_at": 0}))
    assert main._logo_version("NOPE") == letter     # still the letter meanwhile

    monkeypatch.setattr(main, "_ticker_domain", lambda s: "nope.test")
    monkeypatch.setattr(icons, "fetch_site_icon", lambda d: disc((9, 90, 200, 255)))
    main._icon_step()
    assert main._logo_version("NOPE") not in (letter, None)
    assert not miss.exists()


def test_test_mode_png_and_raw(client, monkeypatch):
    no_network(monkeypatch)
    img = Image.open(BytesIO(client.get(f"{API}/logo/ASML?test=1").content))
    assert img.size == (64, 64) and img.getpixel((32, 32)) == (0, 0, 255, 255)
    r = client.get(f"{API}/logo/ASML?test=1&size=36&format=rgb565a8")
    assert len(r.content) == 36 * 36 * 3


def test_manifest(client):
    cached("AAPL")
    logos = client.get(f"{API}/logos?symbols=aapl,,AAPL, ,IONQ").json()["logos"]
    assert logos == {
        "AAPL": {"url": f"{API}/logo/AAPL", "cached": True},
        "IONQ": {"url": f"{API}/logo/IONQ", "cached": False},
    }


# --- which picture ----------------------------------------------------------

def test_source_order(monkeypatch, tmp_path):
    no_network(monkeypatch)
    own = tmp_path / "own.png"
    own.write_bytes(png(disc((1, 1, 200, 255))))
    collect(AAA=disc((0, 200, 0, 255)), BBB=disc((200, 0, 0, 255)))
    listed(AAA="Alpha Corp Common Stock")
    cached("AAA")
    monkeypatch.setattr(main, "_logo_overrides", {"AAA": own.as_uri()})
    assert main._picture("AAA").path == own                       # override
    monkeypatch.setattr(main, "_logo_overrides", {"AAA": "collection:BBB"})
    assert main._picture("AAA").path == main.ICON_DIR / "BBB.png"
    monkeypatch.setattr(main, "_logo_overrides", {})
    assert main._picture("AAA").path == main.ICON_DIR / "AAA.png"  # collection
    assert main._picture("BTC-USD").job[0] == "coingecko"
    assert main._picture("ZZZ").job == ("yahoo", "ZZZ", "ZZZ")


def test_override_url_is_fetched_without_yahoo(client, monkeypatch):
    fetched = []
    monkeypatch.setattr(main, "_logo_overrides", {"IONQ": "https://example.test/ionq.png"})
    monkeypatch.setattr(main, "_http_get",
                        lambda url, timeout=10: fetched.append(url) or png(disc((9, 200, 30, 255))))
    monkeypatch.setattr(main, "_ticker_domain", lambda s: pytest.fail("yahoo asked"))
    assert client.get(f"{API}/logo/IONQ").status_code == 200
    assert fetched == ["https://example.test/ionq.png"]


def test_override_forms_are_loaded(tmp_path, monkeypatch):
    f = tmp_path / "src.json"
    f.write_text(json.dumps({"FOO": "logo_overrides/NVDA.png", "bar": "https://x.test/y.png",
                             "BNY": "collection:BK", "MS": "site:x.test"}))
    monkeypatch.setattr(main, "LOGO_OVERRIDES_FILE", f)
    ov = main._load_logo_overrides()
    assert ov["FOO"].startswith("file://") and ov["FOO"].endswith("/logo_overrides/NVDA.png")
    assert (ov["BAR"], ov["BNY"], ov["MS"]) == ("https://x.test/y.png", "collection:BK", "site:x.test")


NAMES = {
    "BRK.A": "Berkshire Hathaway Inc. Common Stock",
    "BRK.B": "Berkshire Hathaway Inc. New Common Stock",
    "BAC": "Bank of America Corporation Common Stock",
    "BAC$K": "Bank of America Corporation Depositary Shares, each representing a 1/1,000th interest",
    "GOOG": "Alphabet Inc. - Class C Capital Stock",
    "GOOGL": "Alphabet Inc. - Class A Common Stock",
    "ABCD": "Abcd Acquisition Corp. - Class A Ordinary Shares",
    "ABCDW": "Abcd Acquisition Corp. - Warrant",
    "FBNC": "First Bancorp - Common Stock",
    "FBP": "First BanCorp. New Common Stock",
    "AAC.U": "Ares Acquisition Corporation III Units, each consisting of one share",
    "AACU": "Another Company Common Stock",
    "ARMA": "Armada Acquisition Corp. II - Class A Ordinary Share",
    "ARMB": "Armada Acquisition Corp. III - Class A Ordinary Share",
    "PREF": "Preferred Bank - Common Stock",
    "PREFX": "Preferred Apartment Communities, Inc. Series A Preferred",
    "AMPL": "Amplify Energy Corp. Common Stock",
    "FNF": "Fidelity National Financial, Inc. Common Stock",
    "FELE": "Franklin Electric Co., Inc. - Common Stock",
    "IVV": ("iShares Core S&P 500 ETF", True),
    "SPY": ("State Street SPDR S&P 500 ETF Trust", True),
    "XLK": ("The Technology Select Sector SPDR Fund", True),
    "QQQ": ("Invesco QQQ Trust, Series 1", True),
    "VOO": ("Vanguard S&P 500 ETF", True),
    "FB": ("ProShares S&P 500 Dynamic Buffer ETF", True),
    "ZZET": ("Unknown Brand Income ETF", True),
    "USO": ("United States Oil Fund", True),
}


@pytest.mark.parametrize("symbol, expected", [
    ("BRK.A", ("collection", "BRKA", "exact")),
    ("BRK.B", ("collection", "BRKB", "exact")),
    ("BAC$K", ("collection", "BAC", "company")),
    ("GOOGL", ("collection", "GOOG", "company")),
    ("ABCDW", ("collection", "ABCD", "company")),
    # same words, different companies or securities: no match
    ("FBP", ("lookup", "FBP", "")),
    ("AAC.U", ("lookup", "AAC.U", "")),
    ("ARMB", ("lookup", "ARMB", "")),
    ("PREFX", ("lookup", "PREFX", "")),
    # company names that start like a fund brand
    ("AMPL", ("lookup", "AMPL", "")),
    ("FNF", ("lookup", "FNF", "")),
    ("FELE", ("lookup", "FELE", "")),
    # funds
    ("IVV", ("domain", "blackrock.com", "fund")),
    ("SPY", ("domain", "ssga.com", "fund")),
    ("XLK", ("domain", "ssga.com", "fund")),
    ("QQQ", ("collection", "IVZ", "fund")),
    ("VOO", ("domain", "vanguard.com", "fund")),
    ("FB", ("domain", "proshares.com", "fund")),   # not the old Facebook icon
    ("ZZET", ("lookup", "ZZET", "")),
    ("USO", ("collection", "USO", "exact")),       # checked by eye
])
def test_matching(symbol, expected):
    collect(**{n: disc((0, 128, 255, 255)) for n in
               "BRKA BRKB BAC GOOG ABCD FBNC AACU ARMA PREF IVZ FB ZZET USO".split()})
    listed(**NAMES)
    assert main._catalog().choose(symbol) == expected


def test_units_of_one_company_share_one_lookup():
    listed(NEWC="New Co - Class A Ordinary Shares", NEWCU="New Co - Units",
           NEWCW="New Co - Warrant")
    assert {main._picture(s).job for s in ("NEWC", "NEWCU", "NEWCW")} == {("yahoo", "NEWC", "NEWC")}


def test_real_issuer_file_is_well_formed():
    issuers, etf_exact = icons.load_issuers(main.ISSUERS_FILE)
    assert len(issuers) > 100 and etf_exact
    assert all(isinstance(p, str) and isinstance(t, str) for p, t, *_ in issuers)
    assert len({row[0].lower() for row in issuers}) == len(issuers)


def test_yahoo_form_of_listing_symbols(monkeypatch):
    monkeypatch.setattr(main, "EXTRA_SYMBOLS", {"OPAP.AT"})     # typed in Yahoo's form
    assert main._yahoo_symbol("OPAP.AT") == "OPAP.AT"
    assert [main._yahoo_symbol(s) for s in ("BRK.B", "BAC$K", "AAC.U", "AAC.W", "AMD")] == [
        "BRK-B", "BAC-PK", "AAC-UN", "AAC-WT", "AMD"]


def test_old_and_new_symbol_cache(tmp_path, monkeypatch):
    path = tmp_path / "symbols.cache.json"
    monkeypatch.setattr(main, "SYMBOL_CACHE_FILE", path)
    path.write_text(json.dumps(["AMD", "SPY"]))
    assert main._load_cached_symbols() == {"AMD": ("", False), "SPY": ("", False)}
    syms = {"SPY": ("SPDR S&P 500 ETF Trust", True), "AMD": ("AMD Common Stock", False)}
    main._save_cached_symbols(syms)
    assert main._load_cached_symbols() == syms
    assert set(json.loads(path.read_text())) == {"AMD", "SPY"}  # an older release can read it


def test_name_files_give_name_and_etf_flag():
    text = ("ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol\n"
            "SPY|SPDR S&P 500 ETF Trust|P|SPY|Y|100|N|SPY\n"
            "ZTST|Test|N|ZTST|N|100|Y|ZTST\nFile Creation Time: x|||||||\n")
    assert main._parse_nasdaq_file(text) == {"SPY": ("SPDR S&P 500 ETF Trust", True)}


# --- looks ------------------------------------------------------------------

def luminance_at(img, x, y):
    r, g, b, a = img.getpixel((x, y))
    return (r + g + b) / 3, a


@pytest.mark.parametrize("size", [32, 36, 48, 64])
def test_near_black_mark_sits_on_a_white_tile(size):
    out = icons.render(disc((10, 10, 10, 255)), size, 1.0)
    assert out.getpixel((size // 2, 1)) == (255, 255, 255, 255)   # tile
    assert luminance_at(out, size // 2, size // 2)[0] < 30        # mark
    assert out.getpixel((0, 0))[3] == 0                           # rounded


def test_partly_black_mark_is_readable():
    """A black letter with an orange stroke under it (Amazon)."""
    img = Image.new("RGBA", (250, 250), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle([60, 20, 190, 160], fill=(0, 0, 0, 255))
    d.rectangle([20, 190, 230, 220], fill=(255, 153, 0, 255))
    assert icons.classify(icons.autocrop_alpha(img)) == "white"


def test_greys_and_thin_marks_need_more_contrast_than_a_large_coloured_mark():
    def look(img):
        return icons.classify(icons.autocrop_alpha(img))

    blue = (0, 100, 180, 255)           # 2.5:1 on the screen colour
    assert look(disc(blue)) == "plain"
    assert look(disc((100, 100, 100, 255))) == "white"
    thin = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(thin).line([10, 190, 190, 10], fill=blue, width=16)
    assert look(thin) == "white"


def test_dark_and_white_parts_get_a_light_rim_not_a_tile():
    img = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 90, 99], fill=(0, 0, 0, 255))
    d.rectangle([110, 0, 199, 99], fill=(255, 255, 255, 255))
    out = icons.render(img, 64, 1.0)
    assert luminance_at(out, 10, 32)[0] < 30        # colours kept
    assert luminance_at(out, 0, 32)[0] > 200        # rim beside the black part
    assert luminance_at(out, 55, 32)[0] > 200       # white part kept
    assert out.getpixel((32, 2))[3] == 0            # no tile


def test_rim_leaves_cut_out_letters_alone():
    img = Image.new("RGBA", (200, 200), (0, 0, 0, 255))
    d = ImageDraw.Draw(img)
    d.rectangle([12, 12, 188, 188], fill=(255, 255, 255, 255))
    d.rectangle([70, 70, 130, 130], fill=(0, 0, 0, 0))      # a hole
    d.rectangle([0, 0, 199, 40], fill=(0, 0, 0, 0))         # not a square tile
    out = icons.render(img, 64, 1.0)
    assert out.getpixel((32, 32 + 0))[3] == 0 or out.getpixel((32, 37))[3] == 0


def test_light_mark_and_dark_mark_with_light_outline_stay_plain():
    assert icons.classify(icons.autocrop_alpha(disc((255, 255, 255, 255)))) == "plain"
    ring = disc((255, 255, 255, 255))
    ImageDraw.Draw(ring).ellipse([45, 45, 205, 205], fill=(0, 0, 0, 255))
    assert icons.classify(icons.autocrop_alpha(ring)) == "plain"


def test_opaque_square_fills_with_rounded_corners():
    out = icons.render(solid((200, 30, 30, 255)), 64, 1.0)
    assert out.getpixel((0, 0))[3] == 0 and out.getpixel((32, 0))[3] == 255
    assert out.getpixel((0, 32))[3] == 255
    assert out.getpixel((8, 8))[3] == 255                        # about 22 % radius


def test_wide_mark_keeps_its_shape_centred():
    out = icons.render(solid((255, 80, 0, 255), 160, 40), 64, 0.94)
    assert out.getchannel("A").getbbox() == (2, 24, 62, 39)


def test_edges_do_not_bleed_dark():
    src = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    ImageDraw.Draw(src).ellipse([8, 8, 192, 192], fill=(255, 255, 255, 255))
    out = icons.render(src, 48, 0.94)
    edge = [p for p in out.getdata() if 0 < p[3] < 250]
    assert edge and all(min(p[:3]) >= 180 for p in edge)


@pytest.mark.parametrize("symbol", ["A", "BK", "SNDK", "WWWW"])
def test_letter_icons_render(symbol):
    out = icons.render(icons.letter_image(symbol), 36, 1.0)
    assert out.getpixel((18, 0))[3] == 255 and len(set(out.getdata())) > 10


# --- the website icon -------------------------------------------------------

def web(pages):
    def get(url, limit):
        if url in pages:
            return pages[url], url
        raise urllib.error.HTTPError(url, 404, "no", None, None)

    return get


def test_site_icon_prefers_touch_icon_then_favicon_then_services():
    home = "https://www.x.test/"
    page = (b'<link rel="icon" href="/big.png" sizes="192x192">'
            b'<link rel="apple-touch-icon" href="/touch.png">')
    pages = {home: page, home + "touch.png": png(disc((1, 2, 200, 255), 120)),
             home + "big.png": png(disc((200, 2, 1, 255), 192))}
    assert icons.fetch_site_icon("x.test", web(pages)).width == 120
    del pages[home + "touch.png"]
    assert icons.fetch_site_icon("x.test", web(pages)).width == 192
    ddg = {"https://icons.duckduckgo.com/ip3/x.test.ico": png(disc((1, 1, 200, 255), 64))}
    assert icons.fetch_site_icon("x.test", web(ddg)).width == 64


def test_site_icon_named_by_the_page_beats_the_default_favicon_ico():
    home = "https://www.x.test/"
    pages = {home: b'<link rel="icon" href="/own.png">',
             home + "own.png": png(disc((200, 2, 1, 255), 64)),
             home + "favicon.ico": png(disc((1, 1, 200, 255), 128))}
    assert icons.fetch_site_icon("x.test", web(pages)).width == 64


def test_site_icon_rejects_tiny_blank_flat_and_generic():
    assert not icons.usable(solid((1, 1, 1, 255), 24, 24))
    assert not icons.usable(Image.new("RGBA", (64, 64), (0, 0, 0, 0)))
    assert not icons.usable(solid((255, 255, 255, 255), 64, 64))
    pixel = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    pixel.putpixel((1, 1), (0, 0, 0, 255))
    assert not icons.usable(pixel)
    assert icons.usable(disc((0, 0, 0, 255), 64))
    url = "https://static.parastorage.com/client/pfavico.png"
    pages = {"https://www.x.test/": f'<link rel="icon" href="{url}">'.encode(),
             url: png(disc((1, 1, 200, 255), 64))}
    assert icons.fetch_site_icon("x.test", web(pages)) is None


def test_site_icon_transient_when_nothing_answers():
    def get(url, limit):
        raise TimeoutError

    with pytest.raises(icons.Transient):
        icons.fetch_site_icon("x.test", get)


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "http://127.0.0.1/x", "http://192.168.1.10/x",
    "http://[::1]/x", "ftp://example.com/x",
])
def test_website_links_cannot_reach_inside(url):
    with pytest.raises(ValueError):
        icons.check_public(url)


# --- the filler -------------------------------------------------------------

@pytest.fixture
def universe(monkeypatch):
    monkeypatch.setattr(main, "_logo_overrides", {})
    monkeypatch.setattr(main, "EXTRA_SYMBOLS", set())
    monkeypatch.setattr(main, "ICON_FILL_SECONDS", 30)
    listed(AAA="Aaa Inc Common Stock", BBB="Bbb Inc Common Stock", CCC="Ccc Inc Common Stock")
    monkeypatch.setattr(main, "_symbols", set(main._names))
    asked = []

    def domain(symbol):
        asked.append(symbol)
        return f"{symbol.lower()}.test"

    monkeypatch.setattr(main, "_ticker_domain", domain)
    monkeypatch.setattr(icons, "fetch_site_icon",
                        lambda d: None if d == "ccc.test" else disc((0, 128, 255, 255)))
    return asked


def drain(monkeypatch, steps=10):
    for _ in range(steps):
        main._fill_state["next"] = 0.0
        main._icon_step()


def test_filler_works_through_one_at_a_time(universe, monkeypatch):
    assert main._icon_counts(0) == {"ready": 0, "letters": 0, "left": 3}
    main._icon_step()
    main._icon_step()                        # within ICON_FILL_SECONDS: nothing
    assert len(universe) == 1
    drain(monkeypatch)
    assert sorted(universe) == ["AAA", "BBB", "CCC"]
    assert main._icon_counts(0) == {"ready": 2, "letters": 1, "left": 0}


def test_filler_does_not_start_over_after_a_restart(universe, monkeypatch):
    main._icon_step()
    done = universe.copy()
    main._fill_queue.clear()
    main._fill_state.update(next=0.0, rebuild=0.0, names=None)   # restart
    universe.clear()
    drain(monkeypatch)
    assert len(universe) == 2 and not set(universe) & set(done)


def test_filler_yields_to_requests_and_can_be_off(universe, monkeypatch):
    monkeypatch.setattr(main, "_inflight", 1)
    main._icon_step()
    monkeypatch.setattr(main, "_inflight", 0)
    monkeypatch.setattr(main, "_polling", True)
    main._icon_step()
    monkeypatch.setattr(main, "_polling", False)
    monkeypatch.setattr(main, "ICON_FILL_SECONDS", 0)
    main._icon_step()
    assert universe == []
    assert main._logo_version("AAA") is None
    main._icon_step()                        # asked for: still looked up
    assert universe == ["AAA"]


def test_filler_backs_off_long_when_refused(universe, monkeypatch):
    calls = []

    def refused(symbol):
        calls.append(symbol)
        raise icons.Refused("yahoo")

    monkeypatch.setattr(main, "_ticker_domain", refused)
    drain(monkeypatch)
    assert len(calls) == 1
    until, delay = main._backoff["yahoo"]
    assert delay >= 15 * 60
    assert not list(main.LOGO_CACHE_DIR.glob("*.miss.json"))     # no verdict
    main._backoff["yahoo"] = (0, delay)
    main._fill_state["rebuild"] = 0
    main._fill_queue.clear()
    drain(monkeypatch)
    assert main._backoff["yahoo"][1] == 2 * delay


def test_filler_treats_a_run_of_silence_as_refusal(universe, monkeypatch):
    def silent(symbol):
        raise icons.Transient

    monkeypatch.setattr(main, "_ticker_domain", silent)
    for n in range(5):
        main._run_job(("yahoo", f"Q{n}", f"Q{n}"))
    assert main._backed_off("yahoo")
    note = json.loads((main.LOGO_CACHE_DIR / "Q0.miss.json").read_text())
    assert note["retry_at"] - note["ts"] == pytest.approx(6 * 3600)


@pytest.mark.parametrize("code, error", [(429, icons.Refused), (500, icons.Transient)])
def test_coingecko_refusal_is_noticed(monkeypatch, code, error):
    def get(path):
        raise urllib.error.HTTPError(path, code, "x", None, None)

    monkeypatch.setattr(main, "_coingecko_get", get)
    with pytest.raises(error):
        main._coingecko_logo_image("BTC-USD")


def test_health_reports_progress(client, universe):
    assert client.get(f"{API}/health").json()["icons"] == {"ready": 0, "letters": 0, "left": 3}


# --- the collection download ------------------------------------------------

def archive(members) -> io.BytesIO:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data, *kind in members:
            info = tarfile.TarInfo(name)
            if kind:
                info.type, info.linkname = kind[0], "/etc/passwd"
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    buf.seek(0)
    return buf


def test_archive_keeps_only_strictly_named_pngs(tmp_path):
    good = png(disc((0, 128, 255, 255), 40))
    top = "icons-main/ticker_icons/"
    dest = tmp_path / "data" / "icons"
    written, skipped = update_icons.install(archive([
        (top + "AAPL.png", good),
        (top + "BF.B.png", good),
        (top + "../../evil.png", good),
        ("/abs/ticker_icons/ABS.png", good),
        (top + "..png", good),
        (top + ".hidden.png", good),
        (top + "lower.png", good),
        (top + "NOTPNG.png", b"<html>"),
        (top + "BIG.png", good + b"0" * update_icons.MAX_FILE),
        (top + "LINK.png", b"", tarfile.SYMTYPE),
        (top + "sub/DEEP.png", good),
        ("icons-main/crypto_icons/BTC.png", good),
    ]), dest, min_files=1)
    files = sorted(p.name for p in dest.iterdir())
    assert "AAPL.png" in files and "BF.B.png" in files
    assert set(files) <= {"AAPL.png", "BF.B.png", "ABS.png"}  # ABS: folder name is never used
    assert written == len(files) and skipped >= 5
    assert not list(tmp_path.rglob("evil.png")) and not list(tmp_path.rglob("LINK.png"))


def test_archive_swap_is_atomic_and_repeatable(tmp_path):
    dest = tmp_path / "icons"
    dest.mkdir()
    (dest / "OLD.png").write_bytes(b"old")
    one = png(disc((0, 128, 255, 255), 40))
    for n, name in enumerate(["AAA", "BBB", "CCC"]):
        update_icons.install(archive([(f"r/ticker_icons/{name}.png", one)]), dest, min_files=1)
        assert dest.is_symlink() and [p.name for p in dest.iterdir()] == [f"{name}.png"]
    assert len(list((tmp_path / "icons.d").iterdir())) == 2   # current and previous

    with pytest.raises(RuntimeError):
        update_icons.install(archive([]), dest, min_files=1)
    assert [p.name for p in dest.iterdir()] == ["CCC.png"]


def test_service_notices_a_new_collection(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "_logo_overrides", {})
    one = png(disc((0, 128, 255, 255), 40))
    update_icons.install(archive([("r/ticker_icons/AAA.png", one)]), main.ICON_DIR, min_files=1)
    assert main._picture("BBB").pending
    update_icons.install(archive([("r/ticker_icons/BBB.png", one)]), main.ICON_DIR, min_files=1)
    assert main._picture("BBB").path is not None

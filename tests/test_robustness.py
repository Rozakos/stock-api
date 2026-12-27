from datetime import datetime

from fastapi.testclient import TestClient

import main


def test_active_set_may_grow_while_the_poller_reads_it(monkeypatch):
    import threading

    active = {f"S{i}": datetime.utcnow() for i in range(2000)}
    monkeypatch.setattr(main, "_active", active)
    monkeypatch.setattr(main, "QUOTE_MAX_ACTIVE", 10**6)
    stop = threading.Event()

    def requests():
        i = 0
        while not stop.is_set():
            active[f"N{i % 5000}"] = datetime.utcnow()
            active.pop(f"N{(i + 2500) % 5000}", None)
            i += 1

    t = threading.Thread(target=requests)
    t.start()
    try:
        for _ in range(100):
            assert len(main._active_symbols()) >= 2000
    finally:
        stop.set()
        t.join()


def test_crypto_symbol_cannot_add_query_parameters(monkeypatch):
    seen = []
    monkeypatch.setattr(main, "_coingecko_get", lambda path: seen.append(path) or [])
    main._coingecko_markets(["btc&vs_currency=eur"])
    assert "&vs_currency=eur" not in seen[0]


def test_chart_answers_kept_are_limited(monkeypatch):
    monkeypatch.setattr(main, "_auth", lambda *a: None)
    monkeypatch.setattr(main, "_symbols", set())
    monkeypatch.setattr(main, "_range_cache", {})
    monkeypatch.setattr(main, "RANGE_CACHE_MAX", 3)
    monkeypatch.setattr(main, "_fetch_range", lambda s, r, prepost: {"symbol": s, "points": []})
    client = TestClient(main.app)
    for symbol in ("A", "B", "C", "D"):
        assert client.get(f"/stocks/api/v1/history/{symbol}?range=1y").status_code == 200
    assert [key[0] for key in main._range_cache] == ["B", "C", "D"]


def test_addresses_that_made_keys_are_forgotten_after_an_hour(monkeypatch):
    now = main.time.time()
    monkeypatch.setattr(main, "_token_create_hits", {"old": [now - 4000], "new": [now - 10]})
    main._rate_limit_create("me")
    assert set(main._token_create_hits) == {"new", "me"}

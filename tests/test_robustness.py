from datetime import datetime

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

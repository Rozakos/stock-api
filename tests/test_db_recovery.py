import asyncio

import main


class _Pool:
    def __init__(self, *args, **kwargs): pass
    def close(self): pass


def test_database_down_at_start_recovers_by_itself(monkeypatch):
    attempts = []

    class Pool(_Pool):
        def open(self, wait=True, timeout=10):
            attempts.append(1)
            if len(attempts) < 3:
                raise OSError("database not there")

    monkeypatch.setattr(main, "_pool", None)
    monkeypatch.setattr(main, "ConnectionPool", Pool)
    monkeypatch.setattr(main, "_init_db", lambda pool: None)
    monkeypatch.setattr(main, "_load_hot_from_db", lambda: main.OrderedDict(AMD=None))
    monkeypatch.setattr(main, "_hot", main.OrderedDict())
    monkeypatch.setattr(main, "DB_RETRY_SECONDS", 0)

    assert main._connect_db() is False and main._pool is None
    asyncio.run(asyncio.wait_for(main._db_loop(), 5))

    assert len(attempts) == 3
    assert isinstance(main._pool, Pool)
    assert list(main._hot) == ["AMD"]


def test_failed_table_setup_closes_the_pool(monkeypatch):
    closed = []

    class Pool(_Pool):
        def open(self, wait=True, timeout=10): pass
        def close(self): closed.append(1)

    def broken(pool):
        raise RuntimeError("no rights")

    monkeypatch.setattr(main, "_pool", None)
    monkeypatch.setattr(main, "ConnectionPool", Pool)
    monkeypatch.setattr(main, "_init_db", broken)
    assert main._connect_db() is False
    assert main._pool is None and closed == [1]

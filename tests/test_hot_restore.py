import math

import main


class _Cursor:
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, sql, args=None): self.sql = sql
    def fetchall(self): return [("NEW",), ("MID",)]   # newest first, as ORDER BY ... DESC


class _Conn(_Cursor):
    def cursor(self): return _Cursor()


class _Pool:
    def connection(self): return _Conn()


def test_newest_symbol_is_last_to_be_evicted(monkeypatch):
    monkeypatch.setattr(main, "_pool", _Pool())
    assert list(main._load_hot_from_db()) == ["MID", "NEW"]


def test_quote_drops_values_json_cannot_hold():
    q = main._build_quote("AMD", [100.0, math.inf, math.nan, None, 110.0])
    assert q["last"] == 110.0
    assert all(math.isfinite(c) for c in q["closes"])

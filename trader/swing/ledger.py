"""The swing bot's records (SQLite in state/swing/swing.db)."""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS equity (date TEXT PRIMARY KEY, equity REAL, cash REAL, positions INTEGER, spy REAL);
CREATE TABLE IF NOT EXISTS trades (id INTEGER PRIMARY KEY AUTOINCREMENT, symbol TEXT, qty REAL, entry_date TEXT,
    entry_price REAL, exit_date TEXT, exit_price REAL, ret REAL, pl REAL, days INTEGER, reason TEXT);
CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT, symbol TEXT, side TEXT, qty REAL,
    reason TEXT, status TEXT, fill_date TEXT, fill_price REAL);
CREATE TABLE IF NOT EXISTS days (date TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, text TEXT);
"""


def clean(x):
    """NaN/inf -> None and numpy scalars -> Python, so the data is valid JSON for the dashboard."""
    if isinstance(x, dict):
        return {str(k): clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    if hasattr(x, "item") and not isinstance(x, (str, bytes)):
        try:
            x = x.item()
        except (ValueError, AttributeError):
            pass
    if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
        return None
    return x


class Ledger:
    def __init__(self, state_dir: Path):
        state_dir.mkdir(parents=True, exist_ok=True)
        self.path = state_dir / "swing.db"
        with self._c() as c:
            c.executescript(SCHEMA)

    def _c(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    # key/value state (cash, positions, pending orders, ...)
    def get(self, key: str, default=None):
        with self._c() as c:
            r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(r["value"]) if r else default

    def put(self, **kv):
        with self._c() as c:
            for k, v in kv.items():
                c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (k, json.dumps(clean(v), default=str)))

    def add_equity(self, date: str, equity: float, cash: float, positions: int, spy: float | None):
        with self._c() as c:
            c.execute("INSERT OR REPLACE INTO equity VALUES (?,?,?,?,?)", (date, equity, cash, positions, spy))

    def add_trade(self, **t):
        with self._c() as c:
            c.execute("INSERT INTO trades(symbol,qty,entry_date,entry_price,exit_date,exit_price,ret,pl,days,reason) "
                      "VALUES (:symbol,:qty,:entry_date,:entry_price,:exit_date,:exit_price,:ret,:pl,:days,:reason)", t)

    def add_order(self, date, symbol, side, qty, reason, status="pending") -> int:
        with self._c() as c:
            return c.execute("INSERT INTO orders(date,symbol,side,qty,reason,status) VALUES (?,?,?,?,?,?)",
                             (date, symbol, side, qty, reason, status)).lastrowid

    def update_order(self, oid: int, status: str, fill_date=None, fill_price=None):
        with self._c() as c:
            c.execute("UPDATE orders SET status=?, fill_date=?, fill_price=? WHERE id=?", (status, fill_date, fill_price, oid))

    def put_day(self, date: str, data: dict):
        with self._c() as c:
            c.execute("INSERT OR REPLACE INTO days VALUES (?,?)", (date, json.dumps(clean(data), default=str)))

    def event(self, kind: str, text: str):
        with self._c() as c:
            c.execute("INSERT INTO events(ts,kind,text) VALUES (?,?,?)", (datetime.now().isoformat(timespec="seconds"), kind, text))

    # reads
    def rows(self, sql: str, args=()) -> list[dict]:
        with self._c() as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    def equity_series(self) -> list[dict]:
        return self.rows("SELECT * FROM equity ORDER BY date")

    def trades(self, limit: int = 500) -> list[dict]:
        return self.rows("SELECT * FROM trades ORDER BY exit_date DESC, id DESC LIMIT ?", (limit,))

    def orders(self, limit: int = 200) -> list[dict]:
        return self.rows("SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,))

    def last_day(self) -> dict | None:
        r = self.rows("SELECT * FROM days ORDER BY date DESC LIMIT 1")
        return {"date": r[0]["date"], **json.loads(r[0]["data"])} if r else None

    def events(self, limit: int = 100) -> list[dict]:
        return self.rows("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))

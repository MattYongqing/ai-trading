"""SQLite journal of runs, orders and daily equity."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, equity REAL, rebalanced INTEGER,
  targets TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS orders (
  id INTEGER PRIMARY KEY, ts TEXT, run_id INTEGER, symbol TEXT, side TEXT,
  notional REAL, close_all INTEGER, broker_id TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS equity (
  day TEXT PRIMARY KEY, equity REAL);
CREATE TABLE IF NOT EXISTS experiments (
  id INTEGER PRIMARY KEY, ts TEXT, kind TEXT, label TEXT, config TEXT, inputs TEXT,
  stats TEXT, note TEXT DEFAULT '');
"""


class Journal:
    def __init__(self, state_dir: Path):
        self.db = sqlite3.connect(Path(state_dir) / "journal.db")
        self.db.executescript(SCHEMA)

    def log_run(self, kind: str, equity: float, rebalanced: bool, targets: dict | None, notes: list[str]) -> int:
        cur = self.db.execute(
            "INSERT INTO runs (ts, kind, equity, rebalanced, targets, notes) VALUES (?,?,?,?,?,?)",
            (datetime.now(NY).isoformat(timespec="seconds"), kind, equity, int(rebalanced),
             json.dumps(targets or {}), "\n".join(notes)))
        self.db.commit()
        return cur.lastrowid

    def unmark_rebalance(self, run_id: int) -> None:
        """Orders failed: don't count this run as the month's rebalance, so the next trading day tries again."""
        self.db.execute("UPDATE runs SET rebalanced=0 WHERE id=?", (run_id,))
        self.db.commit()

    def log_order(self, run_id: int, o, broker_id: str, status: str) -> None:
        self.db.execute(
            "INSERT INTO orders (ts, run_id, symbol, side, notional, close_all, broker_id, status) VALUES (?,?,?,?,?,?,?,?)",
            (datetime.now(NY).isoformat(timespec="seconds"), run_id, o.symbol, o.side, o.notional,
             int(o.close_all), broker_id, status))
        self.db.commit()

    def record_equity(self, day: str, equity: float) -> None:
        self.db.execute("INSERT OR REPLACE INTO equity (day, equity) VALUES (?,?)", (day, equity))
        self.db.commit()

    def peak_equity(self) -> float:
        row = self.db.execute("SELECT MAX(equity) FROM equity").fetchone()
        return float(row[0] or 0.0)

    def last_rebalance(self) -> str | None:
        row = self.db.execute(
            "SELECT ts FROM runs WHERE rebalanced=1 AND kind='live' ORDER BY id DESC LIMIT 1").fetchone()
        return row[0][:10] if row else None  # YYYY-MM-DD (ET)

    def ran_today(self, day: str) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM runs WHERE kind IN ('live','dry') AND substr(ts,1,10)=? LIMIT 1", (day,)).fetchone()
        return row is not None

    def equity_series(self) -> list[tuple[str, float]]:
        return self.db.execute("SELECT day, equity FROM equity ORDER BY day").fetchall()

    def orders_since(self, since: str) -> list[tuple]:
        return self.db.execute(
            "SELECT ts, symbol, side, notional, close_all, status FROM orders WHERE ts>=? ORDER BY id", (since,)).fetchall()

    def recent_runs(self, limit: int = 50) -> list[dict]:
        rows = self.db.execute(
            "SELECT id, ts, kind, equity, rebalanced, targets, notes FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"id": r[0], "ts": r[1], "kind": r[2], "equity": r[3], "rebalanced": bool(r[4]),
                 "targets": json.loads(r[5] or "{}"), "notes": [n for n in (r[6] or "").split("\n") if n]}
                for r in rows]

    def recent_orders(self, limit: int = 100) -> list[dict]:
        rows = self.db.execute(
            "SELECT ts, run_id, symbol, side, notional, close_all, broker_id, status FROM orders ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
        keys = ["ts", "run_id", "symbol", "side", "notional", "close_all", "broker_id", "status"]
        return [dict(zip(keys, r)) for r in rows]

    # ---- experiment log: every backtest / walk-forward with its exact settings and results
    def log_experiment(self, kind: str, label: str, config: dict, inputs: dict, stats: dict) -> int:
        cur = self.db.execute(
            "INSERT INTO experiments (ts, kind, label, config, inputs, stats) VALUES (?,?,?,?,?,?)",
            (datetime.now(NY).isoformat(timespec="seconds"), kind, label, json.dumps(config),
             json.dumps(inputs), json.dumps(stats, default=float)))
        self.db.commit()
        return cur.lastrowid

    def experiments(self, limit: int = 200) -> list[dict]:
        rows = self.db.execute(
            "SELECT id, ts, kind, label, config, inputs, stats, note FROM experiments ORDER BY id DESC LIMIT ?",
            (limit,)).fetchall()
        return [{"id": r[0], "ts": r[1], "kind": r[2], "label": r[3], "config": json.loads(r[4]),
                 "inputs": json.loads(r[5]), "stats": json.loads(r[6]), "note": r[7] or ""} for r in rows]

    def set_experiment_note(self, exp_id: int, note: str) -> bool:
        cur = self.db.execute("UPDATE experiments SET note=? WHERE id=?", (note[:500], exp_id))
        self.db.commit()
        return cur.rowcount > 0

    def delete_experiment(self, exp_id: int) -> bool:
        cur = self.db.execute("DELETE FROM experiments WHERE id=?", (exp_id,))
        self.db.commit()
        return cur.rowcount > 0

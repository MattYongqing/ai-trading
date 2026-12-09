"""Did each bot run today? Used by watchdog.ps1 (every 15 min on the PC) to alert on missed runs.

    python -m trader.health        -> prints one line per problem (nothing when all is well)

The 3:45 pm bots (paper, Robinhood, Webull) count as missed after 4:10 pm ET on a trading day
with no journal entry for today; the swing bot (decides at 4:45 pm) after 5:15 pm.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent.parent
STATE = Path(os.environ.get("TRADER_STATE_ROOT", ROOT / "state"))

# name -> (journal, how to read the last run date, deadline ET)
BOTS = {
    "Paper bot": (STATE / "journal.db", "runs", time(16, 10)),
    "Robinhood bot": (STATE / "robinhood" / "journal.db", "runs", time(16, 10)),
    "Webull bot": (STATE / "webull-bot" / "journal.db", "runs", time(16, 10)),
    "Swing bot": (STATE / "swing" / "swing.db", "swing", time(17, 15)),
}


def last_run_date(path: Path, kind: str) -> str | None:
    """ET date (YYYY-MM-DD) of the bot's last run, or None if it never ran / no journal."""
    if not path.exists():
        return None
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        if kind == "swing":
            row = c.execute("SELECT value FROM kv WHERE key='last_date'").fetchone()
            return json.loads(row[0]) if row else None
        row = c.execute("SELECT ts FROM runs WHERE kind != 'config' ORDER BY id DESC LIMIT 1").fetchone()
        return row[0][:10] if row else None
    except sqlite3.Error:
        return None


def is_trading_day(day) -> bool:
    """Ask Alpaca's market calendar; if that fails, assume weekdays are trading days."""
    if day.weekday() >= 5:
        return False
    key = os.environ.get("ALPACA_API_KEY") or os.environ.get("ALPACA_SWING_API_KEY")
    sec = os.environ.get("ALPACA_SECRET_KEY") or os.environ.get("ALPACA_SWING_SECRET_KEY")
    if not (key and sec):
        return True
    try:
        from alpaca.trading.client import TradingClient
        from alpaca.trading.requests import GetCalendarRequest
        cal = TradingClient(key, sec, paper=True).get_calendar(GetCalendarRequest(start=day, end=day))
        return any(str(d.date)[:10] == day.isoformat() for d in cal)
    except Exception:
        return True


def missed(now: datetime | None = None, bots: dict | None = None, trading_day=is_trading_day) -> list[str]:
    now = (now or datetime.now(ET)).astimezone(ET)
    bots = BOTS if bots is None else bots
    today = now.date()
    due = [(n, p, k) for n, (p, k, dl) in bots.items() if now.time() >= dl and p.exists()]
    if not due or not trading_day(today):
        return []
    out = []
    for name, path, kind in due:
        last = last_run_date(path, kind)
        if last != today.isoformat():
            out.append(f"{name} didn't run today (last run: {last or 'never'}).")
    return out


if __name__ == "__main__":
    problems = missed()
    for p in problems:
        print(p)
    sys.exit(1 if problems else 0)

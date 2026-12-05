"""Swing bot engine. One daily step, used by BOTH the backtest (replay) and the live paper bot:

  after the close on day t:  1) fill yesterday's orders at today's open
                             2) mark positions to today's close, update each one's highest close
                             3) exits: trailing stop / below 50-day  -> sell at the next open
                             4) entries: today's breakouts, strongest first, into free slots -> buy at the next open

Live accounts: "virtual" (fills at the real next-day open price, kept in our ledger) or "alpaca" (a separate
Alpaca PAPER account via ALPACA_SWING_API_KEY / ALPACA_SWING_SECRET_KEY; market orders queued after the close
fill at the open). Paper only, by design.
"""
from __future__ import annotations

import logging
import math
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from .config import SWING_STATE, SwingConfig
from .signals import (current_members, entry_signals, exit_reason, indicators, member_mask, members_table, why_not)

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")


def _nan(x) -> bool:
    return x is None or (isinstance(x, float) and math.isnan(x))


@dataclass
class Book:
    cash: float
    positions: dict = field(default_factory=dict)   # sym -> {qty, entry_price, entry_date, peak, last, days}
    pending: list = field(default_factory=list)     # [{symbol, side, qty, reason, date, id}]
    unchecked: list = field(default_factory=list)   # live: broker orders whose outcome lookup failed, retried next run


# ----------------------------------------------------------------------------- the daily step
def fill_pending(book: Book, day: str, opens: dict, cost: float, on_trade=None) -> list[dict]:
    """Virtual fills at today's open: sells first (frees cash), then buys."""
    done = []
    for o in sorted(book.pending, key=lambda o: o["side"] != "sell"):
        sym, px = o["symbol"], opens.get(o["symbol"])
        if o["side"] == "sell":
            p = book.positions.get(sym)
            if not p:
                o.update(status="canceled", note="not held")
                done.append(o)
                continue
            if _nan(px):
                px = p["last"]                       # halted / delisted: last known price
            book.cash += p["qty"] * px * (1 - cost)
            ret = px * (1 - cost) / (p["entry_price"] * (1 + cost)) - 1
            t = {"symbol": sym, "qty": p["qty"], "entry_date": p["entry_date"], "entry_price": p["entry_price"],
                 "exit_date": day, "exit_price": px, "ret": ret, "pl": p["qty"] * (px * (1 - cost) - p["entry_price"] * (1 + cost)),
                 "days": p["days"], "reason": o["reason"]}
            if on_trade:
                on_trade(t)
            del book.positions[sym]
        else:
            if _nan(px) or sym in book.positions:
                o.update(status="canceled", note="no open price" if _nan(px) else "already held")
                done.append(o)
                continue
            qty = min(o["qty"], math.floor(book.cash / (px * (1 + cost))))
            if qty < 1:
                o.update(status="canceled", note="not enough cash")
                done.append(o)
                continue
            book.cash -= qty * px * (1 + cost)
            book.positions[sym] = {"qty": qty, "entry_price": px, "entry_date": day, "peak": px, "last": px, "days": 0}
            o["qty"] = qty
        o.update(status="filled", fill_price=px, fill_date=day)
        done.append(o)
    book.pending = []
    return done


def decide(book: Book, day: str, closes: dict, signals: set, rank: dict, sma_exit: dict, cfg: SwingConfig,
           earnings_ok=None, blocked=None) -> dict:
    """Mark to today's close, then queue exits and entries for the next open.
    blocked: optional callable symbol -> reason (str) or None, asked only for signals that would otherwise be
    bought (live: "not tradable at Alpaca"); a blocked signal doesn't use a slot."""
    for sym, p in book.positions.items():
        c = closes.get(sym)
        if not _nan(c):
            p["last"] = c
            p["peak"] = max(p["peak"], c)
        p["days"] += 1
    equity = book.cash + sum(p["qty"] * p["last"] for p in book.positions.values())
    orders, exits = [], {}
    for sym, p in book.positions.items():
        r = exit_reason(closes.get(sym), p["peak"], sma_exit.get(sym), cfg)
        if r:
            exits[sym] = r
            orders.append({"symbol": sym, "side": "sell", "qty": p["qty"], "reason": r, "date": day})
    slots = cfg.max_positions - (len(book.positions) - len(exits))
    cands = sorted((s for s in signals if s not in book.positions), key=lambda s: rank.get(s, 0))
    chosen, skipped = [], {}
    for s in cands:
        if len(chosen) >= slots:
            skipped[s] = "no free slot"
            continue
        c = closes.get(s)
        qty = math.floor(equity * cfg.position_pct / c) if not _nan(c) and c > 0 else 0
        if qty < 1:
            skipped[s] = "price too high for one slot"
            continue
        if earnings_ok is not None and not earnings_ok(s):
            skipped[s] = f"earnings within {cfg.earnings_skip_days} days"
            continue
        why = blocked(s) if blocked else None
        if why:
            skipped[s] = why
            continue
        chosen.append(s)
        orders.append({"symbol": s, "side": "buy", "qty": qty, "reason": "breakout", "date": day})
    book.pending = orders
    return {"equity": equity, "exits": exits, "candidates": cands, "chosen": chosen, "skipped": skipped, "orders": orders}


def replay(O: pd.DataFrame, C: pd.DataFrame, V: pd.DataFrame, M: pd.DataFrame, spy: pd.Series, cfg: SwingConfig,
           start: str) -> tuple[pd.Series, list[dict]]:
    """Backtest through the exact live step."""
    ind = indicators(C, V, spy, cfg)
    sig, rank = entry_signals(C, V, M, ind, cfg)
    book, eq, trades = Book(cash=cfg.start_cash), [], []
    dates = C.index[C.index >= pd.Timestamp(start)]
    for t in dates:
        day = t.date().isoformat()
        fill_pending(book, day, O.loc[t].to_dict(), cfg.cost, on_trade=trades.append)
        row = sig.loc[t]
        info = decide(book, day, C.loc[t].to_dict(), set(row.index[row.values]), rank.loc[t].to_dict(),
                      ind["sma_exit"].loc[t].to_dict(), cfg)
        eq.append(info["equity"])
    return pd.Series(eq, index=dates), trades


# ----------------------------------------------------------------------------- live data
def data_keys() -> tuple[str, str]:
    """Market data is the same from any Alpaca account: prefer the swing account's keys, else the main ones."""
    for k, v in (("ALPACA_SWING_API_KEY", "ALPACA_SWING_SECRET_KEY"), ("ALPACA_API_KEY", "ALPACA_SECRET_KEY")):
        if os.environ.get(k, "").strip() and os.environ.get(v, "").strip():
            return os.environ[k].strip(), os.environ[v].strip()
    return "", ""


def fetch_bars(syms: list[str], days: int = 300) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Daily open/close/volume (split+dividend adjusted) through today's close, from Alpaca."""
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    key, sec = data_keys()
    if not key:
        raise RuntimeError("No Alpaca keys in .env (ALPACA_SWING_API_KEY or ALPACA_API_KEY, used for price data)")
    client = StockHistoricalDataClient(key, sec)
    end = datetime.now(NY) - timedelta(minutes=16)        # free plan: SIP data older than 15 minutes
    start = end - timedelta(days=int(days * 1.5) + 10)
    frames = []
    for i in range(0, len(syms), 100):
        df = client.get_stock_bars(StockBarsRequest(symbol_or_symbols=syms[i:i + 100], timeframe=TimeFrame.Day,
                                                    start=start, end=end, adjustment=Adjustment.ALL, feed=DataFeed.SIP)).df
        if not df.empty:
            frames.append(df[["open", "close", "volume"]])
    if not frames:
        raise RuntimeError("No price data returned")
    df = pd.concat(frames)
    out = []
    for k in ("open", "close", "volume"):
        x = df[k].unstack(level="symbol")
        x.index = pd.to_datetime(x.index).tz_convert(NY).normalize().tz_localize(None)
        out.append(x.sort_index())
    O, C, V = out
    return O, C.ffill(limit=3), V


def earnings_soon(syms: list[str], days: int) -> dict[str, str]:
    """symbol -> report date, for reports within `days` days (Robinhood). Empty if unavailable."""
    if not syms or days <= 0:
        return {}
    try:
        from ..watch import earnings_calendar
        return {s: e["date"] for s, e in earnings_calendar(syms, days).items()}
    except Exception as e:
        log.warning("earnings check failed: %s", e)
        return {}


# ----------------------------------------------------------------------------- Alpaca paper account (optional)
class AlpacaSwing:
    """A second Alpaca PAPER account just for the swing bot. paper=True is hard-coded."""

    def __init__(self):
        from alpaca.trading.client import TradingClient
        self.t = TradingClient(os.environ["ALPACA_SWING_API_KEY"], os.environ["ALPACA_SWING_SECRET_KEY"], paper=True)

    def positions(self) -> dict[str, dict]:
        return {p.symbol: {"qty": float(p.qty), "avg": float(p.avg_entry_price)} for p in self.t.get_all_positions()}

    def account(self) -> tuple[float, float]:
        a = self.t.get_account()
        return float(a.cash), float(a.equity)

    def last_sell_price(self, sym: str) -> float | None:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        for o in self.t.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, symbols=[sym], limit=10)):
            if str(o.side).lower().endswith("sell") and o.filled_avg_price:
                return float(o.filled_avg_price)
        return None

    def tradable(self, sym: str) -> bool:
        """False only when Alpaca says the stock can't be traded (e.g. inactive). On an API error, assume
        tradable: the order check after the open still catches a rejection."""
        try:
            return bool(self.t.get_asset(sym).tradable)
        except Exception as e:
            log.warning("swing: asset check failed for %s (%s)", sym, e)
            return True

    def order_status(self, broker_id: str) -> tuple[str, float | None]:
        o = self.t.get_order_by_id(broker_id)
        st = getattr(o.status, "value", str(o.status)).lower()
        return st, (float(o.filled_avg_price) if o.filled_avg_price else None)

    def submit(self, sym: str, side: str, qty: float) -> str:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest
        o = self.t.submit_order(MarketOrderRequest(symbol=sym, qty=qty, side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
                                                   time_in_force=TimeInForce.DAY))   # queued after the close -> fills at the open
        return str(o.id)


def resolve_mode(cfg: SwingConfig) -> str:
    has = bool(os.environ.get("ALPACA_SWING_API_KEY") and os.environ.get("ALPACA_SWING_SECRET_KEY"))
    if cfg.mode == "alpaca" and not has:
        raise RuntimeError("swing.mode is alpaca but ALPACA_SWING_API_KEY / ALPACA_SWING_SECRET_KEY are missing in .env")
    return "alpaca" if (cfg.mode == "alpaca" or (cfg.mode == "auto" and has)) else "virtual"


RETRY_RUNS = 5   # give up on an order-status lookup after this many failed runs


def check_orders(pending: list[dict], acct: AlpacaSwing, day: str, filled_syms: dict,
                 unchecked: list[dict] | None = None) -> tuple[list[dict], list[dict]]:
    """What happened at Alpaca to yesterday's orders: filled, rejected, canceled, expired, ...
    filled_syms: {symbol: fill_price} seen in the position sync, used when an order has no broker id.
    unchecked: orders from earlier runs whose lookup failed. Returns (outcomes, still_unchecked): an order
    whose lookup fails and that the position sync doesn't show as filled is kept for a retry next run
    (up to RETRY_RUNS), so a temporary API error doesn't hide a rejection."""
    out, retry = [], []
    for o in list(pending) + list(unchecked or []):
        st, px = None, None
        if o.get("broker_id"):
            try:
                st, px = acct.order_status(o["broker_id"])
            except Exception as e:
                log.warning("swing: order status failed for %s (%s)", o["symbol"], e)
        if st is None:   # no broker id (or lookup failed): judge by the position sync
            if o.get("broker_id") and o["symbol"] not in filled_syms:
                tries = o.get("tries", 0) + 1
                if tries < RETRY_RUNS:
                    retry.append({**o, "tries": tries})
                    continue
                st = "unknown"
            else:
                st = "filled" if o["symbol"] in filled_syms else ("error" if o.get("submit_error") else "not filled")
                px = filled_syms.get(o["symbol"])
        out.append({"id": o.get("id"), "symbol": o["symbol"], "side": o["side"], "qty": o["qty"], "reason": o["reason"],
                    "status": st, "fill_price": px if st == "filled" else None, "fill_date": day if st == "filled" else None,
                    "note": o.get("submit_error") or ("status lookup kept failing" if st == "unknown" else None)})
    return out, retry


def sync_alpaca(book: Book, acct: AlpacaSwing, day: str, opens: dict, on_trade) -> list[dict]:
    """Bring the book in line with the Alpaca paper account after the open fills."""
    pos, fills = acct.positions(), []
    for sym in list(book.positions):
        if sym not in pos:   # sold
            p = book.positions.pop(sym)
            px = acct.last_sell_price(sym) or opens.get(sym) or p["last"]
            on_trade({"symbol": sym, "qty": p["qty"], "entry_date": p["entry_date"], "entry_price": p["entry_price"],
                      "exit_date": day, "exit_price": px, "ret": px / p["entry_price"] - 1, "pl": p["qty"] * (px - p["entry_price"]),
                      "days": p["days"], "reason": next((o["reason"] for o in book.pending if o["symbol"] == sym), "sold")})
            fills.append({"symbol": sym, "side": "sell", "fill_price": px})
    for sym, q in pos.items():
        if sym not in book.positions:   # bought
            book.positions[sym] = {"qty": q["qty"], "entry_price": q["avg"], "entry_date": day, "peak": q["avg"],
                                   "last": q["avg"], "days": 0}
            fills.append({"symbol": sym, "side": "buy", "fill_price": q["avg"], "qty": q["qty"]})
        else:
            book.positions[sym]["qty"] = q["qty"]
    book.cash, _ = acct.account()
    book.pending = []
    return fills


# ----------------------------------------------------------------------------- live run
def run_live(cfg: SwingConfig, send: bool = True, force: bool = False) -> dict:
    from .. import notify
    from ..config import load_settings
    from .ledger import Ledger
    led = Ledger(SWING_STATE)
    s = load_settings()  # telegram settings
    table = members_table(SWING_STATE / "members.csv")
    universe = [u.upper() for u in cfg.universe] or current_members(table)
    b = led.get("book") or {"cash": cfg.start_cash}
    book = Book(cash=b["cash"], positions=b.get("positions", {}), pending=b.get("pending", []),
                unchecked=b.get("unchecked", []))
    mode = resolve_mode(cfg)
    syms = sorted(set(universe) | set(book.positions) | {"SPY"})
    O, C, V = fetch_bars(syms, 300)
    t = C.index[-1]
    day = t.date().isoformat()
    today = datetime.now(NY).date().isoformat()
    if not force:
        if led.get("last_date") and led.get("last_date") >= day:
            return {"skipped": f"already ran for {day}"}
        if day != today:
            return {"skipped": f"no trading today (last bar {day})"}
    spy = C["SPY"]
    stocks = [x for x in C.columns if x != "SPY"]
    Cs, Vs = C[stocks], V.reindex(columns=stocks)
    M = pd.DataFrame(False, index=Cs.index, columns=stocks)
    M[[x for x in universe if x in M.columns]] = True       # live: today's index members
    ind = indicators(Cs, Vs, spy, cfg)
    sig_df, rank_df = entry_signals(Cs, Vs, M, ind, cfg)
    # 1) fills at today's open
    trades, order_check = [], []
    if mode == "virtual":
        fills = fill_pending(book, day, O.loc[t].to_dict(), cfg.cost, on_trade=trades.append)
    else:
        acct0 = AlpacaSwing()
        pending = list(book.pending)
        fills = sync_alpaca(book, acct0, day, O.loc[t].to_dict(), trades.append)
        order_check, book.unchecked = check_orders(pending, acct0, day, {f["symbol"]: f["fill_price"] for f in fills},
                                                   book.unchecked)
    for o in fills + order_check:
        if o.get("id"):
            led.update_order(o["id"], o["status"], o.get("fill_date"), o.get("fill_price"))
    problems = [o for o in order_check if o["status"] != "filled"]
    for o in problems:
        led.event("order", f"{day}: {o['side']} {o['qty']:g} {o['symbol']} {o['status']}" + (f" ({o['note']})" if o.get("note") else ""))
    for tr in trades:
        led.add_trade(**tr)
    # 2-4) decide
    row = sig_df.loc[t]
    sig = set(row.index[row.values])
    rank = rank_df.loc[t].to_dict()
    top = sorted(sig - set(book.positions), key=lambda x: rank.get(x, 0))[: cfg.max_positions + 10]
    soon = earnings_soon(top, cfg.earnings_skip_days)
    acct = AlpacaSwing() if mode == "alpaca" else None
    not_tradable = []

    def blocked(x):   # asked lazily, only for signals decide() would buy
        if acct and not acct.tradable(x):
            not_tradable.append(x)
            return "not tradable at Alpaca"
        return None
    info = decide(book, day, Cs.loc[t].to_dict(), sig, rank, ind["sma_exit"].loc[t].to_dict(), cfg,
                  earnings_ok=lambda x: x not in soon, blocked=blocked)
    for o in book.pending:
        o["id"] = led.add_order(day, o["symbol"], o["side"], o["qty"], o["reason"])
        if acct:
            try:
                o["broker_id"] = acct.submit(o["symbol"], o["side"], o["qty"])
                led.update_order(o["id"], "submitted")
            except Exception as e:
                o["submit_error"] = str(e)[:200]
                led.update_order(o["id"], f"error: {e}")
                led.event("order", f"{day}: {o['side']} {o['qty']:g} {o['symbol']} not sent ({e})")
    if acct:
        cash, equity = acct.account()
    else:
        cash, equity = book.cash, info["equity"]
    # dashboard snapshot: candidates, near-breakouts, positions with stop levels
    rs = ind["mom"].where(M).rank(axis=1, pct=True).loc[t]
    def card(x):
        return {"symbol": x, "close": Cs.at[t, x], "high": ind["hi"].at[t, x], "vol_ratio": Vs.at[t, x] / ind["vavg"].at[t, x]
                if ind["vavg"].at[t, x] else None, "mom": ind["mom"].at[t, x], "rs": rs.get(x)}
    near = []
    passes = M.loc[t] & (Cs.loc[t] > ind["sma_trend"].loc[t]) & (rs >= cfg.rs_min)
    for x in passes[passes].index:
        gap = Cs.at[t, x] / ind["hi"].at[t, x] - 1
        if -0.03 <= gap < 0 and x not in book.positions:
            near.append({**card(x), "gap": gap})
    near.sort(key=lambda r: -r["gap"])
    positions = []
    for x, p in book.positions.items():
        stop = max(p["peak"] * (1 - cfg.trail_pct), ind["sma_exit"].at[t, x] if x in ind["sma_exit"].columns else 0)
        positions.append({**p, "symbol": x, "stop_trail": p["peak"] * (1 - cfg.trail_pct),
                          "stop_sma": ind["sma_exit"].at[t, x] if x in ind["sma_exit"].columns else None,
                          "stop": stop, "to_stop": p["last"] / stop - 1 if stop else None,
                          "gain": p["last"] / p["entry_price"] - 1, "value": p["qty"] * p["last"], "exit": info["exits"].get(x)})
    led.put_day(day, {"mode": mode, "equity": equity, "cash": cash, "market_ok": bool(ind["spy_ok"].loc[t]),
                      "spy": float(spy.loc[t]), "spy_sma200": float(spy.rolling(200).mean().loc[t]),
                      "signals": [{**card(x), "status": "buy" if x in info["chosen"] else info["skipped"].get(x, "")} for x in
                                  sorted(sig, key=lambda x: rank.get(x, 0))[:25]],
                      "near": near[:15], "positions": positions, "exits": info["exits"],
                      "orders": [{k: o[k] for k in ("symbol", "side", "qty", "reason")} for o in book.pending],
                      "fills": [{k: f.get(k) for k in ("symbol", "side", "qty", "fill_price", "status", "note")} for f in fills],
                      "trades": trades, "earnings_soon": soon, "universe": len(universe),
                      "order_problems": [{k: o.get(k) for k in ("symbol", "side", "qty", "status", "note")} for o in problems],
                      "not_tradable": sorted(not_tradable)})
    led.add_equity(day, equity, cash, len(book.positions), float(spy.loc[t]))
    if not led.get("start_date"):
        led.put(start_date=day, start_equity=equity, start_spy=float(spy.loc[t]))
    led.put(book=asdict(book), last_date=day, mode=mode)
    # Telegram: only when something happened
    lines = []
    for f in fills:
        if f.get("status", "filled") == "filled":
            lines.append(f"{'🟢 Bought' if f['side'] == 'buy' else '🔴 Sold'} {f['symbol']} at ${f['fill_price']:,.2f}")
    for o in problems:
        lines.append(f"⚠️ Alpaca {o['status']}: {o['side'].upper()} {o['qty']:g} {o['symbol']}" + (f" ({o['note']})" if o.get("note") else ""))
    for x in sorted(not_tradable):
        lines.append(f"⚠️ Skipped {x}: not tradable at Alpaca")
    for tr in trades:
        lines.append(f"   {tr['symbol']}: {tr['ret']:+.1%} in {tr['days']} days ({tr['reason']})")
    for o in book.pending:
        lines.append(f"⏭️ Tomorrow's open: {o['side'].upper()} {o['qty']:g} {o['symbol']} ({o['reason']})")
    if lines and send:
        head = f"🎯 Swing bot ({'virtual' if mode == 'virtual' else 'Alpaca'} paper) — account ${equity:,.0f}, {len(book.positions)} positions"
        notify.send(s, "\n".join([head] + lines))
    if send and datetime.now(NY).strftime("%a").lower() == cfg.report_day.lower()[:3]:
        from .report import weekly_text
        notify.send(s, weekly_text(led, cfg))
    led.event("run", f"{day}: {len(fills)} fills, {len(book.pending)} new orders, equity ${equity:,.0f}")
    return {"date": day, "mode": mode, "equity": equity, "fills": len(fills), "orders": len(book.pending),
            "signals": len(sig), "positions": len(book.positions)}

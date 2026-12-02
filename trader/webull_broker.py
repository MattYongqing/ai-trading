"""Webull as a broker for the same strategy engine.

Safety layers, in order:
  1. Starts in Webull's SANDBOX (test money, WEBULL_SANDBOX_APP_KEY/SECRET) and in shadow mode:
     orders are planned and checked with Webull's preview_stock_order, never placed.
     Real orders need webull.live_orders: true AND dry_run: false. environment: prod = REAL MONEY.
  2. Webull's own server is started with a symbol allow-list = the strategy's ETFs, so it refuses
     any order for a stock you hold yourself (PLTR, ...), plus a per-order dollar limit.
  3. The client may call exactly these trading tools and nothing else: place_stock_order,
     preview_stock_order, cancel_order. No options, combos, algo, futures, crypto, replace.
  4. Hard dollar caps per buy order and per day (webull.max_order_usd / max_day_usd).
  5. Cash only: margin buying power is never used.
  6. It only cancels orders it placed itself (client order IDs starting with "ptbot").

Prices, history and the market clock come from Alpaca's free data API, like the Robinhood bot.
"""
from __future__ import annotations

import logging
import math
import re
import time
import uuid
from pathlib import Path

from .broker import AccountSnapshot
from .config import Settings
from .risk import Order
from .robinhood.broker import DayLedger, _num, find_list, pick
from . import webull as _wb
from .webull import WebullMCP, _key, is_rate_limited, looks_like_error, short_error, text_balance, text_rows

log = logging.getLogger(__name__)

TRADE_TOOLS = ("place_stock_order", "preview_stock_order", "cancel_order")
ORDER_PREFIX = "ptbot"
RETRY_WAITS = (15, 30, 60)   # seconds to wait before re-trying an order Webull rate-limited (same order ID)


class _Retry(Exception):
    """Webull didn't take the order for a temporary reason (429 / helper quit); safe to try again."""


def _qty(x: float) -> float:
    return float(f"{x:.5f}".rstrip("0").rstrip(".") or 0)


def parse_orders(text) -> list[dict]:
    """Order blocks of get_open_orders / get_order_history text -> [{client_order_id, symbol, side, ...}]."""
    if not isinstance(text, str):
        return find_list(text, "orders", "data", "items")
    out, cur = [], None
    for line in text.splitlines():
        if ":" not in line or not line.startswith("    "):
            continue
        k, v = line.split(":", 1)
        key, v = _key(k), v.strip()
        if key == "client_order_id":
            cur = {}
            out.append(cur)
        if cur is not None:
            cur.setdefault(key, None if v in ("", "N/A", "None") else v)
    return out


class WebullBroker:
    name = "webull"

    def __init__(self, s: Settings, mcp: WebullMCP | None = None, data=None):
        self.s, self.wb = s, s.webull
        self.live = bool(self.wb.live_orders) and not s.dry_run
        self.mcp = mcp or WebullMCP(environment=self.wb.environment, toolsets="account,trading", allow=TRADE_TOOLS,
                                    whitelist=sorted(self.strategy_symbols()), max_order_usd=self.wb.max_order_usd)
        self.ledger = DayLedger(Path(s.state_dir) / "webull_day.json")
        self._data = data
        self._acct: dict | None = None
        self._pos: dict[str, dict] = {}
        self._sleep = time.sleep

    # ------------------------------------------------------------------ trading window
    def begin_trading(self) -> None:
        """Called by the engine for a live run: this process gets Webull first; dashboards/alerts back off."""
        if self.live:
            self.mcp.priority = True
            _wb.mark_busy(True)

    def end_trading(self) -> None:
        if self.live:
            _wb.mark_busy(False)
            self.mcp.priority = False

    # ------------------------------------------------------------------ data from Alpaca
    @property
    def data(self):
        if self._data is None:
            from .broker import AlpacaBroker
            self._data = AlpacaBroker(self.s)
        return self._data

    def daily_closes(self, symbols, days, end=None):
        return self.data.daily_closes(symbols, days, end)

    def clock(self) -> dict:
        return self.data.clock()

    def strategy_symbols(self) -> set[str]:
        st, tb = self.s.strategy, self.s.turbo
        return set(st.universe) | {st.safe_asset} | ({tb.trade} if tb.enabled else set())

    # ------------------------------------------------------------------ account
    def _choose(self, accts: list[dict]) -> dict:
        want = str(self.wb.account_id or "").strip()
        if want:
            m = [a for a in accts if want in (str(a.get("id")), str(a.get("number")))
                 or str(a.get("number", "")).endswith(want) or str(a.get("id", "")).endswith(want)]
            if len(m) != 1:
                raise RuntimeError(f"Webull account '…{want[-4:]}' not found (or ambiguous)")
            return m[0]
        if len(accts) != 1:
            seen = ", ".join(f"…{str(a.get('number') or a.get('id'))[-4:]} {a.get('label') or a.get('type')}" for a in accts)
            raise RuntimeError(f"Webull has {len(accts)} accounts ({seen}); set webull.account_id")
        return accts[0]

    def _read(self) -> tuple[dict, dict, list[dict]]:
        """Account, balance and positions in ONE server session."""
        async def go(call):
            accts = find_list(text_rows(await call("get_account_list"), "ID:"), "list", "accounts")
            if not accts:
                raise RuntimeError("Webull returned no accounts for this App Key")
            a = self._choose(accts)
            aid = a.get("id") or a.get("account_id")
            bal = text_balance(await call("get_account_balance", {"account_id": aid}))
            pos = text_rows(await call("get_account_positions", {"account_id": aid}), "Symbol:", {"cost": "cost_price"})
            return a, bal, find_list(pos, "list", "positions")
        a, bal, rows = self.mcp.session(go)
        self._acct = a
        pos = {}
        for r in rows:
            sym, qty = pick(r, "symbol"), _num(pick(r, "qty", "quantity"))
            if not sym or not qty or str(pick(r, "type", default="EQUITY")).upper() != "EQUITY":
                continue
            sym = str(sym).upper()
            last = _num(pick(r, "last", "last_price"))
            mv = _num(pick(r, "market_value")) or (qty * last if last else None)
            pos[sym] = {"symbol": sym, "qty": qty, "price": last, "market_value": mv,
                        "avg_entry": _num(pick(r, "cost_price")), "managed": sym in self.strategy_symbols()}
        self._pos = pos
        return a, bal, list(pos.values())

    def _aid(self) -> str:
        if self._acct is None:
            self._read()
        return str(self._acct.get("id") or self._acct.get("account_id"))

    def snapshot(self) -> AccountSnapshot:
        a, bal, pos = self._read()
        managed = [p for p in pos if p["managed"]]
        cash = _num(pick(bal, "total_cash_balance", "cash_balance")) or 0.0
        cash = max(cash, 0.0)  # cash only; never margin
        equity = cash + sum(p["market_value"] or 0 for p in managed)  # your own stocks aren't the bot's money
        clk = self.clock()
        return AccountSnapshot(equity=equity, last_equity=equity, cash=cash,
                               positions={p["symbol"]: p["market_value"] or 0.0 for p in managed},
                               market_open=bool(clk["is_open"]), account_status="ACTIVE")

    # ------------------------------------------------------------------ orders
    def _order_args(self, o: Order) -> dict:
        if o.symbol not in self.strategy_symbols():
            raise PermissionError(f"{o.symbol} isn't a strategy symbol; the Webull bot never trades it")
        args = {"account_id": self._aid(), "symbol": o.symbol, "side": o.side.upper(), "order_type": "MARKET",
                "time_in_force": "DAY", "market": "US", "trading_session": "CORE"}
        if o.side == "buy":
            # Whole shares (plain QTY market order). Webull kept refusing dollar-amount (fractional) buys
            # through the API, while whole-share orders preview fine. Leftover cash under one share stays cash.
            px = self._live_price(o.symbol)
            if not px:
                raise RuntimeError(f"No price for {o.symbol}; not sent")
            qty = math.floor(o.notional / px)
            if qty < 1:
                raise RuntimeError(f"${o.notional:,.2f} is less than one share of {o.symbol} (${px:,.2f}); skipped")
            return {**args, "entrust_type": "QTY", "quantity": qty}
        p = self._pos.get(o.symbol) or {}
        held = p.get("qty") or 0
        if not held:
            raise RuntimeError(f"No {o.symbol} shares to sell")
        if o.close_all or not p.get("price"):
            qty = held
        else:
            qty = min(held, o.notional / p["price"])
        return {**args, "entrust_type": "QTY", "quantity": _qty(qty)}

    def _preview_args(self, args: dict) -> dict:
        pa = {k: v for k, v in args.items() if k not in ("entrust_type", "total_cash_amount")}
        if args.get("entrust_type") == "AMOUNT":   # preview only takes a share count
            px = self._price(args["symbol"])
            pa["quantity"] = _qty(args["total_cash_amount"] / px) if px else 1
        return pa

    @staticmethod
    def _check_preview(args: dict, res) -> None:
        if is_rate_limited(res):
            raise _Retry(short_error(res))
        if isinstance(res, str) and re.search(r"validation error|account error|rejected|insufficient", res, re.I):
            raise RuntimeError(f"Webull preview rejected {args['side']} {args['symbol']}: {res.strip()[:160]}")

    def _preview(self, args: dict) -> str:
        """Ask Webull to preview the order (places nothing). Raises if Webull rejects it."""
        res = self.mcp.call("preview_stock_order", self._preview_args(args))
        self._check_preview(args, res)
        return res

    def _live_price(self, sym: str) -> float | None:
        try:
            return float(self.data.quote(sym)["price"])
        except Exception:
            return self._price(sym)

    def _price(self, sym: str) -> float | None:
        p = self._pos.get(sym)
        if p and p.get("price"):
            return p["price"]
        try:
            c = self.daily_closes([sym], 5)
            return float(c[sym].dropna().iloc[-1])
        except Exception:
            return None

    def review(self, o: Order) -> str:
        self._preview(self._order_args(o))
        return "Webull preview OK"

    def submit(self, o: Order) -> str:
        if o.side == "buy":
            if o.notional > self.wb.max_order_usd:
                raise RuntimeError(f"{o} exceeds max_order_usd ${self.wb.max_order_usd:,.0f}; not sent")
            if self.ledger.spent_today() + o.notional > self.wb.max_day_usd:
                raise RuntimeError(f"{o} would exceed today's buy limit max_day_usd ${self.wb.max_day_usd:,.0f}; not sent")
        args = self._order_args(o)
        if not self.live:
            self._preview(args)
            return "shadow"
        coid = (ORDER_PREFIX + uuid.uuid4().hex)[:32]   # fixed for every retry, so Webull can't double-place
        pa = self._preview_args(args)
        tries = {"n": 0}

        async def go(call):
            if tries["n"] > 1 and coid in str(await call("get_order_history", {"account_id": args["account_id"]})):
                return "already placed"   # an earlier try got through before the connection dropped
            self._check_preview(args, await call("preview_stock_order", pa))
            res = await call("place_stock_order", {**args, "client_order_id": coid})
            if is_rate_limited(res):
                raise _Retry(short_error(res))
            if looks_like_error(res) or (isinstance(res, str) and re.search(r"validation error|account error", res, re.I)):
                raise RuntimeError(f"Webull refused {o}: {short_error(res)}")
            return res

        last = None
        for wait in (0, *RETRY_WAITS):
            if wait:
                log.warning("Webull didn't take %s (%s); trying again in %ss", o, last, wait)
                self._sleep(wait)
            tries["n"] += 1
            try:
                self.mcp.session(go)   # ONE server start (one login) for preview + place
                break
            except Exception as e:
                msg = str(e)
                if not (isinstance(e, _Retry) or is_rate_limited(msg) or "Connection closed" in msg
                        or "timed out" in msg.lower()):
                    raise
                last = short_error(msg) if is_rate_limited(msg) else msg[:120]
        else:
            raise RuntimeError(f"Webull didn't take {o} after {1 + len(RETRY_WAITS)} tries: {last}")
        if o.side == "buy":
            self.ledger.add(o.notional)
        log.info("Webull order placed (%s): %s -> %s", self.wb.environment, o, coid)
        return coid

    def cancel_open_orders(self) -> None:
        if not self.live:
            return
        aid = self._aid()

        async def go(call):   # one session for the lookup and all cancels
            for r in parse_orders(await call("get_open_orders", {"account_id": aid})):
                coid = str(r.get("client_order_id") or "")
                if coid.startswith(ORDER_PREFIX):   # only this bot's orders; yours are left alone
                    await call("cancel_order", {"account_id": aid, "client_order_id": coid})
        self.mcp.session(go)

    def flatten(self) -> None:
        self._read()
        for p in [p for p in self._pos.values() if p["managed"]]:
            self.submit(Order(p["symbol"], "sell", p["market_value"] or 0.0, close_all=True))

    # ------------------------------------------------------------------ dashboard helpers
    def account(self) -> dict:
        snap = self.snapshot()
        a = self._acct or {}
        return {"equity": snap.equity, "last_equity": snap.last_equity, "cash": snap.cash, "buying_power": snap.cash,
                "status": snap.account_status, "account_number": str(a.get("number") or a.get("id") or "")}

    def positions_detail(self) -> list[dict]:
        if not self._pos:
            self._read()
        out = []
        for p in self._pos.values():
            if not p["managed"]:
                continue
            cost = (p["avg_entry"] or 0) * p["qty"]
            mv = p["market_value"] or 0.0
            out.append({"symbol": p["symbol"], "qty": p["qty"], "avg_entry": p["avg_entry"], "price": p["price"],
                        "market_value": mv, "cost_basis": cost or None,
                        "unrealized_pl": (mv - cost) if cost else 0.0, "unrealized_plpc": (mv / cost - 1) if cost else 0.0,
                        "intraday_pl": None, "change_today": None})
        return out

    def recent_orders(self, limit: int = 50) -> list[dict]:
        rows = parse_orders(self.mcp.call("get_order_history", {"account_id": self._aid()}))[:limit]
        out = []
        for r in rows:
            coid = str(r.get("client_order_id") or "")
            out.append({"id": str(r.get("order_id") or coid), "submitted_at": r.get("place_time_at"),
                        "filled_at": r.get("filled_time_at"), "symbol": r.get("symbol"),
                        "side": str(r.get("side") or "").lower(), "notional": None,
                        "qty": _num(r.get("total_quantity")), "filled_qty": _num(r.get("filled_quantity")),
                        "filled_avg_price": _num(r.get("filled_price")),
                        "status": str(r.get("status") or "") + ("" if coid.startswith(ORDER_PREFIX) else " (you)")})
        return out

    def portfolio_history(self, period: str = "1M", timeframe: str = "1D") -> list:
        return []  # the dashboard falls back to the bot's own equity journal

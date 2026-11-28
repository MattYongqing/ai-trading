"""Robinhood Agentic account as a broker for the same strategy engine.

REAL MONEY. Safety layers, in order:
  1. Shadow mode by default: orders are only *simulated* with review_equity_order.
     Real orders need robinhood.live_orders: true AND dry_run: false in config.
  2. Hard dollar caps per order and per day (robinhood.max_order_usd / max_day_usd).
  3. Every real order is simulated first; blocking warnings stop it.
  4. Robinhood's own "Trade Approvals" setting (on by default) can require your tap
     in the app for each order.
  5. Orders can only ever touch the Agentic account (Robinhood enforces this).

Prices, history and the market clock still come from Alpaca's free data API.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..broker import AccountSnapshot
from ..config import Settings
from ..risk import Order
from .mcp_client import RobinhoodMCP

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")


# ----------------------------------------------------------------------------- tolerant parsing
def _num(v):
    try:
        return float(str(v).replace("$", "").replace(",", ""))
    except (TypeError, ValueError):
        return None


def pick(d, *names, default=None):
    """First matching key (case-insensitive), searched in d and nested dicts one level down."""
    if not isinstance(d, dict):
        return default
    low = {k.lower(): v for k, v in d.items()}
    for n in names:
        if n.lower() in low and low[n.lower()] not in (None, ""):
            return low[n.lower()]
    for v in d.values():
        if isinstance(v, dict):
            r = pick(v, *names)
            if r is not None:
                return r
    return default


def find_list(data, *hints):
    """Return the list of records inside a reply (it may be wrapped in a dict)."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for h in hints:
            for k, v in data.items():
                if k.lower() == h and isinstance(v, list):
                    return v
        for v in data.values():
            if isinstance(v, list) and (not v or isinstance(v[0], dict)):
                return v
    return []


def is_agentic(acct: dict) -> bool:
    blob = json.dumps(acct).lower()
    return "agentic" in blob or '"mcp' in blob or "agent" in str(pick(acct, "type", "account_type", "nickname", "name", default="")).lower()


@dataclass
class DayLedger:
    path: Path

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def spent_today(self) -> float:
        d = self._read()
        return float(d.get(datetime.now(NY).date().isoformat(), 0.0))

    def add(self, usd: float) -> None:
        d = self._read()
        k = datetime.now(NY).date().isoformat()
        d = {k: float(d.get(k, 0.0)) + usd}  # keep only today
        self.path.write_text(json.dumps(d))


class RobinhoodBroker:
    name = "robinhood"

    def __init__(self, s: Settings, mcp: RobinhoodMCP | None = None, data=None):
        self.s = s
        self.mcp = mcp or RobinhoodMCP(s.state_dir)
        self.rh = s.robinhood
        self.live = bool(self.rh.live_orders) and not s.dry_run
        self.ledger = DayLedger(Path(s.state_dir) / "robinhood_day.json")
        self._data = data          # AlpacaBroker for prices + clock (lazy)
        self._acct_no = self.rh.account_number or None
        self._positions_qty: dict[str, float] = {}

    # ------------------------------------------------------------------ data from Alpaca
    @property
    def data(self):
        if self._data is None:
            from ..broker import AlpacaBroker
            self._data = AlpacaBroker(self.s)
        return self._data

    def daily_closes(self, symbols, days, end=None):
        return self.data.daily_closes(symbols, days, end)

    def clock(self) -> dict:
        return self.data.clock()

    # ------------------------------------------------------------------ account
    def _with_account(self, tool: str, args: dict | None = None) -> dict:
        args = dict(args or {})
        props = self.mcp.params_of(tool)
        for key in ("account_number", "account_id", "account"):
            if key in props and self._acct_no:
                args[key] = self._acct_no
                break
        return args

    def agentic_account(self) -> dict:
        accts = find_list(self.mcp.call("get_accounts"), "accounts", "results")
        if not accts:
            raise RuntimeError("Robinhood returned no accounts")
        if self._acct_no:
            for a in accts:
                if str(pick(a, "account_number", "number", "id", default="")) == str(self._acct_no):
                    return a
            raise RuntimeError(f"Agentic account {self._acct_no} not found in your Robinhood accounts")
        ag = [a for a in accts if is_agentic(a)]
        if len(ag) != 1:
            names = [f"{pick(a, 'account_number', 'number', default='?')} ({pick(a, 'type', 'account_type', 'nickname', 'name', default='?')})" for a in accts]
            raise RuntimeError("Couldn't tell which account is the Agentic one. Set robinhood.account_number in "
                               f"config.robinhood.yaml. Accounts seen: {names}")
        self._acct_no = str(pick(ag[0], "account_number", "number", "id"))
        return ag[0]

    def _positions(self) -> list[dict]:
        rows = find_list(self.mcp.call("get_equity_positions", self._with_account("get_equity_positions")), "positions", "results")
        out = []
        for p in rows:
            acct = pick(p, "account_number", "account")
            if acct and self._acct_no and str(acct) != str(self._acct_no):
                continue  # positions from your other (non-agentic) accounts are read-only context; ignore
            sym = pick(p, "symbol", "ticker")
            qty = _num(pick(p, "quantity", "shares", "qty"))
            if not sym or not qty:
                continue
            mv = _num(pick(p, "market_value", "equity", "value"))
            price = _num(pick(p, "price", "last_price", "last_trade_price", "current_price"))
            out.append({"symbol": str(sym).upper(), "qty": qty, "market_value": mv, "price": price,
                        "avg_entry": _num(pick(p, "average_buy_price", "average_cost", "avg_cost", "cost_basis_per_share"))})
        missing = [p["symbol"] for p in out if p["market_value"] is None]
        if missing:
            prices = self.quotes(missing)
            for p in out:
                if p["market_value"] is None and prices.get(p["symbol"]):
                    p["price"] = prices[p["symbol"]]
                    p["market_value"] = p["qty"] * prices[p["symbol"]]
        self._positions_qty = {p["symbol"]: p["qty"] for p in out}
        return out

    def quotes(self, symbols: list[str]) -> dict[str, float]:
        props = self.mcp.params_of("get_equity_quotes")
        arg = "symbols" if "symbols" in props or not props else next(iter(props))
        val = symbols if (props.get(arg, {}).get("type") in (None, "array")) else ",".join(symbols)
        rows = find_list(self.mcp.call("get_equity_quotes", {arg: val}), "quotes", "results")
        out = {}
        for q in rows:
            sym = pick(q, "symbol", "ticker")
            px = _num(pick(q, "last_trade_price", "last_price", "price", "ask_price", "mark"))
            if sym and px:
                out[str(sym).upper()] = px
        return out

    def snapshot(self) -> AccountSnapshot:
        a = self.agentic_account()
        pos = self._positions()
        mv = sum(p["market_value"] or 0 for p in pos)
        cash = _num(pick(a, "cash", "cash_balance", "buying_power", "cash_available_for_trading", "withdrawable_cash")) or 0.0
        equity = _num(pick(a, "equity", "total_equity", "portfolio_value", "total_value", "account_value")) or (cash + mv)
        last = _num(pick(a, "last_equity", "previous_close_equity", "equity_previous_close", "previous_equity")) or equity
        clk = self.clock()
        status = "ACTIVE" if not pick(a, "deactivated", "is_deactivated", "locked") else "INACTIVE"
        return AccountSnapshot(equity=equity, last_equity=last, cash=cash,
                               positions={p["symbol"]: p["market_value"] or 0.0 for p in pos},
                               market_open=bool(clk["is_open"]), account_status=status)

    # ------------------------------------------------------------------ orders
    def _order_args(self, o: Order) -> dict:
        props = self.mcp.params_of("place_equity_order")
        args = {"symbol": o.symbol, "side": o.side, "order_type": "market"}
        if "time_in_force" in props:
            enum = props["time_in_force"].get("enum") or []
            args["time_in_force"] = next((e for e in ("gfd", "day", "DAY", "GFD") if e in enum), enum[0] if enum else "gfd")
        ot_enum = props.get("order_type", {}).get("enum") or []
        if ot_enum and "market" not in ot_enum:
            args["order_type"] = next((e for e in ot_enum if "market" in e.lower()), ot_enum[0])
        side_enum = props.get("side", {}).get("enum") or []
        if side_enum and o.side not in side_enum:
            args["side"] = next((e for e in side_enum if e.lower() == o.side), o.side)
        if o.close_all:
            qty = self._positions_qty.get(o.symbol)
            if not qty:
                self._positions()
                qty = self._positions_qty.get(o.symbol)
            if not qty:
                raise RuntimeError(f"No {o.symbol} position to sell")
            args["quantity"] = qty
        else:
            args["amount"] = round(o.notional, 2)  # dollar amount (fractional shares)
        return args

    def review(self, o: Order) -> str:
        """Simulate an order with Robinhood (places nothing). Returns a short summary."""
        res = self.mcp.call("review_equity_order", self._order_args(o))
        warnings = pick(res, "warnings", "alerts", "errors", default=None) if isinstance(res, dict) else None
        if warnings:
            return f"Robinhood review warnings: {warnings}"
        return "Robinhood review OK"

    def submit(self, o: Order) -> str:
        # Caps limit new money going in (buys). Sells always go through: they reduce risk,
        # and a cap must never trap you in a falling position.
        if o.side == "buy":
            if o.notional > self.rh.max_order_usd:
                raise RuntimeError(f"{o} exceeds max_order_usd ${self.rh.max_order_usd:,.0f}; not sent")
            if self.ledger.spent_today() + o.notional > self.rh.max_day_usd:
                raise RuntimeError(f"{o} would exceed today's buy limit max_day_usd ${self.rh.max_day_usd:,.0f}; not sent")
        args = self._order_args(o)
        rev = self.mcp.call("review_equity_order", args)
        blocking = pick(rev, "errors", "blocking", default=None) if isinstance(rev, dict) else None
        if blocking:
            raise RuntimeError(f"Robinhood review blocked {o}: {blocking}")
        if not self.live:
            return "shadow"
        res = self.mcp.call("place_equity_order", args)
        if o.side == "buy":
            self.ledger.add(o.notional)
        oid = pick(res, "id", "order_id") if isinstance(res, dict) else None
        state = pick(res, "state", "status") if isinstance(res, dict) else None
        log.info("Robinhood order placed: %s -> %s %s", o, oid, state)
        return str(oid or state or "placed")

    def cancel_open_orders(self) -> None:
        if not self.live:
            return
        rows = find_list(self.mcp.call("get_equity_orders", self._with_account("get_equity_orders")), "orders", "results")
        for r in rows:
            st = str(pick(r, "state", "status", default="")).lower()
            if st in ("queued", "unconfirmed", "confirmed", "open", "pending", "partially_filled", "new", "accepted"):
                oid = pick(r, "id", "order_id")
                if oid:
                    key = next(iter(self.mcp.params_of("cancel_equity_order")), "order_id")
                    self.mcp.call("cancel_equity_order", {key: oid})

    def flatten(self) -> None:
        for p in self._positions():
            self.submit(Order(p["symbol"], "sell", p["market_value"] or 0.0, close_all=True))

    # ------------------------------------------------------------------ dashboard helpers (same shape as AlpacaBroker)
    def account(self) -> dict:
        snap = self.snapshot()
        return {"equity": snap.equity, "last_equity": snap.last_equity, "cash": snap.cash, "buying_power": snap.cash,
                "status": snap.account_status, "account_number": self._acct_no}

    def positions_detail(self) -> list[dict]:
        out = []
        for p in self._positions():
            cost = (p["avg_entry"] or 0) * p["qty"]
            mv = p["market_value"] or 0.0
            out.append({"symbol": p["symbol"], "qty": p["qty"], "avg_entry": p["avg_entry"], "price": p["price"],
                        "market_value": mv, "cost_basis": cost or None,
                        "unrealized_pl": (mv - cost) if cost else 0.0, "unrealized_plpc": (mv / cost - 1) if cost else 0.0,
                        "intraday_pl": None, "change_today": None})
        return out

    def recent_orders(self, limit: int = 50) -> list[dict]:
        rows = find_list(self.mcp.call("get_equity_orders", self._with_account("get_equity_orders")), "orders", "results")[:limit]
        return [{"id": str(pick(r, "id", "order_id", default="")), "submitted_at": pick(r, "created_at", "submitted_at"),
                 "filled_at": pick(r, "last_transaction_at", "filled_at"), "symbol": pick(r, "symbol", "ticker"),
                 "side": str(pick(r, "side", default="")).lower(), "notional": _num(pick(r, "dollar_based_amount", "amount", "notional")),
                 "qty": _num(pick(r, "quantity", "qty")), "filled_qty": _num(pick(r, "cumulative_quantity", "filled_quantity")),
                 "filled_avg_price": _num(pick(r, "average_price", "filled_avg_price")),
                 "status": str(pick(r, "state", "status", default=""))} for r in rows]

    def portfolio_history(self, period: str = "1M", timeframe: str = "1D") -> list:
        return []  # not offered by the Robinhood MCP; the dashboard falls back to the bot's own equity journal

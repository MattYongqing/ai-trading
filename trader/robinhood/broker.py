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
    """Robinhood marks the one account an agent may trade with agentic_allowed=true."""
    return acct.get("agentic_allowed") is True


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
        self._unmanaged: list[dict] = []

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
    def strategy_symbols(self) -> set[str]:
        st, tb = self.s.strategy, self.s.turbo
        return set(st.universe) | {st.safe_asset} | ({tb.trade} if tb.enabled else set())

    def agentic_account(self) -> dict:
        accts = find_list(self.mcp.call("get_accounts"), "accounts", "results")
        if not accts:
            raise RuntimeError("Robinhood returned no accounts")
        if self.rh.account_number:
            match = [a for a in accts if str(a.get("account_number")) == str(self.rh.account_number)]
            if not match:
                raise RuntimeError(f"Account ending {str(self.rh.account_number)[-4:]} not found")
            a = match[0]
            if a.get("agentic_allowed") is False:
                raise RuntimeError(f"Account ending {str(self.rh.account_number)[-4:]} is not agentic_allowed (read-only)")
        else:
            ag = [a for a in accts if a.get("agentic_allowed") is True]
            if len(ag) != 1:
                raise RuntimeError(f"Expected exactly one agentic_allowed account, found {len(ag)}. "
                                   "Open/fund the Agentic account in the Robinhood app, or set robinhood.account_number.")
            a = ag[0]
        self._acct_no = str(a["account_number"])
        return a

    def _acct(self) -> str:
        if not self._acct_no:
            self.agentic_account()
        return self._acct_no

    def quotes(self, symbols: list[str]) -> dict[str, float]:
        out = {}
        for i in range(0, len(symbols), 20):  # Robinhood: up to 20 symbols per call keeps closes included
            rows = find_list(self.mcp.call("get_equity_quotes", {"symbols": symbols[i:i + 20]}), "results", "quotes")
            for r in rows:
                q = r.get("quote", r) if isinstance(r, dict) else {}
                sym, px = q.get("symbol"), _num(q.get("last_trade_price") or q.get("bid_price"))
                if sym and px:
                    out[str(sym).upper()] = px
        return out

    def _positions(self, include_unmanaged: bool = False) -> list[dict]:
        rows = find_list(self.mcp.call("get_equity_positions", {"account_number": self._acct()}), "positions", "results")
        out = []
        for p in rows:
            sym, qty = p.get("symbol"), _num(p.get("quantity"))
            if not sym or not qty or str(p.get("type", "long")).lower() != "long":
                continue
            out.append({"symbol": str(sym).upper(), "qty": qty, "avg_entry": _num(p.get("average_buy_price")),
                        "sellable": _num(p.get("shares_available_for_sells")) or qty})
        prices = self.quotes([p["symbol"] for p in out]) if out else {}
        for p in out:
            p["price"] = prices.get(p["symbol"])
            p["market_value"] = p["qty"] * p["price"] if p["price"] else None
            p["managed"] = p["symbol"] in self.strategy_symbols()
        self._positions_qty = {p["symbol"]: p["sellable"] for p in out}
        self._unmanaged = [p for p in out if not p["managed"]]
        return out if include_unmanaged else [p for p in out if p["managed"]]

    def portfolio(self) -> dict:
        return self.mcp.call("get_portfolio", {"account_number": self._acct()})

    def snapshot(self) -> AccountSnapshot:
        a = self.agentic_account()
        pf = self.portfolio()
        pos = self._positions(include_unmanaged=True)
        managed = [p for p in pos if p["managed"]]
        unmanaged_value = sum(p["market_value"] or 0 for p in pos if not p["managed"])
        cash = _num(pf.get("cash"))
        bp = pf.get("buying_power")
        bp = _num(bp.get("buying_power")) if isinstance(bp, dict) else _num(bp)
        cash = min(x for x in (cash, bp) if x is not None) if (cash is not None or bp is not None) else 0.0
        total = _num(pf.get("total_value")) or (cash + sum(p["market_value"] or 0 for p in pos))
        # Holdings outside the strategy (e.g. stocks you bought yourself) are left alone and not counted as
        # money the bot can invest.
        equity = total - unmanaged_value
        clk = self.clock()
        status = "ACTIVE" if (a.get("state", "active") == "active" and not a.get("deactivated")) else "INACTIVE"
        return AccountSnapshot(equity=equity, last_equity=equity, cash=cash,
                               positions={p["symbol"]: p["market_value"] or 0.0 for p in managed},
                               market_open=bool(clk["is_open"]), account_status=status)

    # ------------------------------------------------------------------ orders
    def _order_args(self, o: Order) -> dict:
        args = {"account_number": self._acct(), "symbol": o.symbol, "side": o.side, "type": "market",
                "time_in_force": "gfd", "market_hours": "regular_hours"}
        if o.close_all:
            qty = self._positions_qty.get(o.symbol)
            if qty is None:
                self._positions(include_unmanaged=True)
                qty = self._positions_qty.get(o.symbol)
            if not qty:
                raise RuntimeError(f"No sellable {o.symbol} shares")
            args["quantity"] = f"{qty:.6f}".rstrip("0").rstrip(".")
        else:
            args["dollar_amount"] = f"{o.notional:.2f}"  # fractional, dollar-based market order
        return args

    @staticmethod
    def _checks(review) -> list:
        """Pre-trade alerts from review_equity_order (empty = fine)."""
        if not isinstance(review, dict):
            return []
        oc = review.get("order_checks")
        if not oc:
            return []
        if isinstance(oc, dict):
            return [f"{k}: {v}" for k, v in oc.items() if v]
        return list(oc) if isinstance(oc, list) else [str(oc)]

    def review(self, o: Order) -> str:
        """Simulate an order with Robinhood (places nothing). Returns a short summary."""
        res = self.mcp.call("review_equity_order", self._order_args(o))
        checks = self._checks(res)
        approval = isinstance(res, dict) and res.get("customer_approval_required")
        if checks:
            return "Robinhood flagged: " + "; ".join(map(str, checks))
        return "Robinhood review OK" + (" (would need your approval in the app)" if approval else "")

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
        checks = self._checks(rev)
        if checks:
            raise RuntimeError(f"Robinhood review flagged {o}: {'; '.join(map(str, checks))}")
        if not self.live:
            return "shadow"
        import uuid
        res = self.mcp.call("place_equity_order", {**args, "ref_id": str(uuid.uuid4())})
        if o.side == "buy":
            self.ledger.add(o.notional)
        oid = pick(res, "id", "order_id") if isinstance(res, dict) else None
        state = pick(res, "state", "status") if isinstance(res, dict) else None
        log.info("Robinhood order placed: %s -> %s %s", o, oid, state)
        return str(oid or state or "placed")

    def cancel_open_orders(self) -> None:
        if not self.live:
            return
        rows = find_list(self.mcp.call("get_equity_orders", {"account_number": self._acct(), "state_group": "open"}), "orders")
        for r in rows:
            # only cancel orders this bot's agent placed; leave anything you placed yourself alone
            if r.get("id") and r.get("agent_initiated") and r.get("symbol") in self.strategy_symbols():
                self.mcp.call("cancel_equity_order", {"account_number": self._acct(), "order_id": r["id"]})

    def flatten(self) -> None:
        for p in self._positions():  # strategy holdings only; your own stocks are left alone
            self.submit(Order(p["symbol"], "sell", p["market_value"] or 0.0, close_all=True))

    # ------------------------------------------------------------------ dashboard helpers (same shape as AlpacaBroker)
    def account(self) -> dict:
        snap = self.snapshot()
        return {"equity": snap.equity, "last_equity": snap.last_equity, "cash": snap.cash, "buying_power": snap.cash,
                "status": snap.account_status, "account_number": self._acct_no}

    def positions_detail(self) -> list[dict]:
        out = []
        for p in self._positions():  # strategy holdings only
            cost = (p["avg_entry"] or 0) * p["qty"]
            mv = p["market_value"] or 0.0
            out.append({"symbol": p["symbol"], "qty": p["qty"], "avg_entry": p["avg_entry"], "price": p["price"],
                        "market_value": mv, "cost_basis": cost or None,
                        "unrealized_pl": (mv - cost) if cost else 0.0, "unrealized_plpc": (mv / cost - 1) if cost else 0.0,
                        "intraday_pl": None, "change_today": None})
        return out

    def recent_orders(self, limit: int = 50) -> list[dict]:
        rows = find_list(self.mcp.call("get_equity_orders", {"account_number": self._acct()}), "orders")[:limit]
        out = []
        for r in rows:
            dba = r.get("dollar_based_amount")
            out.append({"id": str(r.get("id", "")), "submitted_at": r.get("created_at"), "filled_at": r.get("last_transaction_at"),
                        "symbol": r.get("symbol"), "side": str(r.get("side", "")).lower(),
                        "notional": _num(dba.get("amount")) if isinstance(dba, dict) else _num(dba),
                        "qty": _num(r.get("quantity")), "filled_qty": _num(r.get("cumulative_quantity")),
                        "filled_avg_price": _num(r.get("average_price")),
                        "status": str(r.get("state", "")) + ("" if r.get("agent_initiated") else " (you)")})
        return out

    def portfolio_history(self, period: str = "1M", timeframe: str = "1D") -> list:
        return []  # not offered by the Robinhood MCP; the dashboard falls back to the bot's own equity journal

    # ------------------------------------------------------------------ read-only view of ALL accounts
    def all_accounts(self) -> dict:
        """Every Robinhood account (read-only) with holdings, for the dashboard. Places nothing."""
        accts = [a for a in find_list(self.mcp.call("get_accounts"), "accounts")
                 if not a.get("deactivated") and not a.get("permanently_deactivated")]
        pairs = []
        for a in accts:
            pairs += [("get_portfolio", {"account_number": a["account_number"]}),
                      ("get_equity_positions", {"account_number": a["account_number"]})]
        res = self.mcp.call_many(pairs)
        raw_pos, symbols = {}, set()
        for i, a in enumerate(accts):
            pos = res[2 * i + 1]
            rows = [] if isinstance(pos, Exception) else find_list(pos, "positions")
            rows = [r for r in rows if _num(r.get("quantity")) and str(r.get("type", "long")).lower() == "long"]
            raw_pos[a["account_number"]] = rows
            symbols |= {str(r["symbol"]).upper() for r in rows if r.get("symbol")}
        syms = sorted(symbols)
        quotes = {}
        qres = self.mcp.call_many([("get_equity_quotes", {"symbols": syms[i:i + 20]}) for i in range(0, len(syms), 20)]) if syms else []
        for q in qres:
            if isinstance(q, Exception):
                continue
            for r in find_list(q, "results", "quotes"):
                qq = r.get("quote", r)
                sym = str(qq.get("symbol", "")).upper()
                last = _num(qq.get("last_trade_price"))
                prev = _num(qq.get("adjusted_previous_close") or qq.get("previous_close"))
                if sym and last:
                    quotes[sym] = (last, prev)
        bot_syms = self.strategy_symbols()
        kinds = {"individual": "Individual", "ira_roth": "Roth IRA", "ira_traditional": "Traditional IRA", "joint": "Joint"}
        out_accts, combined = [], {}
        for i, a in enumerate(accts):
            no = a["account_number"]
            pf = res[2 * i] if not isinstance(res[2 * i], Exception) else {}
            is_bot = a.get("agentic_allowed") is True
            positions = []
            for r in raw_pos[no]:
                sym, qty = str(r["symbol"]).upper(), _num(r["quantity"])
                last, prev = quotes.get(sym, (None, None))
                avg = _num(r.get("average_buy_price"))
                val = qty * last if last else None
                cost = qty * avg if avg else None
                p = {"symbol": sym, "qty": qty, "price": last, "value": val, "avg_cost": avg, "cost": cost,
                     "pl": (val - cost) if (val is not None and cost) else None,
                     "plpc": (val / cost - 1) if (val is not None and cost) else None,
                     "day_pct": (last / prev - 1) if (last and prev) else None,
                     "day_pl": qty * (last - prev) if (last and prev) else None,
                     "bot": is_bot and sym in bot_syms}
                positions.append(p)
                c = combined.setdefault(sym, {"symbol": sym, "qty": 0.0, "value": 0.0, "cost": 0.0, "day_pl": 0.0,
                                              "day_pct": p["day_pct"], "accounts": []})
                c["qty"] += qty
                c["value"] += val or 0.0
                c["cost"] += cost or 0.0
                c["day_pl"] += p["day_pl"] or 0.0
                c["accounts"].append(no[-4:])
            positions.sort(key=lambda x: -(x["value"] or 0))
            mgmt = "Robinhood-managed" if a.get("management_type") == "managed" else "Self-directed"
            label = (a.get("nickname") or "").strip() or f"{kinds.get(a.get('brokerage_account_type'), a.get('brokerage_account_type', 'Account'))}"
            out_accts.append({
                "last4": no[-4:], "label": label, "kind": kinds.get(a.get("brokerage_account_type"), a.get("brokerage_account_type")),
                "type": a.get("type"), "management": mgmt, "bot": is_bot,
                "total": _num(pf.get("total_value")) or 0.0, "cash": _num(pf.get("cash")) or 0.0,
                "equities": _num(pf.get("equity_value")) or 0.0, "crypto": _num(pf.get("crypto_value")) or 0.0,
                "options": _num(pf.get("options_value")) or 0.0, "positions": positions,
                "day_pl": sum(p["day_pl"] or 0 for p in positions),
                "pl": sum(p["pl"] or 0 for p in positions), "error": str(res[2 * i]) if isinstance(res[2 * i], Exception) else None})
        out_accts.sort(key=lambda x: -x["total"])
        comb = sorted(combined.values(), key=lambda c: -c["value"])
        for c in comb:
            c["pl"] = c["value"] - c["cost"] if c["cost"] else None
            c["plpc"] = c["value"] / c["cost"] - 1 if c["cost"] else None
        tot = lambda k: sum(a[k] for a in out_accts)
        return {"accounts": out_accts, "combined": comb,
                "totals": {"total": tot("total"), "cash": tot("cash"), "equities": tot("equities"), "crypto": tot("crypto"),
                           "options": tot("options"), "day_pl": tot("day_pl"), "pl": tot("pl"),
                           "positions": sum(len(a["positions"]) for a in out_accts)},
                "asof": datetime.now(NY).isoformat(timespec="seconds")}

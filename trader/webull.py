"""Webull, view-only: read balances and positions through Webull's official Cloud MCP server.

Sign in once with `python -m trader webull login` (or double-click "Connect Webull.cmd"). On
Webull's authorization page, tick your account(s) and the read-only capabilities (account and
market data). There's no need to grant trading: this module never places orders.
Tokens are saved to state/webull/webull_oauth.json and refreshed automatically.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import ROOT
from .robinhood.broker import _num, find_list, pick
from .robinhood.mcp_client import OAuthMCP

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")
WEBULL_URL = "https://api.webull.com/mcp"
STATE_DIR = ROOT / "state" / "webull"
NEVER_CALL = ("place", "cancel", "modify", "replace", "submit", "create_order", "preview")  # read-only guard


class WebullMCP(OAuthMCP):
    LOGIN_CMD = "python -m trader webull login"

    def __init__(self, state_dir: Path = STATE_DIR, interactive: bool = False):
        super().__init__(state_dir, interactive=interactive, server_url=WEBULL_URL,
                         token_file="webull_oauth.json", client_name="Paper Trader dashboard (view-only)")

    def call(self, tool, args=None):
        if any(w in tool.lower() for w in NEVER_CALL):
            raise PermissionError(f"Webull integration is view-only; refusing to call {tool}")
        return super().call(tool, args)

    def call_many(self, pairs):
        for tool, _ in pairs:
            if any(w in tool.lower() for w in NEVER_CALL):
                raise PermissionError(f"Webull integration is view-only; refusing to call {tool}")
        return super().call_many(pairs)


def connected(state_dir: Path = STATE_DIR) -> bool:
    return (Path(state_dir) / "webull_oauth.json").exists()


def _find_tool(tools: dict, must: tuple[str, ...], any_of: tuple[str, ...] = ()) -> str | None:
    names = sorted(tools)
    for n in names:
        low = n.lower()
        if all(m in low for m in must) and (not any_of or any(a in low for a in any_of)) \
                and not any(w in low for w in NEVER_CALL):
            return n
    return None


def _acct_param(schema: dict) -> str | None:
    props = (schema or {}).get("properties", {}) or {}
    for k in props:
        if "account" in k.lower():
            return k
    return None


class WebullView:
    def __init__(self, mcp: WebullMCP | None = None):
        self.mcp = mcp or WebullMCP()

    def _tools(self) -> dict:
        tools = self.mcp.tools()
        t_list = _find_tool(tools, ("account",), ("list", "accounts", "get_account_info", "profile"))
        t_bal = _find_tool(tools, ("balance",)) or _find_tool(tools, ("asset",)) or _find_tool(tools, ("account", "summary"))
        t_pos = _find_tool(tools, ("position",)) or _find_tool(tools, ("holding",))
        return {"list": t_list, "balance": t_bal, "positions": t_pos, "all": tools}

    def all_accounts(self) -> list[dict]:
        t = self._tools()
        if not t["list"] and not t["positions"]:
            raise RuntimeError(f"Couldn't find Webull account tools. Available: {sorted(t['all'])[:40]}")
        accts = find_list(self.mcp.call(t["list"]), "accounts", "account_list", "data", "list") if t["list"] else [{}]
        if not accts:
            accts = [{}]
        pairs, ids = [], []
        for a in accts:
            aid = pick(a, "account_id", "accountId", "account_number", "id", "secAccountId")
            ids.append(aid)
            for key in ("balance", "positions"):
                tool = t[key]
                if not tool:
                    continue
                p = _acct_param(t["all"][tool]["input_schema"])
                pairs.append((tool, {p: aid} if (p and aid) else {}))
        res = iter(self.mcp.call_many(pairs)) if pairs else iter(())
        out = []
        for a, aid in zip(accts, ids):
            bal = next(res) if t["balance"] else {}
            pos = next(res) if t["positions"] else []
            if isinstance(bal, Exception):
                bal = {"_error": str(bal)}
            rows = [] if isinstance(pos, Exception) else find_list(pos, "positions", "holdings", "items", "data", "list")
            positions = []
            for r in rows:
                sym = pick(r, "symbol", "ticker", "disSymbol", "instrument_symbol")
                qty = _num(pick(r, "quantity", "qty", "position", "shares", "holding_quantity"))
                if not sym or not qty:
                    continue
                price = _num(pick(r, "last_price", "lastPrice", "market_price", "price", "close"))
                val = _num(pick(r, "market_value", "marketValue", "value")) or (qty * price if price else None)
                avg = _num(pick(r, "cost_price", "costPrice", "average_cost", "avg_cost", "unit_cost", "average_price"))
                cost = _num(pick(r, "cost", "total_cost", "cost_basis")) or (qty * avg if avg else None)
                pl = _num(pick(r, "unrealized_profit_loss", "unrealizedProfitLoss", "unrealized_pl", "pnl")) \
                    or ((val - cost) if (val is not None and cost) else None)
                day_pct = _num(pick(r, "day_change_rate", "changeRatio", "change_ratio", "day_pl_rate"))
                positions.append({"symbol": str(sym).upper(), "qty": qty, "price": price, "value": val,
                                  "avg_cost": avg, "cost": cost, "pl": pl,
                                  "plpc": (pl / cost) if (pl is not None and cost) else None,
                                  "day_pct": day_pct, "day_pl": (val * day_pct / (1 + day_pct)) if (val and day_pct) else None,
                                  "bot": False})
            positions.sort(key=lambda p: -(p["value"] or 0))
            equities = sum(p["value"] or 0 for p in positions)
            cash = _num(pick(bal, "cash_balance", "cashBalance", "total_cash", "cash", "settled_cash", "available_cash")) or 0.0
            total = _num(pick(bal, "total_asset", "totalAsset", "net_liquidation", "netLiquidation", "total_value",
                              "account_value", "total_market_value")) or (equities + cash)
            kind = str(pick(a, "account_type", "accountType", "type", default="") or "").replace("_", " ").title()
            label = pick(a, "nickname", "account_name", "name", default="") or (f"Webull {kind}".strip() or "Webull")
            out.append({"broker": "webull", "last4": str(aid or "")[-4:] or "—", "label": str(label), "kind": kind or "Brokerage",
                        "type": kind.lower() or None, "management": "Self-directed", "bot": False,
                        "total": total, "cash": cash, "equities": equities, "crypto": 0.0, "options": 0.0,
                        "positions": positions, "day_pl": sum(p["day_pl"] or 0 for p in positions),
                        "pl": sum(p["pl"] or 0 for p in positions), "error": bal.get("_error") if isinstance(bal, dict) else None})
        return out


def check(verbose: bool = False) -> None:
    import json
    m = WebullMCP()
    tools = m.tools()
    print(f"Connected to Webull Cloud MCP: {len(tools)} tools")
    for name, t in sorted(tools.items()):
        props = t["input_schema"].get("properties", {})
        print(f"  {name}({', '.join(props)})")
    v = WebullView(m)
    t = v._tools()
    print(f"\nUsing: accounts={t['list']}  balance={t['balance']}  positions={t['positions']}")
    try:
        for a in v.all_accounts():
            print(f"\n== Webull {a['label']} ...{a['last4']}: total ${a['total']:,.2f}, cash ${a['cash']:,.2f}, {len(a['positions'])} positions")
            for p in a["positions"][:15]:
                print(f"   {p['symbol']:6} {p['qty']:>10.4f}  ${(p['value'] or 0):>10,.2f}")
    except Exception as e:
        print("\n!! Couldn't read holdings yet:", e)
    if verbose:
        for key in ("list", "balance", "positions"):
            if t[key]:
                try:
                    print(f"\n-- raw {t[key]}:\n" + json.dumps(m.call(t[key]), indent=1, default=str)[:2500])
                except Exception as e:
                    print(f"\n-- raw {t[key]}: {e}")

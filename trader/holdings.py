"""All your brokerage accounts in one view-only list: Robinhood (every account) + Webull.

Used by the dashboard's "All accounts" tab on both the paper (:8088) and Robinhood (:8089)
dashboards. Nothing here places orders.
"""
from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from .config import ROOT, load_settings

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")
RH_STATE = ROOT / "state" / "robinhood"


def sources() -> dict:
    from . import webull
    return {"robinhood": (RH_STATE / "robinhood_oauth.json").exists(), "webull": webull.connected()}


def _robinhood_accounts() -> list[dict]:
    from .robinhood.broker import RobinhoodBroker
    from .robinhood.mcp_client import RobinhoodMCP
    cfg = ROOT / "config.robinhood.yaml"
    s = load_settings(cfg if cfg.exists() else ROOT / "config.robinhood.example.yaml")
    s.state_dir = RH_STATE
    rb = RobinhoodBroker(s, mcp=RobinhoodMCP(RH_STATE))
    accts = rb.all_accounts()["accounts"]
    for a in accts:
        a["broker"] = "robinhood"
    return accts


def _webull_accounts() -> list[dict]:
    from .webull import WebullView
    accts = WebullView().all_accounts()
    cfg = ROOT / "config.webull.yaml"
    if cfg.exists():  # mark what the Webull bot manages (only when it trades your real account)
        try:
            s = load_settings(cfg)
            if s.webull.environment == "prod":
                st, tb = s.strategy, s.turbo
                bot_syms = set(st.universe) | {st.safe_asset} | ({tb.trade} if tb.enabled else set())
                want = str(s.webull.account_id or "")
                for a in accts:
                    if (not want or a["last4"] == want[-4:]) and (want or len(accts) == 1):
                        a["bot"] = True
                        for p in a["positions"]:
                            p["bot"] = p["symbol"] in bot_syms
        except Exception:
            log.exception("couldn't read config.webull.yaml")
    return accts


def all_holdings() -> dict:
    src, accounts, errors = sources(), [], {}
    for name, fn in (("robinhood", _robinhood_accounts), ("webull", _webull_accounts)):
        if not src[name]:
            continue
        try:
            accounts += fn()
        except Exception as e:  # one broker failing shouldn't hide the other
            log.exception("%s holdings failed", name)
            errors[name] = str(e)
    accounts.sort(key=lambda a: -a["total"])
    combined: dict[str, dict] = {}
    for a in accounts:
        tag = f"{'RH' if a['broker'] == 'robinhood' else 'WB'} …{a['last4']}"
        for p in a["positions"]:
            c = combined.setdefault(p["symbol"], {"symbol": p["symbol"], "qty": 0.0, "value": 0.0, "cost": 0.0,
                                                  "day_pl": 0.0, "day_pct": p.get("day_pct"), "accounts": []})
            c["qty"] += p["qty"]
            c["value"] += p["value"] or 0.0
            c["cost"] += p["cost"] or 0.0
            c["day_pl"] += p["day_pl"] or 0.0
            if c["day_pct"] is None:
                c["day_pct"] = p.get("day_pct")
            c["accounts"].append(tag)
    comb = sorted(combined.values(), key=lambda c: -c["value"])
    for c in comb:
        c["pl"] = c["value"] - c["cost"] if c["cost"] else None
        c["plpc"] = c["value"] / c["cost"] - 1 if c["cost"] else None
    tot = lambda k: sum(a.get(k) or 0 for a in accounts)
    return {"accounts": accounts, "combined": comb, "sources": src, "errors": errors,
            "totals": {"total": tot("total"), "cash": tot("cash"), "equities": tot("equities"), "crypto": tot("crypto"),
                       "options": tot("options"), "day_pl": tot("day_pl"), "pl": tot("pl"),
                       "positions": sum(len(a["positions"]) for a in accounts)},
            "asof": datetime.now(NY).isoformat(timespec="seconds")}

"""Run the dashboard against a fake broker with synthetic data (no Alpaca keys needed).

    DASHBOARD_PASSWORD=demo python tests/demo_dashboard.py
then open http://localhost:8099 (user: matt, password: demo).
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_trader import FakeBroker, synthetic_closes, with_tqqq  # noqa: E402
from trader.config import load_settings  # noqa: E402
from trader.engine import run_once  # noqa: E402
from trader.journal import Journal  # noqa: E402


class DemoBroker(FakeBroker):
    def __init__(self, closes):
        super().__init__(closes)
        self.closes = closes.copy()
        self.closes["SPY"] = closes["SPY"]
        self._pos = {}

    # engine API
    def submit(self, o):
        px = float(self.closes[o.symbol].iloc[-1])
        if o.side == "buy":
            q = o.notional / px
            old = self._pos.get(o.symbol, (0, px))
            self._pos[o.symbol] = (old[0] + q, (old[0] * old[1] + q * px) / (old[0] + q))
        else:
            self._pos.pop(o.symbol, None)
        return super().submit(o)

    def snapshot(self):
        s = super().snapshot()
        s.positions = {k: q * float(self.closes[k].iloc[-1]) * 1.01 for k, (q, _) in self._pos.items()}
        s.cash = s.equity - sum(s.positions.values())
        return s

    # dashboard API
    def account(self):
        mv = sum(p["market_value"] for p in self.positions_detail())
        cash = 100_000 - sum(q * c for q, c in self._pos.values())
        return {"equity": mv + cash, "last_equity": 100_000, "cash": cash, "buying_power": cash * 2,
                "status": "ACTIVE", "account_number": "PA-DEMO"}

    def positions_detail(self):
        out = []
        for k, (q, cost) in self._pos.items():
            px = float(self.closes[k].iloc[-1]) * 1.01
            out.append({"symbol": k, "qty": q, "avg_entry": cost, "price": px, "market_value": q * px,
                        "cost_basis": q * cost, "unrealized_pl": q * (px - cost), "unrealized_plpc": px / cost - 1,
                        "intraday_pl": q * px * 0.004, "change_today": 0.004})
        return out

    def recent_orders(self, limit=50):
        now = datetime.now(timezone.utc)
        return [{"id": str(i), "submitted_at": (now - timedelta(minutes=5 * i)).isoformat(),
                 "filled_at": now.isoformat(), "symbol": o.symbol, "side": o.side, "notional": o.notional,
                 "qty": None, "filled_qty": o.notional / float(self.closes[o.symbol].iloc[-1]),
                 "filled_avg_price": float(self.closes[o.symbol].iloc[-1]), "status": "filled"}
                for i, o in enumerate(self.submitted)]

    def portfolio_history(self, period="1M", timeframe="1D"):
        n = {"1D": 78, "1W": 35, "1M": 22, "3M": 63, "1A": 252, "all": 300}[period]
        step = 300 if period == "1D" else 3600 if period == "1W" else 86400
        rng = np.random.default_rng(4)
        eq = 100_000 * np.exp(np.cumsum(0.0004 + 0.006 * rng.standard_normal(n)))
        t0 = int(datetime.now(timezone.utc).timestamp()) - n * step
        return [(t0 + i * step, float(e)) for i, e in enumerate(eq)]

    def clock(self):
        now = datetime.now(timezone.utc)
        return {"is_open": True, "next_open": (now + timedelta(hours=18)).isoformat(),
                "next_close": (now + timedelta(hours=3)).isoformat(), "timestamp": now.isoformat()}

    def flatten(self):
        self._pos.clear()

    def all_accounts(self):
        """Made-up accounts for previewing the All accounts tab."""
        import random
        rnd = random.Random(3)
        def acct(last4, label, kind, mgmt, bot, cash, syms):
            pos = []
            for sym in syms:
                qty, avg = rnd.uniform(1, 40), rnd.uniform(20, 400)
                px = avg * rnd.uniform(.7, 1.5); prev = px / (1 + rnd.uniform(-.03, .03))
                pos.append({"symbol": sym, "qty": qty, "price": px, "value": qty * px, "avg_cost": avg, "cost": qty * avg,
                            "pl": qty * (px - avg), "plpc": px / avg - 1, "day_pct": px / prev - 1, "day_pl": qty * (px - prev),
                            "bot": bot and sym in ("SPY", "BIL", "QQQ")})
            pos.sort(key=lambda p: -p["value"]); eq = sum(p["value"] for p in pos)
            return {"last4": last4, "label": label, "kind": kind, "type": "cash", "management": mgmt, "bot": bot,
                    "total": eq + cash, "cash": cash, "equities": eq, "crypto": 0.0, "options": 0.0, "positions": pos,
                    "day_pl": sum(p["day_pl"] for p in pos), "pl": sum(p["pl"] for p in pos), "error": None}
        A = [acct("1111", "Individual", "Individual", "Self-directed", False, -8000, ["AAPL", "MSFT", "NVDA", "AMZN", "TSLA", "GOOGL"]),
             acct("2222", "Roth IRA", "Roth IRA", "Self-directed", False, 300, ["VTI", "VXUS", "AAPL", "SCHD"]),
             acct("3333", "Roth IRA", "Roth IRA", "Robinhood-managed", False, 90, ["VOO", "QQQ", "BND", "VEA", "VWO"]),
             acct("4444", "MCP", "Individual", "Self-directed", True, 768, ["QQQ", "NKE"])]
        comb = {}
        for a in A:
            for p in a["positions"]:
                c = comb.setdefault(p["symbol"], {"symbol": p["symbol"], "qty": 0, "value": 0, "cost": 0, "day_pl": 0, "day_pct": p["day_pct"], "accounts": []})
                c["qty"] += p["qty"]; c["value"] += p["value"]; c["cost"] += p["cost"]; c["day_pl"] += p["day_pl"]; c["accounts"].append(a["last4"])
        comb = sorted(comb.values(), key=lambda c: -c["value"])
        for c in comb:
            c["pl"] = c["value"] - c["cost"]; c["plpc"] = c["value"] / c["cost"] - 1
        t = lambda k: sum(a[k] for a in A)
        return {"accounts": sorted(A, key=lambda a: -a["total"]), "combined": comb,
                "totals": {"total": t("total"), "cash": t("cash"), "equities": t("equities"), "crypto": 0, "options": 0,
                           "day_pl": t("day_pl"), "pl": t("pl"), "positions": sum(len(a["positions"]) for a in A)},
                "asof": datetime.now(timezone.utc).isoformat()}


def main():
    tmp = Path(tempfile.mkdtemp())
    cfg = tmp / "config.yaml"
    cfg.write_text((Path(__file__).resolve().parent.parent / "config.example.yaml").read_text()
                   .replace("  enabled: false", "  enabled: true"))
    os.environ["TRADER_STATE_DIR"] = str(tmp / "state")
    os.environ.setdefault("DASHBOARD_PASSWORD", "demo")

    today = pd.Timestamp.now().normalize()
    closes = synthetic_closes(days=3000, seed=11, end=today - pd.offsets.BDay(1),
                              trends={"QQQ": 0.0009, "GLD": 0.0007, "SPY": 0.0006, "TLT": -0.0002})
    closes = with_tqqq(closes)
    broker = DemoBroker(closes)
    s = load_settings(cfg)
    j = Journal(s.state_dir)
    run_once(s, broker, j, today=today - pd.Timedelta(days=40))
    run_once(s, broker, j, today=today - pd.Timedelta(days=6))
    j.log_run("config", 100_400, False, None, ["Settings changed from dashboard:", "strategy.rebalance: monthly → weekly"])

    import uvicorn
    from trader.dashboard.app import create_app
    uvicorn.run(create_app(str(cfg), broker=broker), host="127.0.0.1", port=int(os.environ.get("PORT", 8099)),
                log_level="warning")


if __name__ == "__main__":
    main()

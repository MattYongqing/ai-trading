"""Backtest the LIVE swing engine (trader/swing) on 2016-2026: same code path as the paper bot.

    python research/swing_replay.py [research/swing_data_ocv.pkl] [key=value ...]
e.g.  python research/swing_replay.py research/swing_data_ocv.pkl trail_pct=0.2 max_positions=8
"""
from __future__ import annotations

import os
import pickle
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from trader.swing.config import SwingConfig, validate  # noqa: E402
from trader.swing.engine import replay  # noqa: E402
from trader.swing.signals import member_mask  # noqa: E402

START = "2016-11-01"


def load(path):
    d = pickle.load(open(path, "rb"))
    P = d["panel"]
    O, C, V = (P[k].sort_index() for k in ("open", "close", "volume"))
    keep = C.index.dayofweek < 5
    O, C, V = O[keep], C[keep].ffill(limit=3), V[keep]
    spy = C["SPY"]
    st = [c for c in C.columns if c != "SPY"]
    return O[st], C[st], V[st], member_mask(d["members"], C.index, st), spy


def summarize(eq: pd.Series, trades: list[dict], spy: pd.Series) -> dict:
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    r = eq.pct_change().dropna()
    t = pd.DataFrame(trades)
    s = spy.reindex(eq.index)
    out = {"per year": (eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1, "worst drop": (eq / eq.cummax() - 1).min(),
           "sharpe": r.mean() / r.std() * 252 ** .5, "SPY per year": (s.iloc[-1] / s.iloc[0]) ** (1 / yrs) - 1}
    if len(t):
        out.update({"trades/yr": len(t) / yrs, "win %": (t.ret > 0).mean(), "avg win": t.ret[t.ret > 0].mean(),
                    "avg loss": t.ret[t.ret <= 0].mean(), "avg days": t.days.mean()})
    return out


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 and "=" not in sys.argv[1] else "research/swing_data_ocv.pkl"
    cfg = SwingConfig()
    for kv in [a for a in sys.argv[1:] if "=" in a]:
        k, v = kv.split("=", 1)
        cur = getattr(cfg, k)
        setattr(cfg, k, type(cur)(v) if not isinstance(cur, bool) else v.lower() in ("1", "true", "yes"))
    validate(cfg)
    O, C, V, M, spy = load(path)
    eq, trades = replay(O, C, V, M, spy, cfg, START)
    res = summarize(eq, trades, spy)
    for k, v in res.items():
        print(f"{k:14} {v:.1%}" if k not in ("sharpe", "trades/yr", "avg days") else f"{k:14} {v:.2f}")
    y = eq.resample("YE").last()
    print("years:", " ".join(f"{d.year}:{v:+.0%}" for d, v in zip(y.index, y.pct_change().fillna(y.iloc[0] / eq.iloc[0] - 1))))

"""Research: faster exits for the Turbo (TQQQ) sleeve, tested on 1995-2026 with the bot's own engine.

    python research/turbo_exit.py [config.yaml]     (needs research/longtest.pkl: run longtest.py first)

Each variant only changes WHEN the turbo sleeve is invested; vol targeting and everything else stay
as configured. The core rotation is untouched.
"""
from __future__ import annotations

import os
import pickle
import sys

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

import trader.backtest as bt  # noqa: E402
from research.longtest import build  # noqa: E402
from trader.backtest import _stats, run_backtest  # noqa: E402
from trader.config import load_settings, parse_raw, to_dict  # noqa: E402

ORIG = bt.turbo_fraction


def make(sma=200, fast_sma=None, dd=None, dd_win=63, vol_window=None):
    def tf(closes, t):
        sig = closes[t.signal]
        base_sma = sig.rolling(sma, min_periods=sma).mean()
        ok = sig > base_sma
        if fast_sma:
            ok &= sig > sig.rolling(fast_sma, min_periods=fast_sma).mean()
        if dd:
            ok &= sig >= (1 - dd) * sig.rolling(dd_win, min_periods=1).max()
        vw = vol_window or t.vol_window
        vol = closes[t.trade].pct_change().rolling(vw, min_periods=vw).std() * np.sqrt(252)
        frac = ok.astype(float) * (t.vol_target / vol).clip(upper=1.0)
        warm = sig.rolling(200, min_periods=200).mean().notna() & vol.notna()
        return frac.where(warm)
    return tf


VARIANTS = {
    "Now: QQQ > 200-day": make(),
    "QQQ > 100-day": make(sma=100),
    "QQQ > 50-day": make(sma=50),
    "200-day AND 50-day": make(fast_sma=50),
    "200-day AND <10% off 3-mo high": make(dd=0.10, dd_win=63),
    "200-day AND <15% off 6-mo high": make(dd=0.15, dd_win=126),
    "200-day, faster vol (10d)": make(vol_window=10),
}
EPISODES = [("2000-02", "2000-03-24", "2002-10-09"), ("2008", "2007-10-09", "2009-03-09"),
            ("2015-16", "2015-03-01", "2016-11-04"), ("2018 Q4", "2018-09-20", "2018-12-24"),
            ("2020 Covid", "2020-02-19", "2020-03-23"), ("2022", "2021-11-19", "2022-10-12"),
            ("2025 tariff", "2025-02-19", "2025-04-08"), ("2026 now", "2026-10-06", "2026-11-27")]


def worst(e, a, b):
    x = e[(e.index >= a) & (e.index <= b)]
    return (x / x.cummax() - 1).min()


def main(cfg_path):
    s = load_settings(cfg_path) if cfg_path else load_settings()
    cfg = {k: v for k, v in to_dict(s).items() if k not in ("broker", "state_dir", "dry_run", "robinhood", "webull")}
    cfg["turbo"] = {**cfg["turbo"], "enabled": True}
    d = build(pickle.load(open(os.path.join(HERE, "longtest.pkl"), "rb")))
    rows = []
    for name, fn in VARIANTS.items():
        bt.turbo_fraction = fn
        r = run_backtest(d, parse_raw(cfg), cost_bps=5.0)
        e = r.equity
        st, st16 = _stats(e), _stats(e[e.index >= "2016-01-01"])
        tq = r.weights[s.turbo.trade] > 0.01
        switches = int((tq != tq.shift()).sum()) / max((e.index[-1] - e.index[0]).days / 365.25, 1)
        row = {"variant": name, "per year": st["cagr"], "since 2016": st16["cagr"], "worst": st["max_drawdown"],
               "sharpe": st["sharpe"], "in/out per yr": switches}
        row.update({ep: worst(e, a, b) for ep, a, b in EPISODES})
        rows.append(row)
        print(f"done: {name}", flush=True)
    bt.turbo_fraction = ORIG
    df = pd.DataFrame(rows).set_index("variant")
    pd.set_option("display.width", 250)
    print("\nWhole period 1995-2026:")
    print(df[["per year", "since 2016", "worst", "sharpe", "in/out per yr"]].to_string(
        formatters={"per year": "{:.1%}".format, "since 2016": "{:.1%}".format, "worst": "{:.1%}".format,
                    "sharpe": "{:.2f}".format, "in/out per yr": "{:.1f}".format}))
    print("\nWorst drop inside each sell-off:")
    eps = [e[0] for e in EPISODES]
    print(df[eps].to_string(formatters={k: "{:.0%}".format for k in eps}))
    df.to_csv(os.path.join(HERE, "turbo_exit.csv"))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)

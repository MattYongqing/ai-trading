"""Research: crypto strategies alone and as a small sleeve next to Core + Turbo.

Run: python research/fetch_yahoo.py (with BTC-USD, ETH-USD) then python research/crypto.py
Costs: 30 bps per trade (Alpaca crypto taker fee 0.25% at small volume, plus spread).
Crypto trades 24/7; this samples weekday closes, the same days the bot runs.
"""
from __future__ import annotations

import os
import sys
import warnings

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(__file__))
from bold import backtest, build, hold, load, rotation, sma, stats, trend_lev, vol_target_lev, window  # noqa: E402

COST = 30.0
warnings.simplefilter("ignore", FutureWarning)


def momentum_pick(d, syms, lookback=63, n=200):
    """Hold whichever coin has the stronger 3-month return, if it's above its 200-day average."""
    px = d[syms]
    mom = px / px.shift(lookback) - 1
    ok = px > sma(px, n)
    sc = mom.where(ok)
    best = sc.idxmax(axis=1)
    w = pd.DataFrame(0.0, index=d.index, columns=syms)
    for s in syms:
        w.loc[best == s, s] = 1.0
    return w.where(mom.notna().all(axis=1) & sma(px, n).notna().all(axis=1))


def blend_multi(parts: list[tuple[pd.Series, float]]) -> pd.Series:
    """Monthly-rebalanced mix of equity curves [(curve, weight), ...]."""
    curves = [c for c, _ in parts]
    idx = curves[0].dropna().index
    for c in curves[1:]:
        idx = idx.intersection(c.dropna().index)
    R = np.column_stack([c.reindex(idx).pct_change().fillna(0).to_numpy() for c in curves])
    tw = np.array([wt for _, wt in parts])
    v, out, month = tw.copy(), [], None
    for t, r in zip(idx, R):
        v = v * (1 + r)
        tot = v.sum()
        if month is not None and t.month != month:
            v = tot * tw
        month = t.month
        out.append(tot)
    return pd.Series(out, index=idx)


def main(path):
    px, rf = load(path)
    d = build(px, rf)
    for s in ("BTC-USD", "ETH-USD"):
        d[s.split("-")[0]] = px[s]
    # keep stock-market trading days only (the bot's schedule); crypto moves on holidays roll into the next day
    d = d[d["SPY"].notna()]

    S = {
        "BTC buy & hold": backtest(hold(d, "BTC"), d, cost_bps=COST),
        "ETH buy & hold": backtest(hold(d, "ETH"), d, cost_bps=COST),
        "C1 BTC when > 200d": backtest(trend_lev(d, "BTC", "BTC"), d, cost_bps=COST),
        "C1b BTC when > 100d": backtest(trend_lev(d, "BTC", "BTC", 100), d, cost_bps=COST),
        "C2 BTC >200d, vol 40%": backtest(vol_target_lev(d, "BTC", "BTC", 0.40), d, cost_bps=COST),
        "C3 BTC >200d, vol 60%": backtest(vol_target_lev(d, "BTC", "BTC", 0.60), d, cost_bps=COST),
        "C4 BTC/ETH stronger >200d": backtest(momentum_pick(d, ["BTC", "ETH"]), d, cost_bps=COST),
    }
    rot = backtest(rotation(d, ["SPY", "QQQ", "IWM", "EFA", "EEM", "VNQ", "TLT", "IEF", "GLD", "DBC"],
                            top=3, lookbacks=(21, 63, 126)), d)
    turbo = backtest(vol_target_lev(d, "QQQ", "TQQQ", 0.30), d)
    ct = blend_multi([(rot, 0.5), (turbo, 0.5)])
    S["Core + Turbo 50% (live now)"] = ct
    for pct in (0.10, 0.20):
        S[f"CT + {int(pct*100)}% crypto (C2)"] = blend_multi([(rot, 0.5 * (1 - pct)), (turbo, 0.5 * (1 - pct)), (S["C2 BTC >200d, vol 40%"], pct)])
        S[f"CT + {int(pct*100)}% BTC buy&hold"] = blend_multi([(rot, 0.5 * (1 - pct)), (turbo, 0.5 * (1 - pct)), (S["BTC buy & hold"], pct)])
    S["SPY buy & hold"] = backtest(hold(d, "SPY"), d)

    for title, start in [("Since mid-2015 (Bitcoin era)", "2015-07-01"), ("Since 2018 (after the 2017 bubble)", "2018-01-01"),
                         ("Since 2021", "2021-01-01")]:
        print(f"\n=== {title}")
        print(f"{'strategy':32}{'CAGR':>8}{'Sharpe':>7}{'MaxDD':>8}{'WorstYr':>8}{'Underwtr':>9}")
        for k, e in S.items():
            e2 = e[e.index >= start].dropna()
            if len(e2) < 50:
                continue
            e2 = e2 / e2.iloc[0]
            st = stats(e2)
            print(f"{k:32}{st['cagr']:>+8.1%}{st['sharpe']:>7.2f}{st['maxdd']:>8.0%}{st['worst_year']:>+8.0%}{st['underwater_yrs']:>8.1f}y")

    W = [("2018 crypto crash", "2018-01-02", "2018-12-14"), ("COVID", "2020-02-19", "2020-03-23"),
         ("2022 (crypto+stocks)", "2022-01-03", "2022-12-30"), ("2024", "2024-01-02", "2024-12-31"), ("2025→", "2025-01-02", "2026-11-27")]
    print("\n=== Windows (total return)")
    print(f"{'strategy':32}" + "".join(f"{w[0][:16]:>17}" for w in W))
    for k, e in S.items():
        print(f"{k:32}" + "".join(f"{window(e, a, b):>+17.0%}" if not np.isnan(window(e, a, b)) else f"{'n/a':>17}" for _, a, b in W))

    yr = pd.DataFrame({"BTC": S["BTC buy & hold"], "C2 BTC vt40": S["C2 BTC >200d, vol 40%"],
                       "CT": ct, "CT+10% C2": S["CT + 10% crypto (C2)"]}).resample("YE").last().pct_change()
    print("\nYear by year:")
    print((yr[yr.index.year >= 2016] * 100).round(0).to_string())
    corr = pd.DataFrame({"BTC": S["BTC buy & hold"], "C2": S["C2 BTC >200d, vol 40%"], "CT": ct}).resample("ME").last().pct_change().corr()
    print("\nMonthly return correlation:\n", corr.round(2).to_string())


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "yahoo.pkl"))

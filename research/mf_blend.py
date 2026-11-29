"""Research: add a managed-futures slice (trend-following across futures) to the bot, 2010-2026.

    python research/mf_blend.py [config.yaml]   (needs research/longtest.pkl and research/mf_data.pkl)
MF = AQR Managed Futures fund (AQMIX, after fees) until DBMF launched in May 2019, then DBMF (the ETF you'd buy).
Blends are rebalanced monthly.
"""
from __future__ import annotations

import os
import pickle
import sys

import pandas as pd
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from research.bold import splice  # noqa: E402
from research.longtest import build  # noqa: E402
from trader.backtest import _stats, run_backtest  # noqa: E402
from trader.config import parse_raw  # noqa: E402


def blend(a: pd.Series, b: pd.Series, wb: float) -> pd.Series:
    ra, rb = a.pct_change().fillna(0), b.pct_change().fillna(0)
    va, vb, out, m = 1 - wb, wb, [], None
    for t, x, y in zip(ra.index, ra.values, rb.values):
        va *= 1 + x; vb *= 1 + y
        tot = va + vb
        if m is not None and t.month != m:
            va, vb = tot * (1 - wb), tot * wb
        m = t.month
        out.append(tot)
    return pd.Series(out, index=ra.index)


def worst(e, a, b):
    x = e[(e.index >= a) & (e.index <= b)]
    return (x / x.cummax() - 1).min()


def ret(e, a, b):
    x = e[(e.index >= a) & (e.index <= b)]
    return x.iloc[-1] / x.iloc[0] - 1


def main(cfg_path):
    cfg = yaml.safe_load(open(cfg_path)) if cfg_path else {}
    for k in ("broker", "state_dir", "dry_run"):
        cfg.pop(k, None)
    d = build(pickle.load(open(os.path.join(HERE, "longtest.pkl"), "rb")))
    bot = run_backtest(d, parse_raw(cfg)).equity
    mf_raw = pickle.load(open(os.path.join(HERE, "mf_data.pkl"), "rb"))
    mf = splice(mf_raw["AQMIX"], mf_raw["DBMF"]).dropna()
    idx = bot.index.intersection(mf.index)
    idx = idx[idx >= "2010-02-01"]
    b, m = bot.reindex(idx), mf.reindex(idx).ffill()
    spy = d["SPY"].reindex(idx)
    print(f"{idx[0].date()} to {idx[-1].date()}. Daily correlation: bot vs MF {b.pct_change().corr(m.pct_change()):.2f}, "
          f"SPY vs MF {spy.pct_change().corr(m.pct_change()):.2f}\n")
    rows = {"Bot only": b, "Managed futures only": m, "Hold SPY": spy}
    for w in (0.10, 0.15, 0.20, 0.30):
        rows[f"Bot {100 - int(w * 100)}% + MF {int(w * 100)}%"] = blend(b, m, w)
    hdr = f"{'':22}{'per year':>9}{'worst':>8}{'sharpe':>7}{'2022':>7}{'2015-16':>9}{'2020 crash':>11}{'2026 now':>9}{'2018 Q4':>9}"
    print(hdr)
    for k, e in rows.items():
        st = _stats(e / e.iloc[0])
        print(f"{k:22}{st['cagr']:>9.1%}{st['max_drawdown']:>8.1%}{st['sharpe']:>7.2f}{ret(e, '2022-01-01', '2022-12-31'):>7.0%}"
              f"{worst(e, '2015-03-01', '2016-11-04'):>9.0%}{worst(e, '2020-02-19', '2020-03-23'):>11.0%}"
              f"{worst(e, '2026-10-06', '2026-11-27'):>9.0%}{worst(e, '2018-09-20', '2018-12-24'):>9.0%}")
    for sym in ("ASFYX", "KMLM"):   # robustness: other managed-futures funds over their own history
        x = mf_raw[sym].dropna()
        j = b.index.intersection(x.index)
        e1, e2 = b.reindex(j), blend(b.reindex(j), x.reindex(j), 0.15)
        s1, s2 = _stats(e1 / e1.iloc[0]), _stats(e2 / e2.iloc[0])
        print(f"\nCheck with {sym} ({j[0].date()}+): bot {s1['cagr']:.1%}/{s1['max_drawdown']:.1%}/{s1['sharpe']:.2f}  ->  "
              f"with 15% {sym} {s2['cagr']:.1%}/{s2['max_drawdown']:.1%}/{s2['sharpe']:.2f}  (per year/worst/sharpe)")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)

"""Research: split the account into 4 parts that rebalance on different days of the month.

    python research/tranche_test.py [config.yaml]   (needs research/longtest.pkl)
Same strategy and settings; only the rebalance day differs (trading day 1, 6, 11, 16 of each month).
The split account = the 4 parts held side by side (no moving money between them).
"""
from __future__ import annotations

import os
import pickle
import sys

import pandas as pd
import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from research.longtest import build  # noqa: E402
from trader.backtest import _stats, run_backtest  # noqa: E402
from trader.config import parse_raw  # noqa: E402


def main(cfg_path):
    cfg = yaml.safe_load(open(cfg_path)) if cfg_path else {}
    for k in ("broker", "state_dir", "dry_run"):
        cfg.pop(k, None)
    s = parse_raw(cfg)
    d = build(pickle.load(open(os.path.join(HERE, "longtest.pkl"), "rb")))
    offs = [0, 5, 10, 15]
    curves = {}
    for o in offs:
        e = run_backtest(d, s, rebalance_offset=o).equity
        curves[f"day {o + 1}"] = e / e.iloc[0]
    df = pd.DataFrame(curves).dropna()
    df["split (4 parts)"] = df[[f"day {o + 1}" for o in offs]].mean(axis=1)
    print(f"Settings: {s.strategy.rebalance}, turbo {'on ' + str(int(s.turbo.allocation*100)) + '%' if s.turbo.enabled else 'off'}; "
          f"{df.index[0].date()} to {df.index[-1].date()}\n")
    print(f"{'':18}{'per year':>9}{'worst drop':>12}{'sharpe':>8}{'since 2016':>12}")
    for c in df.columns:
        st, s16 = _stats(df[c]), _stats(df[c][df.index >= "2016-01-01"])
        print(f"{c:18}{st['cagr']:>9.1%}{st['max_drawdown']:>12.1%}{st['sharpe']:>8.2f}{s16['cagr']:>12.1%}")
    yr = df.resample("YE").last().pct_change().dropna()
    singles = yr[[f"day {o + 1}" for o in offs]]
    spread = singles.max(axis=1) - singles.min(axis=1)
    print("\nTiming luck: how far apart the 4 single-day versions ended up each year")
    print(f"  average gap {spread.mean():.1%}, biggest {spread.max():.1%} ({spread.idxmax().year})")
    for y in spread.sort_values(ascending=False).index[:6]:
        print(f"  {y.year}: best {singles.loc[y].max():+.1%}, worst {singles.loc[y].min():+.1%}, split account {yr.loc[y, 'split (4 parts)']:+.1%}")
    worst_single_year = singles.min(axis=1)
    print(f"\nWorst calendar year: single day-1 {yr['day 1'].min():+.1%}, unluckiest single version {worst_single_year.min():+.1%}, "
          f"split {yr['split (4 parts)'].min():+.1%}")
    df.to_csv(os.path.join(HERE, "tranche_curves.csv"))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)

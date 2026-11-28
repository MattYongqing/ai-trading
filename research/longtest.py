"""Long backtest (from ~1995) of the LIVE strategy, using the bot's own backtest engine.

    python research/longtest.py [config.yaml]

Most of the strategy's ETFs only exist since 2001-2007, so earlier years use stand-ins
(index funds / indexes from Yahoo), switching to the real ETF from its first day:

  SPY  <- VFINX (Vanguard 500)            QQQ  <- ^NDX (Nasdaq-100, price only)
  IWM  <- NAESX (Vanguard small cap)      EFA  <- PRITX (T. Rowe Price Intl Stock)
  EEM  <- VEIEX (Vanguard EM, 1994)       VNQ  <- FRESX (Fidelity Real Estate)
  TLT  <- VUSTX (Vanguard long Treasury)  IEF  <- VFITX (Vanguard interm. Treasury)
  DBC  <- ^SPGSCI (S&P GSCI commodities)  BIL  <- 3-month T-bill rate (^IRX)
  GLD  <- gold futures GC=F (2000-08); before that FSAGX (gold MINERS fund; rough, more volatile)
  TQQQ <- simulated 3x daily Nasdaq-100 minus borrowing cost and 0.95% fee (real TQQQ from 2010)

Writes research/longtest.pkl (data) and prints yearly and crisis results.
"""
from __future__ import annotations

import os
import pickle
import sys
import time

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from research.bold import leveraged, splice  # noqa: E402
from research.fetch_yahoo import fetch  # noqa: E402
from trader.backtest import run_backtest  # noqa: E402
from trader.config import load_settings, parse_raw, to_dict  # noqa: E402

PROXY = {"SPY": ["VFINX"], "QQQ": ["^NDX"], "IWM": ["NAESX"], "EFA": ["PRITX"], "EEM": ["VEIEX"],
         "VNQ": ["FRESX"], "TLT": ["VUSTX"], "IEF": ["VFITX"], "DBC": ["^SPGSCI"], "GLD": ["FSAGX", "GC=F"]}
EXTRA = ["^IRX", "BIL", "TQQQ"]
CACHE = os.path.join(HERE, "longtest.pkl")


def get_data() -> dict:
    if os.path.exists(CACHE) and time.time() - os.path.getmtime(CACHE) < 86400:
        return pickle.load(open(CACHE, "rb"))
    syms = sorted({x for v in PROXY.values() for x in v} | set(PROXY) | set(EXTRA))
    raw = {}
    for s in syms:
        for attempt in range(3):
            try:
                raw[s] = fetch(s)
                break
            except Exception as e:  # Yahoo hiccup: retry, then give up on this symbol
                if attempt == 2:
                    print(f"  {s}: download failed ({e})")
                time.sleep(1.5)
        time.sleep(0.4)
    pickle.dump(raw, open(CACHE, "wb"))
    return raw


def build(raw: dict) -> pd.DataFrame:
    px = pd.DataFrame(raw).sort_index()
    px = px[px.index.dayofweek < 5]
    days = px["VFINX"].dropna().index          # US trading days
    px = px.reindex(days).ffill(limit=5)       # fill brief holes (holidays differ for futures/indexes)
    rf = (px["^IRX"].ffill() / 100 / 252).fillna(0.0)
    d = pd.DataFrame(index=days)
    for etf, chain in PROXY.items():
        s = px[chain[0]]
        for nxt in chain[1:] + [etf]:
            s = splice(s, px.get(nxt))
        d[etf] = s
    d["BIL"] = splice((1 + rf).cumprod(), px.get("BIL"))
    d["TQQQ"] = splice(leveraged(d["QQQ"], rf, 3), px.get("TQQQ"))
    return d


def yearly(eq: pd.Series) -> pd.Series:
    y = eq.resample("YE").last()
    first = eq.iloc[0]
    return pd.concat([pd.Series([first], index=[eq.index[0]]), y]).pct_change().dropna()


def window(eq, a, b):
    e = eq[(eq.index >= a) & (eq.index <= b)]
    return e.iloc[-1] / e.iloc[0] - 1 if len(e) > 1 else np.nan


def dd_window(eq, a, b):
    e = eq[(eq.index >= a) & (eq.index <= b)]
    return (e / e.cummax() - 1).min() if len(e) > 1 else np.nan


def main(cfg_path: str | None):
    s = load_settings(cfg_path) if cfg_path else load_settings()
    raw = get_data()
    d = build(raw)
    first = d.dropna().index[0]
    print(f"Data: all stand-ins available from {first.date()} (test starts after the 200-day warm-up)\n")

    cfg = to_dict(s)
    core_cfg = {**cfg, "turbo": {**cfg["turbo"], "enabled": False}}
    for k in ("broker", "state_dir", "dry_run", "robinhood", "webull"):
        core_cfg.pop(k, None)
    runs = {}
    live_cfg = {k: v for k, v in cfg.items() if k not in ("broker", "state_dir", "dry_run", "robinhood", "webull")}
    runs["Core + Turbo (live)" if s.turbo.enabled else "Core (live)"] = run_backtest(d, parse_raw(live_cfg), cost_bps=5.0)
    if s.turbo.enabled:
        runs["Core only"] = run_backtest(d, parse_raw(core_cfg), cost_bps=5.0)
    start = list(runs.values())[0].equity.index[0]
    bench = {}
    for sym in ("SPY", "QQQ", "TQQQ"):
        e = d[sym][d.index >= start].dropna()
        bench[f"Hold {sym}"] = e / e.iloc[0]
    from trader.backtest import _stats
    curves = {k: r.equity / r.equity.iloc[0] for k, r in runs.items()} | bench

    print(f"Settings: {s.strategy.rebalance}, top {s.strategy.top_n}, "
          f"turbo {'on ' + str(int(s.turbo.allocation * 100)) + '%' if s.turbo.enabled else 'off'}\n")
    print(f"{'':22} {'$1 grew to':>11} {'per year':>9} {'worst drop':>11} {'Sharpe':>7}")
    for k, e in curves.items():
        st = _stats(e)
        print(f"{k:22} {e.iloc[-1]:>10.1f}x {st['cagr']:>9.1%} {st['max_drawdown']:>11.1%} {st['sharpe']:>7.2f}")

    periods = [("1995-99 boom", "1995-01-01", "1999-12-31"), ("2000-02 dot-com crash", "2000-03-24", "2002-10-09"),
               ("2003-07 recovery", "2002-10-10", "2007-10-09"), ("2007-09 financial crisis", "2007-10-09", "2009-03-09"),
               ("2009-19 bull market", "2009-03-10", "2019-12-31"), ("2020 Covid crash", "2020-02-19", "2020-03-23"),
               ("2022 bear market", "2022-01-03", "2022-10-12"), ("2023-now", "2023-01-01", "2030-01-01")]
    names = list(curves)
    print("\nReturn over each period (and worst drop inside it):")
    print(f"{'':26}" + "".join(f"{n[:16]:>18}" for n in names))
    for label, a, b in periods:
        row = "".join(f"{window(curves[n], a, b):>9.0%} ({dd_window(curves[n], a, b):>5.0%})" for n in names)
        print(f"{label:26}{row}")

    print("\nCalendar years:")
    ys = pd.DataFrame({n: yearly(curves[n]) for n in names})
    print(f"{'':6}" + "".join(f"{n[:16]:>18}" for n in names))
    for t, r in ys.iterrows():
        print(f"{t.year:<6}" + "".join(f"{v:>18.0%}" for v in r.values))
    worse = (ys.iloc[:, 0] < 0).sum()
    print(f"\nLosing years for '{names[0]}': {worse} of {len(ys)}")
    out = os.path.join(HERE, "longtest_curves.csv")
    pd.DataFrame(curves).to_csv(out)
    print("curves saved to", out)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)

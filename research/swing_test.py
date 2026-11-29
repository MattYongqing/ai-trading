"""Research: swing-trading individual S&P 500 stocks, 2016-2026, as a real account would.

    python research/swing_test.py DATA.pkl [IRX_SOURCE.pkl]

DATA.pkl: {"panel": {"high","low","close","volume": DataFrame}, "members": ticker/start_date/end_date}
(made by the fetch script: Alpaca daily bars, split/dividend adjusted, for every stock that was in the
S&P 500 at any time since 2016). Only stocks that were in the index ON THAT DAY can be bought, which
removes most survivorship bias. Remaining bias: stocks Alpaca has no data for (some delisted ones).

Account rules: up to MAX_POS stocks at once, each 1/MAX_POS of equity at entry; unused cash earns the
3-month T-bill rate; COST per side for spread + slippage. Signals use the day's close; "same close"
assumes the 3:45 pm run gets about that price, "next close" waits one day (pessimistic).
Earnings dates are NOT filtered in this test (no historical earnings calendar).
"""
from __future__ import annotations

import os
import pickle
import sys

import numpy as np
import pandas as pd

MAX_POS = 10
COST = 0.001          # 0.10% per side
START = "2016-11-01"  # Alpaca history starts 2016-01; this is after the 200-day warm-up


def rsi(px: pd.DataFrame, n=2) -> pd.DataFrame:
    ch = px.diff()
    up = ch.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-ch.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def member_mask(members: pd.DataFrame, idx: pd.DatetimeIndex, cols) -> pd.DataFrame:
    m = pd.DataFrame(False, index=idx, columns=cols)
    for r in members.itertuples():
        if r.ticker not in m.columns:
            continue
        a = r.start_date
        b = r.end_date if pd.notna(r.end_date) else idx[-1] + pd.Timedelta(days=1)
        m.loc[(idx >= a) & (idx < b), r.ticker] = True
    return m


def simulate(C, entry_sig, rank, exit_fn, rf, lag=0, max_hold=None, stop=None, trail=None):
    """Day-by-day account. entry_sig/rank: DataFrames; exit_fn(t, sym, pos) -> bool (uses close of day t)."""
    dates = C.index[C.index >= START]
    cash, pos, eq_hist, trades = 1.0, {}, [], []
    pending = []                      # (sym) entries to fill next close when lag=1
    Cv = C
    for t in dates:
        px = Cv.loc[t]
        # mark to market + interest on cash
        cash *= 1 + rf.get(t, 0.0)
        for s, p in pos.items():
            if pd.notna(px.get(s)):
                p["last"] = px[s]
                p["peak"] = max(p["peak"], px[s])
                p["days"] += 1
        equity = cash + sum(p["shares"] * p["last"] for p in pos.values())
        # exits at today's close
        for s in list(pos):
            p = pos[s]
            c = px.get(s)
            gone = pd.isna(c)
            hit_stop = stop is not None and not gone and c <= p["entry"] * (1 - stop)
            hit_trail = trail is not None and not gone and c <= p["peak"] * (1 - trail)
            too_long = max_hold is not None and p["days"] >= max_hold
            if gone or hit_stop or hit_trail or too_long or exit_fn(t, s, p):
                sell_px = p["last"]
                cash += p["shares"] * sell_px * (1 - COST)
                trades.append({"sym": s, "entry_date": p["date"], "exit_date": t, "ret": sell_px * (1 - COST) / (p["entry"] * (1 + COST)) - 1,
                               "days": p["days"]})
                del pos[s]
        equity = cash + sum(p["shares"] * p["last"] for p in pos.values())
        # entries
        if lag:
            todo, pending = pending, []
        else:
            todo = None
        slots = MAX_POS - len(pos)
        if slots > 0:
            if lag:
                cands = [s for s in todo if s not in pos and pd.notna(px.get(s))][:slots]
            else:
                sig = entry_sig.loc[t]
                cands = [s for s in rank.loc[t][sig[sig].index].sort_values().index if s not in pos][:slots]
            for s in cands:
                size = min(equity / MAX_POS, cash)
                if size <= equity * 0.02:
                    break
                c = px[s]
                pos[s] = {"shares": size * (1 - COST) / c, "entry": c, "last": c, "peak": c, "days": 0, "date": t}
                cash -= size
        if lag:
            sig = entry_sig.loc[t]
            pending = [s for s in rank.loc[t][sig[sig].index].sort_values().index if s not in pos][:MAX_POS]
        eq_hist.append(cash + sum(p["shares"] * p["last"] for p in pos.values()))
        pos_count = len(pos)
    eq = pd.Series(eq_hist, index=dates)
    return eq, pd.DataFrame(trades)


def summary(name, eq, tr=None):
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    r = eq.pct_change().dropna()
    out = {"strategy": name, "per year": (eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1,
           "worst drop": (eq / eq.cummax() - 1).min(), "sharpe": r.mean() / r.std() * 252 ** .5}
    if tr is not None and len(tr):
        out.update({"trades/yr": len(tr) / yrs, "win %": (tr.ret > 0).mean(), "avg trade": tr.ret.mean(),
                    "avg win": tr.ret[tr.ret > 0].mean(), "avg loss": tr.ret[tr.ret <= 0].mean(), "avg days": tr.days.mean()})
    return out


def main(path, irx_path=None):
    d = pickle.load(open(path, "rb"))
    P, members = d["panel"], d["members"]
    C, V = P["close"].sort_index(), P["volume"].sort_index()
    C = C[C.index.dayofweek < 5]
    V = V.reindex(C.index)
    spy = C["SPY"].copy()
    stocks = [c for c in C.columns if c != "SPY"]
    C, V = C[stocks].ffill(limit=3), V[stocks]
    M = member_mask(members, C.index, stocks)
    rf = pd.Series(0.0, index=C.index)
    irx = d.get("^IRX")
    if irx is None and irx_path and os.path.exists(irx_path):
        irx = pickle.load(open(irx_path, "rb")).get("^IRX")
    if irx is not None:
        rf = (irx.reindex(C.index).ffill() / 100 / 252).fillna(0.0)
    rf_d = rf.to_dict()

    sma200, sma50, sma5 = C.rolling(200).mean(), C.rolling(50).mean(), C.rolling(5).mean()
    dvol = (C * V).rolling(50).mean()
    base = M & (C > sma200) & (C > 10) & (dvol > 20e6)
    r2 = rsi(C, 2)
    mom126 = C / C.shift(126) - 1

    results, trades = [], {}
    # 1) Pullback: RSI(2) < 10 in an uptrend; exit when close > 5-day average; rank: deepest dip first
    pull = base & (r2 < 10)
    ex_pull = lambda t, s, p: C.at[t, s] > sma5.at[t, s]
    for lag in (0, 1):
        for stop, label in ((None, "no stop"), (0.10, "10% stop")):
            eq, tr = simulate(C, pull, r2, ex_pull, rf_d, lag=lag, max_hold=10, stop=stop)
            nm = f"Pullback, {label}, {'same' if lag == 0 else 'next'} close"
            results.append(summary(nm, eq, tr)); trades[nm] = (eq, tr)
    # 2) Breakout: new 50-day closing high on 1.5x volume, top-20% 6-month strength; 15% trailing stop
    rs_rank = mom126.where(M).rank(axis=1, pct=True)
    brk = base & (C >= C.rolling(50).max()) & (V > 1.5 * V.rolling(50).mean()) & (rs_rank >= 0.8)
    ex_none = lambda t, s, p: C.at[t, s] < sma50.at[t, s]          # also leave if it falls below its 50-day
    for lag in (0, 1):
        eq, tr = simulate(C, brk, -mom126, ex_none, rf_d, lag=lag, trail=0.15)
        nm = f"Breakout, 15% trailing stop, {'same' if lag == 0 else 'next'} close"
        results.append(summary(nm, eq, tr)); trades[nm] = (eq, tr)
    spy_eq = spy[spy.index >= START].dropna()
    results.append(summary("Hold SPY", spy_eq / spy_eq.iloc[0]))
    df = pd.DataFrame(results).set_index("strategy")
    pd.set_option("display.width", 250)
    fm = {k: "{:.1%}".format for k in ("per year", "worst drop", "win %", "avg trade", "avg win", "avg loss")}
    fm.update({"sharpe": "{:.2f}".format, "trades/yr": "{:.0f}".format, "avg days": "{:.1f}".format})
    print(df.to_string(formatters=fm, na_rep="—"))
    # calendar years
    print("\nCalendar years:")
    ys = {}
    for nm in list(trades)[:1] + [list(trades)[4]]:
        e = trades[nm][0]; ys[nm[:28]] = e.resample("YE").last().pct_change().fillna(e.resample("YE").last().iloc[0] / e.iloc[0] - 1)
    s = spy_eq / spy_eq.iloc[0]; ys["Hold SPY"] = s.resample("YE").last().pct_change().fillna(s.resample("YE").last().iloc[0] - 1)
    yy = pd.DataFrame(ys); yy.index = yy.index.year
    print(yy.to_string(formatters={k: "{:.0%}".format for k in yy.columns}))
    pickle.dump({"results": df, "curves": {k: v[0] for k, v in trades.items()} | {"Hold SPY": s},
                 "trades": {k: v[1] for k, v in trades.items()}}, open(os.path.join(os.path.dirname(path), "swing_results.pkl"), "wb"))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)

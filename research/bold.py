"""Research: bolder strategies, tested on long history (incl. 2000 and 2008).

Run:  python research/bold.py [path/to/yahoo.pkl]
Data: run research/fetch_yahoo.py first (writes research/yahoo.pkl).

Leveraged ETFs only exist since 2009-10, so earlier years use a simulated version built
from the index: daily return = L * index_return - (L-1) * cash_rate - expense_ratio/252.
The simulation is checked against the real ETF where they overlap.

Timing: lag=2 matches the live bot (signal from yesterday's close, trade today near the
close, earn from tomorrow). lag=1 assumes you can trade at today's close on today's signal
(roughly possible with a 3:45 pm run using the 3:45 price); it is shown for fast strategies.
"""
from __future__ import annotations

import os
import pickle
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

EXPENSE = {3: 0.0095, 2: 0.0095}


# ----------------------------------------------------------------------------- data
def load(path: str) -> tuple[pd.DataFrame, pd.Series]:
    raw = pickle.load(open(path, "rb"))
    px = pd.DataFrame(raw).sort_index()
    px = px[px.index.dayofweek < 5]
    rf = (px["^IRX"].ffill() / 100 / 252).fillna(0.0)   # daily T-bill yield
    return px.drop(columns=["^IRX"]), rf


def leveraged(index_px: pd.Series, rf: pd.Series, L: int) -> pd.Series:
    r = index_px.pct_change()
    lr = L * r - (L - 1) * rf.reindex(r.index).ffill() - EXPENSE[L] / 252
    return (1 + lr.fillna(0)).cumprod().where(index_px.notna())


def splice(sim: pd.Series, real: pd.Series | None) -> pd.Series:
    """Simulated history, then the real ETF from its first day (returns chained)."""
    if real is None or real.dropna().empty:
        return sim
    real = real.dropna()
    start = real.index[0]
    r = pd.concat([sim.pct_change()[sim.index < start], real.pct_change()[real.index >= start]])
    first = sim.first_valid_index()
    if first is None or first > start:
        first = start
    out = (1 + r.fillna(0)).cumprod()
    return out.where(out.index >= first)


def build(px: pd.DataFrame, rf: pd.Series) -> pd.DataFrame:
    d = pd.DataFrame(index=px.index)
    d["SPX"] = px["^GSPC"]
    d["NDX"] = px["^NDX"]
    d["SPY"] = splice(px["^GSPC"], px.get("SPY"))           # pre-1993: index (no dividends; conservative)
    d["QQQ"] = splice(px["^NDX"], px.get("QQQ"))
    d["SSO"] = splice(leveraged(d["SPY"], rf, 2), px.get("SSO"))
    d["UPRO"] = splice(leveraged(d["SPY"], rf, 3), px.get("UPRO"))
    d["QLD"] = splice(leveraged(d["QQQ"], rf, 2), px.get("QLD"))
    d["TQQQ"] = splice(leveraged(d["QQQ"], rf, 3), px.get("TQQQ"))
    d["CASH"] = (1 + rf).cumprod()
    for s in ["TLT", "IEF", "GLD", "BIL", "IWM", "EFA", "EEM", "VNQ", "DBC",
              "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB"]:
        if s in px:
            d[s] = px[s]
    return d


# ----------------------------------------------------------------------------- engine
def backtest(w: pd.DataFrame, d: pd.DataFrame, lag: int = 2, cost_bps: float = 5.0) -> pd.Series:
    """w: target weights decided with data through each day's close (rows sum <= 1, rest = cash)."""
    start = w.dropna(how="all").index[0]
    w = w.fillna(0.0)
    rets = d[w.columns].pct_change().fillna(0.0)
    held = w.shift(lag - 1).fillna(0.0)          # traded at close of day t+lag-1
    cash = (1 - held.sum(axis=1)).clip(lower=0)
    port = (held.shift(1) * rets).sum(axis=1) + cash.shift(1).fillna(0) * d["CASH"].pct_change().fillna(0)
    turnover = held.diff().abs().sum(axis=1).fillna(0)
    port -= turnover * cost_bps / 1e4
    eq = (1 + port[port.index >= start]).cumprod()
    eq.attrs["turnover"] = float(turnover[turnover.index >= start].sum() / max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9))
    eq.attrs["exposure"] = float(held[held.index >= start].sum(axis=1).mean())
    return eq


def stats(eq: pd.Series) -> dict:
    eq = eq.dropna()
    r = eq.pct_change().dropna()
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    dd = eq / eq.cummax() - 1
    under = (dd < 0).astype(int)
    longest = (under.groupby((under != under.shift()).cumsum()).cumsum()).max() / 252
    yearly = eq.resample("YE").last().pct_change().dropna()
    return {"cagr": (eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1, "vol": r.std() * np.sqrt(252),
            "sharpe": r.mean() / r.std() * np.sqrt(252) if r.std() else 0, "maxdd": dd.min(),
            "worst_year": yearly.min() if len(yearly) else np.nan, "underwater_yrs": longest,
            "turnover": eq.attrs.get("turnover", 0), "exposure": eq.attrs.get("exposure", 1)}


def window(eq: pd.Series, a: str, b: str) -> float:
    e = eq[(eq.index >= a) & (eq.index <= b)]
    return e.iloc[-1] / e.iloc[0] - 1 if len(e) > 1 else np.nan


# ----------------------------------------------------------------------------- signals
def sma(s, n): return s.rolling(n, min_periods=n).mean()


def rsi(s: pd.Series, n: int = 2) -> pd.Series:
    ch = s.diff()
    up = ch.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-ch.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


def hold(d, sym):
    return pd.DataFrame({sym: d[sym].notna().astype(float).where(d[sym].notna())})


def trend_lev(d, signal_sym, trade_sym, n=200, riskoff=None):
    """Hold trade_sym while signal_sym closes above its n-day average; else cash (or riskoff)."""
    on = (d[signal_sym] > sma(d[signal_sym], n)).astype(float).where(sma(d[signal_sym], n).notna())
    w = pd.DataFrame({trade_sym: on})
    if riskoff:
        ro_ok = (d[riskoff] > sma(d[riskoff], n)).astype(float)
        w[riskoff] = (1 - on) * ro_ok
    return w


def vol_target_lev(d, signal_sym, trade_sym, target=0.30, n=200, vol_win=20):
    on = (d[signal_sym] > sma(d[signal_sym], n)).astype(float).where(sma(d[signal_sym], n).notna())
    rv = d[trade_sym].pct_change().rolling(vol_win).std() * np.sqrt(252)
    size = (target / rv).clip(upper=1.0)
    return pd.DataFrame({trade_sym: on * size})


def rotation(d, universe, top=3, lookbacks=(63, 126, 252), n=200, monthly=True):
    px = d[universe]
    mom = sum(px / px.shift(lb) - 1 for lb in lookbacks) / len(lookbacks)
    ok = (px > sma(px, n)) & (mom > 0)
    sc = mom.where(ok)
    rank = sc.rank(axis=1, ascending=False)
    w = (rank <= top).astype(float) / top
    w = w.where(sc.notna(), 0.0)
    w[mom.isna().any(axis=1)] = np.nan   # start only once every ETF in the universe has history
    if monthly:
        first = w.index.to_series().dt.to_period("M").ne(w.index.to_series().dt.to_period("M").shift())
        w = w.where(first).ffill()
    return w


def rsi2(d, signal_sym, trade_sym, entry=10, n=200):
    """Connors RSI(2): buy dips in an uptrend, sell on the bounce (close above 5-day average)."""
    s = d[signal_sym]
    up = s > sma(s, n)
    r = rsi(s, 2)
    exit_ = s > sma(s, 5)
    pos, state = [], 0.0
    for u, rv, ex in zip(up.values, r.values, exit_.values):
        if state == 0 and u and rv < entry:
            state = 1.0
        elif state == 1 and (ex or not u):
            state = 0.0
        pos.append(state)
    w = pd.DataFrame({trade_sym: pos}, index=d.index)
    return w.where(sma(s, n).notna())


# ----------------------------------------------------------------------------- report
def main(path):
    px, rf = load(path)
    d = build(px, rf)

    # 1) check the simulation against the real TQQQ / UPRO
    print("Simulation check (where the real ETF exists):")
    for real, idx, L in [("TQQQ", "QQQ", 3), ("UPRO", "SPY", 3), ("QLD", "QQQ", 2)]:
        r = px[real].dropna()
        sim = leveraged(d[idx], rf, L).reindex(r.index)
        cr = lambda s: (s.iloc[-1] / s.iloc[0]) ** (365.25 / (s.index[-1] - s.index[0]).days) - 1
        print(f"  {real}: real CAGR {cr(r):+.1%} vs simulated {cr(sim):+.1%}  (since {r.index[0].date()})")

    rot_univ = ["SPY", "QQQ", "IWM", "EFA", "EEM", "VNQ", "TLT", "IEF", "GLD", "DBC"]
    sectors = ["XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB"]
    S = {
        "SPY buy & hold": (hold(d, "SPY"), 2),
        "QQQ buy & hold": (hold(d, "QQQ"), 2),
        "TQQQ buy & hold": (hold(d, "TQQQ"), 2),
        "Current rotation (monthly)": (rotation(d, rot_univ, top=3, lookbacks=(21, 63, 126)), 2),
        "1 TQQQ when QQQ > 200d": (trend_lev(d, "QQQ", "TQQQ"), 2),
        "1b  same, 150d": (trend_lev(d, "QQQ", "TQQQ", 150), 2),
        "1c  same, 250d": (trend_lev(d, "QQQ", "TQQQ", 250), 2),
        "2 QLD (2x) when QQQ > 200d": (trend_lev(d, "QQQ", "QLD"), 2),
        "3 UPRO when SPY > 200d": (trend_lev(d, "SPY", "UPRO"), 2),
        "4 TQQQ vol-targeted 30%": (vol_target_lev(d, "QQQ", "TQQQ", 0.30), 2),
        "5 TQQQ>200d, else TLT": (trend_lev(d, "QQQ", "TQQQ", riskoff="TLT"), 2),
        "6 Sector rotation top 3": (rotation(d, sectors, top=3), 2),
        "7 Rotation top 1 (all-in)": (rotation(d, rot_univ, top=1, lookbacks=(21, 63, 126)), 2),
        "8 RSI(2) dip-buy QQQ": (rsi2(d, "QQQ", "QQQ"), 1),
        "8b RSI(2) dip-buy via TQQQ": (rsi2(d, "QQQ", "TQQQ"), 1),
        "8c RSI(2) TQQQ, lag 2": (rsi2(d, "QQQ", "TQQQ"), 2),
    }
    eqs = {k: backtest(w, d, lag=lag) for k, (w, lag) in S.items()}
    cs = eqs["Current rotation (monthly)"]
    eqs["9 50% rotation + 50% #1"] = blend(cs, eqs["1 TQQQ when QQQ > 200d"])

    common_start = max(e.dropna().index[0] for e in eqs.values())
    periods = [("Full history (each from its own start)", None), (f"Common window {common_start.date()} →", common_start),
               ("Alpaca era 2016-10 →", pd.Timestamp("2016-10-20"))]
    for title, start in periods:
        print(f"\n=== {title}")
        print(f"{'strategy':30}{'start':>8}{'CAGR':>8}{'Sharpe':>7}{'MaxDD':>8}{'WorstYr':>8}{'Underwtr':>9}{'Turn':>6}{'Expo':>6}")
        for k, e in eqs.items():
            e2 = e[e.index >= start] if start is not None else e
            e2 = e2 / e2.iloc[0]
            e2.attrs = e.attrs
            st = stats(e2)
            print(f"{k:30}{e2.index[0].year:>8}{st['cagr']:>+8.1%}{st['sharpe']:>7.2f}{st['maxdd']:>8.0%}"
                  f"{st['worst_year']:>+8.0%}{st['underwater_yrs']:>8.1f}y{st['turnover']:>5.0f}x{st['exposure']:>6.0%}")

    print("\n=== Crash windows (total return)")
    W = [("Dot-com 2000-03→2002-10", "2000-03-24", "2002-10-09"), ("GFC 2007-10→2009-03", "2007-10-09", "2009-03-09"),
         ("COVID 2020-02→2020-03", "2020-02-19", "2020-03-23"), ("2022 bear", "2022-01-03", "2022-12-30"),
         ("Recovery 2023-2024", "2023-01-03", "2024-12-31")]
    print(f"{'strategy':30}" + "".join(f"{w[0][:14]:>15}" for w in W))
    for k, e in eqs.items():
        print(f"{k:30}" + "".join(f"{window(e, a, b):>+15.0%}" if not np.isnan(window(e, a, b)) else f"{'n/a':>15}" for _, a, b in W))
    print("\n=== Robustness: #4 vol-targeted TQQQ (since 1986 / since 2006)")
    print(f"{'variant':34}{'CAGR86':>8}{'Sh86':>6}{'DD86':>7}{'CAGR06':>8}{'Sh06':>6}{'DD06':>7}{'Dotcom':>8}{'GFC':>6}{'2022':>6}")
    for label, kw, lag, cost in [("target 30%, 20d vol, 200d (base)", {}, 2, 5), ("target 20%", {"target": 0.20}, 2, 5),
                                  ("target 40%", {"target": 0.40}, 2, 5), ("vol window 60d", {"vol_win": 60}, 2, 5),
                                  ("trend 150d", {"n": 150}, 2, 5), ("trend 250d", {"n": 250}, 2, 5),
                                  ("costs 20 bps", {}, 2, 20), ("lag 1 (trade on same-day signal)", {}, 1, 5),
                                  ("QLD (2x) instead, target 30%", {"trade": "QLD"}, 2, 5),
                                  ("UPRO on SPY, target 30%", {"trade": "UPRO", "sig": "SPY"}, 2, 5)]:
        kw = dict(kw); trade = kw.pop("trade", "TQQQ"); sig = kw.pop("sig", "QQQ")
        e = backtest(vol_target_lev(d, sig, trade, **kw), d, lag=lag, cost_bps=cost)
        a = stats(e[e.index >= "1986-01-01"] / e[e.index >= "1986-01-01"].iloc[0])
        e06 = e[e.index >= "2006-09-01"]; b = stats(e06 / e06.iloc[0])
        print(f"{label:34}{a['cagr']:>+8.1%}{a['sharpe']:>6.2f}{a['maxdd']:>7.0%}{b['cagr']:>+8.1%}{b['sharpe']:>6.2f}{b['maxdd']:>7.0%}"
              f"{window(e,'2000-03-24','2002-10-09'):>+8.0%}{window(e,'2007-10-09','2009-03-09'):>+6.0%}{window(e,'2022-01-03','2022-12-30'):>+6.0%}")
    vt = backtest(vol_target_lev(d, "QQQ", "TQQQ"), d)
    for wa in (0.5, 0.7):
        e = blend(cs, vt, wa); st = stats(e)
        print(f"Blend {int(wa*100)}% rotation + {int(100-wa*100)}% #4 (2006→): CAGR {st['cagr']:+.1%}  Sharpe {st['sharpe']:.2f}  MaxDD {st['maxdd']:.0%}  "
              f"worst yr {st['worst_year']:+.0%}  GFC {window(e,'2007-10-09','2009-03-09'):+.0%}  2022 {window(e,'2022-01-03','2022-12-30'):+.0%}")
    yearly = pd.DataFrame({"SPY": eqs["SPY buy & hold"], "#4 TQQQ vt30": vt, "#1 TQQQ>200d": eqs["1 TQQQ when QQQ > 200d"]}).resample("YE").last().pct_change()
    print("\nYear by year since 2000:")
    print((yearly[yearly.index.year >= 2000] * 100).round(0).to_string())
    return eqs, d


def blend(a: pd.Series, b: pd.Series, wa: float = 0.5) -> pd.Series:
    idx = a.dropna().index.intersection(b.dropna().index)
    ra, rb = a.reindex(idx).pct_change().fillna(0), b.reindex(idx).pct_change().fillna(0)
    # monthly rebalanced 50/50
    eq, va, vb, out, month = 1.0, wa, 1 - wa, [], None
    for t, x, y in zip(idx, ra.values, rb.values):
        va *= 1 + x; vb *= 1 + y
        tot = va + vb
        if month is not None and t.month != month:
            va, vb = tot * wa, tot * (1 - wa)
        month = t.month
        out.append(tot)
    e = pd.Series(out, index=idx)
    e.attrs = {"turnover": (a.attrs.get("turnover", 0) + b.attrs.get("turnover", 0)) / 2,
               "exposure": (a.attrs.get("exposure", 1) + b.attrs.get("exposure", 1)) / 2}
    return e


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "yahoo.pkl"))

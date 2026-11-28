"""Daily backtest that reuses the exact strategy + weight-capping code the live bot uses.

Timing matches the live bot: on a rebalance day the signal uses closes through the
previous day, the trade happens at that day's close, and it earns returns from the next day.
Costs are charged on turnover (commission-free broker, so this is spread + slippage).
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .config import Settings
from .risk import cap_weights
from .strategy import is_rebalance_day, min_history, scores, volatility, weights_from_scores


@dataclass
class BacktestResult:
    equity: pd.Series
    benchmark: pd.Series
    weights: pd.DataFrame
    stats: dict
    bench_stats: dict


def _stats(eq: pd.Series, turnover: float | None = None) -> dict:
    rets = eq.pct_change().dropna()
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
    dd = eq / eq.cummax() - 1
    out = {
        "start": eq.index[0].date().isoformat(), "end": eq.index[-1].date().isoformat(),
        "total_return": eq.iloc[-1] / eq.iloc[0] - 1,
        "cagr": (eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1,
        "volatility": rets.std() * np.sqrt(252),
        "sharpe": (rets.mean() / rets.std() * np.sqrt(252)) if rets.std() > 0 else 0.0,
        "max_drawdown": dd.min(),
        "worst_day": rets.min(),
    }
    if turnover is not None:
        out["annual_turnover"] = turnover / years
    return out


def run_backtest(closes: pd.DataFrame, s: Settings, cost_bps: float = 5.0,
                 benchmark: str = "SPY", start_capital: float = 100_000.0,
                 start: str | pd.Timestamp | None = None) -> BacktestResult:
    st = s.strategy
    syms = st.universe + [st.safe_asset]
    missing = [x for x in syms if x not in closes.columns]
    if missing:
        raise ValueError(f"Missing price history for {missing}")
    px = closes[syms].dropna(how="any")
    if len(px) <= min_history(st) + 1:
        raise ValueError("Not enough overlapping history for the backtest")

    sc = scores(px, st).shift(1)        # signal on day d uses data through d-1
    vol = volatility(px, st).shift(1)
    rets = px.pct_change().fillna(0.0)
    dates = px.index[min_history(st) + 1:]
    if start is not None:  # earlier data is still used to warm up the signals
        dates = dates[dates >= pd.Timestamp(start)]
    if len(dates) < 2:
        raise ValueError("Start date leaves no data to test")

    # numpy inner loop (fast enough to run dozens of variants for walk-forward tests)
    R = rets.loc[dates].to_numpy()
    SC = sc.loc[dates]
    VOL = vol.loc[dates] if st.weighting == "inverse_vol" else None
    pos = {sym: i for i, sym in enumerate(syms)}
    invest = 1 - s.risk.cash_buffer_pct
    w = np.zeros(len(syms))
    eq = np.empty(len(dates))
    hist = np.empty((len(dates), len(syms)))
    # rebalance on the first trading day of each new period (same rule as is_rebalance_day)
    if st.rebalance == "daily":
        reb = np.ones(len(dates), dtype=bool)
    else:
        iso = dates.isocalendar()
        key = (iso["year"] * 100 + iso["week"]).to_numpy() if st.rebalance == "weekly" \
            else (dates.year * 100 + dates.month).to_numpy()
        reb = np.r_[True, key[1:] != key[:-1]]
    cur, last_reb, turnover = start_capital, None, 0.0
    for k, d in enumerate(dates):
        r = R[k]
        port = float(w @ r)
        cur *= 1 + port                                   # earn today's return on yesterday's holdings
        w = w * (1 + r) / (1 + port)                      # drift; cash earns 0
        if reb[k]:
            tgt = cap_weights(weights_from_scores(SC.iloc[k], st, None if VOL is None else VOL.iloc[k]),
                              s.risk, st.safe_asset)
            new_w = np.zeros(len(syms))
            for sym, wt in tgt.items():
                new_w[pos[sym]] = wt * invest
            # same no-churn rule as live: skip small adjustments to positions we keep holding
            small = (np.abs(new_w - w) < s.risk.min_trade_pct) & (new_w > 0)
            new_w[small] = w[small]
            trade = float(np.abs(new_w - w).sum())
            cur *= 1 - trade * cost_bps / 1e4
            turnover += trade
            w, last_reb = new_w, d
        eq[k] = cur
        hist[k] = w

    equity = pd.Series(eq, index=dates, name="strategy")
    bench_px = closes[benchmark].reindex(dates).ffill() if benchmark in closes else px[st.universe[0]].reindex(dates)
    bench = (bench_px / bench_px.iloc[0] * start_capital).rename(benchmark)
    return BacktestResult(equity, bench, pd.DataFrame(hist, index=dates, columns=syms),
                          _stats(equity, turnover), _stats(bench))


def format_report(r: BacktestResult) -> str:
    rows = [("Total return", "total_return", "{:+.1%}"), ("CAGR", "cagr", "{:+.1%}"),
            ("Volatility", "volatility", "{:.1%}"), ("Sharpe", "sharpe", "{:.2f}"),
            ("Max drawdown", "max_drawdown", "{:.1%}"), ("Worst day", "worst_day", "{:.1%}")]
    out = [f"Backtest {r.stats['start']} → {r.stats['end']}", "",
           f"{'':16}{'Strategy':>12}{r.benchmark.name + ' hold':>14}"]
    for label, key, fmt in rows:
        out.append(f"{label:16}{fmt.format(r.stats[key]):>12}{fmt.format(r.bench_stats[key]):>14}")
    out.append(f"{'Turnover / yr':16}{r.stats['annual_turnover']:>11.1f}x")
    held = (r.weights > 0.01).mean().sort_values(ascending=False)
    out += ["", "Share of days held: " + ", ".join(f"{k} {v:.0%}" for k, v in held.items() if v > 0)]
    return "\n".join(out)

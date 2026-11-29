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
from .strategy import (combine, is_rebalance_day, min_history, scores, turbo_fraction, turbo_min_history,
                       volatility, weights_from_scores)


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
                 start: str | pd.Timestamp | None = None, rebalance_offset: int = 0) -> BacktestResult:
    st, tb = s.strategy, s.turbo
    turbo = tb.enabled
    syms = st.universe + [st.safe_asset] + ([tb.trade] if turbo else [])
    cols = list(dict.fromkeys(syms + ([tb.signal] if turbo else [])))
    missing = [x for x in cols if x not in closes.columns]
    if missing:
        raise ValueError(f"Missing price history for {missing}")
    px_all = closes[cols].dropna(how="any")
    px = px_all[syms]
    warm = max(min_history(st), turbo_min_history(tb) if turbo else 0)
    if len(px) <= warm + 1:
        raise ValueError("Not enough overlapping history for the backtest")

    sc = scores(px, st).shift(1)        # signal on day d uses data through d-1
    vol = volatility(px, st).shift(1)
    tf = turbo_fraction(px_all, tb).shift(1).fillna(0.0) if turbo else None
    rets = px.pct_change().fillna(0.0)
    dates = px.index[warm + 1:]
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
    TF = tf.loc[dates].to_numpy() if turbo else None
    exempt = (tb.trade,) if turbo else ()
    a = tb.allocation if turbo else 0.0
    iq, isafe = (pos[tb.trade], pos[st.safe_asset]) if turbo else (None, None)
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
        if rebalance_offset:   # research: rebalance on the Nth trading day of each period instead of the first
            pos_in = np.zeros(len(dates), dtype=int)
            for k in range(1, len(dates)):
                pos_in[k] = 0 if key[k] != key[k - 1] else pos_in[k - 1] + 1
            reb = pos_in == rebalance_offset
            reb[0] = True
    cur, last_reb, turnover = start_capital, None, 0.0
    for k, d in enumerate(dates):
        r = R[k]
        port = float(w @ r)
        cur *= 1 + port                                   # earn today's return on yesterday's holdings
        w = w * (1 + r) / (1 + port)                      # drift; cash earns 0
        if reb[k]:
            core = weights_from_scores(SC.iloc[k], st, None if VOL is None else VOL.iloc[k])
            tgt = cap_weights(combine(core, float(TF[k]) if turbo else 0.0, tb, st.safe_asset),
                              s.risk, st.safe_asset, exempt)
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
        elif turbo:
            # between core rebalances only the turbo ETF moves, swapping with T-bills (same as plan_turbo)
            want, have = TF[k] * a * invest, w[iq]
            delta = want - have
            if abs(delta) >= max(tb.min_change * a, 1e-9):
                if delta > 0:
                    spare = max(0.0, invest - w.sum())
                    from_b = min(w[isafe], max(0.0, delta - spare))
                    buy = min(delta, spare + from_b)
                    w[isafe] -= from_b
                    w[iq] += buy
                    trade = from_b + buy
                else:
                    w[iq] = want
                    w[isafe] += -delta
                    trade = -2 * delta
                cur *= 1 - trade * cost_bps / 1e4
                turnover += trade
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

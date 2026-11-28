"""Walk-forward test: does tuning the settings actually help on data it hasn't seen?

How it works:
  1. Backtest a small, fixed grid of sensible settings over the full history.
  2. Cut the timeline into folds. For each fold, pick the setting with the best Sharpe
     on the previous `train_years` only, then record how that pick did over the next
     `test_years`, which it never saw.
  3. Stitch the test periods into one out-of-sample equity curve.

Compare three things:
  - Out-of-sample (honest): what tuning would really have delivered.
  - Best in hindsight: the single best setting over the whole period. It always looks
    great, because it was picked by looking at the answers.
  - Your current settings, and SPY buy-and-hold.
A big gap between "best in hindsight" and "out-of-sample" means the tuning is just fitting noise.
"""
from __future__ import annotations

import copy
import itertools
from dataclasses import dataclass

import numpy as np
import pandas as pd

from .backtest import run_backtest
from .config import Settings, validate

DEFAULT_GRID = {
    "rebalance": ["weekly", "monthly"],
    "top_n": [3, 4],
    "sma_window": [150, 200],
    "trend_filter": ["price_sma", "sma_cross"],
    "weighting": ["equal", "inverse_vol"],
}


@dataclass
class WalkForwardResult:
    oos_equity: pd.Series
    current_equity: pd.Series
    hindsight_equity: pd.Series
    benchmark: pd.Series
    folds: list[dict]
    stats: dict[str, dict]
    hindsight_label: str
    grid_size: int


def label(params: dict) -> str:
    if params.get("trend_filter") == "sma_cross":
        tf = f"cross {params.get('fast_sma_window', 50)}/{params.get('sma_window')}"
    else:
        tf = f"price>{params.get('sma_window')}d"
    wt = " · risk-sized" if params.get("weighting") == "inverse_vol" else ""
    return f"top {params.get('top_n')} · {params.get('rebalance')} · {tf}{wt}"


def _variant(base: Settings, params: dict) -> Settings | None:
    s = copy.deepcopy(base)
    for k, v in params.items():
        setattr(s.strategy, k, v)
    if s.risk.max_position_pct < 1 / s.strategy.top_n:  # keep each variant valid under the position cap
        s.risk.max_position_pct = round(1 / s.strategy.top_n, 4)
    try:
        validate(s)
    except ValueError:
        return None
    return s


def _sharpe(r: pd.Series) -> float:
    return float(r.mean() / r.std() * np.sqrt(252)) if len(r) > 20 and r.std() > 0 else -np.inf


def _stats(eq: pd.Series) -> dict:
    r = eq.pct_change().dropna()
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
    return {"total_return": float(eq.iloc[-1] / eq.iloc[0] - 1),
            "cagr": float((eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1),
            "volatility": float(r.std() * np.sqrt(252)),
            "sharpe": _sharpe(r) if len(r) > 20 else 0.0,
            "max_drawdown": float((eq / eq.cummax() - 1).min())}


def walk_forward(closes: pd.DataFrame, s: Settings, *, train_years: int = 3, test_years: int = 1,
                 grid: dict | None = None, cost_bps: float = 5.0, start=None, benchmark: str = "SPY",
                 switch_cost_bps: float = 10.0) -> WalkForwardResult:
    grid = grid or DEFAULT_GRID
    keys = list(grid)
    variants: list[tuple[dict, Settings]] = []
    for combo in itertools.product(*(grid[k] for k in keys)):
        params = dict(zip(keys, combo))
        v = _variant(s, params)
        if v is not None:
            variants.append((params, v))
    if not variants:
        raise ValueError("No valid settings in the grid")

    # One full-history backtest per variant; reuse its daily returns for every fold.
    rets, equities = {}, {}
    for i, (params, v) in enumerate(variants):
        r = run_backtest(closes, v, cost_bps=cost_bps, benchmark=benchmark, start=start)
        equities[i], rets[i] = r.equity, r.equity.pct_change().fillna(0.0)
    cur = run_backtest(closes, s, cost_bps=cost_bps, benchmark=benchmark, start=start)
    common = cur.equity.index
    for i in rets:
        common = common.intersection(rets[i].index)
    rets = {i: r.reindex(common) for i, r in rets.items()}
    cur_r = cur.equity.pct_change().fillna(0.0).reindex(common)
    bench = cur.benchmark.reindex(common)

    first, last = common[0], common[-1]
    fold_start = first + pd.DateOffset(years=train_years)
    if fold_start >= last:
        raise ValueError(f"Need more than {train_years} years of history for walk-forward")

    oos, folds, prev_pick = [], [], None
    t0 = fold_start
    while t0 < last:
        t1 = min(t0 + pd.DateOffset(years=test_years), last + pd.Timedelta(days=1))
        train = (common >= t0 - pd.DateOffset(years=train_years)) & (common < t0)
        test = (common >= t0) & (common < t1)
        if test.sum() < 5:
            break
        scores = {i: _sharpe(r[train]) for i, r in rets.items()}
        pick = max(scores, key=scores.get)
        seg = rets[pick][test].copy()
        if prev_pick is not None and pick != prev_pick:  # changing settings means reshuffling the portfolio
            seg.iloc[0] -= switch_cost_bps / 1e4
        oos.append(seg)
        b = bench[test]
        folds.append({
            "train": f"{common[train][0].date()} → {common[train][-1].date()}",
            "test": f"{common[test][0].date()} → {common[test][-1].date()}",
            "picked": label(variants[pick][0]), "params": variants[pick][0],
            "train_sharpe": scores[pick],
            "test_return": float((1 + seg).prod() - 1),
            "current_return": float((1 + cur_r[test]).prod() - 1),
            "spy_return": float(b.iloc[-1] / b.iloc[0] - 1) if len(b) > 1 else 0.0,
        })
        prev_pick = pick
        t0 = t1

    oos_r = pd.concat(oos)
    idx = oos_r.index
    eq = lambda r: 100_000 * (1 + r).cumprod()
    oos_eq = eq(oos_r)
    cur_eq = eq(cur_r.reindex(idx))
    full_scores = {i: _sharpe(r) for i, r in rets.items()}
    best = max(full_scores, key=full_scores.get)
    hind_eq = eq(rets[best].reindex(idx))
    bench_eq = bench.reindex(idx) / bench.reindex(idx).iloc[0] * 100_000
    return WalkForwardResult(
        oos_equity=oos_eq.rename("out_of_sample"), current_equity=cur_eq.rename("current"),
        hindsight_equity=hind_eq.rename("hindsight"), benchmark=bench_eq.rename(benchmark),
        folds=folds, hindsight_label=label(variants[best][0]), grid_size=len(variants),
        stats={"out_of_sample": _stats(oos_eq), "hindsight_best": _stats(hind_eq),
               "current": _stats(cur_eq), "benchmark": _stats(bench_eq)})


def verdict(r: WalkForwardResult) -> str:
    oos, hind, cur = r.stats["out_of_sample"], r.stats["hindsight_best"], r.stats["current"]
    gap = hind["sharpe"] - oos["sharpe"]
    msgs = []
    if gap > 0.4:
        msgs.append(f"Big gap between best-in-hindsight (Sharpe {hind['sharpe']:.2f}) and out-of-sample "
                    f"({oos['sharpe']:.2f}): tuning mostly fits noise. Don't trust settings picked by backtest alone.")
    else:
        msgs.append(f"Out-of-sample Sharpe {oos['sharpe']:.2f} is close to best-in-hindsight {hind['sharpe']:.2f}: "
                    "the results hold up reasonably on unseen data.")
    if oos["sharpe"] < cur["sharpe"] - 0.05:
        msgs.append("Re-tuning every year did worse than just keeping your current settings.")
    elif oos["sharpe"] > cur["sharpe"] + 0.05:
        msgs.append("Re-tuning every year beat keeping your current settings, on unseen data.")
    picks = {f["picked"] for f in r.folds}
    if len(picks) > len(r.folds) / 2:
        msgs.append(f"It picked {len(picks)} different settings across {len(r.folds)} periods: no single setting is consistently best.")
    return " ".join(msgs)


def format_report(r: WalkForwardResult) -> str:
    rows = [("Out-of-sample (honest)", "out_of_sample"), (f"Best in hindsight", "hindsight_best"),
            ("Your current settings", "current"), (f"{r.benchmark.name} buy & hold", "benchmark")]
    out = [f"Walk-forward test: {r.grid_size} settings, {len(r.folds)} test periods "
           f"({r.oos_equity.index[0].date()} → {r.oos_equity.index[-1].date()})", "",
           f"{'':26}{'Return':>9}{'CAGR':>8}{'Sharpe':>8}{'Max DD':>9}"]
    for name, k in rows:
        st = r.stats[k]
        out.append(f"{name:26}{st['total_return']:>+9.1%}{st['cagr']:>+8.1%}{st['sharpe']:>8.2f}{st['max_drawdown']:>9.1%}")
    out.append(f"\nBest in hindsight = {r.hindsight_label}\n")
    out.append(f"{'Test period':25} {'Picked (from prior years)':34}{'It did':>8}{'Current':>9}{'SPY':>8}")
    for f in r.folds:
        out.append(f"{f['test']:25} {f['picked']:34}{f['test_return']:>+8.1%}{f['current_return']:>+9.1%}{f['spy_return']:>+8.1%}")
    out += ["", verdict(r)]
    return "\n".join(out)

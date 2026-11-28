"""Trend-filtered momentum rotation across a basket of ETFs.

Each rebalance:
  1. Score every ETF by the average of its 1-, 3- and 6-month returns.
  2. Drop any ETF trading below its 200-day moving average, or with a negative score.
  3. Hold the top N survivors at equal weight. Empty slots go to T-bills (BIL).

This is a well-known, deliberately simple rules-based approach (dual momentum /
trend following). It is a starting point to learn the plumbing, not an edge.
"""
from __future__ import annotations

import pandas as pd

from .config import StrategyConfig, TurboConfig


def min_history(cfg: StrategyConfig) -> int:
    return max(max(cfg.lookbacks), cfg.sma_window, cfg.vol_window) + 1


def momentum(px: pd.DataFrame | pd.Series, cfg: StrategyConfig):
    return sum(px / px.shift(lb) - 1 for lb in cfg.lookbacks) / len(cfg.lookbacks)


def hurdle(closes: pd.DataFrame, cfg: StrategyConfig) -> pd.Series | float:
    """The score an ETF must beat: 0, or the safe asset's own score (Antonacci's 'beat T-bills' rule)."""
    if cfg.abs_momentum == "safe_asset" and cfg.safe_asset in closes.columns:
        return momentum(closes[cfg.safe_asset], cfg)
    return 0.0


def scores(closes: pd.DataFrame, cfg: StrategyConfig) -> pd.DataFrame:
    """Momentum score per date/symbol; NaN where the asset is filtered out."""
    px = closes[cfg.universe]
    mom = momentum(px, cfg)
    h = hurdle(closes, cfg)
    beats = mom.gt(h, axis=0) if isinstance(h, pd.Series) else mom > h
    return mom.where(trend_ok(px, cfg) & beats)


def volatility(closes: pd.DataFrame, cfg: StrategyConfig) -> pd.DataFrame:
    """Annualized volatility of daily returns over vol_window days."""
    px = closes[cfg.universe]
    return px.pct_change().rolling(cfg.vol_window, min_periods=cfg.vol_window).std() * (252 ** 0.5)


def trend_ok(px: pd.DataFrame, cfg: StrategyConfig) -> pd.DataFrame:
    """True where the asset passes the trend filter."""
    slow = px.rolling(cfg.sma_window, min_periods=cfg.sma_window).mean()
    if cfg.trend_filter == "sma_cross":
        fast = px.rolling(cfg.fast_sma_window, min_periods=cfg.fast_sma_window).mean()
        return fast > slow
    return px > slow


def weights_from_scores(row: pd.Series, cfg: StrategyConfig, vols: pd.Series | None = None) -> dict[str, float]:
    picks = row.dropna().sort_values(ascending=False).head(cfg.top_n).index.tolist()
    w = {sym: 1.0 / cfg.top_n for sym in picks}
    if cfg.weighting == "inverse_vol" and picks and vols is not None:
        v = vols.reindex(picks)
        if v.notna().all() and (v > 0).all():
            inv = 1.0 / v
            budget = len(picks) / cfg.top_n  # same total as equal weight; empty slots still go to the safe asset
            w = {sym: float(inv[sym] / inv.sum() * budget) for sym in picks}
    empty = cfg.top_n - len(picks)
    if empty:
        w[cfg.safe_asset] = empty / cfg.top_n
    return w


def target_weights(closes: pd.DataFrame, cfg: StrategyConfig) -> dict[str, float]:
    """Target weights using every close in `closes` (caller passes data through yesterday)."""
    if len(closes) < min_history(cfg):
        raise ValueError(f"Need {min_history(cfg)} daily bars, got {len(closes)}")
    missing = [s for s in cfg.universe if s not in closes.columns]
    if missing:
        raise ValueError(f"Missing price history for {missing}")
    return weights_from_scores(scores(closes, cfg).iloc[-1], cfg, volatility(closes, cfg).iloc[-1])


def is_rebalance_day(today: pd.Timestamp, last_rebalance: pd.Timestamp | None, freq: str) -> bool:
    if last_rebalance is None:
        return True
    today, last = pd.Timestamp(today).normalize(), pd.Timestamp(last_rebalance).normalize()
    if today <= last:
        return False
    if freq == "daily":
        return True
    if freq == "weekly":
        return today.isocalendar()[:2] != last.isocalendar()[:2]
    if freq == "monthly":
        return (today.year, today.month) != (last.year, last.month)
    raise ValueError(freq)


def signal_table(closes: pd.DataFrame, cfg: StrategyConfig) -> list[dict]:
    """Per-symbol breakdown of the latest signal, for humans (dashboard)."""
    px = closes[cfg.universe]
    sc = scores(closes, cfg).iloc[-1]
    sma = px.rolling(cfg.sma_window, min_periods=cfg.sma_window).mean().iloc[-1]
    fast = px.rolling(cfg.fast_sma_window, min_periods=cfg.fast_sma_window).mean().iloc[-1]
    ok = trend_ok(px, cfg).iloc[-1]
    vol = volatility(closes, cfg).iloc[-1]
    h = hurdle(closes, cfg)
    h_now = float(h.iloc[-1]) if isinstance(h, pd.Series) else 0.0
    weights = weights_from_scores(sc, cfg, vol)
    ranked = sc.dropna().sort_values(ascending=False).index.tolist()
    rows = []
    for sym in cfg.universe:
        last = float(px[sym].iloc[-1])
        rets = {f"r{lb}": float(px[sym].iloc[-1] / px[sym].iloc[-1 - lb] - 1) for lb in cfg.lookbacks}
        mom = sum(rets.values()) / len(rets)
        above = bool(ok[sym])
        if not above:
            why = (f"{cfg.fast_sma_window}-day avg below {cfg.sma_window}-day" if cfg.trend_filter == "sma_cross"
                   else f"below {cfg.sma_window}-day average")
        elif mom <= h_now:
            why = (f"score below T-bills ({h_now:+.1%})" if cfg.abs_momentum == "safe_asset" else "negative momentum")
        elif sym in weights:
            why = f"rank {ranked.index(sym) + 1}: held"
        else:
            why = f"rank {ranked.index(sym) + 1}: not in top {cfg.top_n}"
        rows.append({"symbol": sym, "price": last, "sma": float(sma[sym]), "above_sma": above,
                     "pct_vs_sma": (float(fast[sym]) if cfg.trend_filter == "sma_cross" else last) / float(sma[sym]) - 1, **rets, "score": mom,
                     "eligible": bool(pd.notna(sc[sym])), "vol": float(vol[sym]) if pd.notna(vol[sym]) else None, "rank": ranked.index(sym) + 1 if sym in ranked else None,
                     "target": weights.get(sym, 0.0), "why": why})
    rows.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0, -r["score"]))
    return rows


# ----------------------------------------------------------------------------- turbo sleeve
def turbo_min_history(t: TurboConfig) -> int:
    return max(t.sma_window, t.vol_window) + 2


def turbo_fraction(closes: pd.DataFrame, t: TurboConfig) -> pd.Series:
    """Share of the turbo sleeve to hold in t.trade on each day (0..1). NaN during warm-up."""
    sig = closes[t.signal]
    trend = sig > sig.rolling(t.sma_window, min_periods=t.sma_window).mean()
    vol = closes[t.trade].pct_change().rolling(t.vol_window, min_periods=t.vol_window).std() * (252 ** 0.5)
    size = (t.vol_target / vol).clip(upper=1.0)
    frac = trend.astype(float) * size
    return frac.where(sig.rolling(t.sma_window, min_periods=t.sma_window).mean().notna() & vol.notna())


def turbo_status(closes: pd.DataFrame, t: TurboConfig) -> dict:
    sig = closes[t.signal]
    sma_ = sig.rolling(t.sma_window, min_periods=t.sma_window).mean().iloc[-1]
    vol = float(closes[t.trade].pct_change().rolling(t.vol_window).std().iloc[-1] * (252 ** 0.5))
    frac = float(turbo_fraction(closes, t).iloc[-1])
    return {"signal": t.signal, "trade": t.trade, "signal_price": float(sig.iloc[-1]), "sma": float(sma_),
            "above": bool(sig.iloc[-1] > sma_), "pct_vs_sma": float(sig.iloc[-1] / sma_ - 1), "vol": vol,
            "fraction": frac, "account_weight": frac * t.allocation, "allocation": t.allocation}


def combine(core: dict[str, float], frac: float, t: TurboConfig, safe_asset: str) -> dict[str, float]:
    """Merge core weights (scaled to 1 - allocation) with the turbo sleeve (idle part in safe asset)."""
    a = t.allocation if t.enabled else 0.0
    out = {k: v * (1 - a) for k, v in core.items()}
    if a:
        if frac > 0:
            out[t.trade] = frac * a
        if frac < 1:
            out[safe_asset] = out.get(safe_asset, 0.0) + (1 - frac) * a
    return {k: v for k, v in out.items() if v > 1e-9}

"""Swing rules, shared by the live bot and the backtest (same code, same numbers).

Entry (decided after the close, bought at the next open):
  - in the S&P 500 that day, price > min_price, enough $ volume, above its 200-day average
  - closes at a new `breakout_days` closing high on volume > volume_mult x its 50-day average
  - 6-month return in the top (1 - rs_min) of the index
  - SPY above its 200-day average (market filter)
  ranked by 6-month return, strongest first
Exit (decided after the close, sold at the next open):
  - close <= highest close since buying x (1 - trail_pct)   -> "trailing stop"
  - close < its exit_sma-day average                         -> "below 50-day"
"""
from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

from .config import SwingConfig

log = logging.getLogger(__name__)
MEMBERS_CSV = Path(__file__).with_name("sp500_members.csv")
REMOTE = "https://raw.githubusercontent.com/fja05680/sp500/master/sp500_ticker_start_end.csv"


# ----------------------------------------------------------------------------- universe
def members_table(refresh_to: Path | None = None) -> pd.DataFrame:
    """S&P 500 membership history (ticker, start_date, end_date). Refreshes from GitHub weekly when a
    cache path is given; falls back to the copy shipped with the bot."""
    src = MEMBERS_CSV
    if refresh_to is not None:
        import time
        try:
            if not refresh_to.exists() or time.time() - refresh_to.stat().st_mtime > 7 * 86400:
                import requests
                r = requests.get(REMOTE, timeout=20)
                r.raise_for_status()
                if "ticker,start_date" in r.text[:100]:
                    refresh_to.parent.mkdir(parents=True, exist_ok=True)
                    refresh_to.write_text(r.text)
            if refresh_to.exists():
                src = refresh_to
        except Exception as e:  # offline: the bundled list is fine for a while
            log.warning("S&P 500 list refresh failed (%s); using the bundled copy", e)
            if refresh_to.exists():
                src = refresh_to
    return pd.read_csv(src, parse_dates=["start_date", "end_date"])


def current_members(table: pd.DataFrame) -> list[str]:
    return sorted(table[table.end_date.isna()].ticker.astype(str))


def member_mask(table: pd.DataFrame, idx: pd.DatetimeIndex, cols) -> pd.DataFrame:
    m = pd.DataFrame(False, index=idx, columns=list(cols))
    for r in table.itertuples():
        if r.ticker not in m.columns:
            continue
        b = r.end_date if pd.notna(r.end_date) else idx[-1] + pd.Timedelta(days=1)
        m.loc[(idx >= r.start_date) & (idx < b), r.ticker] = True
    return m


# ----------------------------------------------------------------------------- rules
def indicators(C: pd.DataFrame, V: pd.DataFrame, spy: pd.Series, cfg: SwingConfig) -> dict:
    return {
        "sma_trend": C.rolling(cfg.trend_sma).mean(),
        "sma_exit": C.rolling(cfg.exit_sma).mean(),
        "hi": C.rolling(cfg.breakout_days).max(),
        "vavg": V.rolling(50).mean(),
        "dvol": (C * V).rolling(50).mean(),
        "mom": C / C.shift(cfg.rs_days) - 1,
        "spy_ok": spy > spy.rolling(200).mean(),
    }


def entry_signals(C: pd.DataFrame, V: pd.DataFrame, M: pd.DataFrame, ind: dict, cfg: SwingConfig):
    """(signal DataFrame of bools, rank DataFrame: lower = better)."""
    rs = ind["mom"].where(M).rank(axis=1, pct=True)
    base = M & (C > ind["sma_trend"]) & (C > cfg.min_price) & (ind["dvol"] > cfg.min_dollar_volume)
    sig = base & (C >= ind["hi"]) & (V > cfg.volume_mult * ind["vavg"]) & (rs >= cfg.rs_min)
    if cfg.market_filter:
        ok = ind["spy_ok"].reindex(C.index).fillna(False).astype(bool)
        sig = sig.mul(ok, axis=0).astype(bool)
    return sig.fillna(False), -ind["mom"]


def exit_reason(close: float | None, peak: float, sma_exit: float | None, cfg: SwingConfig) -> str | None:
    if close is None or pd.isna(close):
        return "no price"
    if close <= peak * (1 - cfg.trail_pct):
        return "trailing stop"
    if sma_exit is not None and pd.notna(sma_exit) and close < sma_exit:
        return f"below {cfg.exit_sma}-day"
    return None


def why_not(sym: str, t, C, V, M, ind, cfg) -> str:
    """Human explanation for the dashboard: which rule a stock fails today."""
    c = C.at[t, sym]
    if not M.at[t, sym]:
        return "not in the S&P 500"
    if pd.isna(c):
        return "no price"
    if c <= ind["sma_trend"].at[t, sym]:
        return f"below its {cfg.trend_sma}-day average"
    if c < ind["hi"].at[t, sym]:
        return f"{c / ind['hi'].at[t, sym] - 1:.1%} below its {cfg.breakout_days}-day high"
    if V.at[t, sym] <= cfg.volume_mult * ind["vavg"].at[t, sym]:
        return "volume too light for a breakout"
    return "6-month strength not in the top group"

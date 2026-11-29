"""Settings for the swing bot (config.swing.yaml). Paper only."""
from __future__ import annotations

import os
import shutil
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import yaml

from ..config import ROOT

SWING_STATE = ROOT / "state" / "swing"


@dataclass
class SwingConfig:
    # account
    mode: str = "auto"                 # auto (Alpaca paper if ALPACA_SWING_* keys exist, else virtual) | virtual | alpaca
    start_cash: float = 100_000.0      # virtual account only
    cost: float = 0.0005               # virtual fills: spread + slippage per side
    max_positions: int = 10
    position_pct: float = 0.10         # of account value, per new position
    # entry: buy leaders breaking out to a new N-day closing high on heavy volume
    breakout_days: int = 50
    volume_mult: float = 1.5           # today's volume vs its 50-day average
    rs_min: float = 0.80               # 6-month return in the top 20% of the S&P 500
    rs_days: int = 126
    trend_sma: int = 200               # the stock must be above its 200-day average
    min_price: float = 10.0
    min_dollar_volume: float = 20e6    # average daily $ traded (50 days)
    market_filter: bool = True         # only buy while SPY is above its 200-day average
    earnings_skip_days: int = 5        # don't buy if earnings are within this many days
    # exit
    trail_pct: float = 0.15            # sell if the close falls 15% below the highest close since buying
    exit_sma: int = 50                 # ...or closes below its 50-day average
    # schedule (ET, trading days)
    run_time: str = "16:45"
    report_day: str = "fri"
    universe: list = field(default_factory=list)   # empty = current S&P 500


def _fill(data: dict | None) -> SwingConfig:
    c = SwingConfig()
    known = {f.name for f in fields(SwingConfig)}
    for k, v in (data or {}).items():
        if k not in known:
            raise ValueError(f"Unknown swing setting: {k}")
        setattr(c, k, v)
    validate(c)
    return c


def validate(c: SwingConfig) -> None:
    if c.mode not in ("auto", "virtual", "alpaca"):
        raise ValueError("swing.mode must be auto, virtual or alpaca")
    if not 1 <= c.max_positions <= 50 or not 0 < c.position_pct <= 0.5:
        raise ValueError("max_positions 1-50, position_pct 0-0.5")
    if not 0.02 <= c.trail_pct <= 0.6 or c.exit_sma < 5 or c.breakout_days < 10 or c.trend_sma < 20:
        raise ValueError("trail_pct 0.02-0.6, exit_sma >= 5, breakout_days >= 10, trend_sma >= 20")
    if not 0 <= c.rs_min < 1 or c.volume_mult < 0 or c.cost < 0 or c.start_cash <= 0:
        raise ValueError("rs_min 0-1, volume_mult >= 0, cost >= 0, start_cash > 0")


def config_path() -> Path:
    return Path(os.environ.get("SWING_CONFIG", ROOT / "config.swing.yaml"))


def load(path: str | Path | None = None) -> SwingConfig:
    p = Path(path) if path else config_path()
    ex = ROOT / "config.swing.example.yaml"
    if not p.exists() and ex.exists() and path is None:
        shutil.copyfile(ex, p)
    raw = (yaml.safe_load(p.read_text()) if p.exists() else {}) or {}
    return _fill(raw.get("swing", raw))


def to_dict(c: SwingConfig) -> dict:
    return asdict(c)


def save(c: SwingConfig, path: str | Path | None = None) -> None:
    validate(c)
    p = Path(path) if path else config_path()
    p.write_text("# Swing bot settings (paper). Changed by the dashboard or the weekly review.\n"
                 + yaml.safe_dump({"swing": asdict(c)}, sort_keys=False))

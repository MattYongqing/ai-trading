"""Settings: config.yaml for strategy/risk, .env for secrets."""
from __future__ import annotations

import os
import re
import shutil
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path

import yaml

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class StrategyConfig:
    universe: list[str] = field(default_factory=lambda: [
        "SPY", "QQQ", "IWM", "EFA", "EEM", "VNQ", "TLT", "IEF", "GLD", "DBC"])
    safe_asset: str = "BIL"          # where unused slots go (T-bills ETF)
    top_n: int = 3                   # how many assets to hold
    lookbacks: list[int] = field(default_factory=lambda: [21, 63, 126])  # ~1, 3, 6 months
    sma_window: int = 200            # trend filter: only hold assets above their 200-day average
    trend_filter: str = "price_sma"  # price_sma: price > SMA(sma_window) | sma_cross: SMA(fast) > SMA(sma_window)
    fast_sma_window: int = 50        # only used by sma_cross (the classic 50/200 "golden cross")
    abs_momentum: str = "zero"       # zero: score must be > 0 | safe_asset: score must beat the safe asset's (T-bills)
    weighting: str = "equal"         # equal: 1/top_n each | inverse_vol: calmer ETFs get more money (equal risk)
    vol_window: int = 63             # days of daily returns used to measure volatility (~3 months)
    rebalance: str = "weekly"        # daily | weekly | monthly


@dataclass
class RiskConfig:
    cash_buffer_pct: float = 0.02        # never invest the last 2% of equity
    max_position_pct: float = 0.40       # no single symbol above 40% of equity
    min_trade_usd: float = 25.0          # skip trades smaller than this
    min_trade_pct: float = 0.01          # ...or smaller than 1% of equity (avoids churn)
    daily_loss_halt_pct: float = 0.03    # skip today's buys if equity is down 3% since yesterday
    drawdown_halt_pct: float = 0.15      # hard halt (kill switch) if equity falls 15% from its peak
    max_orders_per_run: int = 20
    max_data_age_days: int = 5           # refuse to trade on stale prices


@dataclass
class TurboConfig:
    """Optional leveraged sleeve: part of the account in a 3x ETF, sized by volatility.

    Each day: if `signal` closes above its sma_window-day average, hold `trade` sized so the
    sleeve targets `vol_target` annual volatility (never more than 100% of the sleeve).
    Otherwise the sleeve sits in the safe asset (T-bills). Trades only when the target
    moves by more than `min_change` of the sleeve, to avoid daily churn.
    """
    enabled: bool = False
    allocation: float = 0.50     # share of the account in the turbo sleeve (rest = core rotation)
    signal: str = "QQQ"          # trend is judged on this (unleveraged) ETF
    trade: str = "TQQQ"          # what the sleeve actually holds (3x Nasdaq-100)
    sma_window: int = 200
    vol_target: float = 0.30     # annual volatility the sleeve aims for
    vol_window: int = 20         # days of TQQQ returns used to measure volatility
    min_change: float = 0.10     # trade only if the sleeve's target moves by 10% of the sleeve or more


@dataclass
class RobinhoodConfig:
    """Real-money Robinhood Agentic account. Orders are placed only when live_orders is true
    AND dry_run is false. Otherwise the bot runs in shadow mode: it plans each trade and checks
    it with Robinhood's order simulator (review_equity_order), but places nothing."""
    live_orders: bool = False
    account_number: str = ""          # blank = auto-detect the Agentic account
    max_order_usd: float = 1000.0     # hard cap per order
    max_day_usd: float = 3000.0       # hard cap on total buys + sells per day


@dataclass
class WebullConfig:
    """Webull account for the bot. Starts in Webull's SANDBOX (test money) and in shadow mode.
    Real orders need live_orders: true AND dry_run: false. With environment: prod that is REAL MONEY.
    Stocks you hold yourself are never sold: Webull's server only accepts orders for the strategy's ETFs."""
    environment: str = "sandbox"      # sandbox (Webull test money, sandbox keys) | prod (your real account)
    live_orders: bool = False
    account_id: str = ""              # blank = the only stock account; or its last 4 digits / full ID
    max_order_usd: float = 1000.0     # hard cap per buy order (also enforced by Webull's server)
    max_day_usd: float = 3000.0       # hard cap on total buys per day


@dataclass
class WatchConfig:
    """Read-only alerts about the stocks you own in Robinhood/Webull (Telegram + dashboard)."""
    enabled: bool = True
    times: list = field(default_factory=lambda: ["08:45", "16:20"])   # ET, weekdays
    move_pct: float = 0.05            # alert on a daily move this big...
    move_sigma: float = 3.0           # ...or this many times the stock's usual daily move
    earnings_days: int = 7            # warn this many days before an earnings report
    concentration_pct: float = 0.25   # warn when one stock is this share of everything you own
    news: bool = True                 # attach Webull headlines to big moves
    max_news_symbols: int = 6


@dataclass
class ScheduleConfig:
    run_time: str = "15:45"              # America/New_York, trading days only
    report_day: str = "fri"              # weekly Telegram report after the run


@dataclass
class Settings:
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    turbo: TurboConfig = field(default_factory=TurboConfig)
    robinhood: RobinhoodConfig = field(default_factory=RobinhoodConfig)
    webull: WebullConfig = field(default_factory=WebullConfig)
    watch: WatchConfig = field(default_factory=WatchConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    data_feed: str = "sip"               # free plan allows SIP history older than 15 min
    broker: str = "alpaca"               # alpaca (paper) | robinhood (Agentic account) | webull
    dry_run: bool = False                # compute orders, never submit
    state_dir: Path = ROOT / "state"
    api_key: str = ""
    secret_key: str = ""
    telegram_token: str = ""
    telegram_chat_id: str = ""


def _fill(cls, data: dict | None):
    obj = cls()
    if not data:
        return obj
    known = {f.name for f in fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"Unknown {cls.__name__} keys in config.yaml: {sorted(unknown)}")
    for k, v in data.items():
        setattr(obj, k, v)
    return obj


def parse_raw(raw: dict | None) -> Settings:
    """Build + validate Settings from a config.yaml-shaped dict (no secrets, no disk)."""
    raw = raw or {}
    unknown = set(raw) - {"strategy", "risk", "turbo", "robinhood", "webull", "watch", "schedule", "data_feed", "dry_run", "state_dir", "broker"}
    if unknown:
        raise ValueError(f"Unknown top-level keys: {sorted(unknown)}")
    s = Settings(
        strategy=_fill(StrategyConfig, raw.get("strategy")),
        risk=_fill(RiskConfig, raw.get("risk")),
        turbo=_fill(TurboConfig, raw.get("turbo")),
        robinhood=_fill(RobinhoodConfig, raw.get("robinhood")),
        webull=_fill(WebullConfig, raw.get("webull")),
        watch=_fill(WatchConfig, raw.get("watch")),
        schedule=_fill(ScheduleConfig, raw.get("schedule")),
    )
    s.broker = str(raw.get("broker", s.broker)).lower()
    s.data_feed = raw.get("data_feed", s.data_feed)
    s.dry_run = bool(raw.get("dry_run", s.dry_run))
    if "state_dir" in raw:
        s.state_dir = Path(raw["state_dir"])
    validate(s)
    return s


def config_path(config_path: str | Path | None = None) -> Path:
    return Path(config_path or os.environ.get("TRADER_CONFIG", ROOT / "config.yaml"))


def load_settings(config_path_: str | Path | None = None) -> Settings:
    if load_dotenv:
        load_dotenv(ROOT / ".env")
    path = config_path(config_path_)
    example = ROOT / "config.example.yaml"
    if not path.exists() and example.exists() and config_path_ is None and "TRADER_CONFIG" not in os.environ:
        shutil.copyfile(example, path)  # first run: start from the example settings
    raw = (yaml.safe_load(path.read_text()) if path.exists() else {}) or {}
    s = parse_raw(raw)
    if os.environ.get("DRY_RUN", "").lower() in ("1", "true", "yes"):
        s.dry_run = True
    s.broker = os.environ.get("TRADER_BROKER", s.broker).lower()
    if s.broker == "robinhood" and "state_dir" not in raw:
        s.state_dir = ROOT / "state" / "robinhood"   # keep Robinhood's journal and login separate from paper
    if s.broker == "webull" and "state_dir" not in raw:
        s.state_dir = ROOT / "state" / "webull-bot"  # the bot's journal; the Webull token stays in state/webull
    s.state_dir = Path(os.environ.get("TRADER_STATE_DIR", s.state_dir))
    s.state_dir.mkdir(parents=True, exist_ok=True)
    s.api_key = os.environ.get("ALPACA_API_KEY", "")
    s.secret_key = os.environ.get("ALPACA_SECRET_KEY", "")
    s.telegram_token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    s.telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    return s


def to_dict(s: Settings) -> dict:
    """The editable part of Settings, shaped like config.yaml."""
    return {
        "broker": s.broker, "dry_run": s.dry_run, "data_feed": s.data_feed,
        "strategy": asdict(s.strategy), "risk": asdict(s.risk), "turbo": asdict(s.turbo),
        "robinhood": asdict(s.robinhood), "webull": asdict(s.webull), "watch": asdict(s.watch), "schedule": asdict(s.schedule),
    }


def coerce(raw: dict) -> dict:
    """Fix types coming from a web form (numbers as strings, symbol lists, etc.)."""
    out = {"broker": str(raw.get("broker", "alpaca")).lower(), "dry_run": bool(raw.get("dry_run", False)),
           "data_feed": str(raw.get("data_feed", "sip"))}
    types = {"strategy": StrategyConfig, "risk": RiskConfig, "turbo": TurboConfig, "robinhood": RobinhoodConfig, "webull": WebullConfig, "watch": WatchConfig,
             "schedule": ScheduleConfig}
    for sect, cls in types.items():
        defaults, given, sec = asdict(cls()), raw.get(sect) or {}, {}
        for k, v in given.items():
            if k not in defaults:
                raise ValueError(f"Unknown setting {sect}.{k}")
            d = defaults[k]
            if isinstance(d, list):
                items = v if isinstance(v, list) else str(v).replace(",", " ").split()
                sec[k] = [int(x) for x in items] if d and isinstance(d[0], int) else [str(x).strip().upper() for x in items]
            elif isinstance(d, bool):
                sec[k] = bool(v)
            elif isinstance(d, int):
                sec[k] = int(float(v))
            elif isinstance(d, float):
                sec[k] = float(v)
            else:
                sec[k] = str(v).strip()
        if sect == "strategy" and "safe_asset" in sec:
            sec["safe_asset"] = sec["safe_asset"].upper()
        if sect == "turbo":
            for k in ("signal", "trade"):
                if k in sec:
                    sec[k] = sec[k].upper()
        out[sect] = sec
    if out["data_feed"] not in ("sip", "iex"):
        raise ValueError("data_feed must be sip or iex")
    hh, _, mm = str(out.get("schedule", {}).get("run_time", "15:45")).partition(":")
    if not (hh.isdigit() and mm.isdigit() and 9 <= int(hh) <= 15 and 0 <= int(mm) < 60):
        raise ValueError("schedule.run_time must be HH:MM between 09:30 and 15:59 ET")
    return out


HEADER = "# Paper trader settings. Secrets go in .env, not here.\n# Edited from the dashboard; comments are not preserved.\n\n"


def save_config(raw: dict, path: str | Path | None = None) -> Settings:
    """Validate and write config.yaml in place (in place keeps Docker bind mounts working)."""
    raw = coerce(raw)
    s = parse_raw(raw)
    p = config_path(path)
    with open(p, "w") as f:
        f.write(HEADER + yaml.safe_dump(raw, sort_keys=False, default_flow_style=None))
    return s


def validate(s: Settings) -> None:
    st, r = s.strategy, s.risk
    if st.rebalance not in ("daily", "weekly", "monthly"):
        raise ValueError("strategy.rebalance must be daily, weekly or monthly")
    if not 1 <= st.top_n <= len(st.universe):
        raise ValueError("strategy.top_n must be between 1 and the universe size")
    if len(set(st.universe)) != len(st.universe) or not st.universe:
        raise ValueError("strategy.universe must be a non-empty list without duplicates")
    if not st.lookbacks or any(lb < 1 for lb in st.lookbacks) or st.sma_window < 5:
        raise ValueError("lookbacks must be positive and sma_window at least 5")
    if st.trend_filter not in ("price_sma", "sma_cross"):
        raise ValueError("strategy.trend_filter must be price_sma or sma_cross")
    if not 2 <= st.fast_sma_window < st.sma_window:
        raise ValueError("strategy.fast_sma_window must be at least 2 and shorter than sma_window")
    if st.abs_momentum not in ("zero", "safe_asset"):
        raise ValueError("strategy.abs_momentum must be zero or safe_asset")
    if st.weighting not in ("equal", "inverse_vol"):
        raise ValueError("strategy.weighting must be equal or inverse_vol")
    if not 10 <= st.vol_window <= 260:
        raise ValueError("strategy.vol_window must be between 10 and 260")
    if st.safe_asset in st.universe:
        raise ValueError("safe_asset must not also be in the universe")
    if 1.0 / st.top_n > r.max_position_pct + 1e-9:
        raise ValueError(
            f"top_n={st.top_n} gives {1/st.top_n:.0%} per position, above max_position_pct={r.max_position_pct:.0%}")
    for name in ("cash_buffer_pct", "max_position_pct", "daily_loss_halt_pct", "drawdown_halt_pct", "min_trade_pct"):
        if not 0 <= getattr(r, name) <= 1:
            raise ValueError(f"risk.{name} must be between 0 and 1")
    if r.max_orders_per_run < 1 or r.min_trade_usd < 0 or r.max_data_age_days < 1:
        raise ValueError("max_orders_per_run and max_data_age_days must be >= 1, min_trade_usd >= 0")
    if s.broker not in ("alpaca", "robinhood", "webull"):
        raise ValueError("broker must be alpaca, robinhood or webull")
    w = s.watch
    for t in w.times:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(t)):
            raise ValueError(f"watch.times must be HH:MM (24h), got {t!r}")
    if not 0 < w.move_pct < 1 or w.move_sigma <= 0 or not 0 < w.concentration_pct <= 1 or not 0 <= w.earnings_days <= 31:
        raise ValueError("watch: move_pct 0-1, move_sigma > 0, concentration_pct 0-1, earnings_days 0-31")
    wb = s.webull
    if wb.environment not in ("sandbox", "prod"):
        raise ValueError("webull.environment must be sandbox or prod")
    if wb.max_order_usd <= 0 or wb.max_day_usd < wb.max_order_usd:
        raise ValueError("webull: max_order_usd must be > 0 and max_day_usd >= max_order_usd")
    rh = s.robinhood
    if rh.max_order_usd <= 0 or rh.max_day_usd < rh.max_order_usd:
        raise ValueError("robinhood: max_order_usd must be > 0 and max_day_usd >= max_order_usd")
    t = s.turbo
    if not 0 < t.allocation <= 1:
        raise ValueError("turbo.allocation must be between 0 and 1 (e.g. 0.5 = half the account)")
    if not 0.05 <= t.vol_target <= 1.5 or not 5 <= t.vol_window <= 260 or not 20 <= t.sma_window <= 400:
        raise ValueError("turbo: vol_target 0.05-1.5, vol_window 5-260, sma_window 20-400")
    if not 0 <= t.min_change <= 1:
        raise ValueError("turbo.min_change must be between 0 and 1")
    if t.trade in st.universe or t.trade == st.safe_asset:
        raise ValueError("turbo.trade must not also be in the core universe or be the safe asset")
    if s.schedule.report_day.lower()[:3] not in ("mon", "tue", "wed", "thu", "fri"):
        raise ValueError("schedule.report_day must be a weekday (mon..fri)")


def settings_label(cfg: dict) -> str:
    """Short human label for a config dict, e.g. 'top 3 · weekly · price>200d · equal · >0'."""
    st = cfg.get("strategy", {})
    tf = (f"cross {st.get('fast_sma_window')}/{st.get('sma_window')}" if st.get("trend_filter") == "sma_cross"
          else f"price>{st.get('sma_window')}d")
    sizing = "risk-sized" if st.get("weighting") == "inverse_vol" else "equal"
    hurdle = "beat T-bills" if st.get("abs_momentum") == "safe_asset" else ">0"
    label = f"top {st.get('top_n')} · {st.get('rebalance')} · {tf} · {sizing} · {hurdle}"
    tb = cfg.get("turbo", {})
    if tb.get("enabled"):
        label += f" + {int(round(tb.get('allocation', 0) * 100))}% turbo {tb.get('trade')} (vol {int(round(tb.get('vol_target', 0) * 100))}%)"
    return label

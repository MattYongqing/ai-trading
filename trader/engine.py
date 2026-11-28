"""One trading run: snapshot -> risk gates -> signals -> orders -> journal -> alert."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

import pandas as pd

from . import notify
from .config import Settings
from .journal import Journal
from .risk import Order, check_gates, plan_orders
from .strategy import is_rebalance_day, min_history, target_weights

log = logging.getLogger(__name__)


@dataclass
class RunResult:
    traded: bool
    rebalanced: bool
    orders: list[Order] = field(default_factory=list)
    targets: dict[str, float] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    equity: float = 0.0


def run_once(s: Settings, broker, journal: Journal, today: pd.Timestamp | None = None,
             force_rebalance: bool = False) -> RunResult:
    today = pd.Timestamp(today or pd.Timestamp.now(tz="America/New_York")).tz_localize(None).normalize()
    kind = "dry" if s.dry_run else "live"
    snap = broker.snapshot()
    res = RunResult(traded=False, rebalanced=False, equity=snap.equity)

    journal.record_equity(today.date().isoformat(), snap.equity)
    if snap.account_status.upper().split(".")[-1] != "ACTIVE":
        res.notes.append(f"Account status is {snap.account_status}; not trading.")
        _finish(s, journal, kind, res)
        return res

    symbols = s.strategy.universe + [s.strategy.safe_asset]
    closes = broker.daily_closes(symbols, min_history(s.strategy) + 5)
    closes = closes[closes.index < today]  # signals use completed days only
    age = (today - closes.index[-1]).days if len(closes) else 999

    gate = check_gates(equity=snap.equity, last_equity=snap.last_equity, peak_equity=journal.peak_equity(),
                       risk=s.risk, state_dir=s.state_dir, market_open=snap.market_open, data_age_days=age)
    res.notes += gate.reasons
    if not gate.can_trade:
        _finish(s, journal, kind, res)
        return res

    last = journal.last_rebalance()
    due = force_rebalance or is_rebalance_day(today, pd.Timestamp(last) if last else None, s.strategy.rebalance)
    res.targets = target_weights(closes, s.strategy)
    if not due:
        res.notes.append(f"Not a rebalance day ({s.strategy.rebalance}); holding.")
        _finish(s, journal, kind, res)
        return res

    res.orders = plan_orders(target=res.targets, positions=snap.positions, equity=snap.equity, cash=snap.cash,
                             risk=s.risk, safe_asset=s.strategy.safe_asset, can_buy=gate.can_buy)
    res.rebalanced = True
    if not res.orders:
        res.notes.append("Portfolio already on target; no orders.")
        _finish(s, journal, kind, res)
        return res

    run_id = _finish(s, journal, kind, res, alert=False)
    if s.dry_run:
        for o in res.orders:
            journal.log_order(run_id, o, "", "dry_run")
        _alert(s, res, kind)
        return res

    broker.cancel_open_orders()
    sells = [o for o in res.orders if o.side == "sell"]
    buys = [o for o in res.orders if o.side == "buy"]
    for batch in (sells, buys):
        for o in batch:
            try:
                oid = broker.submit(o)
                journal.log_order(run_id, o, oid, "submitted")
            except Exception as e:  # keep going; one bad symbol shouldn't block the rest
                log.exception("Order failed: %s", o)
                journal.log_order(run_id, o, "", f"error: {e}")
                res.notes.append(f"Order failed {o}: {e}")
        if batch is sells and sells and buys:
            time.sleep(5)  # let market sells fill so their cash is available for buys
    res.traded = True
    _alert(s, res, kind)
    return res


def _finish(s, journal, kind, res, alert=True) -> int:
    run_id = journal.log_run(kind, res.equity, res.rebalanced, res.targets, res.notes)
    if alert:
        _alert(s, res, kind)
    return run_id


def _alert(s, res: RunResult, kind: str) -> None:
    lines = [f"📈 Paper trader ({kind}) — equity ${res.equity:,.2f}"]
    if res.targets:
        lines.append("Targets: " + ", ".join(f"{k} {v:.0%}" for k, v in sorted(res.targets.items(), key=lambda kv: -kv[1])))
    lines += [str(o) for o in res.orders]
    lines += res.notes
    msg = "\n".join(lines)
    log.info(msg)
    # Only ping Telegram when something happened or something is wrong.
    if res.orders or any(w in msg for w in ("Kill", "halt", "paused", "failed", "status")):
        notify.send(s, msg)

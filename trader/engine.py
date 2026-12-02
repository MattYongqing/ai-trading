"""One trading run: snapshot -> risk gates -> signals -> orders -> journal -> alert."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

import pandas as pd

from . import notify
from .config import Settings
from .journal import Journal
from .risk import Order, check_gates, plan_orders, plan_turbo
from .strategy import combine, is_rebalance_day, min_history, target_weights, turbo_fraction, turbo_min_history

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
    live = not s.dry_run and hasattr(broker, "begin_trading")
    if live:
        broker.begin_trading()   # Webull: this run gets the connection first; dashboards back off
    try:
        return _run_once(s, broker, journal, today, force_rebalance)
    finally:
        if live:
            broker.end_trading()


def _run_once(s: Settings, broker, journal: Journal, today, force_rebalance: bool) -> RunResult:
    today = pd.Timestamp(today or pd.Timestamp.now(tz="America/New_York")).tz_localize(None).normalize()
    kind = "dry" if s.dry_run else "live"
    snap = broker.snapshot()
    res = RunResult(traded=False, rebalanced=False, equity=snap.equity)

    if snap.last_equity == snap.equity:  # broker didn't report yesterday's close (Robinhood): use our journal
        prev = [e for d, e in journal.equity_series() if d < today.date().isoformat()]
        if prev:
            snap.last_equity = prev[-1]
    journal.record_equity(today.date().isoformat(), snap.equity)
    if snap.account_status.upper().split(".")[-1] != "ACTIVE":
        res.notes.append(f"Account status is {snap.account_status}; not trading.")
        _finish(s, journal, kind, res)
        return res

    tb = s.turbo
    symbols = list(dict.fromkeys(s.strategy.universe + [s.strategy.safe_asset] + ([tb.signal, tb.trade] if tb.enabled else [])))
    need = max(min_history(s.strategy), turbo_min_history(tb) if tb.enabled else 0)
    closes = broker.daily_closes(symbols, need + 5)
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
    core = target_weights(closes, s.strategy)
    frac = 0.0
    if tb.enabled:
        f = turbo_fraction(closes, tb).iloc[-1]
        if pd.isna(f):
            res.notes.append(f"Not enough {tb.trade}/{tb.signal} history for turbo; turbo sleeve stays in {s.strategy.safe_asset}.")
            f = 0.0
        frac = float(f)
        res.notes.append(f"Turbo: {tb.signal} {'above' if frac > 0 else 'below'} its {tb.sma_window}-day average; "
                         f"{tb.trade} target {frac:.0%} of the sleeve = {frac * tb.allocation:.0%} of the account.")
    res.targets = combine(core, frac, tb, s.strategy.safe_asset)
    exempt = (tb.trade,) if tb.enabled else ()

    if due:
        res.orders = plan_orders(target=res.targets, positions=snap.positions, equity=snap.equity, cash=snap.cash,
                                 risk=s.risk, safe_asset=s.strategy.safe_asset, can_buy=gate.can_buy, exempt=exempt)
        res.rebalanced = True
    elif tb.enabled:
        res.orders = plan_turbo(trade=tb.trade, want_weight=frac * tb.allocation, positions=snap.positions,
                                equity=snap.equity, cash=snap.cash, risk=s.risk, safe_asset=s.strategy.safe_asset,
                                sleeve=tb.allocation, min_change=tb.min_change, can_buy=gate.can_buy)
        res.notes.append(f"Core: not a rebalance day ({s.strategy.rebalance}); holding."
                         + ("" if res.orders else f" Turbo within its {tb.min_change:.0%} band; no change."))
    else:
        res.notes.append(f"Not a rebalance day ({s.strategy.rebalance}); holding.")
        _finish(s, journal, kind, res)
        return res

    if not res.orders:
        if due:
            res.notes.append("Portfolio already on target; no orders.")
        _finish(s, journal, kind, res)
        return res

    run_id = _finish(s, journal, kind, res, alert=False)
    if s.dry_run:
        for o in res.orders:
            status = "dry_run"
            if hasattr(broker, "review"):  # shadow mode: ask the broker to simulate/preview the order
                try:
                    status = "shadow: " + broker.review(o)
                except Exception as e:
                    status = f"shadow: review failed: {e}"
                    res.notes.append(f"{s.broker.title()} review failed for {o}: {e}")
            journal.log_order(run_id, o, "", status)
        _alert(s, res, kind)
        return res

    broker.cancel_open_orders()
    failed = 0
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
                failed += 1
        if batch is sells and sells and buys:
            time.sleep(5)  # let market sells fill so their cash is available for buys
    if failed and res.rebalanced:
        journal.unmark_rebalance(run_id)   # retry tomorrow instead of sitting in cash until next month
        res.notes.append(f"{failed} order(s) failed; the bot will try the rebalance again next trading day.")
    res.traded = True
    _alert(s, res, kind)
    return res


def _finish(s, journal, kind, res, alert=True) -> int:
    run_id = journal.log_run(kind, res.equity, res.rebalanced, res.targets, res.notes)
    if alert:
        _alert(s, res, kind)
    return run_id


def _alert(s, res: RunResult, kind: str) -> None:
    if s.broker in ("robinhood", "webull"):
        from .brokers import mode_label
        icon, name = ("🪶", "Robinhood") if s.broker == "robinhood" else ("🐂", "Webull")
        lines = [f"{icon} {name} ({mode_label(s)}) — equity ${res.equity:,.2f}"]
    else:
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

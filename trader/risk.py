"""Risk checks and order planning. Pure functions: no network, easy to test."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .config import RiskConfig


@dataclass
class Order:
    symbol: str
    side: str            # "buy" | "sell"
    notional: float      # dollars
    close_all: bool = False  # sell the entire position

    def __str__(self) -> str:
        what = "ALL" if self.close_all else f"${self.notional:,.2f}"
        return f"{self.side.upper():4} {self.symbol:5} {what}"


@dataclass
class Gate:
    can_buy: bool
    can_trade: bool
    reasons: list[str]


def kill_file(state_dir: Path) -> Path:
    return Path(state_dir) / "KILL"


def check_gates(*, equity: float, last_equity: float, peak_equity: float,
                risk: RiskConfig, state_dir: Path, market_open: bool,
                data_age_days: int, engage: bool = True) -> Gate:
    """Decide whether this run may trade at all, and whether it may buy."""
    reasons: list[str] = []
    can_trade, can_buy = True, True

    if kill_file(state_dir).exists():
        return Gate(False, False, ["Kill switch is on (state/KILL). Run `resume` to clear it."])
    if not market_open:
        return Gate(False, False, ["Market is closed."])
    if data_age_days > risk.max_data_age_days:
        return Gate(False, False, [f"Price data is {data_age_days} days old; refusing to trade."])

    if peak_equity > 0 and equity < peak_equity * (1 - risk.drawdown_halt_pct):
        dd = 1 - equity / peak_equity
        if engage:
            kill_file(state_dir).write_text(f"Auto-halt: drawdown {dd:.1%} from peak ${peak_equity:,.2f}\n")
        verb = "Kill switch engaged." if engage else "Kill switch would engage on next run."
        return Gate(False, False, [f"Drawdown {dd:.1%} exceeds {risk.drawdown_halt_pct:.0%}. {verb}"])

    if last_equity > 0 and equity < last_equity * (1 - risk.daily_loss_halt_pct):
        can_buy = False
        reasons.append(f"Down {1 - equity / last_equity:.1%} today; buys paused, sells allowed.")
    return Gate(can_buy, can_trade, reasons)


def cap_weights(weights: dict[str, float], risk: RiskConfig, safe_asset: str,
                exempt: tuple[str, ...] = ()) -> dict[str, float]:
    """Clamp each risky position to max_position_pct; overflow goes to the safe asset.
    `exempt` symbols (the turbo ETF) are bounded by their own sleeve size instead."""
    out, overflow = {}, 0.0
    for sym, w in weights.items():
        if sym != safe_asset and sym not in exempt and w > risk.max_position_pct:
            overflow += w - risk.max_position_pct
            w = risk.max_position_pct
        out[sym] = w
    if overflow:
        out[safe_asset] = out.get(safe_asset, 0.0) + overflow
    total = sum(out.values())
    if total > 1 + 1e-9:  # never lever up
        out = {k: v / total for k, v in out.items()}
    return out


def plan_orders(*, target: dict[str, float], positions: dict[str, float], equity: float,
                cash: float, risk: RiskConfig, safe_asset: str, can_buy: bool = True,
                exempt: tuple[str, ...] = ()) -> list[Order]:
    """Turn target weights + current market values into orders. Sells first, then buys."""
    target = cap_weights(target, risk, safe_asset, exempt)
    investable = equity * (1 - risk.cash_buffer_pct)
    threshold = max(risk.min_trade_usd, risk.min_trade_pct * equity)

    sells, buys = [], []
    for sym in sorted(set(target) | set(positions)):
        want = target.get(sym, 0.0) * investable
        have = positions.get(sym, 0.0)
        diff = want - have
        if sym not in target and have > 0:
            sells.append(Order(sym, "sell", round(have, 2), close_all=True))
        elif diff <= -threshold:
            sells.append(Order(sym, "sell", round(-diff, 2)))
        elif diff >= threshold:
            buys.append(Order(sym, "buy", round(diff, 2)))

    if not can_buy:
        buys = []
    # Spend only settled cash + sell proceeds (never margin), keeping the buffer.
    cash = cash + sum(o.notional for o in sells) - equity * risk.cash_buffer_pct
    funded = []
    for o in sorted(buys, key=lambda o: -o.notional):
        amt = round(min(o.notional, max(cash, 0.0)), 2)
        if amt >= risk.min_trade_usd:
            funded.append(Order(o.symbol, "buy", amt))
            cash -= amt
    orders = sells + funded
    if len(orders) > risk.max_orders_per_run:
        raise RuntimeError(f"Planned {len(orders)} orders, above max_orders_per_run={risk.max_orders_per_run}")
    return orders


def plan_turbo(*, trade: str, want_weight: float, positions: dict[str, float], equity: float, cash: float,
               risk: RiskConfig, safe_asset: str, sleeve: float, min_change: float,
               can_buy: bool = True) -> list[Order]:
    """Between core rebalances: adjust only the turbo ETF, swapping with the safe asset (T-bills)."""
    investable_want = want_weight * equity * (1 - risk.cash_buffer_pct)
    have = positions.get(trade, 0.0)
    diff = investable_want - have
    if abs(diff) < max(risk.min_trade_usd, min_change * sleeve * equity):
        return []
    if diff < 0:
        close_all = investable_want < risk.min_trade_usd
        sell = round(have if close_all else -diff, 2)
        orders = [Order(trade, "sell", sell, close_all=close_all)]
        park = round(sell - max(0.0, -cash), 2)   # proceeds go to T-bills (repay any negative cash first)
        if park >= risk.min_trade_usd:
            orders.append(Order(safe_asset, "buy", park))
        return orders
    if not can_buy:
        return []
    spare_cash = max(0.0, cash - equity * risk.cash_buffer_pct)
    from_bills = min(positions.get(safe_asset, 0.0), max(0.0, diff - spare_cash))
    orders = []
    if from_bills >= risk.min_trade_usd:
        orders.append(Order(safe_asset, "sell", round(from_bills, 2),
                            close_all=from_bills >= positions.get(safe_asset, 0.0) - 0.01))
    buy = round(min(diff, spare_cash + from_bills), 2)
    if buy >= risk.min_trade_usd:
        orders.append(Order(trade, "buy", buy))
    return orders

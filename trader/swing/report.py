"""Swing bot statistics and the weekly report (Telegram + dashboard + weekly review)."""
from __future__ import annotations

from datetime import date, timedelta

from .config import SwingConfig
from .ledger import Ledger

# what the 2016-2026 backtest of the live engine looked like (research/swing_replay.py, default settings)
EXPECT = {"win_rate": 0.436, "avg_win": 0.148, "avg_loss": -0.064, "trades_per_week": 53 / 52, "avg_days": 41,
          "per_year": 0.142, "worst_drop": -0.214}


def stats(led: Ledger) -> dict:
    eq = led.equity_series()
    tr = led.trades(10_000)
    out = {"days": len(eq), "trades": len(tr)}
    if eq:
        e0, e1 = eq[0]["equity"], eq[-1]["equity"]
        s0, s1 = eq[0]["spy"], eq[-1]["spy"]
        peak, dd = 0.0, 0.0
        for r in eq:
            peak = max(peak, r["equity"])
            dd = min(dd, r["equity"] / peak - 1) if peak else dd
        out.update({"start": eq[0]["date"], "asof": eq[-1]["date"], "equity": e1, "return": e1 / e0 - 1 if e0 else 0,
                    "spy_return": s1 / s0 - 1 if s0 else None, "max_drop": dd, "positions": eq[-1]["positions"]})
    if tr:
        wins = [t["ret"] for t in tr if t["ret"] > 0]
        losses = [t["ret"] for t in tr if t["ret"] <= 0]
        gw, gl = sum(t["pl"] for t in tr if t["pl"] > 0), -sum(t["pl"] for t in tr if t["pl"] <= 0)
        out.update({"win_rate": len(wins) / len(tr), "avg_win": sum(wins) / len(wins) if wins else None,
                    "avg_loss": sum(losses) / len(losses) if losses else None, "avg_days": sum(t["days"] for t in tr) / len(tr),
                    "profit_factor": gw / gl if gl else None, "best": max(tr, key=lambda t: t["ret"]),
                    "worst": min(tr, key=lambda t: t["ret"]),
                    "reasons": {r: sum(1 for t in tr if t["reason"] == r) for r in {t["reason"] for t in tr}}})
    out["expect"] = EXPECT
    return out


def weekly_text(led: Ledger, cfg: SwingConfig) -> str:
    st = stats(led)
    week_ago = (date.today() - timedelta(days=7)).isoformat()
    wk = [t for t in led.trades(500) if t["exit_date"] >= week_ago]
    lines = ["📊 Swing bot weekly report (paper)"]
    if "equity" in st:
        vs = f" vs SPY {st['spy_return']:+.1%}" if st.get("spy_return") is not None else ""
        lines.append(f"Account ${st['equity']:,.0f}: {st['return']:+.1%} since {st['start']}{vs}; worst drop {st['max_drop']:.1%}")
        lines.append(f"Open positions: {st.get('positions', 0)} of {cfg.max_positions}")
    if wk:
        lines.append("Closed this week:")
        lines += [f"  {t['symbol']} {t['ret']:+.1%} in {t['days']}d ({t['reason']})" for t in wk]
    else:
        lines.append("No trades closed this week.")
    if st["trades"]:
        lines.append(f"All trades: {st['trades']}, won {st['win_rate']:.0%} (backtest {EXPECT['win_rate']:.0%}), "
                     f"avg win {st['avg_win'] or 0:+.1%} / loss {st['avg_loss'] or 0:+.1%} (backtest +14.8% / -6.4%)")
        if st["trades"] < 20:
            lines.append("Too few trades to judge yet — the backtest averaged about 1 a week.")
    return "\n".join(lines)

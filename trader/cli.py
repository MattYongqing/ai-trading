"""Command line: python -m trader <command>"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from . import notify
from .config import load_settings
from .journal import Journal
from .risk import kill_file

NY = ZoneInfo("America/New_York")
log = logging.getLogger("trader")


def _broker(s, interactive=False):
    from .brokers import make_broker
    return make_broker(s, interactive=interactive)


def cmd_run(s, args):
    from .engine import run_once
    if args.dry_run:
        s.dry_run = True
    res = run_once(s, _broker(s), Journal(s.state_dir), force_rebalance=args.force)
    print(f"Equity ${res.equity:,.2f}  rebalanced={res.rebalanced}  traded={res.traded}")
    if res.targets:
        print("Targets:", ", ".join(f"{k} {v:.0%}" for k, v in sorted(res.targets.items(), key=lambda kv: -kv[1])))
    for o in res.orders:
        print("  ", o)
    for n in res.notes:
        print("  -", n)


def cmd_status(s, args):
    b = _broker(s)
    snap = b.snapshot()
    j = Journal(s.state_dir)
    print(f"Equity     ${snap.equity:,.2f}  (prev close ${snap.last_equity:,.2f}, "
          f"{snap.equity / snap.last_equity - 1:+.2%} today)" if snap.last_equity else f"Equity ${snap.equity:,.2f}")
    print(f"Cash       ${snap.cash:,.2f}")
    print(f"Market     {'OPEN' if snap.market_open else 'closed'}")
    from .brokers import mode_label
    print(f"Broker     {s.broker} ({mode_label(s)})")
    print(f"Kill sw.   {'ON — ' + kill_file(s.state_dir).read_text().strip() if kill_file(s.state_dir).exists() else 'off'}")
    print(f"Last rebal {j.last_rebalance() or 'never'}   Peak equity ${j.peak_equity():,.2f}")
    print("Positions:")
    for sym, mv in sorted(snap.positions.items(), key=lambda kv: -kv[1]):
        print(f"  {sym:6} ${mv:>12,.2f}  {mv / snap.equity:6.1%}")
    if not snap.positions:
        print("  (none)")


def cmd_backtest(s, args):
    from .backtest import format_report, run_backtest
    if args.csv:
        closes = pd.read_csv(args.csv, index_col=0, parse_dates=True)
    else:
        start = pd.Timestamp(args.start)
        days = (pd.Timestamp.now() - start).days + 400  # extra year+ of warm-up for the 200-day average
        extra = [s.turbo.signal, s.turbo.trade] if s.turbo.enabled else []
        symbols = sorted(set(s.strategy.universe + [s.strategy.safe_asset, args.benchmark] + extra))
        closes = _broker(s).daily_closes(symbols, int(days / 1.6))
    r = run_backtest(closes, s, cost_bps=args.cost_bps, benchmark=args.benchmark,
                     start=None if args.csv else args.start)
    print(format_report(r))
    _log_experiment(s, "backtest", {"start": args.start, "cost_bps": args.cost_bps, "csv": args.csv},
                    {"strategy": r.stats, "benchmark": r.bench_stats})
    out = s.state_dir / "backtest_equity.csv"
    pd.concat([r.equity, r.benchmark], axis=1).to_csv(out)
    print(f"\nEquity curves saved to {out}")


def _log_experiment(s, kind, inputs, stats):
    from .config import settings_label, to_dict
    cfg = to_dict(s)
    exp_id = Journal(s.state_dir).log_experiment(kind, settings_label(cfg), cfg, inputs, stats)
    print(f"\nSaved as experiment #{exp_id} (see the dashboard's Experiments tab).")


def _history(s, start: str, benchmark: str = "SPY") -> pd.DataFrame:
    days = (pd.Timestamp.now() - pd.Timestamp(start)).days + 400
    extra = [s.turbo.signal, s.turbo.trade] if s.turbo.enabled else []
    symbols = sorted(set(s.strategy.universe + [s.strategy.safe_asset, benchmark] + extra))
    return _broker(s).daily_closes(symbols, int(days / 1.6))


def cmd_walkforward(s, args):
    from .walkforward import format_report, walk_forward
    closes = pd.read_csv(args.csv, index_col=0, parse_dates=True) if args.csv else _history(s, args.start)
    r = walk_forward(closes, s, train_years=args.train_years, test_years=args.test_years,
                     cost_bps=args.cost_bps, start=None if args.csv else args.start)
    print(format_report(r))
    from .walkforward import verdict
    _log_experiment(s, "walkforward", {"start": args.start, "cost_bps": args.cost_bps, "csv": args.csv,
                                       "train_years": args.train_years, "test_years": args.test_years},
                    {**r.stats, "verdict": verdict(r), "hindsight_label": r.hindsight_label, "folds": len(r.folds)})


def cmd_kill(s, args):
    kill_file(s.state_dir).write_text(f"Manual kill at {datetime.now(NY):%Y-%m-%d %H:%M} ET\n")
    msg = "🛑 Kill switch ON. No trading until `resume`."
    if args.flatten:
        _broker(s).flatten()
        msg += " All positions closed and open orders canceled."
    print(msg)
    notify.send(s, msg)


def cmd_resume(s, args):
    kf = kill_file(s.state_dir)
    if kf.exists():
        print("Clearing:", kf.read_text().strip())
        kf.unlink()
    if args.reset_peak:
        j = Journal(s.state_dir)
        j.db.execute("DELETE FROM equity")
        j.db.commit()
        print("Peak equity reset (drawdown halt measures from today).")
    print("✅ Kill switch off.")
    notify.send(s, "✅ Paper trader resumed.")


def weekly_report(s) -> str:
    j = Journal(s.state_dir)
    series = j.equity_series()
    since = (datetime.now(NY) - timedelta(days=7)).date().isoformat()
    lines = ["📊 Weekly paper-trading report"]
    if len(series) >= 2:
        df = pd.Series({d: e for d, e in series})
        start_eq = df[df.index < since].iloc[-1] if (df.index < since).any() else df.iloc[0]
        lines.append(f"Equity ${df.iloc[-1]:,.2f}  week {df.iloc[-1] / start_eq - 1:+.2%}  "
                     f"since start {df.iloc[-1] / df.iloc[0] - 1:+.2%}")
        lines.append(f"Max drawdown since start {(df / df.cummax() - 1).min():.1%}  ({len(df)} trading days logged)")
    orders = j.orders_since(since)
    lines.append(f"Orders this week: {len(orders)}")
    for ts, sym, side, notional, close_all, status in orders:
        lines.append(f"  {ts[:10]} {side.upper():4} {sym:5} {'ALL' if close_all else f'${notional:,.0f}'} [{status}]")
    if kill_file(s.state_dir).exists():
        lines.append("⚠️ Kill switch is ON: " + kill_file(s.state_dir).read_text().strip())
    return "\n".join(lines)


def cmd_report(s, args):
    text = weekly_report(s)
    print(text)
    if args.send:
        notify.send(s, text)


def cmd_daemon(s, args):
    """Run forever: once per trading day at schedule.run_time (ET), plus the weekly report.
    config.yaml is re-read every loop, so edits from the dashboard apply to the next run."""
    from .engine import run_once
    b, j = _broker(s), Journal(s.state_dir)
    log.info("Daemon started. Runs at %s ET on trading days. dry_run=%s", s.schedule.run_time, s.dry_run)
    notify.send(s, f"🤖 Paper trader started (runs {s.schedule.run_time} ET, dry_run={s.dry_run}).")
    closed_day, bad_config = None, False  # remember holidays so we don't poll the clock all evening
    watch_done: set = set()
    while True:
        try:
            s = load_settings(args.config)
            bad_config = False
        except Exception as e:  # keep last good settings; alert once
            if not bad_config:
                log.error("config.yaml invalid, keeping previous settings: %s", e)
                notify.send(s, f"⚠️ config.yaml invalid, using previous settings: {e}")
            bad_config = True
        hh, mm = map(int, s.schedule.run_time.split(":"))
        now = datetime.now(NY)
        today = now.date().isoformat()
        try:
            if (now.hour * 60 + now.minute >= hh * 60 + mm and today != closed_day
                    and not j.ran_today(today)):
                clock_open = b.clock()["is_open"]
                if not clock_open:
                    closed_day = today
                else:
                    run_once(s, b, j)
                    if now.strftime("%a").lower() == s.schedule.report_day.lower()[:3]:
                        notify.send(s, weekly_report(s))
        except Exception as e:
            log.exception("Run failed")
            notify.send(s, f"⚠️ Paper trader run failed: {e}")
            time.sleep(600)  # don't hammer on repeated failures
        # holdings watch (read-only alerts about your Robinhood/Webull stocks): paper daemon only, so
        # the alerts don't arrive three times
        if s.broker == "alpaca":
            from . import watch
            due = watch.due_times(s, datetime.now(NY), watch_done)
            if due:
                watch_done.update(due)
                try:
                    res = watch.run(s, send=True)
                    log.info("Holdings watch: %d alerts (%d new), %d stocks", len(res["alerts"]), res["new"], res["watched"])
                except Exception as e:  # alerts must never stop trading
                    log.exception("Holdings watch failed: %s", e)
        time.sleep(30)


def cmd_robinhood(s, args):
    """robinhood login | check: connect the Agentic account and show what the bot sees."""
    from .robinhood.broker import RobinhoodBroker, find_list, is_agentic, pick
    from .robinhood.mcp_client import RobinhoodMCP
    mcp = RobinhoodMCP(s.state_dir, interactive=(args.action == "login"))
    if args.action == "login":
        tools = mcp.tools()
        print(f"Connected to Robinhood. {len(tools)} tools available. Tokens saved in {mcp.storage.path}")
        print("Next: python -m trader robinhood check")
        return
    import json as _json
    tools = mcp.tools()
    print("== Tools and their inputs")
    for name, t in sorted(tools.items()):
        props = t["input_schema"].get("properties", {})
        req = set(t["input_schema"].get("required", []))
        fields = ", ".join(f"{k}{'*' if k in req else ''}:{v.get('type', '?')}{'=' + '|'.join(map(str, v['enum'])) if v.get('enum') else ''}"
                           for k, v in props.items())
        print(f"  {name}({fields})")
    rb = RobinhoodBroker(s, mcp=mcp)
    print("\n== Accounts (numbers shortened)")
    for a in find_list(mcp.call("get_accounts"), "accounts", "results"):
        no = str(pick(a, "account_number", "number", "id", default="?"))
        print(f"  ...{no[-4:]}  {a.get('brokerage_account_type', '?')}/{a.get('type', '?')}"
              f"  {'<- AGENTIC (bot trades here)' if is_agentic(a) else 'read-only'}")
    try:
        snap = rb.snapshot()
        print(f"\n== Agentic account ...{str(rb._acct_no)[-4:]}: strategy money ${snap.equity:,.2f}, cash ${snap.cash:,.2f}")
        for sym, mv in snap.positions.items():
            print(f"  {sym:6} ${mv:,.2f}  (managed by the strategy)")
        for p in rb._unmanaged:
            print(f"  {p['symbol']:6} ${(p['market_value'] or 0):,.2f}  (not in the strategy: left alone)")
    except Exception as e:
        print("\n!! Could not read the Agentic account:", e)
    if args.raw:
        print("\n== Raw replies (for troubleshooting)")
        for tool in ("get_accounts", "get_equity_positions", "get_portfolio"):
            try:
                print(f"-- {tool}:\n" + _json.dumps(mcp.call(tool), indent=1, default=str)[:3000])
            except Exception as e:
                print(f"-- {tool}: {e}")
    print("\nMode:", "LIVE (real orders)" if (s.robinhood.live_orders and not s.dry_run) else "SHADOW (plans + simulates, places nothing)")


def cmd_webull(s, args):
    """webull login | check: connect Webull (view-only) for the dashboard's All accounts tab."""
    from . import webull
    env = "sandbox" if args.sandbox else "prod"
    if args.action == "login":
        if not webull.connected(env):
            pre = "WEBULL_SANDBOX_APP_" if env == "sandbox" else "WEBULL_APP_"
            sys.exit(f"Add {pre}KEY and {pre}SECRET to .env first (see .env.example).")
        print(f"Requesting a Webull {'SANDBOX ' if env == 'sandbox' else ''}API token. "
              "If 2FA is on, approve the request in the Webull app.")
        code = webull.login(environment=env)
        if code:
            sys.exit(f"Webull token request failed (exit {code}). Check the message above.")
        tools = webull.WebullMCP(environment=env).tools()
        print(f"Connected to Webull ({len(tools)} read-only tools). Token saved in {webull.token_dir(env)}")
        print("Next: python -m trader webull check" + (" --sandbox" if args.sandbox else ""))
        return
    if args.action == "bot":
        return _webull_bot_check(s)
    webull.check(verbose=args.raw)


def _webull_bot_check(s):
    """What the Webull bot sees (reads only; places nothing)."""
    from .brokers import make_broker, mode_label
    if s.broker != "webull":
        sys.exit("Use the Webull bot config: python -m trader --config config.webull.yaml webull bot")
    b = make_broker(s)
    snap = b.snapshot()
    a = b._acct or {}
    print(f"Webull {s.webull.environment.upper()} account …{str(a.get('number') or a.get('id'))[-4:]} "
          f"({a.get('label') or a.get('type') or 'account'}) — mode: {mode_label(s)}")
    print(f"Bot money: ${snap.equity:,.2f}  (cash ${snap.cash:,.2f} + strategy ETFs; margin never used)")
    for sym, mv in sorted(snap.positions.items(), key=lambda kv: -kv[1]):
        print(f"  bot   {sym:6} ${mv:>10,.2f}")
    for p in sorted((p for p in b._pos.values() if not p["managed"]), key=lambda p: -(p["market_value"] or 0)):
        print(f"  yours {p['symbol']:6} ${(p['market_value'] or 0):>10,.2f}  (never traded by the bot)")
    print(f"Caps: ${s.webull.max_order_usd:,.0f}/order, ${s.webull.max_day_usd:,.0f}/day of buys. "
          f"Webull will only accept orders for: {', '.join(sorted(b.strategy_symbols()))}")


def cmd_watch(s, args):
    """watch [--send]: check your Robinhood/Webull holdings now and print the alerts."""
    from . import watch
    res = watch.run(s, send=args.send)
    print(f"Checked {res['watched']} stocks at {res['asof']}. {len(res['alerts'])} alerts, {res['new']} not sent before"
          + (" (sent to Telegram)" if args.send and res["new"] else "") + ".")
    print(watch.format_message(res["alerts"]) if res["alerts"] else "Nothing to report.")
    if res["errors"]:
        print("Problems:", res["errors"])


def cmd_swing(s, args):
    """swing run | status | report | daemon : the paper swing bot."""
    from .swing import config as swcfg
    from .swing.ledger import Ledger
    if args.action == "daemon":
        from .swing.daemon import loop
        return loop()
    cfg = swcfg.load()
    led = Ledger(swcfg.SWING_STATE)
    if args.action == "run":
        from .swing.engine import run_live
        print(run_live(cfg, send=not args.no_send, force=args.force))
    elif args.action == "report":
        from .swing.report import weekly_text
        print(weekly_text(led, cfg))
    else:
        from .swing.engine import resolve_mode
        b = led.get("book") or {"cash": cfg.start_cash, "positions": {}, "pending": []}
        print(f"Mode: {resolve_mode(cfg)}  last run: {led.get('last_date') or 'never'}  cash ${b['cash']:,.0f}")
        for sym, p in b.get("positions", {}).items():
            print(f"  {sym:6} {p['qty']:g} @ ${p['entry_price']:,.2f}  now ${p['last']:,.2f} ({p['last'] / p['entry_price'] - 1:+.1%})"
                  f"  stop ${p['peak'] * (1 - cfg.trail_pct):,.2f}")
        for o in b.get("pending", []):
            print(f"  next open: {o['side']} {o['qty']:g} {o['symbol']} ({o['reason']})")


def cmd_dashboard(s, args):
    import uvicorn
    from .dashboard.app import create_app
    uvicorn.run(create_app(args.config), host=args.host, port=args.port, log_level="warning")


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(prog="trader", description="Alpaca paper-trading bot")
    p.add_argument("--config", help="path to config.yaml")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run one trading cycle now")
    r.add_argument("--dry-run", action="store_true", help="plan orders but don't submit")
    r.add_argument("--force", action="store_true", help="rebalance even if not a rebalance day")
    sub.add_parser("status", help="account, positions, kill-switch state")
    bt = sub.add_parser("backtest", help="test the strategy on history")
    bt.add_argument("--start", default="2016-01-01")
    bt.add_argument("--csv", help="use a CSV of daily closes instead of Alpaca data")
    bt.add_argument("--cost-bps", type=float, default=5.0)
    bt.add_argument("--benchmark", default="SPY")
    wf = sub.add_parser("walkforward", help="out-of-sample test: does tuning hold up on unseen years?")
    wf.add_argument("--start", default="2016-01-01")
    wf.add_argument("--csv", help="use a CSV of daily closes instead of Alpaca data")
    wf.add_argument("--train-years", type=int, default=3)
    wf.add_argument("--test-years", type=int, default=1)
    wf.add_argument("--cost-bps", type=float, default=5.0)
    k = sub.add_parser("kill", help="stop all trading")
    k.add_argument("--flatten", action="store_true", help="also sell everything")
    rs = sub.add_parser("resume", help="clear the kill switch")
    rs.add_argument("--reset-peak", action="store_true", help="restart drawdown tracking from today")
    rp = sub.add_parser("report", help="weekly summary")
    rp.add_argument("--send", action="store_true", help="also send to Telegram")
    sub.add_parser("daemon", help="run on schedule forever (for Docker)")
    rh = sub.add_parser("robinhood", help="connect / inspect the Robinhood Agentic account")
    rh.add_argument("action", choices=["login", "check"])
    rh.add_argument("--raw", action="store_true", help="also print raw replies")
    wb = sub.add_parser("webull", help="connect / inspect Webull (login, check = all holdings, bot = what the bot sees)")
    wb.add_argument("action", choices=["login", "check", "bot"])
    wb.add_argument("--sandbox", action="store_true", help="use the sandbox keys (test money)")
    wb.add_argument("--raw", action="store_true", help="also print raw replies")
    sw = sub.add_parser("swing", help="paper swing bot: run | status | report | daemon")
    sw.add_argument("action", choices=["run", "status", "report", "daemon"])
    sw.add_argument("--force", action="store_true", help="run even if it already ran today / market closed")
    sw.add_argument("--no-send", action="store_true", help="don't send Telegram messages")
    w = sub.add_parser("watch", help="read-only alerts about your Robinhood/Webull stocks")
    w.add_argument("--send", action="store_true", help="also send new alerts to Telegram")
    d = sub.add_parser("dashboard", help="web dashboard")
    d.add_argument("--host", default="0.0.0.0")
    d.add_argument("--port", type=int, default=8088)

    args = p.parse_args(argv)
    s = load_settings(args.config)
    {"run": cmd_run, "status": cmd_status, "backtest": cmd_backtest, "kill": cmd_kill,
     "resume": cmd_resume, "report": cmd_report, "daemon": cmd_daemon,
     "dashboard": cmd_dashboard, "walkforward": cmd_walkforward,
     "robinhood": cmd_robinhood, "webull": cmd_webull, "watch": cmd_watch, "swing": cmd_swing}[args.cmd](s, args)


if __name__ == "__main__":
    sys.exit(main())

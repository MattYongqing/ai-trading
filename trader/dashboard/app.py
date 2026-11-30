"""Web dashboard: live account view, strategy signals, bot activity, and settings.

Read-mostly. The only things it can change are config.yaml (validated) and the kill
switch. It never places trades itself, so it can't race the daemon.
"""
from __future__ import annotations

import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from .. import notify
from ..backtest import run_backtest
from ..brokers import is_real_money, mode_label
from ..config import Settings, coerce, load_settings, parse_raw, save_config, settings_label, to_dict
from ..journal import Journal
from ..risk import check_gates, kill_file, plan_orders
from ..strategy import combine, min_history, signal_table, target_weights, turbo_fraction, turbo_min_history, turbo_status

NY = ZoneInfo("America/New_York")
STATIC = Path(__file__).parent / "static"


class Cache:
    """Tiny TTL cache so page refreshes don't hammer Alpaca."""

    def __init__(self):
        self._d, self._lock = {}, threading.Lock()

    def get(self, key, ttl, fn):
        with self._lock:
            hit = self._d.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
        val = fn()
        with self._lock:
            self._d[key] = (time.time(), val)
        return val


def create_app(config_path: str | None = None, broker=None) -> FastAPI:
    app = FastAPI(title="Paper Trader", docs_url=None, redoc_url=None)
    security = HTTPBasic(realm="papertrader")
    cache = Cache()
    state = {"broker": broker}

    def settings() -> Settings:
        return load_settings(config_path)

    user = os.environ.get("DASHBOARD_USER", "matt")
    password = os.environ.get("DASHBOARD_PASSWORD", "")
    if not password:
        raise RuntimeError("Set DASHBOARD_PASSWORD in .env before starting the dashboard")

    def auth(creds: HTTPBasicCredentials = Depends(security)):
        ok = secrets.compare_digest(creds.username.encode(), user.encode()) and \
            secrets.compare_digest(creds.password.encode(), password.encode())
        if not ok:
            raise HTTPException(401, "Wrong username or password", headers={"WWW-Authenticate": "Basic"})

    def csrf(request: Request):
        # A custom header can't be sent cross-site without a CORS preflight, which we never allow.
        if request.headers.get("x-dash") != "1":
            raise HTTPException(403, "Missing X-Dash header")

    def b():
        if state["broker"] is None:
            from ..brokers import make_broker
            state["broker"] = make_broker(settings())
        return state["broker"]

    def closes_for(s: Settings, days: int, ttl: int = 900) -> pd.DataFrame:
        extra = [s.turbo.signal, s.turbo.trade] if s.turbo.enabled else []
        syms = tuple(sorted(set(s.strategy.universe + [s.strategy.safe_asset, "SPY"] + extra)))
        return cache.get(("closes", syms, days, s.data_feed), ttl, lambda: b().daily_closes(list(syms), days))

    def completed(closes: pd.DataFrame) -> pd.DataFrame:
        today = pd.Timestamp.now(tz=NY).tz_localize(None).normalize()
        return closes[closes.index < today]

    @app.exception_handler(Exception)
    async def errors(request, exc):  # show the reason in the UI instead of a blank 500
        return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)

    # ------------------------------------------------------------------ installable app (PWA)
    # These files hold nothing private, so they're served without the password (browsers fetch them that way).
    APP = {"alpaca": ("Paper Trader", "Paper", "paper", "#2563eb"),
           "robinhood": ("Robinhood Trader", "Robinhood", "robinhood", "#0f9d58"),
           "webull": ("Webull Trader", "Webull", "webull", "#d97706")}

    def app_info():
        try:
            br = settings().broker
        except Exception:
            br = "alpaca"
        return APP.get(br, APP["alpaca"])

    @app.get("/manifest.webmanifest")
    def manifest():
        name, short, icon, color = app_info()
        return JSONResponse({
            "id": f"/?app={icon}", "name": name, "short_name": short, "start_url": "/", "scope": "/",
            "display": "standalone", "orientation": "any", "background_color": "#f4f6fa", "theme_color": color,
            "description": "Your trading bots: positions, strategy, accounts and alerts.",
            "icons": [{"src": f"/icons/{icon}-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                      {"src": f"/icons/{icon}-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                      {"src": f"/icons/{icon}-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
        }, media_type="application/manifest+json")

    @app.get("/sw.js")
    def service_worker():
        return FileResponse(STATIC / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/offline.html")
    def offline():
        return FileResponse(STATIC / "offline.html", media_type="text/html")

    @app.get("/icons/{name}")
    def icons(name: str):
        f = STATIC / "icons" / name
        if not (name.endswith(".png") and "/" not in name and ".." not in name and f.exists()):
            raise HTTPException(404)
        return FileResponse(f, media_type="image/png", headers={"Cache-Control": "public, max-age=604800"})

    @app.get("/favicon.ico")
    def favicon():
        return FileResponse(STATIC / "icons" / f"{app_info()[2]}-192.png", media_type="image/png")

    @app.get("/", dependencies=[Depends(auth)])
    def index():
        return FileResponse(STATIC / "index.html")

    # ------------------------------------------------------------------ state
    @app.get("/api/state", dependencies=[Depends(auth)])
    def api_state():
        s = settings()
        fast = {"robinhood": 60, "webull": 180}.get(s.broker, 10)  # be gentle with the brokers' servers (Webull 429s)
        acct = cache.get("acct", fast, lambda: b().account())
        clock = cache.get("clock", 30, lambda: b().clock())
        positions = cache.get("pos", fast, lambda: b().positions_detail())
        j = Journal(s.state_dir)
        runs = [r for r in j.recent_runs(30) if r["kind"] in ("live", "dry")][:1]
        last_targets = runs[0]["targets"] if runs else {}

        eq = acct["equity"]
        for p in positions:
            p["weight"] = p["market_value"] / eq if eq else 0
            p["target"] = last_targets.get(p["symbol"], 0.0)
        for sym, w in last_targets.items():  # targets we don't hold yet
            if not any(p["symbol"] == sym for p in positions):
                positions.append({"symbol": sym, "qty": 0, "market_value": 0, "weight": 0, "target": w,
                                  "price": None, "avg_entry": None, "unrealized_pl": 0, "unrealized_plpc": 0,
                                  "intraday_pl": 0, "change_today": None, "cost_basis": 0})
        positions.sort(key=lambda p: -(p["market_value"] or 0))

        closes = completed(closes_for(s, max(min_history(s.strategy), turbo_min_history(s.turbo)) + 10))
        age = (pd.Timestamp.now(tz=NY).tz_localize(None).normalize() - closes.index[-1]).days
        turbo = None
        if s.turbo.enabled:
            try:
                turbo = turbo_status(closes, s.turbo)
            except Exception as e:  # missing history etc. shouldn't break the page
                turbo = {"error": str(e)}
        gate = check_gates(equity=eq, last_equity=acct["last_equity"], peak_equity=j.peak_equity(),
                           risk=s.risk, state_dir=s.state_dir, market_open=clock["is_open"],
                           data_age_days=age, engage=False)
        peak = max(j.peak_equity(), eq)
        series = j.equity_series()
        start_equity = series[0][1] if series else eq
        last_orders = [o for o in j.recent_orders(50) if runs and o["run_id"] == runs[0]["id"]]
        return {
            "now": datetime.now(NY).isoformat(timespec="seconds"),
            "account": acct, "clock": clock, "positions": positions,
            "invested": sum(p["market_value"] or 0 for p in positions),
            "unrealized_pl": sum(p["unrealized_pl"] or 0 for p in positions),
            "kill": kill_file(s.state_dir).read_text().strip() if kill_file(s.state_dir).exists() else None,
            "dry_run": s.dry_run, "next_run": next_run(s, clock), "broker": s.broker,
            "real_money": is_real_money(s), "mode": mode_label(s),
            "webull_env": s.webull.environment if s.broker == "webull" else None,
            "switcher": switcher(s),
            "last_run": runs[0] if runs else None, "last_rebalance": j.last_rebalance(),
            "last_orders": last_orders, "start_equity": start_equity, "risk_halt": s.risk.drawdown_halt_pct,
            "peak_equity": peak, "drawdown": eq / peak - 1 if peak else 0,
            "gates": {"can_trade": gate.can_trade, "can_buy": gate.can_buy, "reasons": gate.reasons},
            "signals": signal_table(closes, s.strategy), "signal_asof": closes.index[-1].date().isoformat(),
            "strategy": to_dict(s)["strategy"], "turbo_cfg": to_dict(s)["turbo"], "turbo": turbo,
        }

    def switcher(s: Settings) -> dict:
        """Links between the paper (:8088), Robinhood (:8089) and Webull (:8090) dashboards."""
        st = Path(s.state_dir)
        from .. import webull
        from ..config import ROOT
        rh_tokens = st / "robinhood_oauth.json" if s.broker == "robinhood" else ROOT / "state" / "robinhood" / "robinhood_oauth.json"
        return {"current": s.broker, "robinhood_connected": rh_tokens.exists(), "webull_connected": webull.connected(),
                # each dashboard container only mounts its own config, but all share state/
                "webull_bot": s.broker == "webull" or (ROOT / "config.webull.yaml").exists()
                              or (ROOT / "state" / "webull-bot" / "journal.db").exists(),
                "paper_port": int(os.environ.get("DASHBOARD_PAPER_PORT", 8088)),
                "robinhood_port": int(os.environ.get("DASHBOARD_ROBINHOOD_PORT", 8089)),
                "webull_port": int(os.environ.get("DASHBOARD_WEBULL_PORT", 8090))}

    def next_run(s: Settings, clock: dict) -> str:
        hh, mm = map(int, s.schedule.run_time.split(":"))
        now = datetime.now(NY)
        j = Journal(s.state_dir)
        if clock["is_open"]:
            today_run = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
            close = datetime.fromisoformat(clock["next_close"]).astimezone(NY)
            if not j.ran_today(now.date().isoformat()) and today_run < close:
                return max(today_run, now).isoformat(timespec="minutes")
        nxt = datetime.fromisoformat(clock["next_open"]).astimezone(NY)
        if nxt.date() == now.date() and j.ran_today(now.date().isoformat()):
            nxt += timedelta(days=1)
        return nxt.replace(hour=hh, minute=mm, second=0, microsecond=0).isoformat(timespec="minutes")

    # ------------------------------------------------------------------ charts & activity
    @app.get("/api/history", dependencies=[Depends(auth)])
    def api_history(days: int = 260):
        """Recent closes + 200-day average per ETF, for sparklines and trend charts."""
        s = settings()
        n = s.strategy.sma_window
        closes = completed(closes_for(s, max(min_history(s.strategy), turbo_min_history(s.turbo)) + 10))
        out = {}
        for sym in closes.columns:
            px = closes[sym].dropna()
            sm = px.rolling(n, min_periods=n).mean()
            tail = px.iloc[-days:]
            out[sym] = {"t": [int(t.timestamp() * 1000) for t in tail.index],
                        "close": [round(float(v), 4) for v in tail.values],
                        "sma": [None if pd.isna(v) else round(float(v), 4) for v in sm.reindex(tail.index).values]}
        tsym = s.turbo.signal if s.turbo.enabled else None
        if tsym and tsym in closes:
            sm = closes[tsym].rolling(s.turbo.sma_window, min_periods=s.turbo.sma_window).mean()
            out["_turbo_sma"] = [None if pd.isna(v) else round(float(v), 4) for v in sm.reindex(closes[tsym].iloc[-days:].index).values]
        return {"sma_window": n, "series": out}

    @app.get("/api/stock/{symbol}", dependencies=[Depends(auth)])
    def api_stock(symbol: str):
        """One stock or ETF: ~5 years of prices, returns, 52-week range, trend, and what the bot thinks of it."""
        import re
        sym = symbol.upper().strip()
        if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", sym):
            raise HTTPException(400, "Not a valid ticker")
        s = settings()
        try:
            raw = cache.get(("stock", sym), 900, lambda: b().daily_closes([sym], 1300))
        except Exception as e:
            raise HTTPException(404, f"No price history for {sym} ({type(e).__name__})")
        if sym not in raw.columns or raw[sym].dropna().empty:
            raise HTTPException(404, f"No price history for {sym}")
        px = raw[sym].dropna()
        last = float(px.iloc[-1])
        sma50, sma200 = px.rolling(50).mean(), px.rolling(200).mean()

        def ret(n):
            return float(last / px.iloc[-n - 1] - 1) if len(px) > n else None

        def cagr(years):
            n = int(252 * years)
            return float((last / px.iloc[-n - 1]) ** (1 / years) - 1) if len(px) > n else None
        y = px[px.index >= pd.Timestamp(px.index[-1].year, 1, 1)]
        prior = px[px.index < pd.Timestamp(px.index[-1].year, 1, 1)]
        yr = px.iloc[-252:]
        rets = px.pct_change().dropna()
        dd1 = yr / yr.cummax() - 1
        stats = {
            "last_close": last, "last_date": px.index[-1].date().isoformat(),
            "prev_close": float(px.iloc[-2]) if len(px) > 1 else None,
            "returns": {"1W": ret(5), "1M": ret(21), "3M": ret(63), "6M": ret(126),
                        "YTD": float(last / prior.iloc[-1] - 1) if len(prior) and len(y) else None,
                        "1Y": ret(252), "3Y/yr": cagr(3), "5Y/yr": cagr(5)},
            "hi52": float(yr.max()), "lo52": float(yr.min()), "off_high": float(last / yr.max() - 1),
            "sma50": None if pd.isna(sma50.iloc[-1]) else float(sma50.iloc[-1]),
            "sma200": None if pd.isna(sma200.iloc[-1]) else float(sma200.iloc[-1]),
            "vol_1m": float(rets.iloc[-21:].std() * 252 ** 0.5) if len(rets) > 21 else None,
            "vol_1y": float(rets.iloc[-252:].std() * 252 ** 0.5) if len(rets) > 60 else None,
            "max_dd_1y": float(dd1.min()),
            "best_day_1y": float(rets.iloc[-252:].max()), "worst_day_1y": float(rets.iloc[-252:].min()),
        }
        # live price (free IEX feed) and company name, when the data source offers them
        alp = b() if hasattr(b(), "trading") else getattr(b(), "data", None)
        live, name = None, None
        try:
            live = cache.get(("quote", sym), 60, lambda: alp.quote(sym))
        except Exception:
            pass
        try:
            name = cache.get(("name", sym), 86400, lambda: alp.asset_name(sym))
        except Exception:
            pass
        # what the bot thinks of it
        st, tb = s.strategy, s.turbo
        role = ("turbo" if tb.enabled and sym == tb.trade else "safe" if sym == st.safe_asset
                else "core" if sym in st.universe else "signal" if tb.enabled and sym == tb.signal else None)
        bot = {"role": role}
        try:
            if sym in st.universe:
                closes = completed(closes_for(s, max(min_history(st), turbo_min_history(tb)) + 10))
                row = next((r for r in signal_table(closes, st) if r["symbol"] == sym), None)
                if row:
                    bot.update({"row": row, "of": len(st.universe), "top_n": st.top_n,
                                "lookbacks": st.lookbacks, "sma_window": st.sma_window})
            if role == "turbo" or role == "signal":
                closes = completed(closes_for(s, max(min_history(st), turbo_min_history(tb)) + 10))
                bot["turbo"] = turbo_status(closes, tb)
            j = Journal(s.state_dir)
            runs = [r for r in j.recent_runs(30) if r["kind"] in ("live", "dry")][:1]
            bot["target"] = (runs[0]["targets"] or {}).get(sym, 0.0) if runs else None
            held = next((p for p in cache.get("pos", 180 if s.broker == "webull" else 60, lambda: b().positions_detail()) if p["symbol"] == sym), None)
            bot["held"] = held
        except Exception as e:  # the price view should still load
            bot["error"] = str(e)
        step = max(1, len(px) // 900)   # keep the payload small
        idx = list(range(0, len(px), step))
        if idx[-1] != len(px) - 1:
            idx.append(len(px) - 1)
        ser = lambda x: [None if pd.isna(x.iloc[i]) else round(float(x.iloc[i]), 4) for i in idx]
        return {"symbol": sym, "name": name, "live": live, "stats": stats, "bot": bot,
                "series": {"t": [int(px.index[i].timestamp() * 1000) for i in idx], "close": ser(px),
                           "sma50": ser(sma50), "sma200": ser(sma200)}}

    @app.get("/api/stock/{symbol}/extras", dependencies=[Depends(auth)])
    def api_stock_extras(symbol: str):
        """Earnings (Robinhood: next date + beat/miss history) and news (Webull) for one stock. Read-only."""
        import re
        sym = symbol.upper().strip()
        if not re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", sym):
            raise HTTPException(400, "Not a valid ticker")
        out = {"symbol": sym, "earnings": None, "news": None, "errors": {}}
        from ..holdings import RH_STATE
        if (RH_STATE / "robinhood_oauth.json").exists():
            def earn():
                from ..robinhood.broker import find_list
                from ..robinhood.mcp_client import RobinhoodMCP
                rows = find_list(RobinhoodMCP(RH_STATE).call("get_earnings_results", {"symbol": sym}), "results")
                today = datetime.now(NY).date().isoformat()
                q = []
                for r in rows:
                    rep, eps = r.get("report") or {}, r.get("eps") or {}
                    est, act = eps.get("estimate"), eps.get("actual")
                    q.append({"date": rep.get("date"), "timing": rep.get("timing"), "label": f"Q{r.get('quarter')} {r.get('year')}",
                              "estimate": float(est) if est not in (None, "") else None,
                              "actual": float(act) if act not in (None, "") else None})
                q = [x for x in q if x["date"]]
                q.sort(key=lambda x: x["date"])
                nxt = next((x for x in q if x["date"] >= today and x["actual"] is None), None)
                past = [x for x in q if x["actual"] is not None and x["estimate"] is not None][-8:]
                return {"next": nxt, "past": past, "beats": sum(x["actual"] > x["estimate"] for x in past)}
            try:
                out["earnings"] = cache.get(("earn", sym), 6 * 3600, earn)
            except Exception as e:
                out["errors"]["earnings"] = str(e)
        from .. import webull
        if webull.connected():
            try:
                from ..watch import news_for
                out["news"] = cache.get(("news", sym), 1800, lambda: news_for([sym], max_age_days=14).get(sym, []))
            except Exception as e:
                out["errors"]["news"] = str(e)
        return out

    @app.get("/api/watch", dependencies=[Depends(auth)])
    def api_watch():
        from ..watch import latest
        return latest()

    @app.post("/api/watch/run", dependencies=[Depends(auth), Depends(csrf)])
    def api_watch_run():
        """Check holdings now (no Telegram; scheduled runs send)."""
        from ..holdings import all_holdings
        from ..watch import run
        h = cache.get("all_accounts", 300, all_holdings)
        return run(settings(), send=False, holdings=h)

    @app.get("/api/swing", dependencies=[Depends(auth)])
    def api_swing():
        """The paper swing bot: account, positions, today's candidates, trades, weekly reviews."""
        from ..swing import config as swcfg
        from ..swing.engine import resolve_mode
        from ..swing.ledger import Ledger, clean
        from ..swing.report import stats
        try:
            cfg = swcfg.load()
            cfg_err = None
        except Exception as e:
            cfg, cfg_err = swcfg.SwingConfig(), str(e)
        led = Ledger(swcfg.SWING_STATE)
        try:
            mode = resolve_mode(cfg)
        except Exception as e:
            mode = f"error: {e}"
        rev_dir = swcfg.SWING_STATE / "reviews"
        reviews = []
        if rev_dir.exists():
            for f in sorted(rev_dir.glob("*.md"), reverse=True)[:12]:
                reviews.append({"date": f.stem, "text": f.read_text(errors="replace")[:20000]})
        book = led.get("book") or {"cash": cfg.start_cash, "positions": {}, "pending": []}
        return clean({"config": swcfg.to_dict(cfg), "config_error": cfg_err, "mode": mode, "last_date": led.get("last_date"),
                      "start_date": led.get("start_date"), "stats": stats(led), "day": led.last_day(), "book": book,
                      "equity": led.equity_series(), "trades": led.trades(200), "orders": led.orders(60),
                      "events": led.events(30), "reviews": reviews})

    @app.get("/api/equity", dependencies=[Depends(auth)])
    def api_equity(period: str = "1M"):
        tf = {"1D": "5Min", "1W": "1H", "1M": "1D", "3M": "1D", "1A": "1D", "all": "1D"}.get(period)
        if not tf:
            raise HTTPException(400, "bad period")
        hist = cache.get(("hist", period), 60 if period in ("1D", "1W") else 600,
                         lambda: b().portfolio_history(period, tf))
        if hist:
            return {"period": period, "points": [[t * 1000, e] for t, e in hist]}
        # brokers without portfolio history (Robinhood): use the bot's own daily equity journal
        days = {"1D": 2, "1W": 7, "1M": 31, "3M": 92, "1A": 366, "all": 100000}[period]
        cutoff = (datetime.now(NY) - timedelta(days=days)).date().isoformat()
        pts = [[int(pd.Timestamp(d).tz_localize(NY).timestamp() * 1000), e]
               for d, e in Journal(settings().state_dir).equity_series() if d >= cutoff]
        return {"period": period, "points": pts}

    @app.get("/api/all_accounts", dependencies=[Depends(auth)])
    def api_all_accounts(refresh: int = 0):
        """Every connected brokerage account (Robinhood + Webull), view-only."""
        from ..holdings import all_holdings, sources
        if not any(sources().values()):
            raise HTTPException(404, "No brokerage connected yet (Connect Robinhood.cmd / Connect Webull.cmd)")
        if refresh:
            cache._d.pop("all_accounts", None)
        return cache.get("all_accounts", 300, all_holdings)

    @app.get("/api/activity", dependencies=[Depends(auth)])
    def api_activity():
        s = settings()
        j = Journal(s.state_dir)
        return {"runs": j.recent_runs(60), "journal_orders": j.recent_orders(100),
                "broker_orders": cache.get("orders", 120 if s.broker == "webull" else 20, lambda: b().recent_orders(50))}

    # ------------------------------------------------------------------ settings
    @app.get("/api/config", dependencies=[Depends(auth)])
    def api_config():
        return to_dict(settings())

    @app.post("/api/config", dependencies=[Depends(auth), Depends(csrf)])
    async def api_save_config(request: Request):
        new = await request.json()
        old = to_dict(settings())
        try:
            s = save_config(new, config_path)
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e))
        changes = diff(old, to_dict(s))
        if changes:
            j = Journal(settings().state_dir)
            j.log_run("config", cache.get("acct", 10, lambda: b().account())["equity"], False, None,
                      ["Settings changed from dashboard:"] + changes)
            notify.send(s, "⚙️ Settings changed from dashboard:\n" + "\n".join(changes))
        return {"ok": True, "changes": changes, "config": to_dict(s)}

    @app.post("/api/preview", dependencies=[Depends(auth), Depends(csrf)])
    async def api_preview(request: Request):
        """What the bot would do right now with the given (unsaved) settings. Places nothing."""
        body = await request.json()
        s = with_overrides(settings(), body.get("config"))
        acct, j = b().account(), Journal(s.state_dir)
        positions = {p["symbol"]: p["market_value"] for p in b().positions_detail()}
        closes = completed(closes_for(s, max(min_history(s.strategy), turbo_min_history(s.turbo)) + 10))
        frac = 0.0
        if s.turbo.enabled:
            f = turbo_fraction(closes, s.turbo).iloc[-1]
            frac = 0.0 if pd.isna(f) else float(f)
        targets = combine(target_weights(closes, s.strategy), frac, s.turbo, s.strategy.safe_asset)
        age = (pd.Timestamp.now(tz=NY).tz_localize(None).normalize() - closes.index[-1]).days
        gate = check_gates(equity=acct["equity"], last_equity=acct["last_equity"], peak_equity=j.peak_equity(),
                           risk=s.risk, state_dir=s.state_dir, market_open=True, data_age_days=age, engage=False)
        orders = plan_orders(target=targets, positions=positions, equity=acct["equity"], cash=acct["cash"],
                             risk=s.risk, safe_asset=s.strategy.safe_asset, can_buy=gate.can_buy,
                             exempt=(s.turbo.trade,) if s.turbo.enabled else ())
        return {"targets": targets, "orders": [o.__dict__ for o in orders], "gates": gate.reasons,
                "signals": signal_table(closes, s.strategy)}

    @app.post("/api/backtest", dependencies=[Depends(auth), Depends(csrf)])
    async def api_backtest(request: Request):
        body = await request.json()
        s = with_overrides(settings(), body.get("config"))
        start = pd.Timestamp(body.get("start", "2016-01-01"))
        days = (pd.Timestamp.now() - start).days + 400
        closes = closes_for(s, int(days / 1.6), ttl=6 * 3600)
        r = run_backtest(closes, s, cost_bps=float(body.get("cost_bps", 5)), start=start)
        wk = pd.concat([r.equity, r.benchmark], axis=1).resample("W").last().dropna()
        cfg = to_dict(s)
        exp_id = Journal(settings().state_dir).log_experiment(
            "backtest", settings_label(cfg), cfg, {"start": str(start.date()), "cost_bps": float(body.get("cost_bps", 5))},
            {"strategy": r.stats, "benchmark": r.bench_stats})
        return {"experiment_id": exp_id, "stats": r.stats, "bench_stats": r.bench_stats,
                "series": {"strategy": [[int(t.timestamp() * 1000), v] for t, v in wk.iloc[:, 0].items()],
                           "benchmark": [[int(t.timestamp() * 1000), v] for t, v in wk.iloc[:, 1].items()]},
                "held": {k: float(v) for k, v in (r.weights > 0.01).mean().sort_values(ascending=False).items() if v > 0}}

    @app.post("/api/walkforward", dependencies=[Depends(auth), Depends(csrf)])
    async def api_walkforward(request: Request):
        from ..walkforward import verdict, walk_forward
        body = await request.json()
        s = with_overrides(settings(), body.get("config"))
        start = pd.Timestamp(body.get("start", "2016-01-01"))
        days = (pd.Timestamp.now() - start).days + 400
        closes = closes_for(s, int(days / 1.6), ttl=6 * 3600)
        try:
            r = walk_forward(closes, s, train_years=int(body.get("train_years", 3)),
                             test_years=int(body.get("test_years", 1)),
                             cost_bps=float(body.get("cost_bps", 5)), start=start)
        except ValueError as e:
            raise HTTPException(400, str(e))
        wk = lambda eq: [[int(t.timestamp() * 1000), v] for t, v in eq.resample("W").last().dropna().items()]
        cfg = to_dict(s)
        exp_id = Journal(settings().state_dir).log_experiment(
            "walkforward", settings_label(cfg), cfg,
            {"start": str(start.date()), "cost_bps": float(body.get("cost_bps", 5)),
             "train_years": int(body.get("train_years", 3)), "test_years": int(body.get("test_years", 1))},
            {**r.stats, "verdict": verdict(r), "hindsight_label": r.hindsight_label, "folds": len(r.folds)})
        return {"experiment_id": exp_id, "stats": r.stats, "folds": r.folds, "hindsight_label": r.hindsight_label,
                "grid_size": r.grid_size, "verdict": verdict(r),
                "series": {"out_of_sample": wk(r.oos_equity), "hindsight": wk(r.hindsight_equity),
                           "current": wk(r.current_equity), "benchmark": wk(r.benchmark)}}

    @app.get("/api/experiments", dependencies=[Depends(auth)])
    def api_experiments():
        return {"experiments": Journal(settings().state_dir).experiments(), "current": to_dict(settings())}

    @app.post("/api/experiments/{exp_id}/note", dependencies=[Depends(auth), Depends(csrf)])
    async def api_experiment_note(exp_id: int, request: Request):
        body = await request.json()
        if not Journal(settings().state_dir).set_experiment_note(exp_id, str(body.get("note", ""))):
            raise HTTPException(404, "No such experiment")
        return {"ok": True}

    @app.post("/api/experiments/{exp_id}/delete", dependencies=[Depends(auth), Depends(csrf)])
    def api_experiment_delete(exp_id: int):
        if not Journal(settings().state_dir).delete_experiment(exp_id):
            raise HTTPException(404, "No such experiment")
        return {"ok": True}

    def with_overrides(base: Settings, cfg: dict | None) -> Settings:
        if not cfg:
            return base
        try:
            s = parse_raw(coerce(cfg))
        except (ValueError, TypeError) as e:
            raise HTTPException(400, str(e))
        s.state_dir, s.api_key, s.secret_key = base.state_dir, base.api_key, base.secret_key
        return s

    # ------------------------------------------------------------------ controls
    @app.post("/api/kill", dependencies=[Depends(auth), Depends(csrf)])
    async def api_kill(request: Request):
        body = await request.json()
        s = settings()
        kill_file(s.state_dir).write_text(f"Kill from dashboard at {datetime.now(NY):%Y-%m-%d %H:%M} ET\n")
        msg = "🛑 Kill switch ON (dashboard)."
        if body.get("flatten"):
            b().flatten()
            msg += " All positions closed and open orders canceled."
        Journal(s.state_dir).log_run("control", b().account()["equity"], False, None, [msg])
        notify.send(s, msg)
        return {"ok": True, "message": msg}

    @app.post("/api/resume", dependencies=[Depends(auth), Depends(csrf)])
    async def api_resume(request: Request):
        body = await request.json()
        s = settings()
        kill_file(s.state_dir).unlink(missing_ok=True)
        j = Journal(s.state_dir)
        notes = ["✅ Kill switch off (dashboard)."]
        if body.get("reset_peak"):
            j.db.execute("DELETE FROM equity")
            j.db.commit()
            notes.append("Peak equity reset.")
        j.log_run("control", b().account()["equity"], False, None, notes)
        notify.send(s, " ".join(notes))
        return {"ok": True}

    return app


def diff(old: dict, new: dict, prefix: str = "") -> list[str]:
    out = []
    for k in new:
        a, c = old.get(k), new[k]
        if isinstance(c, dict):
            out += diff(a or {}, c, f"{prefix}{k}.")
        elif a != c:
            out.append(f"{prefix}{k}: {a} → {c}")
    return out

"""Holdings watch: read-only alerts about the stocks you own in Robinhood and Webull.

What it looks for (each alert is sent to Telegram once):
  - Earnings coming up within `earnings_days`, and a reminder the day before
  - Big daily moves: |change| >= move_pct, or >= move_sigma x the stock's usual daily move
  - Trend breaks: closing below (or back above) the 200-day average
  - New 52-week highs and lows
  - Concentration: one stock above concentration_pct of everything you own
News headlines (Webull) are attached to big moves. Prices come from Alpaca (free IEX snapshot + daily
history), earnings from Robinhood. Nothing here places or changes orders.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import notify
from .config import ROOT, Settings

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")
STATE = ROOT / "state" / "watch"
ICON = {"earnings": "📅", "move_up": "🚀", "move_down": "📉", "below200": "⚠️", "above200": "✅",
        "high52": "🏔️", "low52": "🕳️", "concentration": "⚖️"}
ORDER = ["earnings", "move_down", "move_up", "below200", "above200", "low52", "high52", "concentration"]


# ----------------------------------------------------------------------------- inputs
def owned(h: dict) -> dict[str, dict]:
    """symbol -> {value, accounts, bot} across every connected account."""
    out: dict[str, dict] = {}
    for a in h.get("accounts", []):
        tag = f"{'RH' if a.get('broker') == 'robinhood' else 'WB'} …{a.get('last4')}"
        for p in a.get("positions", []):
            o = out.setdefault(p["symbol"], {"symbol": p["symbol"], "value": 0.0, "accounts": [], "bot": False})
            o["value"] += p.get("value") or 0.0
            o["accounts"].append(tag)
            o["bot"] = o["bot"] or bool(p.get("bot"))
    return out


def _alpaca(s: Settings):
    """Price data only. Uses the swing paper account's keys when present (data is the same from any account),
    so alerts keep working even if the main bot's keys are being replaced."""
    import copy
    import os
    from .broker import AlpacaBroker
    k, v = os.environ.get("ALPACA_SWING_API_KEY", "").strip(), os.environ.get("ALPACA_SWING_SECRET_KEY", "").strip()
    if k and v:
        s = copy.copy(s)
        s.api_key, s.secret_key = k, v
    return AlpacaBroker(s)


def snapshots(alp, syms: list[str]) -> dict[str, dict]:
    """Latest daily bar vs the previous one (free IEX feed)."""
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockSnapshotRequest
    out = {}

    def take(batch):
        for sym, sn in alp.data.get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=batch, feed=DataFeed.IEX)).items():
            db, pb = getattr(sn, "daily_bar", None), getattr(sn, "previous_daily_bar", None)
            if db and pb and pb.close:
                out[sym] = {"close": float(db.close), "prev": float(pb.close),
                            "date": db.timestamp.astimezone(NY).date().isoformat()}
    for i in range(0, len(syms), 100):
        batch = syms[i:i + 100]
        try:
            take(batch)
        except Exception:  # one odd symbol (OTC, delisted) can fail the batch: retry one by one
            for s1 in batch:
                try:
                    take([s1])
                except Exception:
                    pass
    return out


def history(alp, syms: list[str], days: int = 270) -> pd.DataFrame:
    frames = []
    for i in range(0, len(syms), 100):
        try:
            frames.append(alp.daily_closes(syms[i:i + 100], days))
        except Exception as e:
            log.warning("history batch failed: %s", e)
    return pd.concat(frames, axis=1) if frames else pd.DataFrame()


def earnings_calendar(syms: list[str], days: int) -> dict[str, dict]:
    """symbol -> {date, timing, estimate} for reports in the next `days` days (Robinhood)."""
    from .holdings import RH_STATE
    from .robinhood.broker import find_list
    from .robinhood.mcp_client import RobinhoodMCP
    if not (RH_STATE / "robinhood_oauth.json").exists() or not syms:
        return {}
    m = RobinhoodMCP(RH_STATE)
    res = m.call_many([("get_earnings_calendar", {"symbols": syms[i:i + 25], "days": max(1, min(31, days))})
                       for i in range(0, len(syms), 25)])
    out = {}
    for r in res:
        if isinstance(r, Exception):
            log.warning("earnings calendar failed: %s", r)
            continue
        for e in find_list(r, "results"):
            rep = e.get("report") or {}
            if e.get("symbol") and rep.get("date"):
                est = (e.get("eps") or {}).get("estimate")
                out[e["symbol"]] = {"date": rep["date"], "timing": rep.get("timing"),
                                    "estimate": float(est) if est not in (None, "") else None}
    return out


NEWS_RE = re.compile(r"\[\d+\]\s*\n(.*?)(?=\n\[\d+\]\s*\n|\Z)", re.S)


def parse_news(text, sym: str, max_age_days: int = 4, limit: int = 3) -> list[dict]:
    """Headlines from Webull's get_stock_news text that are actually about `sym`."""
    if not isinstance(text, str):
        return []
    items = []
    for block in NEWS_RE.findall(text):
        f = {}
        for line in block.splitlines():
            if ":" in line:
                k, v = line.strip().split(":", 1)
                f[k.strip()] = v.strip()
        title = f.get("title", "")
        rel = f.get("related_symbols", "")
        if not title or not (re.search(rf"\b{re.escape(sym)}\b", rel) or re.search(rf"\b{re.escape(sym)}\b", title)):
            continue
        try:
            when = datetime.fromisoformat(f.get("publish_time", "").replace("+0000", "+00:00"))
        except ValueError:
            when = None
        if when and datetime.now(when.tzinfo) - when > timedelta(days=max_age_days):
            continue
        items.append({"title": title, "source": f.get("source"), "url": f.get("url"),
                      "time": when.isoformat() if when else None, "sentiment": (f.get("sentiment") or "").lower() or None})
        if len(items) >= limit:
            break
    return items


def news_for(syms: list[str], max_age_days: int = 4) -> dict[str, list[dict]]:
    from . import webull
    if not syms or not webull.connected():
        return {}
    m = webull.WebullMCP(toolsets="market-data")

    async def go(call):
        out = {}
        for sym in syms:
            try:
                out[sym] = parse_news(await call("get_stock_news", {"symbol": sym}), sym, max_age_days)
            except Exception as e:
                log.warning("news for %s failed: %s", sym, e)
        return out
    return m.session(go)


# ----------------------------------------------------------------------------- rules
def price_alerts(sym: str, hist: pd.Series | None, snap: dict | None, cfg) -> list[dict]:
    out = []
    if snap is None:
        return out
    px = hist.dropna() if hist is not None else pd.Series(dtype=float)
    day = snap["date"]
    if len(px) and px.index[-1].date().isoformat() < day:
        px = pd.concat([px, pd.Series([snap["close"]], index=[pd.Timestamp(day)])])
    ret = snap["close"] / snap["prev"] - 1
    dd = pd.Timestamp(day)
    nice = f"{dd.strftime('%a %b')} {dd.day}"
    sigma = px.pct_change().iloc[-21:-1].std() if len(px) > 25 else None
    big = abs(ret) >= cfg.move_pct or (sigma and abs(ret) >= max(0.03, cfg.move_sigma * sigma))
    if big:
        usual = f" (a usual day is ±{sigma:.1%})" if sigma else ""
        out.append({"key": f"move:{sym}:{day}", "kind": "move_up" if ret > 0 else "move_down", "symbol": sym,
                    "text": f"{sym} {ret:+.1%} on {nice}{usual}", "change": ret, "date": day})
    if len(px) >= 202:
        sma = px.rolling(200).mean()
        a0, a1 = px.iloc[-2] >= sma.iloc[-2], px.iloc[-1] >= sma.iloc[-1]
        if a0 and not a1:
            out.append({"key": f"x200:{sym}:{day}:down", "kind": "below200", "symbol": sym, "date": day,
                        "text": f"{sym} closed below its 200-day average (${sma.iloc[-1]:,.2f}) — its long-term uptrend is in question"})
        elif a1 and not a0:
            out.append({"key": f"x200:{sym}:{day}:up", "kind": "above200", "symbol": sym, "date": day,
                        "text": f"{sym} closed back above its 200-day average (${sma.iloc[-1]:,.2f})"})
    if len(px) >= 200:
        yr = px.iloc[-252:]
        wk = pd.Timestamp(day).strftime("%G-W%V")   # at most one high/low alert per stock per week
        if px.iloc[-1] >= yr.max():
            out.append({"key": f"hi52:{sym}:{wk}", "kind": "high52", "symbol": sym, "date": day,
                        "text": f"{sym} hit a new 52-week high (${px.iloc[-1]:,.2f})"})
        elif px.iloc[-1] <= yr.min():
            out.append({"key": f"lo52:{sym}:{wk}", "kind": "low52", "symbol": sym, "date": day,
                        "text": f"{sym} hit a new 52-week low (${px.iloc[-1]:,.2f})"})
    return out


def earnings_alerts(cal: dict[str, dict], today: date, cfg) -> list[dict]:
    out = []
    for sym, e in cal.items():
        try:
            d = date.fromisoformat(e["date"])
        except ValueError:
            continue
        n = (d - today).days
        if n < 0 or n > cfg.earnings_days:
            continue
        when = {"am": "before the open", "pm": "after the close"}.get(e.get("timing") or "", "")
        label = "today" if n == 0 else "tomorrow" if n == 1 else f"in {n} days"
        text = f"{sym} reports earnings {label}, {d.strftime('%a %b')} {d.day}{' ' + when if when else ''}"
        if e.get("estimate") is not None:
            text += f" (expected EPS ${e['estimate']:.2f})"
        out.append({"key": f"earn:{sym}:{e['date']}", "kind": "earnings", "symbol": sym, "date": e["date"], "text": text})
        if n <= 1:   # one more nudge right before
            out.append({"key": f"earn1:{sym}:{e['date']}", "kind": "earnings", "symbol": sym, "date": e["date"], "text": text})
    return out


def concentration_alerts(own: dict[str, dict], cfg, today: date) -> list[dict]:
    total = sum(o["value"] for o in own.values())
    out = []
    for sym, o in own.items():
        w = o["value"] / total if total > 0 else 0
        if w >= cfg.concentration_pct:
            out.append({"key": f"conc:{sym}:{today.strftime('%Y-%m')}", "kind": "concentration", "symbol": sym,
                        "date": today.isoformat(),
                        "text": f"{sym} is {w:.0%} of everything you own (${o['value']:,.0f}) — a big bet on one stock"})
    return out


# ----------------------------------------------------------------------------- run
def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def format_message(alerts: list[dict]) -> str:
    lines = [f"🔔 Holdings watch — {datetime.now(NY).strftime('%a %b %d, %I:%M %p').replace(' 0', ' ')}"]
    seen = set()
    for a in sorted(alerts, key=lambda a: (ORDER.index(a["kind"]) if a["kind"] in ORDER else 99, a["symbol"])):
        if a["text"] in seen:
            continue
        seen.add(a["text"])
        lines.append(f"{ICON.get(a['kind'], '•')} {a['text']}")
        for n in (a.get("news") or [])[:2]:
            lines.append(f"    📰 {n['title']} ({n.get('source') or 'news'})")
    lines.append("View only — nothing was traded.")
    return "\n".join(lines)


def run(s: Settings, send: bool = True, holdings: dict | None = None) -> dict:
    """Check every holding once. Sends only alerts not sent before (when send=True)."""
    cfg = s.watch
    STATE.mkdir(parents=True, exist_ok=True)
    today = datetime.now(NY).date()
    errors: dict[str, str] = {}
    if holdings is None:
        from .holdings import all_holdings
        holdings = all_holdings()
    errors.update({f"holdings:{k}": v for k, v in (holdings.get("errors") or {}).items()})
    own = owned(holdings)
    syms = sorted(own)
    alerts: list[dict] = []
    if syms:
        try:
            alp = _alpaca(s)
            snaps, hist = snapshots(alp, syms), history(alp, syms)
            for sym in syms:
                alerts += price_alerts(sym, hist[sym] if sym in hist.columns else None, snaps.get(sym), cfg)
        except Exception as e:
            log.exception("watch prices failed")
            errors["prices"] = str(e)
        cal = {}
        try:
            cal = earnings_calendar(syms, max(cfg.earnings_days, 14))
            alerts += earnings_alerts(cal, today, cfg)
        except Exception as e:
            log.exception("watch earnings failed")
            errors["earnings"] = str(e)
        alerts += concentration_alerts(own, cfg, today)
        movers = sorted({a["symbol"] for a in alerts if a["kind"] in ("move_up", "move_down", "below200", "low52")})
        if cfg.news and movers:
            try:
                news = news_for(movers[:cfg.max_news_symbols])
                for a in alerts:
                    if a["kind"] in ("move_up", "move_down", "below200", "low52"):
                        a["news"] = news.get(a["symbol"], [])
            except Exception as e:
                log.warning("watch news failed: %s", e)
                errors["news"] = str(e)
    else:
        cal = {}
    for a in alerts:
        a["accounts"] = own.get(a["symbol"], {}).get("accounts", [])
    sent = _read(STATE / "sent.json", {})
    new = [a for a in alerts if a["key"] not in sent]
    # one message per run; the 'earn1' duplicate text only goes out when its own key is new
    if send and new:
        notify.send(s, format_message(new))
        for a in new:
            sent[a["key"]] = today.isoformat()
        cutoff = (today - timedelta(days=60)).isoformat()
        sent = {k: v for k, v in sent.items() if v >= cutoff}
        (STATE / "sent.json").write_text(json.dumps(sent))
    shown = {}
    for a in alerts:   # dashboard list: one line per key family (drop the 'earn1' reminder duplicate)
        if not a["key"].startswith("earn1:"):
            shown[a["key"]] = a
    latest = {"asof": datetime.now(NY).isoformat(timespec="seconds"), "alerts": list(shown.values()),
              "earnings": cal, "watched": len(syms), "errors": errors, "new": len(new)}
    (STATE / "latest.json").write_text(json.dumps(latest, default=str))
    return latest


def latest() -> dict:
    return _read(STATE / "latest.json", {"asof": None, "alerts": [], "earnings": {}, "watched": 0, "errors": {}})


def due_times(s: Settings, now: datetime, done: set) -> list[str]:
    """Scheduled watch times (ET, weekdays) that have passed today and haven't run yet."""
    if now.weekday() >= 5 or not s.watch.enabled:
        return []
    out = []
    for t in s.watch.times:
        hh, mm = map(int, t.split(":"))
        key = f"{now.date().isoformat()} {t}"
        if now.hour * 60 + now.minute >= hh * 60 + mm and key not in done:
            out.append(key)
    return out

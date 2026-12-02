"""Webull, view-only: read balances and positions with your Webull OpenAPI App Key.

Put WEBULL_APP_KEY and WEBULL_APP_SECRET in .env (Webull Developer Console > Access
Credentials > API Keys, Trading API, Retail Individual Mode). Then run
`python -m trader webull login` (or double-click "Connect Webull.cmd") and approve the
request in the Webull app if 2FA is on. The token is saved in state/webull/ and lasts
15 days, refreshing on use.

Talks to Webull's official local MCP server (package `webull-openapi-mcp`) over stdio,
launched with only the `account` toolset so no trading tools exist. NEVER_CALL is a
second guard on top of that: this module never places, cancels or changes orders.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio

from .config import ROOT
from .robinhood.broker import _num, find_list, pick
from .robinhood.mcp_client import parse_result

STATE_DIR = ROOT / "state" / "webull"
NEVER_CALL = ("place", "cancel", "modify", "replace", "submit", "create_order", "preview")  # read-only guard
SERVER_MODULE = "webull_openapi_mcp"
# Every server start logs in to api.webull.com, and Webull answers HTTP 429 when that happens too often.
# All containers share state/, so one gate file spaces server starts out across the bots, dashboards and alerts,
# and while the bot is placing orders everyone else waits their turn.
GATE_FILE = ROOT / "state" / "webull" / ".gate"
BUSY_FILE = ROOT / "state" / "webull" / ".bot_trading"
MIN_GAP_S = 6.0      # seconds between Webull server starts, across all processes
BUSY_FOR_S = 900     # a busy flag older than this is stale (bot crashed mid-run)
LOGIN_CMD = "python -m trader webull login"


def _refuse_trading(tool: str) -> None:
    if any(w in tool.lower() for w in NEVER_CALL):
        raise PermissionError(f"Webull integration is view-only; refusing to call {tool}")


SANDBOX_STATE_DIR = ROOT / "state" / "webull-sandbox"


def _keys(environment: str = "prod") -> tuple[str, str]:
    pre = "WEBULL_SANDBOX_APP_" if environment == "sandbox" else "WEBULL_APP_"
    return os.environ.get(pre + "KEY", "").strip(), os.environ.get(pre + "SECRET", "").strip()


def connected(environment: str = "prod") -> bool:
    """True once the App Key and Secret (live, or sandbox) are in .env."""
    key, secret = _keys(environment)
    return bool(key and secret)


def token_dir(environment: str = "prod") -> Path:
    return SANDBOX_STATE_DIR if environment == "sandbox" else STATE_DIR


def mark_busy(on: bool = True) -> None:
    """The trading bot holds Webull: dashboards and alerts back off until it's done."""
    try:
        if on:
            BUSY_FILE.parent.mkdir(parents=True, exist_ok=True)
            BUSY_FILE.write_text(str(os.getpid()))
        else:
            BUSY_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def bot_busy() -> bool:
    import time
    try:
        return time.time() - BUSY_FILE.stat().st_mtime < BUSY_FOR_S
    except OSError:
        return False


def wait_turn(priority: bool = False) -> None:
    """Block until MIN_GAP_S has passed since the last Webull server start (any process), then claim the slot.
    Non-priority callers (dashboards, alerts) get an error while the bot is trading instead of competing with it."""
    import time
    if not priority and bot_busy():
        raise RuntimeError("Webull is busy placing the bot's orders; try again in a few minutes")
    try:
        GATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(GATE_FILE, "a+") as f:
            try:
                import fcntl
                fcntl.flock(f, fcntl.LOCK_EX)
            except ImportError:   # Windows command line: best effort, no lock
                pass
            f.seek(0)
            try:
                last = float(f.read().strip() or 0)
            except ValueError:
                last = 0.0
            wait = last + MIN_GAP_S - time.time()
            if 0 < wait <= MIN_GAP_S:
                time.sleep(wait)
            f.seek(0)
            f.truncate()
            f.write(f"{time.time():.3f}")
            f.flush()
    except OSError:
        pass


def is_rate_limited(text: Any) -> bool:
    return bool(re.search(r"too many requests|\b429\b|rate-limit", str(text), re.I))


def server_env(state_dir: Path = STATE_DIR, *, environment: str = "prod", toolsets: str = "account",
               whitelist: list[str] | None = None, max_order_usd: float | None = None) -> dict[str, str]:
    """Environment for the Webull server. Default: live US account, account tools only (view-only)."""
    key, secret = _keys(environment)
    if not (key and secret):
        pre = "WEBULL_SANDBOX_APP_" if environment == "sandbox" else "WEBULL_APP_"
        raise RuntimeError(f"Webull isn't set up: add {pre}KEY and {pre}SECRET to .env")
    Path(state_dir).mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "WEBULL_APP_KEY": key, "WEBULL_APP_SECRET": secret,
           "WEBULL_REGION_ID": "us", "WEBULL_ENVIRONMENT": "uat" if environment == "sandbox" else "prod",
           "WEBULL_TOOLSETS": toolsets, "WEBULL_TOKEN_DIR": str(state_dir)}
    if whitelist:   # Webull's own server refuses orders for any other symbol
        env["WEBULL_SYMBOL_WHITELIST"] = ",".join(sorted(set(whitelist)))
    if max_order_usd:
        env["WEBULL_MAX_ORDER_NOTIONAL_USD"] = str(float(max_order_usd))
    return env


class WebullMCP:
    """Synchronous, read-only wrapper around the local Webull MCP server (one short session per call)."""

    LOGIN_CMD = LOGIN_CMD

    def __init__(self, state_dir: Path | None = None, *, environment: str = "prod", toolsets: str = "account",
                 allow: tuple[str, ...] = (), whitelist: list[str] | None = None, max_order_usd: float | None = None,
                 priority: bool = False):
        self.environment = environment
        self.priority = priority   # True only for the trading bot while it places orders
        self.state_dir = Path(state_dir) if state_dir else token_dir(environment)
        self.toolsets, self.allow = toolsets, frozenset(allow)
        self.whitelist, self.max_order_usd = whitelist, max_order_usd
        self._tools: dict[str, dict] | None = None

    def _guard(self, tool: str) -> None:
        if tool not in self.allow:   # only the exact tools a trading client was given; everything else read-only
            _refuse_trading(tool)

    def _params(self):
        from mcp import StdioServerParameters
        env = server_env(self.state_dir, environment=self.environment, toolsets=self.toolsets,
                         whitelist=self.whitelist, max_order_usd=self.max_order_usd)
        return StdioServerParameters(command=sys.executable, args=["-m", SERVER_MODULE, "serve"],
                                     env=env, cwd=str(self.state_dir))

    async def _session_call(self, fn):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        async with stdio_client(self._params()) as (r, w):
            async with ClientSession(r, w) as session:
                await session.initialize()
                return await fn(session)

    def _run(self, fn, retries: int = 2):
        """Run one server session. Webull's helper gives api.webull.com only 5 s at startup and quits on a slow
        connection ("Connection closed"), so that case is retried a couple of times."""
        import time
        for attempt in range(retries + 1):
            wait_turn(self.priority)
            try:
                return anyio.run(self._session_call, fn)
            except BaseException as e:  # unwrap anyio exception groups for a readable message
                inner = e
                while hasattr(inner, "exceptions") and inner.exceptions:
                    inner = inner.exceptions[0]
                if isinstance(inner, (KeyboardInterrupt, SystemExit)):
                    raise inner
                transient = "Connection closed" in str(inner) or "timed out" in str(inner).lower()
                if transient and attempt < retries:
                    time.sleep((10 if self.priority else 3) * (attempt + 1))
                    continue
                raise RuntimeError(f"Webull error: {type(inner).__name__}: {inner}"
                                   + (" (Webull didn't answer in time; check the internet connection)" if transient else "")) from e

    def tools(self) -> dict[str, dict]:
        """{tool name: {"description": ..., "input_schema": {...}}} (cached)."""
        if self._tools is None:
            async def go(session):
                res = await session.list_tools()
                return {t.name: {"description": t.description or "", "input_schema": t.inputSchema or {}}
                        for t in res.tools}
            self._tools = self._run(go)
        return self._tools

    def call(self, tool: str, args: dict | None = None) -> Any:
        result = self.call_many([(tool, args)])[0]
        if isinstance(result, Exception):
            raise result
        return result

    def call_many(self, pairs: list[tuple[str, dict | None]]) -> list[Any]:
        """[(tool, args), ...] over ONE session -> [result or Exception, ...]."""
        for tool, _ in pairs:
            self._guard(tool)

        async def go(session):
            out = []
            for tool, args in pairs:
                try:
                    res = await session.call_tool(tool, {k: v for k, v in (args or {}).items() if v is not None})
                    data = parse_result(res)
                    out.append(RuntimeError(f"{tool} failed: {data}") if getattr(res, "isError", False) else data)
                except Exception as e:  # one failed lookup shouldn't sink the rest
                    out.append(e)
            return out
        return self._run(go)


    def session(self, fn):
        """Run `await fn(call)` inside ONE server session (one process start, one token check).
        `call(tool, args)` is read-only guarded and raises on Webull error replies."""
        async def go(session):
            if self._tools is None:
                res = await session.list_tools()
                self._tools = {t.name: {"description": t.description or "", "input_schema": t.inputSchema or {}}
                               for t in res.tools}

            async def call(tool, args=None):
                self._guard(tool)
                res = await session.call_tool(tool, {k: v for k, v in (args or {}).items() if v is not None})
                data = parse_result(res)
                if getattr(res, "isError", False) or looks_like_error(data):
                    raise RuntimeError(f"{tool} failed: {short_error(data)}")
                return data
            return await fn(call)
        return self._run(go)


_ERR_RE = re.compile(r"(server error|error_code|too many requests|http status: ?[45]\d\d|unauthori[sz]ed|token .*(expired|invalid))", re.I)


def looks_like_error(data: Any) -> bool:
    """The Webull MCP often returns failures as plain text instead of isError=True."""
    if isinstance(data, dict):
        return bool(data.get("error_code") or data.get("error") or (data.get("_error")))
    if isinstance(data, str):
        return bool(_ERR_RE.search(data))
    return False


def short_error(data: Any) -> str:
    txt = str(data)
    if re.search(r"too many requests|429", txt, re.I):
        detail = re.sub(r"\s+", " ", re.sub(r"⚠️[^\n]*\n?", "", txt)).strip()[:220]
        return f"Webull is rate-limiting requests (HTTP 429). Webull said: {detail}"
    if re.search(r"unauthori[sz]ed|token", txt, re.I):
        return "Webull token missing or expired - run 'Connect Webull.cmd' again"
    return txt[:200]


_KV_RE = re.compile(r"([A-Za-z][A-Za-z0-9 &/()]*?):\s*(.*?)(?=\s{2,}[A-Za-z][A-Za-z0-9 &/()]*?:|$)")


def _key(k: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", k.strip().lower()).strip("_")


def _kv(line: str) -> dict:
    line = re.sub(r"^\s*\d+\.\s*", "", line.strip())
    return {_key(k): (None if v.strip() in ("", "N/A") else v.strip()) for k, v in _KV_RE.findall(line)}


def text_rows(data: Any, marker: str, rename: dict | None = None) -> Any:
    """The local Webull MCP answers in text ('Symbol: MP  Qty: 3  ...' per line). Turn that into dicts."""
    if not isinstance(data, str):
        return data
    rows = []
    for line in data.splitlines():
        if marker in line:
            r = _kv(line)
            for a, b in (rename or {}).items():
                if a in r:
                    r[b] = r.pop(a)
            rows.append(r)
    return {"list": rows}


def text_balance(data: Any) -> Any:
    """Top-level 'Key:   value' lines of the balance reply (stops at the per-currency '---' section)."""
    if not isinstance(data, str):
        return data
    out = {}
    for line in data.splitlines():
        if "---" in line:
            break
        if ":" in line and not line.lstrip().startswith(("⚠", "===")):
            k, v = line.split(":", 1)
            v = v.strip()
            out.setdefault(_key(k), None if v in ("", "N/A") else v)
    return out


def login(state_dir: Path | None = None, environment: str = "prod") -> int:
    """Create the Webull API token (approve in the Webull app if 2FA is on). Returns the exit code."""
    state_dir = Path(state_dir) if state_dir else token_dir(environment)
    return subprocess.call([sys.executable, "-m", SERVER_MODULE, "auth"],
                           env=server_env(state_dir, environment=environment), cwd=str(state_dir))


def _find_tool(tools: dict, must: tuple[str, ...], any_of: tuple[str, ...] = ()) -> str | None:
    names = sorted(tools)
    for n in names:
        low = n.lower()
        if all(m in low for m in must) and (not any_of or any(a in low for a in any_of)) \
                and not any(w in low for w in NEVER_CALL):
            return n
    return None


def _acct_param(schema: dict) -> str | None:
    props = (schema or {}).get("properties", {}) or {}
    for k in props:
        if "account" in k.lower():
            return k
    return None


class WebullView:
    def __init__(self, mcp: WebullMCP | None = None):
        self.mcp = mcp or WebullMCP()

    def _tools(self) -> dict:
        tools = self.mcp.tools()
        t_list = _find_tool(tools, ("account",), ("list", "accounts", "get_account_info", "profile"))
        t_bal = _find_tool(tools, ("balance",)) or _find_tool(tools, ("asset",)) or _find_tool(tools, ("account", "summary"))
        t_pos = _find_tool(tools, ("position",)) or _find_tool(tools, ("holding",))
        return {"list": t_list, "balance": t_bal, "positions": t_pos, "all": tools}

    def all_accounts(self) -> list[dict]:
        async def fetch(call):
            t = self._tools()
            if not t["list"] and not t["positions"]:
                raise RuntimeError(f"Couldn't find Webull account tools. Available: {sorted(t['all'])[:40]}")
            accts = find_list(text_rows(await call(t["list"]), "ID:"), "accounts", "account_list", "data", "list") if t["list"] else [{}]
            if not accts:
                raise RuntimeError("Webull returned no accounts for this App Key")
            results, ids = [], []
            for a in accts:
                aid = pick(a, "account_id", "accountId", "account_number", "id", "secAccountId")
                ids.append(aid)
                for key in ("balance", "positions"):
                    tool = t[key]
                    if not tool:
                        continue
                    p = _acct_param(t["all"][tool]["input_schema"])
                    try:
                        r = await call(tool, {p: aid} if (p and aid) else {})
                        # Webull's text 'Cost' column is the per-share cost
                        results.append(text_balance(r) if key == "balance" else text_rows(r, "Symbol:", {"cost": "cost_price"}))
                    except Exception as e:  # one failed lookup shouldn't sink the rest
                        results.append(e)
            return t, accts, ids, results
        t, accts, ids, results = self.mcp.session(fetch)
        res = iter(results)
        out = []
        for a, aid in zip(accts, ids):
            bal = next(res) if t["balance"] else {}
            pos = next(res) if t["positions"] else []
            if isinstance(bal, Exception):
                bal = {"_error": str(bal)}
            elif isinstance(pos, Exception) and not isinstance(bal, dict):
                bal = {}
            if isinstance(pos, Exception) and isinstance(bal, dict) and not bal.get("_error"):
                bal = {**bal, "_error": str(pos)}
            rows = [] if isinstance(pos, Exception) else find_list(pos, "positions", "holdings", "items", "data", "list")
            positions = []
            for r in rows:
                sym = pick(r, "symbol", "ticker", "disSymbol", "instrument_symbol")
                qty = _num(pick(r, "quantity", "qty", "position", "shares", "holding_quantity"))
                if not sym or not qty:
                    continue
                price = _num(pick(r, "last_price", "lastPrice", "market_price", "price", "last", "close"))
                val = _num(pick(r, "market_value", "marketValue", "value")) or (qty * price if price else None)
                avg = _num(pick(r, "cost_price", "costPrice", "average_cost", "avg_cost", "unit_cost", "average_price"))
                cost = _num(pick(r, "cost", "total_cost", "cost_basis")) or (qty * avg if avg else None)
                pl = _num(pick(r, "unrealized_profit_loss", "unrealizedProfitLoss", "unrealized_pl", "unrealized_p_l", "pnl")) \
                    or ((val - cost) if (val is not None and cost) else None)
                day_pct = _num(pick(r, "day_change_rate", "changeRatio", "change_ratio", "day_pl_rate"))
                positions.append({"symbol": str(sym).upper(), "qty": qty, "price": price, "value": val,
                                  "avg_cost": avg, "cost": cost, "pl": pl,
                                  "plpc": (pl / cost) if (pl is not None and cost) else None,
                                  "day_pct": day_pct, "day_pl": (val * day_pct / (1 + day_pct)) if (val and day_pct) else None,
                                  "bot": False})
            positions.sort(key=lambda p: -(p["value"] or 0))
            equities = sum(p["value"] or 0 for p in positions)
            cash = _num(pick(bal, "total_cash_balance", "cash_balance", "cashBalance", "total_cash", "cash", "settled_cash", "available_cash")) or 0.0
            total = _num(pick(bal, "total_asset", "totalAsset", "net_liquidation", "netLiquidation", "total_value",
                              "account_value", "total_market_value")) or (equities + cash)
            kind = str(pick(a, "account_type", "accountType", "type", default="") or "").lower().replace("_", " ").title()
            label = pick(a, "nickname", "account_name", "name", "label", default="") or (f"Webull {kind}".strip() or "Webull")
            out.append({"broker": "webull", "last4": str(pick(a, "number", "account_number", default=None) or aid or "")[-4:] or "—", "label": str(label), "kind": kind or "Brokerage",
                        "type": kind.lower() or None, "management": "Self-directed", "bot": False,
                        "total": total, "cash": cash, "equities": equities, "crypto": 0.0, "options": 0.0,
                        "positions": positions, "day_pl": sum(p["day_pl"] or 0 for p in positions),
                        "pl": sum(p["pl"] or 0 for p in positions), "error": bal.get("_error") if isinstance(bal, dict) else None})
        return out


def check(verbose: bool = False) -> None:
    import json
    m = WebullMCP()
    tools = m.tools()
    print(f"Connected to Webull MCP (local, read-only): {len(tools)} tools")
    for name, t in sorted(tools.items()):
        props = t["input_schema"].get("properties", {})
        print(f"  {name}({', '.join(props)})")
    v = WebullView(m)
    t = v._tools()
    print(f"\nUsing: accounts={t['list']}  balance={t['balance']}  positions={t['positions']}")
    try:
        for a in v.all_accounts():
            print(f"\n== Webull {a['label']} ...{a['last4']}: total ${a['total']:,.2f}, cash ${a['cash']:,.2f}, {len(a['positions'])} positions")
            for p in a["positions"][:15]:
                print(f"   {p['symbol']:6} {p['qty']:>10.4f}  ${(p['value'] or 0):>10,.2f}")
    except Exception as e:
        print("\n!! Couldn't read holdings yet:", e)
    if verbose:
        for key in ("list", "balance", "positions"):
            if t[key]:
                try:
                    print(f"\n-- raw {t[key]}:\n" + json.dumps(m.call(t[key]), indent=1, default=str)[:2500])
                except Exception as e:
                    print(f"\n-- raw {t[key]}: {e}")

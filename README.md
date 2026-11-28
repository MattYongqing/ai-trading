# Paper Trader

A small, rules-based trading bot for an **Alpaca paper account**. It runs once per
trading day at 3:45 pm ET, rebalances weekly, and sends Telegram alerts. The code
only connects to Alpaca's paper endpoint: `paper=True` is hard-coded in `trader/broker.py`.

## The strategy (trend-filtered momentum rotation)

Universe: SPY, QQQ, IWM, EFA, EEM, VNQ, TLT, IEF, GLD, DBC. Once a week:

1. Score each ETF by the average of its 1-, 3- and 6-month returns.
2. Drop any ETF below its 200-day moving average, or with a negative score.
3. Hold the top 3 survivors at about 33% each. Empty slots go to T-bills (BIL).

Trend filter options (`strategy.trend_filter`): `price_sma` (default) requires price above its
200-day average; `sma_cross` instead requires the 50-day average above the 200-day (the classic
"golden cross"), which reacts more slowly and trades less.

Two more options, both off by default. Test them with the walk-forward test before switching:

- `strategy.weighting: inverse_vol` sizes positions by risk instead of equal dollars. Calmer ETFs get
  more money, so each holding contributes similar risk (measured over `vol_window`, 63 days by default).
  The 40% position cap still applies, and any overflow goes to BIL.
- `strategy.abs_momentum: safe_asset` requires an ETF's score to beat T-bills (BIL's own score), not
  just be positive. This is Gary Antonacci's original dual-momentum rule.

### Core + Turbo (optional, bold)

Set `turbo.enabled: true` (or use the dashboard's Settings tab) to split the account:

- **Core** (1 − `allocation`): the rotation strategy above, rebalanced monthly.
- **Turbo** (`allocation`, default 50%): TQQQ (3x Nasdaq-100) while QQQ is above its 200-day average,
  sized each day so the sleeve targets about 30% annual volatility. It holds less when markets are
  turbulent and nothing when the trend is down; the idle part sits in T-bills (BIL). It resizes only when
  the target moves by 10% of the sleeve or more. TQQQ is exempt from the 40% per-position cap (the sleeve
  size is its cap).

Research (`research/bold.py`, simulated back to 1986 and checked against real TQQQ) found that this
volatility-sized version lost about 22–25% in each of the dot-com crash, 2008, COVID and 2022, against
50–85% for "hold TQQQ above the 200-day average". A 50/50 Core + Turbo split returned about 15.6% a year
since 2006 with a 32% worst drop. Expect much bigger swings than the core alone. Leveraged ETFs can lose
most of their value in a fast crash.

Signals use completed daily closes only (never today's partial bar). This is a
well-known textbook approach, chosen because it is simple and easy to check. It is
**not** a proven edge. Backtest it on real data before trusting it with anything.

## Safety layers

| Guard | Default | What happens |
|---|---|---|
| Paper only | hard-coded | Live trading needs a deliberate code change |
| No margin | always | Buys are funded from cash + sell proceeds only |
| Cash buffer | 2% | Never fully invested |
| Position cap | 40% | Overflow goes to BIL |
| Daily loss | −3% vs yesterday | Buys paused that day; sells still allowed |
| Drawdown halt | −15% from peak | Kill switch turns on; needs `resume` |
| Kill switch | `state/KILL` file | No trading at all |
| Stale data | > 5 days old | Run skipped |
| Order cap | 20 per run | Run aborted |
| Churn filter | $25 or 1% of equity | Small adjustments skipped |

## Setup

1. Create a free Alpaca account at https://alpaca.markets. Switch to **Paper Trading**
   and generate API keys. Paper accounts start with $100k; you can reset the balance
   in the dashboard, for example to $10k to match what you would really use.
2. `cp .env.example .env` and paste the paper keys. Also `cp config.example.yaml config.yaml`
   (your own settings file; git never overwrites it). Telegram is optional: use
   @BotFather for a token, then message the bot and read your chat id from
   `https://api.telegram.org/bot<TOKEN>/getUpdates`.
3. Test locally:

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m trader status                     # checks keys + shows the account
python -m trader backtest --start 2016-01-01   # real history vs SPY
python -m trader run --dry-run --force      # shows the orders it would place now
```

4. Deploy on the home server:

```bash
docker compose up -d --build
docker compose logs -f
```

## Dashboard

A web page at `http://<server-ip>:8088`, with a light theme by default and a 🌙 dark toggle:

- **Overview:** big cards for account value (with a 1-month sparkline), today's gain or loss, a countdown
  to the next bot run, and a risk gauge showing how far the account is from the kill switch. Below that:
  an account-value chart (1D–All), a "where your money is" bar (Core / Turbo / T-bills / Cash) with a
  holdings donut, a card per holding (value, profit/loss, a share-vs-target bar and a 6-month mini chart),
  and a Turbo check (Nasdaq vs its 200-day trend line, plus gauges for TQQQ size and volatility).
- **Strategy:** the 3-step rules in plain English, a ranking chart of momentum scores with uptrend and
  downtrend badges and a 6-month mini chart per ETF, the Turbo detail, a preview of the orders the bot
  would place right now, and a safety checklist.
- **Bot activity:** a plain-English timeline ("Bought $16,333 of SPY") with the target mix for each run,
  plus fills from Alpaca.
- **Settings** and **Experiments:** every parameter, backtest and walk-forward tests, and saved runs to compare.

The page refreshes every 15 seconds. The dashboard can't place trades itself; it can only
change settings and turn the kill switch on or off (optionally selling everything).

Setup: add `DASHBOARD_PASSWORD=...` (and optionally `DASHBOARD_USER`) to `.env`, then
`docker compose up -d --build`. Both containers start: `papertrader` (the bot) and
`papertrader-dashboard`. To run it without Docker: `python -m trader dashboard`, then open
http://localhost:8088.

**Keep it private.** It uses a password, but the connection isn't encrypted on its own.
Reach it over your LAN or Tailscale, or put it behind Cloudflare Access if you route it
through your tunnel. Don't expose port 8088 directly to the internet.

To try the dashboard with fake data (no Alpaca keys): `python tests/demo_dashboard.py`, then
open http://localhost:8099 (user `matt`, password `demo`).

## Robinhood (real money, optional)

The same strategy engine can run your **Robinhood Agentic account** through Robinhood's official
Agentic Trading MCP server (`https://agent.robinhood.com/mcp/trading`). This is **real money**, so it starts
in **shadow mode**: every day it reads the Agentic account, plans the trades, and asks Robinhood to
*simulate* each one (`review_equity_order`), but places nothing. You get the same Telegram alerts
(labelled 🪶 Robinhood) and a separate dashboard at `http://localhost:8089`.

**Connect it:** double-click **`Connect Robinhood.cmd`**. It installs the packages, opens a Robinhood
sign-in in your browser (OAuth; the bot never sees your password), prints what it can see
(`robinhood check`), and starts the Robinhood bot and dashboard in Docker. The login tokens are saved in
`state\robinhood\robinhood_oauth.json`. Keep that file private: it's out of git and never leaves your PC.

**Settings:** `config.robinhood.yaml` (or the Settings tab on the :8089 dashboard). Turbo is **off** there by
default.

**Safety layers:**
1. Shadow mode until `robinhood.live_orders: true` (and `dry_run: false`).
2. `max_order_usd` (per buy) and `max_day_usd` (total buys per day) hard caps. Sells are never capped, so
   the bot can always get out.
3. Every real order is simulated first; anything Robinhood flags as an error is not sent.
4. Robinhood's own **Trade Approvals** setting can require your tap in the app for each order. Keep it on
   at first.
5. Orders can only ever touch the Agentic account (Robinhood enforces this). Positions in your other
   Robinhood accounts are ignored.
6. Same kill switch, daily-loss pause and drawdown halt as the paper bot.

**Going live (your decision):** watch shadow mode for a while, fund the Agentic account with an amount you
can afford to lose, set `live_orders: true`, and keep Trade Approvals on until you trust it.

Command line (from this folder, with the venv active):
`python -m trader --config config.robinhood.yaml robinhood login | check [--raw]`, plus the usual
`status`, `run --dry-run`, and so on with the same `--config`.

## Webull bot (optional; starts in Webull's sandbox)

The same strategy can run in a Webull account. It is built like the Robinhood bot, with extra locks:

- **Sandbox first.** `config.webull.yaml` starts with `environment: sandbox`, Webull's test-money
  environment, using `WEBULL_SANDBOX_APP_KEY` / `WEBULL_SANDBOX_APP_SECRET` from `.env`.
- **Shadow mode.** With `live_orders: false` it plans each trade and has Webull *preview* it, placing nothing.
- **Your stocks are never traded.** Webull's own server is started with a symbol allow-list (the
  strategy's ETFs only), so it rejects any order for a stock you hold yourself. Those holdings are
  also left out of the bot's money.
- **Cash only.** Margin buying power is never used.
- Only `place_stock_order`, `preview_stock_order` and `cancel_order` may be called: no options, combos,
  algo, crypto or replace. It cancels only its own orders (IDs start with `ptbot`).
- Per-order and per-day buy caps (`max_order_usd`, `max_day_usd`), also passed to Webull's server.

Start it: double-click **Connect Webull sandbox.cmd** (creates the sandbox token and `config.webull.yaml`),
then **Update now.cmd**. Dashboard: http://localhost:8090 (or use the Paper | Robinhood | Webull switcher).
Check what it sees any time: `python -m trader --config config.webull.yaml webull bot`.

Moving on: `live_orders: true` in the sandbox places **test-money** orders. `environment: prod` +
`live_orders: true` is **REAL MONEY** in your Webull account (uses `WEBULL_APP_KEY`). The bot only
invests the account's *cash*, so add money to that account first.

## All accounts tab (Robinhood + Webull, view-only)

The **💼 All accounts** tab, on both dashboards, shows every connected brokerage account: all your
Robinhood accounts plus Webull. You get totals, today's change, profit/loss, a value-by-account bar, a
top-holdings donut, a combined holdings table (the same stock across accounts is added up) and a
position table for each account. It's strictly view-only.

- **Robinhood:** appears once you've run `Connect Robinhood.cmd`.
- **Webull:** uses your own Webull OpenAPI key. (Webull's Cloud MCP sign-in only accepts the AI apps it has
  approved, so this bot can't use it.)
  1. On webull.com: avatar → **Developer Console** → **Access Credentials** → **API Keys** →
     **Apply for API Service**. Choose the **Trading API**, **Retail Individual Mode**, not the sandbox.
     Approval takes 1–2 business days.
  2. Once approved, register an application and **Generate Key**. The key and secret are shown only once:
     paste them into `.env` as `WEBULL_APP_KEY` and `WEBULL_APP_SECRET`. Keep 2FA on and, if you can, add
     your IP address.
  3. Double-click **`Connect Webull.cmd`** and approve the request in the Webull app if 2FA is on.
     The token is saved in `state\webull\` and lasts 15 days, refreshing each time it's used.

  It runs Webull's official local MCP server (`webull-openapi-mcp`) with only its `account` tools loaded,
  and also refuses to call any order tool. So it can't trade, even though Webull's key allows it.

## Updating

The code lives at https://github.com/MattYongqing/ai-trading.

**Automatic (Windows):** double-click **`Install auto-update.cmd`** in the folder once (or run
`powershell -ExecutionPolicy Bypass -File .\install-autoupdate.ps1`).

That creates a scheduled task, "PaperTrader AutoUpdate", which runs `update.ps1` every day at 6:00 pm
and when you sign in. It only rebuilds when GitHub has new code, never during market hours
(9:25 am – 4:05 pm ET), starts Docker Desktop if it's closed, restarts the bot if it stopped, and sends
a Telegram message when it updates or fails. History is kept in `state\update.log`.
To remove it: `Unregister-ScheduledTask -TaskName "PaperTrader AutoUpdate" -Confirm:$false`.

**Manual:** `.\update.ps1` (add `-Force` to rebuild now even during market hours). On Linux: `./update.sh`.

Your `.env` (keys), `config.yaml` (settings) and `state/` (journal, experiments, kill switch) are not in
git, so updates never touch them. New settings added in an update use their defaults until you change
them on the dashboard. Tip: in Docker Desktop → Settings → General, turn on "Start Docker Desktop when
you sign in" so the bot comes back after a reboot.

## Day-to-day commands

Run these inside the container with `docker compose exec papertrader python -m trader <cmd>`,
or locally with `python -m trader <cmd>`.

| Command | Does |
|---|---|
| `status` | Equity, positions, kill-switch state |
| `report [--send]` | Weekly summary (also sent automatically on Fridays) |
| `run [--dry-run] [--force]` | One cycle now (market must be open) |
| `kill [--flatten]` | Stop trading; `--flatten` also sells everything |
| `resume [--reset-peak]` | Clear the kill switch |
| `backtest [--start] [--cost-bps] [--csv]` | Historical test; curves go to `state/backtest_equity.csv` |
| `walkforward [--start] [--train-years 3] [--test-years 1]` | Out-of-sample test of whether tuning holds up |

## Tuning

Use the dashboard's Settings tab, or edit `config.yaml` directly. Either way, the bot picks up the
change at its next run. Re-run the backtest after any change.
Set `dry_run: true` to watch the bot's decisions for a while without placing orders.

## Walk-forward test (is my tuning real?)

`python -m trader walkforward`, or **Walk-forward test** on the dashboard's Settings tab.

It backtests 32 sensible combinations (top 3 or 4, weekly or monthly, a 150- or 200-day
average, price filter or crossover, equal or risk-based sizing). Then for each year it picks the combination that did best over
the **previous 3 years** and records how it did in the year it **hadn't seen**. The stitched result is
the honest "out-of-sample" line. Compare it with:

- **Best in hindsight:** the top combination chosen by looking at the whole period. This is what
  you get by tuning in the backtest, and it always looks better than reality.
- **Your current settings** and **SPY buy & hold**.

If "best in hindsight" beats "out-of-sample" by a lot, the tuning is fitting noise. Keep simple
settings and don't chase the backtest. The verdict box says this in plain words.

## Experiment log

Every backtest and walk-forward run, from the dashboard or the command line, is saved with its exact
settings, test dates and results. Open the dashboard's **Experiments** tab to:

- see all runs side by side (CAGR, Sharpe, max drawdown, difference from SPY),
- tick two runs to compare them; it shows only the settings that differ and how each result changed,
- add a note to a run ("baseline", "risk-sized test", and so on),
- **Load** a run's settings into the Settings tab, then Save if you want to use them.

Good habit: decide what result would convince you *before* testing, and only switch live settings when
the walk-forward test agrees, not just the backtest.

## Known limits

- Runs at 3:45 pm ET, so it skips half-days when the market closes at 1 pm (orders
  wait until the next full trading day).
- Market orders fill at paper prices. Real fills include spread and slippage
  (the backtest charges 5 bps per trade by default).
- Taxes are not modeled. Weekly rotation in a taxable account produces short-term gains.
- A failed run sends an alert. It retries 10 minutes later only if it failed before
  placing any orders, so it never double-trades.

## Tests

```bash
pip install pytest httpx && python -m pytest -q tests/test_trader.py
```

Not investment advice. This is a learning and paper-trading tool.

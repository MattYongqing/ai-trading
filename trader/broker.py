"""Thin Alpaca wrapper. PAPER ONLY: the live endpoint is never used by this code."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pandas as pd

from .config import Settings
from .risk import Order


@dataclass
class AccountSnapshot:
    equity: float
    last_equity: float     # equity at the previous close
    cash: float
    positions: dict[str, float]   # symbol -> market value
    market_open: bool
    account_status: str


class AlpacaBroker:
    def __init__(self, s: Settings):
        if not s.api_key or not s.secret_key:
            raise RuntimeError("Set ALPACA_API_KEY and ALPACA_SECRET_KEY (paper keys) in .env")
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.trading.client import TradingClient

        # paper=True is hard-coded on purpose. Going live should be a deliberate code change.
        self.trading = TradingClient(s.api_key, s.secret_key, paper=True)
        self.data = StockHistoricalDataClient(s.api_key, s.secret_key)
        self.feed = s.data_feed

    def snapshot(self) -> AccountSnapshot:
        a = self.trading.get_account()
        positions = {p.symbol: float(p.market_value) for p in self.trading.get_all_positions()}
        clock = self.trading.get_clock()
        return AccountSnapshot(
            equity=float(a.equity), last_equity=float(a.last_equity), cash=float(a.cash),
            positions=positions, market_open=bool(clock.is_open), account_status=str(a.status))

    def daily_closes(self, symbols: list[str], days: int, end: datetime | None = None) -> pd.DataFrame:
        """Split- and dividend-adjusted daily closes, one column per symbol, ending yesterday by default."""
        from alpaca.data.enums import Adjustment, DataFeed
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        end = end or datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        start = end - timedelta(days=int(days * 1.6) + 10)  # calendar days to cover trading days
        req = StockBarsRequest(symbol_or_symbols=symbols, timeframe=TimeFrame.Day, start=start, end=end,
                               adjustment=Adjustment.ALL, feed=DataFeed(self.feed))
        df = self.data.get_stock_bars(req).df
        if df.empty:
            raise RuntimeError("No bars returned from Alpaca")
        closes = df["close"].unstack(level="symbol")
        closes.index = pd.to_datetime(closes.index).tz_convert("America/New_York").normalize().tz_localize(None)
        return closes.sort_index().ffill()

    def quote(self, symbol: str) -> dict:
        """Latest trade + previous close (free IEX feed, so it works without a paid data plan)."""
        from alpaca.data.enums import DataFeed
        from alpaca.data.requests import StockSnapshotRequest
        snap = self.data.get_stock_snapshot(StockSnapshotRequest(symbol_or_symbols=[symbol], feed=DataFeed.IEX))[symbol]
        prev = snap.previous_daily_bar.close if snap.previous_daily_bar else None
        return {"price": float(snap.latest_trade.price), "time": snap.latest_trade.timestamp.isoformat(),
                "prev_close": float(prev) if prev else None}

    def asset_name(self, symbol: str) -> str | None:
        try:
            return str(self.trading.get_asset(symbol).name)
        except Exception:
            return None

    def cancel_open_orders(self) -> None:
        self.trading.cancel_orders()

    def submit(self, o: Order) -> str:
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        if o.close_all:
            res = self.trading.close_position(o.symbol)
        else:
            res = self.trading.submit_order(MarketOrderRequest(
                symbol=o.symbol, notional=o.notional,
                side=OrderSide.BUY if o.side == "buy" else OrderSide.SELL,
                time_in_force=TimeInForce.DAY))  # fractional/notional orders must be DAY
        return str(getattr(res, "id", ""))

    def flatten(self) -> None:
        self.trading.close_all_positions(cancel_orders=True)

    # ---- read-only helpers for the dashboard ----
    def positions_detail(self) -> list[dict]:
        f = lambda x: float(x) if x is not None else None
        return [{"symbol": p.symbol, "qty": f(p.qty), "avg_entry": f(p.avg_entry_price), "price": f(p.current_price),
                 "market_value": f(p.market_value), "cost_basis": f(p.cost_basis),
                 "unrealized_pl": f(p.unrealized_pl), "unrealized_plpc": f(p.unrealized_plpc),
                 "intraday_pl": f(p.unrealized_intraday_pl), "change_today": f(p.change_today)}
                for p in self.trading.get_all_positions()]

    def recent_orders(self, limit: int = 50) -> list[dict]:
        from alpaca.trading.enums import QueryOrderStatus
        from alpaca.trading.requests import GetOrdersRequest
        f = lambda x: float(x) if x is not None else None
        orders = self.trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, limit=limit))
        return [{"id": str(o.id), "submitted_at": o.submitted_at.isoformat() if o.submitted_at else None,
                 "filled_at": o.filled_at.isoformat() if o.filled_at else None, "symbol": o.symbol,
                 "side": getattr(o.side, "value", str(o.side)), "notional": f(o.notional), "qty": f(o.qty),
                 "filled_qty": f(o.filled_qty), "filled_avg_price": f(o.filled_avg_price),
                 "status": getattr(o.status, "value", str(o.status))} for o in orders]

    def portfolio_history(self, period: str = "1M", timeframe: str = "1D") -> list[tuple[int, float]]:
        from alpaca.trading.requests import GetPortfolioHistoryRequest
        h = self.trading.get_portfolio_history(GetPortfolioHistoryRequest(period=period, timeframe=timeframe))
        return [(t, e) for t, e in zip(h.timestamp or [], h.equity or []) if e is not None]

    def clock(self) -> dict:
        c = self.trading.get_clock()
        return {"is_open": bool(c.is_open), "next_open": c.next_open.isoformat(), "next_close": c.next_close.isoformat(),
                "timestamp": c.timestamp.isoformat()}

    def account(self) -> dict:
        a = self.trading.get_account()
        return {"equity": float(a.equity), "last_equity": float(a.last_equity), "cash": float(a.cash),
                "buying_power": float(a.buying_power), "status": getattr(a.status, "value", str(a.status)),
                "account_number": a.account_number}

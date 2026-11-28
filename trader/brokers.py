"""Pick the broker from settings: Alpaca (paper), Robinhood (Agentic account) or Webull."""
from __future__ import annotations

from .config import Settings


def make_broker(s: Settings, interactive: bool = False):
    if s.broker == "robinhood":
        from .robinhood.broker import RobinhoodBroker
        from .robinhood.mcp_client import RobinhoodMCP
        if not s.robinhood.live_orders:
            s.dry_run = True  # shadow mode: plan + simulate, never place
        return RobinhoodBroker(s, mcp=RobinhoodMCP(s.state_dir, interactive=interactive))
    if s.broker == "webull":
        from .webull_broker import WebullBroker
        if not s.webull.live_orders:
            s.dry_run = True  # shadow mode: plan + preview, never place
        return WebullBroker(s)
    from .broker import AlpacaBroker
    return AlpacaBroker(s)


def is_real_money(s: Settings) -> bool:
    if s.broker == "webull":
        return s.webull.environment == "prod" and s.webull.live_orders and not s.dry_run
    return s.broker == "robinhood" and s.robinhood.live_orders and not s.dry_run


def mode_label(s: Settings) -> str:
    """'paper', 'shadow', 'sandbox orders' or 'REAL MONEY'."""
    if s.broker == "alpaca":
        return "paper"
    if is_real_money(s):
        return "REAL MONEY"
    if s.broker == "webull" and s.webull.live_orders and not s.dry_run:
        return "sandbox orders (test money)"
    return "shadow, no orders" + (" · sandbox" if s.broker == "webull" and s.webull.environment == "sandbox" else "")

"""Pick the broker from settings: Alpaca (paper) or Robinhood (real money, Agentic account)."""
from __future__ import annotations

from .config import Settings


def make_broker(s: Settings, interactive: bool = False):
    if s.broker == "robinhood":
        from .robinhood.broker import RobinhoodBroker
        from .robinhood.mcp_client import RobinhoodMCP
        if not s.robinhood.live_orders:
            s.dry_run = True  # shadow mode: plan + simulate, never place
        return RobinhoodBroker(s, mcp=RobinhoodMCP(s.state_dir, interactive=interactive))
    from .broker import AlpacaBroker
    return AlpacaBroker(s)


def is_real_money(s: Settings) -> bool:
    return s.broker == "robinhood" and s.robinhood.live_orders and not s.dry_run

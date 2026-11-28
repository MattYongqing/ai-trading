"""Optional Telegram alerts. Silently no-ops when TELEGRAM_* env vars are unset."""
from __future__ import annotations

import logging

import requests

log = logging.getLogger(__name__)


def send(settings, text: str) -> None:
    if not settings.telegram_token or not settings.telegram_chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{settings.telegram_token}/sendMessage",
            json={"chat_id": settings.telegram_chat_id, "text": text[:4000]}, timeout=10)
    except Exception as e:  # alerts must never break trading
        log.warning("Telegram send failed: %s", e)

"""Run the swing bot once per trading day after the close (ET). Paper only."""
from __future__ import annotations

import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config as swcfg
from .engine import run_live

log = logging.getLogger(__name__)
NY = ZoneInfo("America/New_York")


def loop() -> None:
    cfg = swcfg.load()
    log.info("Swing bot started: runs %s ET on weekdays", cfg.run_time)
    done = None
    while True:
        try:
            cfg = swcfg.load()             # dashboard / weekly-review edits apply to the next run
        except Exception as e:
            log.error("config.swing.yaml invalid, keeping previous settings: %s", e)
        now = datetime.now(NY)
        hh, mm = map(int, cfg.run_time.split(":"))
        key = now.date().isoformat()
        if now.weekday() < 5 and now.hour * 60 + now.minute >= hh * 60 + mm and done != key:
            try:
                res = run_live(cfg)
                log.info("Swing run: %s", res)
                done = key
            except Exception as e:
                log.exception("Swing run failed")
                from .. import notify
                from ..config import load_settings
                notify.send(load_settings(), f"⚠️ Swing bot run failed: {e}")
                time.sleep(900)
        time.sleep(60)

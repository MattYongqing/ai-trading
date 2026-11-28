# Weekly review prompt for Claude Code

Run from the papertrader folder (or set as a weekly scheduled task):

```
claude -p "$(cat CLAUDE_REVIEW.md | sed -n '/^---$/,$p')"
```

---

You are reviewing my Alpaca PAPER trading bot in this folder. Do not place, cancel or
modify any orders, and do not edit config.yaml or code. Read only.

1. Run `python -m trader status` and `python -m trader report`.
2. Query `state/journal.db` (sqlite3): runs (last 10, including notes), orders from the
   last 7 days, and the equity table.
3. Write a short review:
   - Week and since-start performance; compare to SPY over the same days if you can.
   - Any errors, failed orders, halts, kill-switch events or skipped runs (missing days).
   - Whether positions match the last run's targets.
   - Anything unusual (large turnover, repeated flip-flopping, a run with no data).
4. End with at most 3 concrete suggestions, marked "for Matt to decide". Do not apply them.

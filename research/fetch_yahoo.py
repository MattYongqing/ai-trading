"""Download long daily price history from Yahoo Finance for research/bold.py.

    python research/fetch_yahoo.py            # writes research/yahoo.pkl
Adjusted closes (dividends + splits). For research only; the live bot uses Alpaca data.
"""
import json
import os
import pickle
import time
import urllib.parse
import urllib.request

import pandas as pd

SYMS = ["^GSPC", "^NDX", "^IRX", "SPY", "QQQ", "TQQQ", "UPRO", "QLD", "SSO", "TLT", "IEF", "GLD", "BIL", "SHY",
        "TMF", "IWM", "EFA", "EEM", "VNQ", "DBC", "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB",
        "BTC-USD", "ETH-USD"]


def fetch(sym: str) -> pd.Series:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
           f"?period1=0&period2={int(time.time())}&interval=1d&events=div%2Csplit")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    d = json.load(urllib.request.urlopen(req, timeout=30))["chart"]["result"][0]
    q = d["indicators"]
    px = q["adjclose"][0]["adjclose"] if "adjclose" in q else q["quote"][0]["close"]
    s = pd.Series(px, index=pd.to_datetime(d["timestamp"], unit="s").normalize(), dtype=float).dropna()
    return s[~s.index.duplicated(keep="last")]


if __name__ == "__main__":
    out = {}
    for s in SYMS:
        try:
            out[s] = fetch(s)
            print(f"{s:6} {out[s].index[0].date()} -> {out[s].index[-1].date()}")
        except Exception as e:  # keep going; one missing symbol shouldn't stop the rest
            print(s, "FAILED", e)
        time.sleep(0.4)
    path = os.path.join(os.path.dirname(__file__), "yahoo.pkl")
    pickle.dump(out, open(path, "wb"))
    print("saved", path)

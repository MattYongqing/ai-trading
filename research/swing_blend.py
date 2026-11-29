import sys, pickle, numpy as np, pandas as pd
sys.path.insert(0, __import__("os").path.join(__import__("os").path.dirname(__import__("os").path.abspath(__file__)), ".."))
import research.swing_test as T
from research.longtest import build
from trader.backtest import run_backtest
from trader.config import parse_raw, to_dict
import yaml
cfg = yaml.safe_load(open("config.yaml"))
for k in ("broker","state_dir","dry_run"): cfg.pop(k, None)
bot = run_backtest(build(pickle.load(open("research/longtest.pkl","rb"))), parse_raw(cfg)).equity
# breakout + market filter, next close
d = pickle.load(open(sys.argv[1] if len(sys.argv) > 1 else "research/swing_data.pkl","rb")); P, members = d["panel"], d["members"]
C, V = P["close"].sort_index(), P["volume"].sort_index(); C = C[C.index.dayofweek<5]; V = V.reindex(C.index)
spy = C["SPY"]; stocks=[c for c in C.columns if c!="SPY"]; C, V = C[stocks].ffill(limit=3), V[stocks]
M = T.member_mask(members, C.index, stocks); rf = (d["^IRX"].reindex(C.index).ffill()/100/252).fillna(0).to_dict()
sma200, sma50 = C.rolling(200).mean(), C.rolling(50).mean(); dvol=(C*V).rolling(50).mean()
base = M&(C>sma200)&(C>10)&(dvol>20e6); mom126=C/C.shift(126)-1; rs=mom126.where(M).rank(axis=1,pct=True)
mkt = (spy > spy.rolling(200).mean()).reindex(C.index).fillna(False)
brk = base&(C>=C.rolling(50).max())&(V>1.5*V.rolling(50).mean())&(rs>=0.8)
brk = brk & pd.DataFrame(np.repeat(mkt.values[:,None],len(stocks),1),index=C.index,columns=stocks)
sw, _ = T.simulate(C, brk, -mom126, lambda t,s,p: C.at[t,s]<sma50.at[t,s], rf, lag=1, trail=0.15)
idx = sw.index.intersection(bot.index); b = bot.reindex(idx); s = sw.reindex(idx); sp = spy.reindex(idx)
rb, rs_, rsp = b.pct_change().dropna(), s.pct_change().dropna(), sp.pct_change().dropna()
print(f"Daily-return correlation  bot vs swing: {rb.corr(rs_):.2f}   bot vs SPY: {rb.corr(rsp):.2f}   swing vs SPY: {rs_.corr(rsp):.2f}")
def blend(wa):
    va, vb, out, m = wa, 1-wa, [], None
    for t, x, y in zip(rb.index, rb.values, rs_.values):
        va*=1+x; vb*=1+y; tot=va+vb
        if m is not None and t.month!=m: va, vb = tot*wa, tot*(1-wa)
        m=t.month; out.append(tot)
    return pd.Series(out, index=rb.index)
rows=[]
for name, e in [("Bot only (Core + 35% Turbo)", b), ("Swing breakout only", s), ("Hold SPY", sp)] + [(f"Bot {int(w*100)}% / swing {int((1-w)*100)}%", blend(w)) for w in (0.8, 0.7, 0.5)]:
    st = T.summary(name, e/e.iloc[0]); y = (e/e.iloc[0])
    st["2022"] = y[(y.index>="2022-01-01")&(y.index<="2022-12-31")].pipe(lambda z: z.iloc[-1]/z.iloc[0]-1)
    st["2026 Oct-Nov"] = y[y.index>="2026-10-06"].pipe(lambda z: (z/z.cummax()-1).min())
    rows.append(st)
df = pd.DataFrame(rows).set_index("strategy")
print(df.to_string(formatters={"per year":"{:.1%}".format,"worst drop":"{:.1%}".format,"sharpe":"{:.2f}".format,"2022":"{:.0%}".format,"2026 Oct-Nov":"{:.0%}".format}))
print("period", idx[0].date(), "to", idx[-1].date())

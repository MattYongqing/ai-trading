import sys, pickle, numpy as np, pandas as pd
sys.path.insert(0, __import__("os").path.join(__import__("os").path.dirname(__import__("os").path.abspath(__file__)), ".."))
import research.swing_test as T
d = pickle.load(open(sys.argv[1] if len(sys.argv) > 1 else "research/swing_data.pkl","rb")); P, members = d["panel"], d["members"]
C, V = P["close"].sort_index(), P["volume"].sort_index(); C = C[C.index.dayofweek<5]; V = V.reindex(C.index)
spy = C["SPY"]; stocks=[c for c in C.columns if c!="SPY"]; C, V = C[stocks].ffill(limit=3), V[stocks]
M = T.member_mask(members, C.index, stocks)
rf = (d["^IRX"].reindex(C.index).ffill()/100/252).fillna(0).to_dict()
sma200, sma50, sma5 = C.rolling(200).mean(), C.rolling(50).mean(), C.rolling(5).mean()
dvol=(C*V).rolling(50).mean(); base = M&(C>sma200)&(C>10)&(dvol>20e6)
r2=T.rsi(C,2); mom126=C/C.shift(126)-1; rs=mom126.where(M).rank(axis=1,pct=True)
mkt = (spy > spy.rolling(200).mean()).reindex(C.index).fillna(False)
res=[]
def go(name, sig, rank, ex, **kw):
    eq,tr=T.simulate(C,sig,rank,ex,rf,**kw); res.append(T.summary(name,eq,tr)); return eq
pull=base&(r2<10); exp=lambda t,s,p: C.at[t,s]>sma5.at[t,s]
for cost in (0.0003, 0.0):
    T.COST=cost; go(f"Pullback, cost {cost*100:.2f}%/side, same close", pull, r2, exp, max_hold=10)
    go(f"Pullback, cost {cost*100:.2f}%/side, next close", pull, r2, exp, max_hold=10, lag=1)
T.COST=0.001
brk=base&(C>=C.rolling(50).max())&(V>1.5*V.rolling(50).mean())&(rs>=0.8)
exb=lambda t,s,p: C.at[t,s]<sma50.at[t,s]
curves={}
curves["mkt"]=go("Breakout + market filter (SPY>200d), next close", brk & pd.DataFrame(np.repeat(mkt.values[:,None],len(stocks),1),index=C.index,columns=stocks), -mom126, exb, lag=1, trail=0.15)
go("Breakout, 20% trailing stop, next close", brk, -mom126, exb, lag=1, trail=0.20)
T.MAX_POS=5; go("Breakout, 5 positions, next close", brk, -mom126, exb, lag=1, trail=0.15); T.MAX_POS=10
T.COST=0.0003; go("Breakout, cost 0.03%/side, next close", brk, -mom126, exb, lag=1, trail=0.15); T.COST=0.001
df=pd.DataFrame(res).set_index("strategy"); pd.set_option("display.width",250)
fm={k:"{:.1%}".format for k in ("per year","worst drop","win %","avg trade","avg win","avg loss")}; fm.update({"sharpe":"{:.2f}".format,"trades/yr":"{:.0f}".format,"avg days":"{:.1f}".format})
print(df.to_string(formatters=fm, na_rep="—"))
e=curves["mkt"]; y=e.resample("YE").last(); print((y.pct_change().fillna(y.iloc[0]/e.iloc[0]-1)).map("{:.0%}".format).to_string())

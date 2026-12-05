import numpy as np
import pandas as pd
import pytest

from trader.backtest import run_backtest
from trader.broker import AccountSnapshot
from trader.config import RiskConfig, Settings, StrategyConfig, validate
from trader.engine import run_once
from trader.journal import Journal
from trader.risk import Order, cap_weights, check_gates, kill_file, plan_orders
from trader.strategy import is_rebalance_day, target_weights

UNIVERSE = ["SPY", "QQQ", "IWM", "EFA", "EEM", "VNQ", "TLT", "IEF", "GLD", "DBC"]


def synthetic_closes(days=900, seed=1, trends=None, end="2026-11-26"):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(end=end, periods=days)
    trends = trends or {}
    data = {}
    for i, sym in enumerate(UNIVERSE + ["BIL"]):
        drift = trends.get(sym, 0.0002 * (i - 5))
        vol = 0.0003 if sym == "BIL" else 0.01
        data[sym] = 100 * np.exp(np.cumsum(drift + vol * rng.standard_normal(days)))
    return pd.DataFrame(data, index=idx)


def settings(tmp_path, **risk):
    s = Settings(state_dir=tmp_path)
    for k, v in risk.items():
        setattr(s.risk, k, v)
    return s


# ---------- strategy ----------

def test_picks_strongest_uptrends():
    closes = synthetic_closes(trends={"QQQ": 0.002, "GLD": 0.0015, "SPY": 0.001})
    w = target_weights(closes, StrategyConfig())
    assert set(w) == {"QQQ", "GLD", "SPY"}
    assert all(abs(v - 1 / 3) < 1e-9 for v in w.values())


def test_all_downtrends_go_to_tbills():
    closes = synthetic_closes(trends={s: -0.001 for s in UNIVERSE})
    assert target_weights(closes, StrategyConfig()) == {"BIL": 1.0}


def test_partial_qualifiers_fill_rest_with_tbills():
    t = {s: -0.001 for s in UNIVERSE}
    t["GLD"] = 0.002
    w = target_weights(synthetic_closes(trends=t), StrategyConfig())
    assert w == pytest.approx({"GLD": 1 / 3, "BIL": 2 / 3})


def test_not_enough_history_raises():
    with pytest.raises(ValueError):
        target_weights(synthetic_closes(days=100), StrategyConfig())


def test_rebalance_calendar():
    d = pd.Timestamp
    assert is_rebalance_day(d("2026-11-23"), None, "weekly")
    assert not is_rebalance_day(d("2026-11-25"), d("2026-11-23"), "weekly")
    assert is_rebalance_day(d("2026-11-30"), d("2026-11-26"), "weekly")
    assert not is_rebalance_day(d("2026-11-30"), d("2026-11-02"), "monthly")
    assert is_rebalance_day(d("2026-12-01"), d("2026-11-30"), "monthly")
    assert not is_rebalance_day(d("2026-11-23"), d("2026-11-23"), "daily")


def test_config_validation():
    s = Settings()
    s.strategy.top_n = 2  # 50% each > 40% cap
    with pytest.raises(ValueError):
        validate(s)


# ---------- risk ----------

def test_cap_weights_moves_overflow_to_safe_asset():
    w = cap_weights({"SPY": 0.6, "GLD": 0.4}, RiskConfig(max_position_pct=0.4), "BIL")
    assert w == pytest.approx({"SPY": 0.4, "GLD": 0.4, "BIL": 0.2})


def test_safe_asset_exempt_from_cap():
    assert cap_weights({"BIL": 1.0}, RiskConfig(), "BIL") == {"BIL": 1.0}


def test_plan_from_cash():
    orders = plan_orders(target={"SPY": 1 / 3, "QQQ": 1 / 3, "GLD": 1 / 3}, positions={},
                         equity=100_000, cash=100_000, risk=RiskConfig(), safe_asset="BIL")
    assert {o.symbol for o in orders} == {"SPY", "QQQ", "GLD"}
    assert all(o.side == "buy" for o in orders)
    total = sum(o.notional for o in orders)
    assert total <= 98_000 + 1  # 2% cash buffer respected


def test_plan_sells_dropped_and_never_uses_margin():
    orders = plan_orders(target={"GLD": 1 / 3, "BIL": 2 / 3}, positions={"SPY": 50_000, "QQQ": 50_000},
                         equity=100_000, cash=0, risk=RiskConfig(), safe_asset="BIL")
    sells = [o for o in orders if o.side == "sell"]
    buys = [o for o in orders if o.side == "buy"]
    assert {o.symbol for o in sells} == {"SPY", "QQQ"} and all(o.close_all for o in sells)
    assert sum(o.notional for o in buys) <= 100_000 - 2_000 + 1


def test_plan_skips_tiny_drift():
    orders = plan_orders(target={"SPY": 0.4, "BIL": 0.6}, positions={"SPY": 39_500, "BIL": 58_500},
                         equity=100_000, cash=2_000, risk=RiskConfig(), safe_asset="BIL")
    assert orders == []


def test_daily_loss_pauses_buys_only(tmp_path):
    g = check_gates(equity=96_000, last_equity=100_000, peak_equity=100_000, risk=RiskConfig(),
                    state_dir=tmp_path, market_open=True, data_age_days=1)
    assert g.can_trade and not g.can_buy
    orders = plan_orders(target={"GLD": 1 / 3, "BIL": 2 / 3}, positions={"SPY": 96_000}, equity=96_000,
                         cash=0, risk=RiskConfig(), safe_asset="BIL", can_buy=g.can_buy)
    assert [o.side for o in orders] == ["sell"]


def test_drawdown_engages_kill_switch(tmp_path):
    g = check_gates(equity=80_000, last_equity=81_000, peak_equity=100_000, risk=RiskConfig(),
                    state_dir=tmp_path, market_open=True, data_age_days=1)
    assert not g.can_trade and kill_file(tmp_path).exists()
    g2 = check_gates(equity=99_000, last_equity=99_000, peak_equity=100_000, risk=RiskConfig(),
                     state_dir=tmp_path, market_open=True, data_age_days=1)
    assert not g2.can_trade  # stays off until manual resume


def test_stale_data_and_closed_market_block(tmp_path):
    kw = dict(equity=1, last_equity=1, peak_equity=1, risk=RiskConfig(), state_dir=tmp_path)
    assert not check_gates(market_open=False, data_age_days=1, **kw).can_trade
    assert not check_gates(market_open=True, data_age_days=9, **kw).can_trade


def test_too_many_orders_raises():
    with pytest.raises(RuntimeError):
        plan_orders(target={}, positions={f"S{i}": 1000 for i in range(30)}, equity=30_000, cash=0,
                    risk=RiskConfig(), safe_asset="BIL")


# ---------- engine with a fake broker ----------

class FakeBroker:
    def __init__(self, closes, equity=100_000, positions=None, cash=None, market_open=True, status="AccountStatus.ACTIVE"):
        self.closes, self.submitted, self.canceled = closes, [], 0
        self.snap = AccountSnapshot(equity, equity, equity if cash is None else cash, positions or {},
                                    market_open, status)

    def snapshot(self):
        return self.snap

    def daily_closes(self, symbols, days, end=None):
        return self.closes[symbols]

    def cancel_open_orders(self):
        self.canceled += 1

    def submit(self, o):
        self.submitted.append(o)
        return f"id-{len(self.submitted)}"


def test_engine_first_run_buys_targets(tmp_path):
    closes = synthetic_closes(trends={"QQQ": 0.002, "GLD": 0.0015, "SPY": 0.001})
    b = FakeBroker(closes)
    res = run_once(settings(tmp_path), b, Journal(tmp_path), today=pd.Timestamp("2026-11-27"))
    assert res.traded and res.rebalanced
    assert {o.symbol for o in b.submitted} == {"QQQ", "GLD", "SPY"}


def test_engine_second_run_same_week_holds(tmp_path):
    closes = synthetic_closes(trends={"QQQ": 0.002, "GLD": 0.0015, "SPY": 0.001})
    j = Journal(tmp_path)
    run_once(settings(tmp_path), FakeBroker(closes), j, today=pd.Timestamp("2026-11-24"))
    b = FakeBroker(closes)
    res = run_once(settings(tmp_path), b, j, today=pd.Timestamp("2026-11-26"))
    assert not res.rebalanced and b.submitted == []


def test_engine_dry_run_submits_nothing(tmp_path):
    s = settings(tmp_path)
    s.dry_run = True
    b = FakeBroker(synthetic_closes(trends={"QQQ": 0.002}))
    res = run_once(s, b, Journal(tmp_path), today=pd.Timestamp("2026-11-27"))
    assert res.orders and b.submitted == []


def test_engine_respects_kill_switch(tmp_path):
    kill_file(tmp_path).write_text("test")
    b = FakeBroker(synthetic_closes())
    res = run_once(settings(tmp_path), b, Journal(tmp_path), today=pd.Timestamp("2026-11-27"))
    assert not res.traded and b.submitted == []


def test_engine_inactive_account(tmp_path):
    b = FakeBroker(synthetic_closes(), status="AccountStatus.INACTIVE")
    res = run_once(settings(tmp_path), b, Journal(tmp_path), today=pd.Timestamp("2026-11-27"))
    assert not res.traded and b.submitted == []


def test_engine_ignores_todays_partial_bar(tmp_path):
    closes = synthetic_closes(end="2026-11-27")
    b = FakeBroker(closes)
    res = run_once(settings(tmp_path), b, Journal(tmp_path), today=pd.Timestamp("2026-11-27"))
    expected = target_weights(closes.iloc[:-1], StrategyConfig())
    assert res.targets == pytest.approx(expected)


# ---------- backtest ----------

def test_backtest_runs_and_beats_cash_on_trending_data(tmp_path):
    closes = synthetic_closes(days=1500, trends={"QQQ": 0.0008, "GLD": 0.0006, "SPY": 0.0005})
    r = run_backtest(closes, settings(tmp_path))
    assert r.stats["total_return"] > 0
    assert -1 < r.stats["max_drawdown"] <= 0
    assert (r.weights.sum(axis=1) <= 1 + 1e-9).all()


def test_backtest_costs_reduce_returns(tmp_path):
    closes = synthetic_closes(days=1200, seed=3)
    cheap = run_backtest(closes, settings(tmp_path), cost_bps=0).stats["total_return"]
    pricey = run_backtest(closes, settings(tmp_path), cost_bps=50).stats["total_return"]
    assert pricey < cheap


# ---------- config save + dashboard API ----------

def test_save_config_validates_and_coerces(tmp_path):
    from trader.config import load_settings, save_config, to_dict
    cfg = tmp_path / "config.yaml"
    s = load_settings(cfg)
    raw = to_dict(s)
    raw["strategy"]["lookbacks"] = "21, 63"
    raw["strategy"]["universe"] = "spy qqq gld tlt"
    raw["risk"]["drawdown_halt_pct"] = "0.2"
    saved = save_config(raw, cfg)
    assert saved.strategy.lookbacks == [21, 63] and saved.strategy.universe == ["SPY", "QQQ", "GLD", "TLT"]
    assert load_settings(cfg).risk.drawdown_halt_pct == 0.2
    raw["strategy"]["top_n"] = 2
    with pytest.raises(ValueError):
        save_config(raw, cfg)
    assert load_settings(cfg).strategy.top_n == 3  # bad save left the file untouched


def _client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from trader.dashboard.app import create_app
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("TRADER_STATE_DIR", str(tmp_path / "state"))
    cfg = tmp_path / "config.yaml"

    class DashFake(FakeBroker):
        def account(self):
            return {"equity": 100_000, "last_equity": 100_000, "cash": 100_000, "buying_power": 100_000,
                    "status": "ACTIVE", "account_number": "PA1"}
        def clock(self):
            return {"is_open": False, "next_open": "2026-12-01T09:30:00-05:00",
                    "next_close": "2026-12-01T16:00:00-05:00", "timestamp": "2026-11-27T16:00:00-05:00"}
        def positions_detail(self):
            return []
        def recent_orders(self, limit=50):
            return []
        def portfolio_history(self, period="1M", timeframe="1D"):
            return [(1, 100_000.0), (2, 100_100.0)]

    closes = synthetic_closes(days=1200, end=pd.Timestamp.now().normalize() - pd.offsets.BDay(1))
    return TestClient(create_app(str(cfg), broker=DashFake(closes))), cfg


def test_dashboard_requires_auth_and_csrf(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch)
    assert c.get("/api/state").status_code == 401
    assert c.get("/api/state", auth=("matt", "wrong")).status_code == 401
    assert c.post("/api/kill", json={}, auth=("matt", "pw")).status_code == 403  # no X-Dash header


def test_dashboard_endpoints(tmp_path, monkeypatch):
    c, cfg = _client(tmp_path, monkeypatch)
    a, h = ("matt", "pw"), {"X-Dash": "1"}
    st = c.get("/api/state", auth=a).json()
    assert st["account"]["equity"] == 100_000 and len(st["signals"]) == 10 and st["kill"] is None
    assert c.get("/api/equity?period=1M", auth=a).json()["points"]
    assert c.get("/api/activity", auth=a).status_code == 200
    pv = c.post("/api/preview", json={}, auth=a, headers=h).json()
    assert pv["orders"] and all(o["side"] == "buy" for o in pv["orders"])
    bt = c.post("/api/backtest", json={"start": "2023-06-01"}, auth=a, headers=h).json()
    assert bt["stats"]["start"] >= "2023-06-01"
    conf = c.get("/api/config", auth=a).json()
    conf["strategy"]["rebalance"] = "monthly"
    r = c.post("/api/config", json=conf, auth=a, headers=h).json()
    assert r["changes"] == ["strategy.rebalance: weekly → monthly"] and "monthly" in cfg.read_text()
    conf["strategy"]["top_n"] = 2
    assert c.post("/api/config", json=conf, auth=a, headers=h).status_code == 400
    assert c.post("/api/kill", json={}, auth=a, headers=h).status_code == 200
    assert c.get("/api/state", auth=a).json()["kill"]
    assert c.post("/api/resume", json={}, auth=a, headers=h).status_code == 200
    assert c.get("/api/state", auth=a).json()["kill"] is None
    kinds = [run["kind"] for run in c.get("/api/activity", auth=a).json()["runs"]]
    assert kinds.count("control") == 2 and "config" in kinds


# ---------- crossover filter + walk-forward ----------

def test_sma_cross_filter_differs_from_price_filter():
    from trader.strategy import trend_ok
    # Sharp recent drop: price falls below the 200d average, but the 50d average is still above it.
    closes = synthetic_closes(days=600, trends={"GLD": 0.002})
    closes.loc[closes.index[-10:], "GLD"] *= np.linspace(0.97, 0.70, 10)
    px = closes[UNIVERSE]
    price = trend_ok(px, StrategyConfig(trend_filter="price_sma")).iloc[-1]["GLD"]
    cross = trend_ok(px, StrategyConfig(trend_filter="sma_cross")).iloc[-1]["GLD"]
    assert not price and cross


def test_sma_cross_validation():
    s = Settings()
    s.strategy.trend_filter = "sma_cross"
    s.strategy.fast_sma_window = 200  # not shorter than sma_window
    with pytest.raises(ValueError):
        validate(s)


def test_walk_forward_runs_and_is_out_of_sample(tmp_path):
    from trader.walkforward import format_report, walk_forward
    closes = synthetic_closes(days=2000, seed=5, trends={"QQQ": 0.0006, "GLD": 0.0004})
    r = walk_forward(closes, settings(tmp_path), train_years=2, test_years=1)
    assert r.grid_size == 32 and len(r.folds) >= 3
    first_test = r.oos_equity.index[0]
    assert first_test >= closes.index[0] + pd.DateOffset(years=2)   # never tests on training data
    for f in r.folds:  # each test window starts after its training window ends
        assert f["train"].split(" → ")[1] < f["test"].split(" → ")[0]
    assert "Out-of-sample" in format_report(r)


def test_dashboard_walkforward_endpoint(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch)
    r = c.post("/api/walkforward", json={"start": "2023-01-01", "test_years": 1},
               auth=("matt", "pw"), headers={"X-Dash": "1"})
    assert r.status_code in (200, 400)  # 400 = not enough history for the requested window
    r = c.post("/api/walkforward", json={"start": "2022-06-01", "train_years": 1},
               auth=("matt", "pw"), headers={"X-Dash": "1"}).json()
    assert r["folds"] and r["verdict"] and set(r["series"]) == {"out_of_sample", "hindsight", "current", "benchmark"}


# ---------- risk sizing, T-bill hurdle, experiments ----------

def test_inverse_vol_gives_calm_assets_more():
    from trader.strategy import weights_from_scores
    cfg = StrategyConfig(weighting="inverse_vol", top_n=3)
    row = pd.Series({"SPY": 0.1, "TLT": 0.08, "GLD": 0.05, "QQQ": np.nan})
    vols = pd.Series({"SPY": 0.20, "TLT": 0.10, "GLD": 0.15})
    w = weights_from_scores(row, cfg, vols)
    assert w["TLT"] > w["GLD"] > w["SPY"] and sum(w.values()) == pytest.approx(1.0)
    # with only 2 picks, 1/3 still goes to the safe asset
    w2 = weights_from_scores(pd.Series({"SPY": 0.1, "TLT": 0.08}), cfg, vols)
    assert w2["BIL"] == pytest.approx(1 / 3) and w2["TLT"] > w2["SPY"]


def test_inverse_vol_respects_position_cap(tmp_path):
    from trader.risk import cap_weights
    from trader.strategy import weights_from_scores
    cfg = StrategyConfig(weighting="inverse_vol")
    w = weights_from_scores(pd.Series({"IEF": 0.03, "SPY": 0.1, "QQQ": 0.12}), cfg,
                            pd.Series({"IEF": 0.05, "SPY": 0.2, "QQQ": 0.3}))
    capped = cap_weights(w, RiskConfig(), "BIL")
    assert max(v for k, v in capped.items() if k != "BIL") <= 0.40 + 1e-9 and capped["BIL"] > 0


def test_tbill_hurdle_filters_weak_positive_scores():
    t = {s: -0.001 for s in UNIVERSE}
    t["GLD"] = 0.0004          # small positive trend
    closes = synthetic_closes(trends=t, seed=2)
    closes["BIL"] = 100 * np.exp(np.cumsum(np.full(len(closes), 0.0012)))  # T-bills "yielding" more than GLD's trend
    zero = target_weights(closes, StrategyConfig(abs_momentum="zero"))
    tb = target_weights(closes, StrategyConfig(abs_momentum="safe_asset"))
    assert "GLD" in zero and tb == {"BIL": 1.0}


def test_backtest_with_new_options(tmp_path):
    s = settings(tmp_path)
    s.strategy.weighting, s.strategy.abs_momentum = "inverse_vol", "safe_asset"
    r = run_backtest(synthetic_closes(days=1200, seed=9), s)
    assert -1 < r.stats["max_drawdown"] <= 0 and (r.weights.sum(axis=1) <= 1 + 1e-9).all()


def test_experiment_log_via_dashboard(tmp_path, monkeypatch):
    c, _ = _client(tmp_path, monkeypatch)
    a, h = ("matt", "pw"), {"X-Dash": "1"}
    bt = c.post("/api/backtest", json={"start": "2023-06-01", "config": None}, auth=a, headers=h).json()
    exps = c.get("/api/experiments", auth=a).json()["experiments"]
    assert exps[0]["id"] == bt["experiment_id"] and exps[0]["kind"] == "backtest"
    assert exps[0]["config"]["strategy"]["top_n"] == 3 and "top 3" in exps[0]["label"]
    assert c.post(f"/api/experiments/{bt['experiment_id']}/note", json={"note": "baseline"}, auth=a, headers=h).status_code == 200
    assert c.get("/api/experiments", auth=a).json()["experiments"][0]["note"] == "baseline"
    assert c.post(f"/api/experiments/{bt['experiment_id']}/delete", json={}, auth=a, headers=h).status_code == 200
    assert c.get("/api/experiments", auth=a).json()["experiments"] == []
    assert c.post("/api/experiments/999/delete", json={}, auth=a, headers=h).status_code == 404


# ---------- turbo sleeve ----------

def with_tqqq(closes):
    c = closes.copy()
    r = c["QQQ"].pct_change().fillna(0)
    c["TQQQ"] = 50 * (1 + 3 * r).cumprod()
    return c


def turbo_settings(tmp_path, **kw):
    s = settings(tmp_path)
    s.turbo.enabled = True
    for k, v in kw.items():
        setattr(s.turbo, k, v)
    return s


def test_turbo_fraction_on_off_and_vol_sizing():
    from trader.config import TurboConfig
    from trader.strategy import turbo_fraction
    up = with_tqqq(synthetic_closes(trends={"QQQ": 0.002}))
    down = with_tqqq(synthetic_closes(trends={"QQQ": -0.002}))
    t = TurboConfig(enabled=True)
    f_up, f_down = turbo_fraction(up, t).iloc[-1], turbo_fraction(down, t).iloc[-1]
    assert 0 < f_up <= 1 and f_down == 0
    calm = TurboConfig(enabled=True, vol_target=0.05)   # tiny target -> small position
    assert turbo_fraction(up, calm).iloc[-1] < f_up


def test_combine_scales_core_and_parks_idle_turbo_in_tbills():
    from trader.config import TurboConfig
    from trader.strategy import combine
    t = TurboConfig(enabled=True, allocation=0.5)
    w = combine({"SPY": 1 / 3, "GLD": 1 / 3, "QQQ": 1 / 3}, 0.6, t, "BIL")
    assert w["TQQQ"] == pytest.approx(0.30) and w["BIL"] == pytest.approx(0.20)
    assert w["SPY"] == pytest.approx(1 / 6) and sum(w.values()) == pytest.approx(1.0)
    assert combine({"SPY": 1.0}, 0.6, TurboConfig(enabled=False), "BIL") == {"SPY": 1.0}


def test_turbo_exempt_from_position_cap():
    w = cap_weights({"TQQQ": 0.5, "SPY": 0.5}, RiskConfig(max_position_pct=0.4), "BIL", exempt=("TQQQ",))
    assert w["TQQQ"] == 0.5 and w["SPY"] == pytest.approx(0.4) and w["BIL"] == pytest.approx(0.1)


def test_plan_turbo_swaps_with_tbills_and_respects_band():
    from trader.risk import plan_turbo
    kw = dict(trade="TQQQ", equity=100_000, risk=RiskConfig(), safe_asset="BIL", sleeve=0.5, min_change=0.10)
    # want 40% of account in TQQQ, have 10%: sell T-bills to fund the buy
    o = plan_turbo(want_weight=0.40, positions={"TQQQ": 10_000, "BIL": 40_000}, cash=2_000, **kw)
    assert [x.side + x.symbol for x in o] == ["sellBIL", "buyTQQQ"] and o[1].notional == pytest.approx(29_200, abs=1)
    # trend turns off: sell all TQQQ, park proceeds in T-bills
    o = plan_turbo(want_weight=0.0, positions={"TQQQ": 40_000, "BIL": 8_000}, cash=2_000, **kw)
    assert o[0].close_all and o[1].symbol == "BIL" and o[1].side == "buy"
    # small change inside the 10%-of-sleeve band (= $5,000): no trade
    assert plan_turbo(want_weight=0.43, positions={"TQQQ": 40_000, "BIL": 8_000}, cash=2_000, **kw) == []
    # daily-loss pause blocks turbo buys
    assert plan_turbo(want_weight=0.40, positions={"TQQQ": 10_000, "BIL": 40_000}, cash=2_000, can_buy=False, **kw) == []


def test_engine_turbo_first_run_and_midmonth_resize(tmp_path):
    closes = with_tqqq(synthetic_closes(trends={"QQQ": 0.002, "GLD": 0.0015, "SPY": 0.001}))
    s = turbo_settings(tmp_path)
    s.strategy.rebalance = "monthly"
    b = FakeBroker(closes)
    res = run_once(s, b, Journal(tmp_path), today=pd.Timestamp("2026-11-03"))
    assert res.rebalanced and "TQQQ" in res.targets
    assert sum(res.targets.values()) == pytest.approx(1.0)
    assert any(o.symbol == "TQQQ" and o.side == "buy" for o in b.submitted)
    # later in the month, trend breaks -> turbo sells TQQQ even though the core doesn't rebalance
    down = closes.copy()
    down.loc[down.index[-15:], "QQQ"] *= np.linspace(0.95, 0.5, 15)
    b2 = FakeBroker(down, positions={"TQQQ": 30_000, "BIL": 18_000, "SPY": 16_000, "GLD": 16_000, "QQQ": 16_000}, cash=4_000)
    res2 = run_once(s, b2, Journal(tmp_path), today=pd.Timestamp("2026-11-20"))
    assert not res2.rebalanced
    assert [o.symbol for o in b2.submitted][:1] == ["TQQQ"] and b2.submitted[0].side == "sell"


def test_backtest_with_turbo(tmp_path):
    closes = with_tqqq(synthetic_closes(days=1500, seed=4, trends={"QQQ": 0.0008}))
    s0 = settings(tmp_path); s0.strategy.rebalance = "monthly"
    s1 = turbo_settings(tmp_path); s1.strategy.rebalance = "monthly"
    r0, r1 = run_backtest(closes, s0), run_backtest(closes, s1)
    assert r1.weights["TQQQ"].max() <= 0.5 * 0.98 + 0.03   # sleeve cap (plus a little drift)
    assert (r1.weights.sum(axis=1) <= 1 + 1e-9).all()
    assert r1.stats["volatility"] > r0.stats["volatility"]  # leverage adds risk


# ---------- Robinhood (fake MCP server; real account never touched) ----------

class FakeRH:
    """Replies shaped like the real Robinhood Agentic Trading MCP server."""

    def __init__(self, review=None):
        self.calls = []
        self.review_reply = review or {"order_checks": {}, "customer_approval_required": True}

    def params_of(self, tool):
        return {}

    def tools(self):
        return {}

    def call(self, tool, args=None):
        self.calls.append((tool, dict(args or {})))
        if tool == "get_accounts":
            return {"accounts": [{"account_number": "5QR11111", "type": "margin", "agentic_allowed": False, "state": "active"},
                                 {"account_number": "AG777777", "type": "cash", "agentic_allowed": True, "state": "active"}]}
        if tool == "get_portfolio":
            return {"total_value": "5000.00", "cash": "1200.00", "buying_power": {"buying_power": "1200.0000"}}
        if tool == "get_equity_positions":
            return {"positions": [{"symbol": "SPY", "quantity": "3", "average_buy_price": "500", "shares_available_for_sells": "3", "type": "long"},
                                  {"symbol": "TQQQ", "quantity": "20", "average_buy_price": "90", "shares_available_for_sells": "20", "type": "long"},
                                  {"symbol": "NKE", "quantity": "10", "average_buy_price": "40", "shares_available_for_sells": "10", "type": "long"}]}
        if tool == "get_equity_quotes":
            px = {"SPY": "600", "TQQQ": "100", "NKE": "50", "GLD": "200"}
            return {"results": [{"quote": {"symbol": x, "last_trade_price": px.get(x, "100")}} for x in args["symbols"]]}
        if tool == "review_equity_order":
            return self.review_reply
        if tool == "place_equity_order":
            return {"id": f"ord{len(self.calls)}", "state": "queued"}
        if tool == "get_equity_orders":
            return {"orders": [{"id": "o1", "state": "queued", "symbol": "SPY", "agent_initiated": True},
                               {"id": "o2", "state": "queued", "symbol": "NKE", "agent_initiated": False}]}
        return {}


class FakeData:
    def clock(self):
        return {"is_open": True}

    def daily_closes(self, symbols, days, end=None):
        return with_tqqq(synthetic_closes(trends={"QQQ": 0.002, "GLD": 0.0015, "SPY": 0.001}))[symbols]


def rh_settings(tmp_path, live=False):
    s = settings(tmp_path)
    s.broker = "robinhood"
    s.robinhood.live_orders = live
    s.robinhood.max_order_usd, s.robinhood.max_day_usd = 2000, 4000
    s.turbo.enabled = True
    return s


def test_rh_uses_agentic_allowed_account_and_leaves_other_stocks_alone(tmp_path):
    from trader.robinhood.broker import RobinhoodBroker
    rb = RobinhoodBroker(rh_settings(tmp_path), mcp=FakeRH(), data=FakeData())
    snap = rb.snapshot()
    assert rb._acct_no == "AG777777" and snap.cash == 1200
    assert snap.positions == {"SPY": 1800.0, "TQQQ": 2000.0}       # NKE isn't in the strategy
    assert snap.equity == 4500.0                                    # 5000 total minus $500 of NKE
    assert [p["symbol"] for p in rb._unmanaged] == ["NKE"]
    assert ("get_equity_positions", {"account_number": "AG777777"}) in rb.mcp.calls


def test_rh_shadow_mode_never_places_orders(tmp_path):
    from trader.brokers import make_broker
    from trader.robinhood.broker import RobinhoodBroker
    s = rh_settings(tmp_path, live=False)
    make_broker(s)                       # factory forces dry_run for shadow mode
    assert s.dry_run
    fake = FakeRH()
    rb = RobinhoodBroker(s, mcp=fake, data=FakeData())
    res = run_once(s, rb, Journal(tmp_path), today=pd.Timestamp("2026-11-27"))
    assert res.orders and not any(t == "place_equity_order" for t, _ in fake.calls)
    assert any(t == "review_equity_order" for t, _ in fake.calls)   # each planned order simulated
    statuses = [o["status"] for o in Journal(tmp_path).recent_orders()]
    assert statuses and all(st.startswith("shadow") for st in statuses)


def test_rh_live_order_args_and_caps(tmp_path):
    from trader.robinhood.broker import RobinhoodBroker
    fake = FakeRH()
    rb = RobinhoodBroker(rh_settings(tmp_path, live=True), mcp=fake, data=FakeData())
    rb.snapshot()
    assert rb.submit(Order("GLD", "buy", 1500.0)).startswith("ord")
    place = [a for t, a in fake.calls if t == "place_equity_order"][-1]
    ref = place.pop("ref_id")
    assert ref and place == {"account_number": "AG777777", "symbol": "GLD", "side": "buy", "type": "market",
                             "time_in_force": "gfd", "market_hours": "regular_hours", "dollar_amount": "1500.00"}
    with pytest.raises(RuntimeError, match="max_order_usd"):
        rb.submit(Order("GLD", "buy", 2500.0))
    rb.submit(Order("IEF", "buy", 1900.0))
    with pytest.raises(RuntimeError, match="max_day_usd"):
        rb.submit(Order("EFA", "buy", 1000.0))          # 1500 + 1900 + 1000 > 4000
    # selling is never capped, and a full exit sells the exact share count
    rb.submit(Order("TQQQ", "sell", 9000.0, close_all=True))
    sell = [a for t, a in fake.calls if t == "place_equity_order"][-1]
    assert sell["quantity"] == "20" and "dollar_amount" not in sell
    # cancel only touches open orders the agent placed for strategy symbols
    rb.cancel_open_orders()
    cancels = [a for t, a in fake.calls if t == "cancel_equity_order"]
    assert cancels == [{"account_number": "AG777777", "order_id": "o1"}]


def test_rh_review_block_stops_order(tmp_path):
    from trader.robinhood.broker import RobinhoodBroker
    fake = FakeRH(review={"order_checks": {"buying_power": "Not enough buying power"}})
    rb = RobinhoodBroker(rh_settings(tmp_path, live=True), mcp=fake, data=FakeData())
    with pytest.raises(RuntimeError, match="flagged"):
        rb.submit(Order("GLD", "buy", 500.0))
    assert not any(t == "place_equity_order" for t, _ in fake.calls)


def test_rh_parse_result_unwraps_data():
    from types import SimpleNamespace
    from trader.robinhood.mcp_client import parse_result
    r = SimpleNamespace(structuredContent=None, content=[SimpleNamespace(type="text", text='{"data": {"x": 1}, "guide": "..."}')])
    assert parse_result(r) == {"x": 1}


def test_config_robinhood_section_roundtrip(tmp_path):
    from trader.config import load_settings, save_config, to_dict
    cfg = tmp_path / "c.yaml"
    raw = to_dict(load_settings(cfg)); raw["broker"] = "robinhood"; raw["robinhood"]["max_order_usd"] = "500"
    s = save_config(raw, cfg)
    assert s.broker == "robinhood" and s.robinhood.max_order_usd == 500.0 and not s.robinhood.live_orders
    raw["robinhood"]["max_day_usd"] = 100   # below per-order cap
    with pytest.raises(ValueError):
        save_config(raw, cfg)


# ---------- Webull (view-only) + merged holdings ----------

class FakeWebull:
    def __init__(self):
        self.calls = []
        self._t = {"get_account_list": {"input_schema": {"properties": {}}},
                   "get_account_balance": {"input_schema": {"properties": {"account_id": {"type": "string"}}}},
                   "get_account_positions": {"input_schema": {"properties": {"account_id": {"type": "string"}}}},
                   "place_stock_order": {"input_schema": {"properties": {}}}}

    def tools(self):
        return self._t

    def call(self, tool, args=None):
        from trader.webull import NEVER_CALL
        assert not any(w in tool for w in NEVER_CALL)
        self.calls.append(tool)
        return {"accounts": [{"account_id": "WB998877", "account_type": "individual_cash"}]}

    def session(self, fn):
        import anyio
        from trader.webull import NEVER_CALL

        async def call(tool, args=None):
            assert not any(w in tool for w in NEVER_CALL)
            if tool == "get_account_list":
                self.calls.append(tool)
                return self.list_reply
            self.calls.append((tool, args))
            if tool == "get_account_balance":
                return {"total_asset": "612.40", "cash_balance": "102.40"}
            return {"holdings": [{"symbol": "SOFI", "quantity": "30", "last_price": "12", "cost_price": "10"},
                                 {"symbol": "QQQ", "quantity": "0.5", "market_value": "300", "cost_price": "500"}]}
        return anyio.run(fn, call)

    list_reply = {"accounts": [{"account_id": "WB998877", "account_type": "individual_cash"}]}


def test_webull_parses_accounts_and_never_calls_trading_tools():
    from trader.webull import WebullView
    fake = FakeWebull()
    accts = WebullView(fake).all_accounts()
    a = accts[0]
    assert a["broker"] == "webull" and a["last4"] == "8877" and a["total"] == 612.40 and a["cash"] == 102.40
    assert {p["symbol"] for p in a["positions"]} == {"SOFI", "QQQ"}
    sofi = next(p for p in a["positions"] if p["symbol"] == "SOFI")
    assert sofi["value"] == 360 and sofi["pl"] == 60
    assert ("get_account_positions", {"account_id": "WB998877"}) in fake.calls
    assert not any("place" in str(c) for c in fake.calls)


def test_webull_error_text_is_an_error_not_a_zero_account():
    from trader.webull import WebullView, looks_like_error, short_error
    txt = "Server error: HTTP Status: 429, Code: TOO_MANY_REQUESTS, Msg: Too many requests"
    assert looks_like_error(txt) and not looks_like_error({"accounts": []})
    assert "rate-limiting" in short_error(txt)
    fake = FakeWebull()
    fake.list_reply = []          # nothing parsed -> must raise, never show a fake $0 account
    with pytest.raises(RuntimeError):
        WebullView(fake).all_accounts()


def test_webull_text_replies_are_parsed():
    from trader.webull import WebullView
    fake = FakeWebull()
    fake.list_reply = ("Disclaimer...\n\n=== Account List ===\n"
                       "1. ID: ABC123XYZ4455  User ID: U1  Number: 5UX4455  Type: MARGIN  Class: X_MARGIN  Label: Individual Margin")
    bal = ("=== Account Balance ===\nCurrency:              USD\nTotal Cash Balance:    50.00\n"
           "Total Market Value:    450.00\nNet Liquidation:       500.00\n\n  --- USD ---\n  Cash Balance:        50.00\n")
    pos = ("=== Positions ===\n"
           "  Symbol: MP  Position ID: P1  Qty: 3  Type: EQUITY  Cost: 50.00  Last: 60.00  Market Value: 180.00  Unrealized P&L: 30.00  Currency: USD\n"
           "  Symbol: AR  Position ID: P2  Qty: 10  Type: EQUITY  Cost: 20.00  Last: 27.00  Market Value: 270.00  Unrealized P&L: 70.00  Currency: USD")
    orig = fake.session

    def session(fn):
        async def wrap(call):
            async def c(tool, args=None):
                if tool == "get_account_balance":
                    return bal
                if tool == "get_account_positions":
                    return pos
                return await call(tool, args)
            return await fn(c)
        return orig(wrap)
    fake.session = session
    a = WebullView(fake).all_accounts()[0]
    assert a["last4"] == "4455" and a["label"] == "Individual Margin" and a["total"] == 500.0 and a["cash"] == 50.0
    mp = next(p for p in a["positions"] if p["symbol"] == "MP")
    assert mp["qty"] == 3 and mp["avg_cost"] == 50.0 and mp["value"] == 180.0 and mp["pl"] == 30.0
    assert round(a["equities"], 2) == 450.0


def test_webull_client_refuses_trading_tools(tmp_path):
    from trader.webull import WebullMCP
    m = WebullMCP(state_dir=tmp_path)
    with pytest.raises(PermissionError):
        m.call("place_stock_order", {"symbol": "SPY"})
    with pytest.raises(PermissionError):
        m.call_many([("cancel_order", {})])


def test_webull_server_env_is_live_us_and_account_tools_only(monkeypatch, tmp_path):
    from trader import webull
    monkeypatch.delenv("WEBULL_APP_KEY", raising=False)
    monkeypatch.delenv("WEBULL_APP_SECRET", raising=False)
    assert not webull.connected()
    with pytest.raises(RuntimeError):
        webull.server_env(tmp_path)
    monkeypatch.setenv("WEBULL_APP_KEY", " k ")
    monkeypatch.setenv("WEBULL_APP_SECRET", "s")
    monkeypatch.setenv("WEBULL_TOOLSETS", "account,trading")  # must be overridden
    assert webull.connected()
    env = webull.server_env(tmp_path)
    assert env["WEBULL_APP_KEY"] == "k" and env["WEBULL_ENVIRONMENT"] == "prod" and env["WEBULL_REGION_ID"] == "us"
    assert env["WEBULL_TOOLSETS"] == "account" and env["WEBULL_TOKEN_DIR"] == str(tmp_path)


def test_all_holdings_merges_brokers(monkeypatch):
    from trader import holdings
    rh = [{"broker": "robinhood", "last4": "8040", "label": "MCP", "total": 900.0, "cash": 768.0, "equities": 132.0,
           "crypto": 0.0, "options": 0.0, "day_pl": 1.0, "pl": 5.0, "bot": True,
           "positions": [{"symbol": "QQQ", "qty": 0.08, "value": 52.7, "cost": 60.0, "day_pl": 0.5, "day_pct": 0.01}]}]
    wb = [{"broker": "webull", "last4": "8877", "label": "Webull", "total": 612.4, "cash": 102.4, "equities": 510.0,
           "crypto": 0.0, "options": 0.0, "day_pl": 2.0, "pl": 10.0, "bot": False,
           "positions": [{"symbol": "QQQ", "qty": 0.5, "value": 300.0, "cost": 250.0, "day_pl": 1.0, "day_pct": 0.01}]}]
    monkeypatch.setattr(holdings, "sources", lambda: {"robinhood": True, "webull": True})
    monkeypatch.setattr(holdings, "_robinhood_accounts", lambda: rh)
    monkeypatch.setattr(holdings, "_webull_accounts", lambda: wb)
    d = holdings.all_holdings()
    assert d["totals"]["total"] == pytest.approx(1512.4) and len(d["accounts"]) == 2
    q = d["combined"][0]
    assert q["symbol"] == "QQQ" and q["value"] == pytest.approx(352.7) and q["accounts"] == ["RH …8040", "WB …8877"]
    # one broker failing doesn't hide the other
    monkeypatch.setattr(holdings, "_webull_accounts", lambda: (_ for _ in ()).throw(RuntimeError("token expired")))
    d2 = holdings.all_holdings()
    assert len(d2["accounts"]) == 1 and "webull" in d2["errors"]


# ---------------------------------------------------------------- Webull bot
class FakeWebullTrade:
    """Text replies in the same format as the local Webull MCP server."""
    LIST = "=== Account List ===\n1. ID: ACC123456789  User ID: U1  Number: 5UX4455  Type: MARGIN  Class: X  Label: Individual Margin"
    BAL = ("=== Account Balance ===\nCurrency:              USD\nTotal Cash Balance:    500.00\n"
           "Net Liquidation:       1500.00\n\n  --- USD ---\n  Buying Power:        3000.00\n")
    POS = ("=== Positions ===\n"
           "  Symbol: PLTR  Position ID: P1  Qty: 4  Type: EQUITY  Cost: 50.00  Last: 175.00  Market Value: 700.00  Unrealized P&L: 500.00  Currency: USD\n"
           "  Symbol: SPY  Position ID: P2  Qty: 0.5  Type: EQUITY  Cost: 580.00  Last: 600.00  Market Value: 300.00  Unrealized P&L: 10.00  Currency: USD")
    OPEN = ("=== Open Orders ===\n\n[Order Entry 1]\nClient Order ID:  ptbotabc\nCombo Type:       NORMAL\n\n  [Order Details]\n"
            "    Client Order ID:    ptbotabc\n    Symbol:             QQQ\n    Side:               BUY\n    Status:             SUBMITTED\n"
            "\n[Order Entry 2]\nClient Order ID:  myown1\n\n  [Order Details]\n    Client Order ID:    myown1\n    Symbol:             PLTR\n"
            "    Side:               SELL\n    Status:             SUBMITTED\n")

    def __init__(self):
        self.calls = []

    def _reply(self, tool, args):
        from trader.webull import _refuse_trading
        from trader.webull_broker import TRADE_TOOLS
        if tool not in TRADE_TOOLS:
            _refuse_trading(tool)
        self.calls.append((tool, dict(args or {})))
        return {"get_account_list": self.LIST, "get_account_balance": self.BAL, "get_account_positions": self.POS,
                "get_open_orders": self.OPEN, "preview_stock_order": "=== Order Preview ===\n  Estimated Cost: 1",
                "place_stock_order": "client_order_id: x\norder_id: 1", "cancel_order": "ok"}.get(tool, "")

    def session(self, fn):
        import anyio

        async def call(tool, args=None):
            return self._reply(tool, args)
        return anyio.run(fn, call)

    def call(self, tool, args=None):
        return self._reply(tool, args)


def _wb(tmp_path, **wb):
    from trader.config import parse_raw
    from trader.webull_broker import WebullBroker

    class Data:
        def clock(self):
            return {"is_open": True}

        def daily_closes(self, syms, days, end=None):
            return pd.DataFrame({s: [100.0] for s in syms})
    s = parse_raw({"broker": "webull", "webull": wb})
    s.state_dir = tmp_path
    fake = FakeWebullTrade()
    return WebullBroker(s, mcp=fake, data=Data()), fake


def test_webull_bot_counts_only_cash_and_strategy_etfs(tmp_path):
    b, _ = _wb(tmp_path)
    snap = b.snapshot()
    assert snap.cash == 500.0                      # margin buying power (3000) is ignored
    assert snap.positions == {"SPY": 300.0}        # PLTR is yours, not the bot's
    assert snap.equity == 800.0


def test_webull_bot_shadow_previews_but_never_places(tmp_path):
    from trader.risk import Order
    b, fake = _wb(tmp_path)
    b.snapshot()
    assert b.submit(Order("QQQ", "buy", 200.0)) == "shadow"
    assert b.review(Order("SPY", "sell", 0, close_all=True)) == "Webull preview OK"
    tools = [c[0] for c in fake.calls]
    assert "preview_stock_order" in tools and "place_stock_order" not in tools
    b.cancel_open_orders()                          # shadow: cancels nothing
    assert "cancel_order" not in [c[0] for c in fake.calls]


def test_webull_bot_never_touches_your_stocks(tmp_path):
    from trader.risk import Order
    b, _ = _wb(tmp_path, live_orders=True)
    b.snapshot()
    with pytest.raises(PermissionError):
        b.submit(Order("PLTR", "sell", 0, close_all=True))
    from trader.webull_broker import WebullBroker
    real = WebullBroker(b.s)                       # Webull's server gets an allow-list of strategy ETFs only
    assert "PLTR" not in real.mcp.whitelist and "SPY" in real.mcp.whitelist


def test_webull_bot_live_orders_and_caps(tmp_path):
    from trader.risk import Order
    b, fake = _wb(tmp_path, live_orders=True, max_order_usd=250, max_day_usd=300)
    b.snapshot()
    coid = b.submit(Order("QQQ", "buy", 200.0))
    assert coid.startswith("ptbot") and len(coid) <= 32
    place = [a for t, a in fake.calls if t == "place_stock_order"][0]
    assert place["entrust_type"] == "QTY" and place["quantity"] == 2 and place["side"] == "BUY"   # whole shares at $100
    with pytest.raises(RuntimeError):
        b.submit(Order("QQQ", "buy", 260.0))       # over per-order cap
    with pytest.raises(RuntimeError):
        b.submit(Order("GLD", "buy", 150.0))       # over the day cap (200 + 150 > 300)
    b.submit(Order("SPY", "sell", 0, close_all=True))
    sell = [a for t, a in fake.calls if t == "place_stock_order"][-1]
    assert sell["entrust_type"] == "QTY" and sell["quantity"] == 0.5 and sell["side"] == "SELL"
    b.cancel_open_orders()
    cancelled = [a["client_order_id"] for t, a in fake.calls if t == "cancel_order"]
    assert cancelled == ["ptbotabc"]               # your own open order is left alone


def test_webull_bot_retries_rate_limited_order_with_same_id(tmp_path):
    from trader.risk import Order
    b, fake = _wb(tmp_path, live_orders=True)
    b._sleep = lambda s: None
    b.snapshot()
    replies = iter(["Server error: HTTP status: 429 Too Many Requests", "client_order_id: x\norder_id: 1"])
    orig = fake._reply
    fake._reply = lambda tool, args: next(replies) if tool == "place_stock_order" and fake.calls.append((tool, dict(args))) is None else orig(tool, args)
    coid = b.submit(Order("QQQ", "buy", 200.0))
    places = [a for t, a in fake.calls if t == "place_stock_order"]
    assert len(places) == 2 and {a["client_order_id"] for a in places} == {coid}   # same ID: can't double-place
    assert b.ledger.spent_today() == 200.0                                        # counted once


def test_webull_bot_retry_skips_order_that_already_went_through(tmp_path):
    from trader.risk import Order
    b, fake = _wb(tmp_path, live_orders=True)
    b._sleep = lambda s: None
    b.snapshot()
    state = {"placed": None, "n": 0}
    orig = fake._reply

    def reply(tool, args):
        if tool == "place_stock_order":
            fake.calls.append((tool, dict(args)))
            state["placed"] = args["client_order_id"]
            raise RuntimeError("McpError: Connection closed")   # order reached Webull, answer got lost
        if tool == "preview_stock_order" and state["n"] == 0:
            state["n"] = 1
            return orig(tool, args)
        if tool == "get_order_history":
            fake.calls.append((tool, dict(args)))
            return f"    Client Order ID:    {state['placed']}"
        return orig(tool, args)
    fake._reply = reply
    coid = b.submit(Order("QQQ", "buy", 200.0))
    assert coid == state["placed"]
    assert len([1 for t, _ in fake.calls if t == "place_stock_order"]) == 1


def test_webull_bot_gives_up_after_retries_and_says_why(tmp_path):
    from trader.risk import Order
    b, fake = _wb(tmp_path, live_orders=True)
    waits = []
    b._sleep = waits.append
    b.snapshot()
    orig = fake._reply
    fake._reply = lambda tool, args: "HTTP status: 429 Too Many Requests" if tool == "place_stock_order" else orig(tool, args)
    with pytest.raises(RuntimeError, match="after 4 tries.*rate-limiting"):
        b.submit(Order("QQQ", "buy", 200.0))
    assert waits == [15, 30, 60] and b.ledger.spent_today() == 0


def test_webull_busy_flag_makes_dashboards_wait_not_the_bot(tmp_path, monkeypatch):
    from trader import webull
    monkeypatch.setattr(webull, "BUSY_FILE", tmp_path / "busy")
    monkeypatch.setattr(webull, "GATE_FILE", tmp_path / "gate")
    monkeypatch.setattr(webull, "MIN_GAP_S", 0.0)
    b, _ = _wb(tmp_path, live_orders=True)
    b.mcp = webull.WebullMCP(state_dir=tmp_path)   # real client object; only the gate is exercised
    b.begin_trading()
    assert webull.bot_busy() and b.mcp.priority
    webull.wait_turn(priority=True)                 # the bot goes ahead
    with pytest.raises(RuntimeError, match="busy placing"):
        webull.wait_turn(priority=False)            # dashboards/alerts back off
    b.end_trading()
    assert not webull.bot_busy() and not b.mcp.priority
    webull.wait_turn(priority=False)


def test_webull_bot_skips_buy_smaller_than_one_share(tmp_path):
    from trader.risk import Order
    b, fake = _wb(tmp_path, live_orders=True)
    b.snapshot()
    with pytest.raises(RuntimeError, match="less than one share"):
        b.submit(Order("QQQ", "buy", 60.0))         # $60 at $100/share
    assert "place_stock_order" not in [c[0] for c in fake.calls]


def test_failed_orders_mean_rebalance_is_retried_next_day(tmp_path):
    from trader.journal import Journal
    j = Journal(tmp_path)
    rid = j.log_run("live", 900.0, True, {"BIL": 1.0}, [])
    assert j.last_rebalance() is not None
    j.unmark_rebalance(rid)
    assert j.last_rebalance() is None


def test_webull_429_message_keeps_webulls_words():
    from trader.webull import short_error
    msg = short_error("Server error (HTTP 429): [TOO_MANY_REQUESTS] fractional orders paused")
    assert "429" in msg and "fractional orders paused" in msg


def test_webull_trading_client_allows_only_listed_tools(tmp_path):
    from trader.webull import WebullMCP
    from trader.webull_broker import TRADE_TOOLS
    m = WebullMCP(state_dir=tmp_path, allow=TRADE_TOOLS)
    m._guard("place_stock_order")
    for bad in ("replace_stock_order", "place_option_order", "place_algo_order", "place_stock_combo_order"):
        with pytest.raises(PermissionError):
            m._guard(bad)


def test_webull_server_env_sandbox_whitelist(monkeypatch, tmp_path):
    from trader import webull
    monkeypatch.setenv("WEBULL_SANDBOX_APP_KEY", "k")
    monkeypatch.setenv("WEBULL_SANDBOX_APP_SECRET", "s")
    env = webull.server_env(tmp_path, environment="sandbox", toolsets="account,trading",
                            whitelist=["SPY", "BIL"], max_order_usd=500)
    assert env["WEBULL_ENVIRONMENT"] == "uat" and env["WEBULL_APP_KEY"] == "k"
    assert env["WEBULL_SYMBOL_WHITELIST"] == "BIL,SPY" and env["WEBULL_MAX_ORDER_NOTIONAL_USD"] == "500.0"


def test_webull_config_defaults_to_sandbox_shadow():
    from trader.brokers import is_real_money, mode_label
    from trader.config import parse_raw
    s = parse_raw({"broker": "webull"})
    assert s.webull.environment == "sandbox" and not s.webull.live_orders and not is_real_money(s)
    assert "shadow" in mode_label(s)
    s2 = parse_raw({"broker": "webull", "webull": {"environment": "prod", "live_orders": True}})
    assert is_real_money(s2)
    with pytest.raises(ValueError):
        parse_raw({"broker": "webull", "webull": {"environment": "paper"}})


def test_dashboard_stock_endpoint(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from trader.dashboard.app import create_app
    closes = synthetic_closes(days=900, seed=5)
    broker = FakeBroker(closes)
    cfg = tmp_path / "config.yaml"
    cfg.write_text("broker: alpaca\n")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "pw")
    monkeypatch.setenv("TRADER_STATE_DIR", str(tmp_path / "state"))
    c = TestClient(create_app(str(cfg), broker=broker))
    r = c.get("/api/stock/spy", auth=("matt", "pw"))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["symbol"] == "SPY" and d["bot"]["role"] == "core" and d["bot"]["row"]["symbol"] == "SPY"
    assert len(d["series"]["t"]) == len(d["series"]["close"]) > 100
    assert d["stats"]["hi52"] >= d["stats"]["last_close"] >= d["stats"]["lo52"]
    assert c.get("/api/stock/NOPE123", auth=("matt", "pw")).status_code == 404
    assert c.get("/api/stock/bad$sym", auth=("matt", "pw")).status_code == 400


# ---------------------------------------------------------------- holdings watch
def _wcfg():
    from trader.config import WatchConfig
    return WatchConfig()


def test_watch_price_rules():
    from trader.watch import price_alerts
    idx = pd.bdate_range("2025-01-01", periods=300)
    up = pd.Series(np.linspace(100, 160, 300), index=idx)            # steady climb
    snap = {"close": 160 * 0.93, "prev": 160.0, "date": (idx[-1] + pd.offsets.BDay(1)).date().isoformat()}
    kinds = {a["kind"] for a in price_alerts("XYZ", up, snap, _wcfg())}
    assert "move_down" in kinds                                        # -7% day
    # crosses below the 200-day average
    s2 = pd.Series(np.r_[np.linspace(100, 120, 250), np.full(49, 120.0)], index=idx[:299])
    snap2 = {"close": 112.0, "prev": 120.0, "date": idx[299].date().isoformat()}   # below the ~117 average, not a 52-week low
    kinds2 = {a["kind"] for a in price_alerts("XYZ", s2, snap2, _wcfg())}
    assert "below200" in kinds2 and "low52" not in kinds2
    # new 52-week high, small move -> only the high
    snap3 = {"close": 161.0, "prev": 160.0, "date": snap["date"]}
    kinds3 = [a["kind"] for a in price_alerts("XYZ", up, snap3, _wcfg())]
    assert kinds3 == ["high52"]


def test_watch_earnings_and_concentration():
    from datetime import date
    from trader.watch import concentration_alerts, earnings_alerts
    today = date(2026, 12, 14)
    cal = {"NKE": {"date": "2026-12-17", "timing": "pm", "estimate": 0.36}, "FAR": {"date": "2027-01-20", "timing": "am"},
           "TMR": {"date": "2026-12-15", "timing": "am"}}
    a = earnings_alerts(cal, today, _wcfg())
    keys = {x["key"] for x in a}
    assert "earn:NKE:2026-12-17" in keys and not any("FAR" in k for k in keys)
    assert "earn1:TMR:2026-12-15" in keys                         # day-before reminder
    assert "after the close" in next(x["text"] for x in a if x["symbol"] == "NKE")
    own = {"PLTR": {"value": 700.0}, "AR": {"value": 200.0}, "MP": {"value": 100.0}}
    c = concentration_alerts(own, _wcfg(), today)
    assert [x["symbol"] for x in c] == ["PLTR"]


def test_watch_news_parsing_keeps_only_relevant_recent():
    from datetime import datetime, timedelta, timezone
    from trader.watch import parse_news
    now = datetime.now(timezone.utc)
    t = lambda d: (now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%S.000+0000")
    text = ("=== Stock News List ===\n\n[1]\n  title: Big macro story\n  source: X\n  publish_time: " + t(0) +
            "\n  sentiment: NEUTRAL\n  related_symbols: ['NVDA']\n\n[2]\n  title: MP Materials gets upgrade\n  source: Benzinga\n"
            "  url: https://example.com/a\n  publish_time: " + t(1) + "\n  sentiment: POSITIVE\n  related_symbols: ['MP']\n\n"
            "[3]\n  title: Old MP story\n  publish_time: " + t(30) + "\n  related_symbols: ['MP']\n")
    items = parse_news(text, "MP")
    assert [i["title"] for i in items] == ["MP Materials gets upgrade"] and items[0]["sentiment"] == "positive"


def test_watch_run_sends_each_alert_once(tmp_path, monkeypatch):
    from trader import watch
    from trader.config import parse_raw
    monkeypatch.setattr(watch, "STATE", tmp_path)
    sent = []
    monkeypatch.setattr(watch.notify, "send", lambda s, msg: sent.append(msg))
    monkeypatch.setattr(watch, "_alpaca", lambda s: object())
    monkeypatch.setattr(watch, "snapshots", lambda alp, syms: {"PLTR": {"close": 90.0, "prev": 100.0, "date": "2026-11-27"}})
    monkeypatch.setattr(watch, "history", lambda alp, syms: pd.DataFrame())
    monkeypatch.setattr(watch, "earnings_calendar", lambda syms, days: {})
    monkeypatch.setattr(watch, "news_for", lambda syms: {"PLTR": [{"title": "Palantir slides", "source": "X"}]})
    h = {"accounts": [{"broker": "webull", "last4": "1418", "positions": [{"symbol": "PLTR", "value": 690.0}, {"symbol": "AR", "value": 150.0}]}]}
    s = parse_raw({})
    r1 = watch.run(s, send=True, holdings=h)
    assert r1["new"] >= 2 and len(sent) == 1 and "PLTR -10.0%" in sent[0] and "Palantir slides" in sent[0]
    r2 = watch.run(s, send=True, holdings=h)
    assert r2["new"] == 0 and len(sent) == 1                      # nothing repeated
    assert watch.latest()["alerts"]


def test_watch_schedule_weekdays_once():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from trader.config import parse_raw
    from trader.watch import due_times
    s = parse_raw({})
    ny = ZoneInfo("America/New_York")
    assert due_times(s, datetime(2026, 11, 30, 8, 30, tzinfo=ny), set()) == []
    d = due_times(s, datetime(2026, 11, 30, 9, 0, tzinfo=ny), set())
    assert d == ["2026-11-30 08:45"]
    assert due_times(s, datetime(2026, 11, 30, 17, 0, tzinfo=ny), set(d)) == ["2026-11-30 16:20"]
    assert due_times(s, datetime(2026, 11, 28, 17, 0, tzinfo=ny), set()) == []     # Saturday


# ---------------------------------------------------------------- swing bot (paper)
def test_swing_step_buy_at_open_then_trailing_stop():
    from trader.swing.config import SwingConfig
    from trader.swing.engine import Book, decide, fill_pending
    cfg = SwingConfig(max_positions=2, position_pct=0.5, trail_pct=0.10, cost=0.0)
    b = Book(cash=10_000.0)
    info = decide(b, "d1", {"AAA": 100.0}, {"AAA"}, {"AAA": -0.5}, {"AAA": 90.0}, cfg)
    assert [o["symbol"] for o in info["orders"]] == ["AAA"] and b.pending[0]["qty"] == 50
    fill_pending(b, "d2", {"AAA": 102.0}, cfg.cost)                    # fills at the NEXT open
    assert b.positions["AAA"]["entry_price"] == 102.0 and b.cash == 10_000 - 50 * 102
    decide(b, "d2", {"AAA": 120.0}, set(), {}, {"AAA": 100.0}, cfg)     # new high close
    assert b.positions["AAA"]["peak"] == 120.0 and not b.pending
    info = decide(b, "d3", {"AAA": 107.0}, set(), {}, {"AAA": 100.0}, cfg)   # 10.8% off the high
    assert info["exits"] == {"AAA": "trailing stop"}
    trades = []
    fill_pending(b, "d4", {"AAA": 106.0}, cfg.cost, on_trade=trades.append)
    assert not b.positions and trades[0]["exit_price"] == 106.0 and abs(trades[0]["ret"] - (106 / 102 - 1)) < 1e-9


def test_swing_slots_and_below_50_day_exit():
    from trader.swing.config import SwingConfig
    from trader.swing.engine import Book, decide
    cfg = SwingConfig(max_positions=1, position_pct=0.5, cost=0.0)
    b = Book(cash=10_000.0, positions={"OLD": {"qty": 10, "entry_price": 50, "entry_date": "d0", "peak": 55, "last": 55, "days": 3}})
    info = decide(b, "d1", {"OLD": 52.0, "NEW": 20.0, "NEW2": 30.0}, {"NEW", "NEW2"}, {"NEW": -0.9, "NEW2": -0.1},
                  {"OLD": 53.0}, cfg)
    assert info["exits"] == {"OLD": "below 50-day"}                     # 52 < 53
    assert info["chosen"] == ["NEW"] and info["skipped"]["NEW2"] == "no free slot"   # one slot freed, strongest wins
    info2 = decide(Book(cash=10_000.0), "d1", {"X": 20.0}, {"X"}, {"X": 0}, {}, cfg, earnings_ok=lambda s: False)
    assert info2["chosen"] == [] and "earnings" in info2["skipped"]["X"]


def test_swing_untradable_signal_is_skipped_and_slot_goes_to_next():
    from trader.swing.config import SwingConfig
    from trader.swing.engine import Book, decide
    cfg = SwingConfig(max_positions=1, position_pct=0.5, cost=0.0)
    asked = []

    def blocked(s):
        asked.append(s)
        return "not tradable at Alpaca" if s == "BAD" else None
    info = decide(Book(cash=10_000.0), "d1", {"BAD": 20.0, "OK": 30.0, "LOW": 40.0}, {"BAD", "OK", "LOW"},
                  {"BAD": -0.9, "OK": -0.1, "LOW": 0.0}, {}, cfg, blocked=blocked)
    assert info["chosen"] == ["OK"] and info["skipped"]["BAD"] == "not tradable at Alpaca"
    assert info["skipped"]["LOW"] == "no free slot" and asked == ["BAD", "OK"]   # only asked when it could be bought
    # lazy check reaches low-ranked signals once the stronger ones are skipped for earnings
    many = {f"E{i}": -1.0 + i / 100 for i in range(20)}
    info = decide(Book(cash=10_000.0), "d1", {**{k: 10.0 for k in many}, "BAD2": 10.0, "OK2": 10.0}, set(many) | {"BAD2", "OK2"},
                  {**many, "BAD2": 0.5, "OK2": 0.6}, {}, cfg, earnings_ok=lambda s: not s.startswith("E"),
                  blocked=lambda s: "not tradable at Alpaca" if s == "BAD2" else None)
    assert info["chosen"] == ["OK2"] and info["skipped"]["BAD2"] == "not tradable at Alpaca"


def test_swing_alpaca_order_check_reports_rejections():
    from trader.swing.engine import check_orders

    class Acct:
        def order_status(self, bid):
            return {"b1": ("filled", 101.5), "b2": ("rejected", None)}[bid]

    pending = [{"id": 1, "symbol": "AAA", "side": "buy", "qty": 10, "reason": "breakout", "broker_id": "b1"},
               {"id": 2, "symbol": "TECH", "side": "buy", "qty": 137, "reason": "breakout", "broker_id": "b2"},
               {"id": 3, "symbol": "OLD", "side": "buy", "qty": 5, "reason": "breakout"},            # no broker id
               {"id": 4, "symbol": "ERR", "side": "buy", "qty": 5, "reason": "breakout", "submit_error": "boom"}]
    res, retry = check_orders(pending, Acct(), "d2", {"AAA": 101.5, "OLD": 9.0})
    assert retry == []
    out = {o["symbol"]: o for o in res}
    assert out["AAA"]["status"] == "filled" and out["AAA"]["fill_price"] == 101.5 and out["AAA"]["fill_date"] == "d2"
    assert out["TECH"]["status"] == "rejected" and out["TECH"]["fill_price"] is None
    assert out["OLD"]["status"] == "filled" and out["OLD"]["fill_price"] == 9.0
    assert out["ERR"]["status"] == "error" and out["ERR"]["note"] == "boom"


def test_swing_alpaca_order_check_retries_failed_lookups():
    from trader.swing.engine import RETRY_RUNS, check_orders

    class Down:
        def order_status(self, bid):
            raise RuntimeError("api down")

    class Up:
        def order_status(self, bid):
            return "rejected", None

    o = {"id": 7, "symbol": "TECH", "side": "buy", "qty": 137, "reason": "breakout", "broker_id": "b7"}
    filled = {"id": 8, "symbol": "AAA", "side": "buy", "qty": 1, "reason": "breakout", "broker_id": "b8"}
    res, retry = check_orders([o, filled], Down(), "d2", {"AAA": 50.0})
    assert [r["symbol"] for r in res] == ["AAA"] and res[0]["status"] == "filled"     # sync proves the fill
    assert [r["symbol"] for r in retry] == ["TECH"] and retry[0]["tries"] == 1         # kept, not "not filled"
    res, retry = check_orders([], Up(), "d3", {}, retry)                                # API back next run
    assert retry == [] and res[0]["id"] == 7 and res[0]["status"] == "rejected"
    left = [o]
    for _ in range(RETRY_RUNS):                                                          # gives up eventually
        res, left = check_orders([], Down(), "d", {}, left)
    assert left == [] and res[0]["status"] == "unknown"


def test_swing_signals_breakout_volume_and_market_filter():
    from trader.swing.config import SwingConfig
    from trader.swing.signals import entry_signals, indicators
    idx = pd.bdate_range("2024-01-01", periods=260)
    up = np.linspace(50, 100, 260)
    C = pd.DataFrame({"BRK": up, "FLAT": np.r_[np.linspace(50, 100, 200), np.full(60, 95.0)], "LITE": up}, index=idx)
    V = pd.DataFrame(1e6, index=idx, columns=C.columns)
    V.iloc[-1, 0] = 3e6                                                   # BRK: heavy volume on the breakout day
    M = pd.DataFrame(True, index=idx, columns=C.columns)
    cfg = SwingConfig(rs_min=0.0, min_dollar_volume=1e6)
    spy_up = pd.Series(np.linspace(300, 400, 260), index=idx)
    sig, rank = entry_signals(C, V, M, indicators(C, V, spy_up, cfg), cfg)
    assert sig.iloc[-1].to_dict() == {"BRK": True, "FLAT": False, "LITE": False}   # LITE: no volume, FLAT: no new high
    spy_down = pd.Series(np.r_[np.linspace(300, 400, 200), np.linspace(400, 300, 60)], index=idx)
    sig2, _ = entry_signals(C, V, M, indicators(C, V, spy_down, cfg), cfg)
    assert not sig2.iloc[-1].any()                                        # SPY below its 200-day: no buying


def test_swing_replay_runs_same_engine():
    from trader.swing.config import SwingConfig
    from trader.swing.engine import replay
    rng = np.random.default_rng(1)
    idx = pd.bdate_range("2020-01-01", periods=600)
    cols = [f"S{i}" for i in range(30)]
    C = pd.DataFrame(np.exp(np.cumsum(rng.normal(0.0008, 0.02, (600, 30)), axis=0)) * 50, index=idx, columns=cols)
    O = C.shift(1).fillna(C) * (1 + rng.normal(0, 0.003, (600, 30)))
    V = pd.DataFrame(rng.uniform(1e6, 4e6, (600, 30)), index=idx, columns=cols)
    spy = pd.Series(np.linspace(300, 450, 600), index=idx)
    M = pd.DataFrame(True, index=idx, columns=cols)
    eq, trades = replay(O, C, V, M, spy, SwingConfig(min_dollar_volume=1e6), "2021-01-01")
    assert len(eq) > 300 and eq.iloc[0] == 100_000 and len(trades) > 5
    assert all(t["exit_date"] > t["entry_date"] for t in trades)


def test_swing_config_validation(tmp_path):
    from trader.swing import config as sc
    p = tmp_path / "s.yaml"
    p.write_text("swing:\n  trail_pct: 0.2\n  max_positions: 8\n")
    c = sc.load(p)
    assert c.trail_pct == 0.2 and c.max_positions == 8 and c.exit_sma == 50
    p.write_text("swing:\n  trail_pct: 0.9\n")
    with pytest.raises(ValueError):
        sc.load(p)
    p.write_text("swing:\n  bogus: 1\n")
    with pytest.raises(ValueError):
        sc.load(p)


# ---------------------------------------------------------------- Robinhood sign-in renewal
def _rh(tmp_path, obtained_ago, expires_in=518400):
    import json, time
    from trader.robinhood.mcp_client import OAuthMCP
    (tmp_path / "robinhood_oauth.json").write_text(json.dumps({
        "client": {"client_id": "cid"}, "obtained_at": time.time() - obtained_ago,
        "tokens": {"access_token": "old", "refresh_token": "r1", "token_type": "Bearer", "expires_in": expires_in}}))
    return OAuthMCP(tmp_path)


class _FakeHttp:
    def __init__(self, posts):
        self.posts = posts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url):
        class R:
            status_code = 404
        return R()

    def post(self, url, data=None, headers=None):
        self.posts.append((url, data))

        class R:
            status_code = 200
            text = ""

            def json(self):
                return {"access_token": "new", "expires_in": 518400, "token_type": "Bearer"}
        return R()


def test_robinhood_renews_sign_in_a_day_before_expiry(tmp_path, monkeypatch):
    import httpx, json
    posts = []
    monkeypatch.setattr(httpx, "Client", lambda **k: _FakeHttp(posts))
    fresh = _rh(tmp_path, obtained_ago=3600)
    assert fresh.refresh() is False and posts == []          # plenty of time left: nothing sent
    old = _rh(tmp_path, obtained_ago=5.5 * 86400)            # half a day left
    assert old.refresh() is True
    assert posts[0][1]["grant_type"] == "refresh_token" and posts[0][1]["refresh_token"] == "r1"
    saved = json.loads((tmp_path / "robinhood_oauth.json").read_text())
    assert saved["tokens"]["access_token"] == "new" and saved["tokens"]["refresh_token"] == "r1"
    assert old.storage.expires_at() > __import__("time").time() + 5 * 86400


def test_robinhood_retries_once_after_refusal_with_renewed_sign_in(tmp_path, monkeypatch):
    from trader.robinhood.mcp_client import LoginRequired
    m = _rh(tmp_path, obtained_ago=3600)
    calls = {"n": 0, "refresh": []}

    def once(fn):
        calls["n"] += 1
        if calls["n"] == 1:
            raise LoginRequired("Sign-in needed")
        return "ok"
    monkeypatch.setattr(m, "_once", once)
    monkeypatch.setattr(m, "refresh", lambda force=False: calls["refresh"].append(force) or force)
    assert m._run(lambda s: None) == "ok" and calls["n"] == 2 and calls["refresh"] == [False, True]

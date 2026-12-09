"""Autopilot: automated strategy / timeframe / market / parameter selection.

Covers the deployment lifecycle (candidate -> promoted -> retired), the fixed
criteria, incubation, the kill switch, the scanner's mode gating and an
end-to-end research run against the in-repo fake exchange.
"""
import asyncio
import json
import time

import numpy as np
import pytest

from grokbot import autopilot as apm
from grokbot.autopilot import Deployments, allowed_statuses, dep_id, run_inline
from grokbot.market.data import Candles
from grokbot.research import history
from grokbot.research import walkforward as wf

DAY = 86400


def result(strategy="volatility", tf="4h", market="futures", promote=True, expectancy=0.15, std=1.4,
           trades=300, max_dd_r=20.0, pf=1.25, symbols=("BTCUSDT", "ETHUSDT"), params=None, failed=()):
    checks = {k: (k not in failed) for k in ("min_trades", "min_pf", "min_expectancy_r", "positive_folds",
                                             "positive_symbols", "max_drawdown")}
    params = params or {**wf.combos(strategy)[0]}
    return {"strategy": strategy, "timeframe": tf, "scenario": market, "promote": promote and not failed,
            "checks": checks, "symbols": list(symbols), "n_symbols": len(symbols), "positive_symbols": 2,
            "positive_symbols_required": 2, "positive_folds": "8/10", "concentration": None,
            "oos": {"trades": trades, "net_r": expectancy * trades, "pf": pf, "win_rate": 38.0,
                    "expectancy_r": expectancy, "std_r": std, "max_dd_r": max_dd_r, "max_dd_pct": 9.0,
                    "return_pct": 20.0, "avg_cost_r": 0.06},
            "deploy_params": params, "latest_params": params, "data_end_ms": int(time.time() * 1000)}


def store(engine) -> Deployments:
    return engine.autopilot.store


# ----------------------------------------------------------------- research engine
def _synthetic(sym, n, tf_ms, seed):
    rng = np.random.default_rng(seed)
    end = int(time.time() * 1000) // tf_ms * tf_ms
    t = (end - n * tf_ms + np.arange(n) * tf_ms).astype(float)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.004, n)))
    lo = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.004, n)))
    v = rng.lognormal(3, 0.5, n)
    return Candles(sym, "4h", t, o, h, lo, c, v, v * c, t + tf_ms - 1, time.time())


def test_walk_forward_reports_deploy_params_and_scaled_symbol_criterion():
    data = {f"S{i}USDT": _synthetic(f"S{i}USDT", 2200, 14_400_000, i) for i in range(5)}
    r = wf.walk_forward(data, "4h", "volatility", "futures")
    assert r["positive_symbols_required"] == 3           # 60% of 5 = the original "3 of 5"
    assert r["n_symbols"] == 5 and r["deploy_params"] in wf.combos("volatility") + [None]
    assert r["oos"]["max_dd_r"] >= 0 and "std_r" in r["oos"]
    nine = {f"S{i}USDT": _synthetic(f"S{i}USDT", 1700, 14_400_000, i) for i in range(9)}
    assert wf.walk_forward(nine, "4h", "trend", "spot")["positive_symbols_required"] == 6
    assert wf.confirm_timeframes("4h") == ["1d"] and wf.confirm_timeframes("15m") == ["1h", "4h"]
    assert wf.confirm_timeframes("1d") == []


def test_scenario_uses_configured_fees(engine):
    engine.cfg.update("fees", {"spot_taker": 0.00075, "spot_maker": 0.00075}, "test")
    sc = wf.scenario_for("spot", engine.cfg.fees)
    assert sc["taker"] == 0.00075 and sc["allow_short"] is False
    assert wf.scenario_for("nocost", engine.cfg.fees)["taker"] == 0.0


# ----------------------------------------------------------------- lifecycle
@pytest.mark.safety
async def test_passing_configuration_becomes_paper_only_candidate(engine):
    s = store(engine)
    out = s.apply([result(), result("trend", promote=False, failed=("min_pf",))], run_id=1)
    assert out["passed"] == ["volatility:4h:futures"]
    d = s.get("volatility:4h:futures")
    assert d["status"] == "candidate" and d["params"] == wf.combos("volatility")[0]
    assert s.get("trend:4h:futures") is None             # failing configurations are never deployed
    assert [x["id"] for x in s.for_mode("paper")] == ["volatility:4h:futures"]
    assert s.for_mode("testnet") == [] and s.for_mode("live") == []   # incubation required first
    assert allowed_statuses("live") == ("promoted",)
    audit = engine.db.all("SELECT * FROM audit_log WHERE action='autopilot.candidate'")
    assert len(audit) == 1 and json.loads(audit[0]["detail"])["deployment"] == "volatility:4h:futures"


async def test_retires_after_two_consecutive_failed_runs_then_cooldown(engine):
    s = store(engine)
    t0 = time.time()
    s.apply([result()], now=t0)
    s.apply([result(failed=("max_drawdown",))], now=t0 + DAY)
    d = s.get("volatility:4h:futures")
    assert d["status"] == "candidate" and d["fail_streak"] == 1   # one marginal fail is tolerated
    s.apply([result()], now=t0 + 2 * DAY)
    assert s.get("volatility:4h:futures")["fail_streak"] == 0
    s.apply([result(failed=("min_pf",))], now=t0 + 3 * DAY)
    s.apply([result(failed=("min_pf",))], now=t0 + 4 * DAY)
    d = s.get("volatility:4h:futures")
    assert d["status"] == "retired" and "2 consecutive" in d["reason"]
    out = s.apply([result()], now=t0 + 10 * DAY)                    # passes again, but cooling down
    assert out["decisions"][0]["action"] == "cooldown" and s.get(d["id"])["status"] == "retired"
    s.apply([result()], now=t0 + 40 * DAY)                          # cooldown (30 days) over
    d = s.get(d["id"])
    assert d["status"] == "candidate" and d["candidate_since"] == pytest.approx(t0 + 40 * DAY)
    assert d["forward"] is None                                     # incubation starts over


async def test_deployment_cap_keeps_the_statistically_strongest(engine):
    engine.cfg.update("autopilot", {"max_deployments": 1}, "test")
    s = store(engine)
    out = s.apply([result("trend", expectancy=0.08, std=1.4), result("volatility", expectancy=0.2, std=1.4)])
    assert [d["id"] for d in s.all(apm.ACTIVE)] == ["volatility:4h:futures"]
    assert {x["action"] for x in out["decisions"]} == {"candidate", "deferred"}


async def test_out_of_space_retires_but_job_errors_change_nothing(engine):
    s = store(engine)
    s.apply([result(), result("trend", "1h", "spot")])
    s.apply([], space={dep_id("volatility", "4h", "futures")})        # trend:1h:spot left the space
    assert s.get("trend:1h:spot")["status"] == "retired"
    assert s.get("volatility:4h:futures")["status"] == "candidate"    # in space, no result: unchanged


async def test_parameters_are_rechosen_once_per_test_window(engine):
    s = store(engine)
    t0 = time.time()
    p1, p2 = wf.combos("volatility")[0], wf.combos("volatility")[3]
    s.apply([result(params=p1)], now=t0)
    s.apply([result(params=p2)], now=t0 + 5 * DAY)                    # 4h test window = 60 days
    assert s.get("volatility:4h:futures")["params"] == p1
    s.apply([result(params=p2)], now=t0 + 61 * DAY)
    d = s.get("volatility:4h:futures")
    assert d["params"] == p2 and d["history"][-1]["event"] == "params_refreshed"


# ----------------------------------------------------------------- incubation / kill switch
def fwd(rs, start=None):
    start = start or time.time() * 1000
    return [{"symbol": "BTCUSDT", "entry_t": int(start + i * 14_400_000), "exit_t": int(start + (i + 1) * 14_400_000),
             "direction": "LONG", "r": r, "reason": "take_profit" if r > 0 else "stop_loss"} for i, r in enumerate(rs)]


async def test_incubation_promotes_only_after_enough_forward_evidence(engine):
    s = store(engine)
    t0 = time.time()
    s.apply([result()], now=t0)
    d = s.get("volatility:4h:futures")
    good = [2.0, -1.0, -1.0, 2.0, -1.0, 2.0, -1.0, -1.0, 2.0, -1.0, 2.0]    # mean ~ +0.36R
    start = t0 * 1000
    assert s.update_forward(d, fwd(good[:5], start), [], t0 + 20 * DAY) is None   # too few trades
    d = s.get(d["id"])
    assert s.update_forward(d, fwd(good, start), [], t0 + 5 * DAY) is None        # enough trades, too early
    d = s.get(d["id"])
    assert d["forward"]["n"] == len(good)                                          # merged, not duplicated
    dec = s.update_forward(d, fwd(good, start), [], t0 + 15 * DAY)
    assert dec["action"] == "promoted"
    d = s.get(d["id"])
    assert d["status"] == "promoted" and d["forward"]["n"] == len(good)
    assert [x["id"] for x in s.for_mode("live")] == [d["id"]]


async def test_incubation_fails_when_forward_results_are_far_below_research(engine):
    s = store(engine)
    t0 = time.time()
    s.apply([result()], now=t0)
    d = s.get("volatility:4h:futures")
    bad = [-1.0] * 8 + [2.0, -1.0]                                          # mean -0.7R vs research +0.15R
    dec = s.update_forward(d, fwd(bad), [], t0 + 15 * DAY)
    assert dec["action"] == "retired" and s.get(d["id"])["status"] == "retired"


@pytest.mark.safety
async def test_disabled_autopilot_freezes_promotion_but_kill_switch_still_protects(engine):
    s = store(engine)
    t0 = time.time()
    s.apply([result(max_dd_r=5.0)], now=t0)
    engine.cfg.update("autopilot", {"enabled": False}, "test")
    d = s.get("volatility:4h:futures")
    good = [2.0, -1.0, -1.0, 2.0, -1.0, 2.0, -1.0, -1.0, 2.0, -1.0, 2.0]
    assert s.update_forward(d, fwd(good, t0 * 1000), [], t0 + 30 * DAY) is None   # would promote if enabled
    assert s.get(d["id"])["status"] == "candidate" and s.for_mode("live") == []
    dec = s.update_forward(s.get(d["id"]), fwd([-1.0] * 6, t0 * 1000 + 10**9), [], t0 + 31 * DAY)
    assert dec["action"] == "retired" and "kill switch" in dec["reason"]


@pytest.mark.safety
async def test_kill_switch_retires_on_drawdown_beyond_worst_research_drawdown(engine):
    s = store(engine)
    t0 = time.time()
    s.apply([result(max_dd_r=5.0)], now=t0)
    d = s.get("volatility:4h:futures")
    dec = s.update_forward(d, fwd([-1.0] * 6), [], t0 + DAY)               # 6R drawdown > 5R
    assert dec["action"] == "retired" and "drawdown" in s.get(d["id"])["reason"]
    assert s.for_mode("paper") == []


def _closed_position(engine, strategy, tf, market, r, opened_at, mode="live", n=[0]):
    n[0] += 1
    tid = f"T{n[0]:05d}"
    risk = 2.0
    engine.db.execute(
        "INSERT INTO trades(id,created_at,updated_at,mode,market,symbol,direction,strategy,timeframe,dedupe_key,"
        "stage,status,score,signal,sizing) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, opened_at, opened_at, mode, market, "BTCUSDT", "LONG", strategy, tf, tid, "CLOSED", "closed", 0.7,
         "{}", json.dumps({"risk_usdt": risk})))
    engine.db.execute(
        "INSERT INTO positions(trade_id,mode,market,symbol,direction,strategy,status,qty,entry_price,stop_price,"
        "target_price,leverage,margin,opened_at,closed_at,realized_pnl) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, mode, market, "BTCUSDT", "LONG", strategy, "CLOSED", "0.01", "60000", "59000", "62000", 1, "600",
         opened_at, opened_at + 3600, str(r * risk)))


@pytest.mark.safety
async def test_kill_switch_uses_actual_trades_and_ignores_testnet(engine):
    s = store(engine)
    t0 = time.time()
    s.apply([result(max_dd_r=50.0)], now=t0)
    d = s.get("volatility:4h:futures")
    d.update(status="promoted")
    s._upsert(d)
    for _ in range(12):   # testnet prices are not real market prices: never counted
        _closed_position(engine, "volatility", "4h", "futures", -1.0, t0 + 60, mode="testnet")
    assert s.actual_record(d) == []
    for r in [-1.0] * 10 + [0.5, -1.0]:
        _closed_position(engine, "volatility", "4h", "futures", r, t0 + 60)
    rs = s.actual_record(d)
    assert len(rs) == 12 and rs[0] == pytest.approx(-1.0)
    dec = s.update_forward(d, [], rs, t0 + 2 * DAY)
    assert dec["action"] == "retired" and "actual expectancy" in s.get(d["id"])["reason"]


# ----------------------------------------------------------------- scanner gating
@pytest.mark.safety
async def test_scanner_trades_deployments_only_where_validated(engine):
    s = store(engine)
    params = wf.combos("volatility")[1]
    s.apply([result(params=params, symbols=("BTCUSDT", "ETHUSDT", "XRPUSDT"))])
    jobs = engine.scanner.plan()
    assert {(j["market"], j["symbol"], j["tf"]) for j in jobs} == {("futures", "BTCUSDT", "4h"),
                                                                    ("futures", "ETHUSDT", "4h")}  # XRP: no rules
    assert all(j["strategies"] == {"volatility": params} and j["confirm"] == ["1d"] for j in jobs)
    engine.state._set("mode", "testnet")
    assert engine.scanner.plan() == []                    # candidates never trade outside paper
    d = s.get("volatility:4h:futures")
    d["status"] = "promoted"
    s._upsert(d)
    assert len(engine.scanner.plan()) == 2
    engine.cfg.update("strategies", {"volatility": {"enabled": False}}, "operator")
    assert engine.scanner.plan() == []                    # the operator's off switch always wins
    engine.cfg.update("strategies", {"volatility": {"enabled": True}}, "operator")
    engine.cfg.update("scanner", {"markets": ["spot"]}, "operator")
    assert engine.scanner.plan() == []


async def test_scanner_labels_deployment_signals(engine):
    from grokbot.strategy import strategies as st
    s = store(engine)
    s.apply([result("momentum", "1h", "spot", symbols=("BTCUSDT",))])
    import grokbot.agents.scanner as scm
    orig_eval = scm.evaluate

    def fake_eval(c, enabled, htf, allow_short=True):
        assert set(enabled) == {"momentum"}
        return [st.Signal("momentum", "LONG", 60000, 59000, 63000, 0.9, ["forced"], {})], []
    scm.evaluate = fake_eval
    try:
        engine.md._klines.pop(("spot", "BTCUSDT", "1h"), None)
        c = await engine.md.klines("spot", "BTCUSDT", "1h", scm.DEEP_KLINES)
        c.close_time[-1] = time.time() * 1000 - 5_000          # just closed
        cands = await engine.scanner.scan()
    finally:
        scm.evaluate = orig_eval
    assert len(cands) == 1 and "autopilot candidate deployment momentum:1h:spot" in cands[0]["signal"].reasons


# ----------------------------------------------------------------- operator cannot bypass
@pytest.mark.safety
async def test_operator_cannot_create_or_promote_deployments(engine, settings):
    from httpx import ASGITransport, AsyncClient

    from grokbot.api.app import create_app
    from conftest import PASSWORD
    app = create_app(settings, engine=engine, start_engine=False)
    app.state.engine = engine
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as cl:
        r = await cl.post("/api/auth/login", json={"password": PASSWORD}, headers={"X-Grok-Request": "1"})
        assert r.status_code == 200
        h = {"X-Grok-Request": "1"}
        r = await cl.put("/api/config/autopilot", json={"deployments": {"volatility:4h:futures": "promoted"}},
                         headers=h)
        assert r.status_code == 400
        r = await cl.put("/api/config/strategies", json={"trend": {"promoted": True}}, headers=h)
        assert r.status_code == 400
        r = await cl.put("/api/config/autopilot", json={"incubation_min_trades": 1}, headers=h)
        assert r.status_code == 400                       # incubation cannot be switched off
        r = await cl.put("/api/config/autopilot", json={"timeframes": ["4h", "1d"], "max_deployments": 3},
                         headers=h)
        assert r.status_code == 200 and engine.cfg.autopilot.max_deployments == 3
        st = (await cl.get("/api/autopilot")).json()
        assert st["rules"]["promotion"] == wf.PROMOTION and st["deployments"] == []
        assert (await cl.post("/api/autopilot/run", headers=h)).status_code == 200
        assert (await cl.post("/api/autopilot/run", headers=h)).status_code == 409   # already queued
    assert engine.db.all("SELECT * FROM deployments") == []


# ----------------------------------------------------------------- data plumbing
async def test_history_cache_downloads_once_then_appends(engine, fake, tmp_path):
    from grokbot.exchange.client import BinanceClient
    from grokbot.exchange.spot import SpotAdapter
    cache = history.HistoryCache(tmp_path / "h", SpotAdapter(BinanceClient("https://data-api.binance.vision", "spot",
                                                                           transport=fake.transport())))
    c = await cache.update("BTCUSDT", "4h", 2500)
    assert len(c) >= 2400 and np.all(np.diff(c.open_time) == 14_400_000)
    n_calls = len(fake.calls)
    assert len(await cache.update("BTCUSDT", "4h", 2500)) == len(c) and len(fake.calls) == n_calls  # fresh
    short = Candles(c.symbol, "4h", c.open_time[:-3], c.open[:-3], c.high[:-3], c.low[:-3], c.close[:-3],
                    c.volume[:-3], c.quote_volume[:-3], c.close_time[:-3], c.fetched_at)
    history.save(short, cache.path("BTCUSDT", "4h"))
    c2 = await cache.update("BTCUSDT", "4h", 2500)
    new_calls = fake.calls[n_calls:]
    assert len(new_calls) == 1 and int(new_calls[0][2]["limit"]) <= 6   # only the missing candles
    assert c2.open_time[-1] == c.open_time[-1] and np.all(np.diff(c2.open_time) == 14_400_000)


async def test_market_data_refetches_when_deeper_history_is_needed(engine, fake):
    engine.md._klines.clear()
    engine.md._kline_depth.clear()
    await engine.md.klines("spot", "BTCUSDT", "4h", 300)
    n = len(fake.calls)
    c = await engine.md.klines("spot", "BTCUSDT", "4h", 999)
    assert len(fake.calls) == n + 1 and len(c) >= 990
    assert int(fake.calls[-1][2]["limit"]) == 1000           # never above Binance's maximum
    await engine.md.klines("spot", "BTCUSDT", "4h", 300)
    assert len(fake.calls) == n + 1                          # deeper cache serves shallower requests


async def test_research_run_end_to_end_with_fake_exchange(engine, monkeypatch):
    monkeypatch.setitem(history.HISTORY_BARS, "4h", 2000)
    engine.cfg.update("autopilot", {"symbols": ["BTCUSDT", "ETHUSDT"], "timeframes": ["4h"],
                                    "markets": ["futures"]}, "test")
    engine.autopilot.run_jobs = run_inline
    summary = await engine.autopilot.run_research("test")
    assert "error" not in summary, summary
    assert summary["configurations"] == 5 and summary["evaluated"] == 5
    assert summary["universe"] == {"4h": ["BTCUSDT", "ETHUSDT"]}
    run = engine.autopilot.last_run()
    assert run["status"] == "ok" and run["summary"]["passed"] == summary["passed"]
    assert (engine.settings.data_dir / "walkforward.json").exists()
    assert (engine.settings.data_dir / "strategy_report.md").exists()
    st = engine.autopilot.status()
    assert st["search_space"]["configurations"] == 5 and st["next_research_at"] > time.time()
    # forward evaluation of a deployment on the cached history
    engine.autopilot.store.apply([result("volatility", "4h", "futures", symbols=("BTCUSDT", "ETHUSDT"))],
                                 now=time.time() - 120 * DAY)
    await engine.autopilot.monitor()
    d = engine.autopilot.store.get("volatility:4h:futures")
    assert d["forward"] is not None and d["forward"]["n"] == len(d["forward"]["trades"])
    assert all(t["entry_t"] >= (d["candidate_since"] or 0) * 1000 for t in d["forward"]["trades"])


async def test_research_jobs_run_in_separate_processes(engine, monkeypatch):
    """The real process pool (spawn) can import and pickle everything it needs."""
    monkeypatch.setitem(history.HISTORY_BARS, "4h", 2000)
    for s in ("BTCUSDT", "ETHUSDT"):
        await engine.autopilot.cache.update(s, "4h")
    job = {"tf": "4h", "strategy": "trend", "scenario": "spot", "sc": wf.SCENARIOS["spot"],
           "cache": str(engine.autopilot.cache.dir), "symbols": ["BTCUSDT", "ETHUSDT"], "min_score": 0.55,
           "min_net_rr": 1.5, "min_fraction": 0.0}
    out = await apm.run_in_processes(apm.research_job, [job], 1)
    assert len(out) == 1 and not out[0].get("error") and out[0]["strategy"] == "trend"


async def test_scheduler_closes_interrupted_runs_and_runs_requested_research(engine, monkeypatch):
    monkeypatch.setitem(history.HISTORY_BARS, "4h", 2000)
    engine.cfg.update("autopilot", {"symbols": ["BTCUSDT", "ETHUSDT"], "timeframes": ["4h"],
                                    "markets": ["futures"]}, "test")
    ap = engine.autopilot
    ap.run_jobs = run_inline
    stale = engine.db.execute("INSERT INTO research_runs(started_at,trigger,status) VALUES(?,?,?)",
                              (time.time() - 3600, "schedule", "running")).lastrowid

    async def quick(stop, seconds, wake=None):
        await asyncio.sleep(0.01)
    monkeypatch.setattr(ap, "_sleep", quick)
    assert ap.request_run("operator") and not ap.request_run("operator")   # one queued run at a time
    stop = asyncio.Event()
    task = asyncio.create_task(ap.loop(stop))
    for _ in range(1000):
        run = ap.last_run()
        if run and run["id"] != stale and run["status"] != "running":
            break
        await asyncio.sleep(0.02)
    stop.set()
    await asyncio.wait_for(task, 10)
    assert engine.db.one("SELECT status FROM research_runs WHERE id=?", (stale,))["status"] == "error"
    run = ap.last_run()
    assert run["status"] == "ok" and run["trigger"] == "operator" and run["summary"]["applied"] is True
    assert ap.next_research_at() > time.time() + 23 * 3600                    # next one is a day away


@pytest.mark.safety
async def test_research_while_autopilot_is_off_only_reports(engine, monkeypatch):
    monkeypatch.setitem(history.HISTORY_BARS, "4h", 2000)
    engine.cfg.update("autopilot", {"symbols": ["BTCUSDT", "ETHUSDT"], "timeframes": ["4h"],
                                    "markets": ["futures"], "enabled": False}, "test")
    engine.autopilot.run_jobs = run_inline
    engine.autopilot.store.apply([result()], now=time.time())   # an existing candidate stays untouched
    before = engine.autopilot.store.get("volatility:4h:futures")
    monkeypatch.setattr(engine.autopilot.store, "apply", lambda *a, **k: pytest.fail("decisions applied while off"))
    summary = await engine.autopilot.run_research("operator")
    assert summary["applied"] is False and summary["decisions"] == [] and summary["evaluated"] == 5
    after = engine.autopilot.store.get("volatility:4h:futures")
    sel = ("status", "params", "params_since", "symbols", "evidence", "candidate_since", "fail_streak")
    assert {k: after[k] for k in sel} == {k: before[k] for k in sel}      # selection frozen (monitoring continues)
    assert engine.autopilot.next_research_at() is None                        # nothing scheduled while off

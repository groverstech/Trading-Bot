"""AGENT 1 - SCANNER.

Scans the Spot and USDⓈ-M Futures pairs that the AUTOPILOT has deployed
strategies on. Each deployment carries its own validated strategy,
timeframe, market, parameters and symbol universe, and the scanner applies
exactly the higher-timeframe confirmation rule the walk-forward research
used. Testnet and live trade PROMOTED deployments only; paper also trades
CANDIDATES (their forward test) and, with paper_research_mode, every enabled
strategy on the configured research timeframes.

Strategies run on CLOSED candles only. The scanner never invents
opportunities: if no strategy's conditions are met, the cycle ends with
explicit no-trade decisions.
"""
from __future__ import annotations

import asyncio
import time
from collections import Counter

from ..config_store import ConfigStore
from ..market.data import TF_SECONDS, MarketData
from ..research.walkforward import confirm_timeframes
from ..strategy import indicators as ind
from ..strategy.strategies import STRATEGIES, NoTrade, evaluate
from .base import Agent

# Candles fetched for deployments: enough history for EMA200 / ADX / ATR to
# converge to the values the walk-forward research computed (Binance max 1000).
DEEP_KLINES = 999


class ScannerAgent(Agent):
    name = "scanner"
    title = "SCANNER"

    def __init__(self, logger, md: MarketData, cfg: ConfigStore, mode_fn=None, deployments_fn=None):
        super().__init__(logger)
        self.md, self.cfg, self.mode_fn = md, cfg, mode_fn
        self.deployments_fn = deployments_fn   # mode -> deployments allowed to trade in that mode
        self.metrics = {"cycles": 0, "signals": 0, "no_trade": 0, "markets_scanned": 0, "last_cycle_ms": 0}
        self.board: dict[str, dict] = {}   # per market:symbol summary for the watchlist
        self.no_trade_reasons: Counter = Counter()
        self._seen: set[str] = set()

    def _mode(self) -> str:
        return self.mode_fn() if self.mode_fn else "paper"

    def plan(self) -> list[dict]:
        """Scan jobs for the current mode: one per (market, symbol, timeframe,
        confirmation timeframes), each with the strategies and parameters to run."""
        mode, sc = self._mode(), self.cfg.scanner
        jobs: dict[tuple, dict] = {}
        covered: set[tuple] = set()

        def job(market, sym, tf, confirm):
            return jobs.setdefault((market, sym, tf, tuple(confirm)), {
                "market": market, "symbol": sym, "tf": tf, "confirm": list(confirm), "strategies": {},
                "deployments": {}})

        for d in (self.deployments_fn(mode) if self.deployments_fn else []):
            st = self.cfg.strategies.get(d["strategy"])
            if not st or not st.enabled or d["strategy"] not in STRATEGIES or d["market"] not in sc.markets:
                continue
            covered.add((d["strategy"], d["timeframe"], d["market"]))
            for sym in d["symbols"]:
                if sym not in self.md.rules[d["market"]]:
                    continue  # not listed on this market (or rules not loaded yet)
                j = job(d["market"], sym, d["timeframe"], confirm_timeframes(d["timeframe"]))
                j["strategies"][d["strategy"]] = d["params"]
                j["deployments"][d["strategy"]] = {"id": d["id"], "status": d["status"]}
        if mode == "paper" and self.cfg.automation.paper_research_mode:
            research = {n: s.params for n, s in self.cfg.strategies.items() if s.enabled and n in STRATEGIES}
            for market in sc.markets:
                for sym in (sc.spot_symbols if market == "spot" else sc.futures_symbols):
                    if sym not in self.md.rules[market]:
                        continue
                    for tf in sc.timeframes:
                        strats = {n: p for n, p in research.items() if (n, tf, market) not in covered}
                        if strats:
                            confirm = [x for x in sc.confirm_timeframes if TF_SECONDS[x] > TF_SECONDS[tf]]
                            j = job(market, sym, tf, confirm)
                            for n, p in strats.items():
                                j["strategies"].setdefault(n, p)
        return list(jobs.values())

    def tradable(self) -> dict[str, dict]:
        """Strategy -> parameters of everything allowed to trade in the current mode."""
        out: dict[str, dict] = {}
        for j in self.plan():
            for n, p in j["strategies"].items():
                out.setdefault(n, p)
        return out

    async def _scan_one(self, j: dict, sem: asyncio.Semaphore) -> list[dict]:
        market, symbol, tf = j["market"], j["symbol"], j["tf"]
        deep = bool(j["deployments"])
        async with sem:
            c = await self.md.klines(market, symbol, tf, DEEP_KLINES if deep else 300)
            htf = {}
            # Confirmation only from timeframes ABOVE the entry timeframe (mirrors research).
            for ctf in j["confirm"]:
                hc = await self.md.klines(market, symbol, ctf, DEEP_KLINES if deep else 250)
                htf[ctf] = ind.trend_direction(hc.close)
        sigs, nots = evaluate(c, j["strategies"], htf, allow_short=(market == "futures"))
        # A signal is only actionable shortly after its candle closed. After a
        # restart (or a slow cycle) the last closed candle can be old and the
        # market far from its close price, so such signals are discarded.
        if len(c):
            age = time.time() - c.close_time[-1] / 1000
            max_age = min(max(120.0, 2.0 * self.cfg.scanner.interval_seconds), TF_SECONDS[tf] * 0.5)
            if sigs and age > max_age:
                nots += [NoTrade(sg.strategy, f"stale signal: candle closed {age:.0f}s ago (max {max_age:.0f}s)") for sg in sigs]
                self.bump("stale_signals_dropped", len(sigs))
                sigs = []
        for sg in sigs:
            dep = j["deployments"].get(sg.strategy)
            sg.reasons.append(f"autopilot {dep['status']} deployment {dep['id']}" if dep else
                              "paper research mode (not validated)")
        for n in nots:
            self.no_trade_reasons[f"{n.strategy}: {n.reason.split('(')[0].strip()}"] += 1
        self.metrics["no_trade"] += len(nots)
        r = ind.rsi(c.close)[-1] if len(c) > 15 else float("nan")
        vm = ind.sma(c.volume, 20)
        self.board[f"{market}:{symbol}"] = {
            "market": market, "symbol": symbol, "timeframe": tf, "rsi": None if r != r else round(float(r), 1),
            "trend": {k: v for k, v in htf.items()},
            "vol_ratio": round(float(c.volume[-1] / vm[-2]), 2) if len(c) > 21 and vm[-2] else None,
            "signals": [s.strategy + ":" + s.direction for s in sigs], "candle": int(c.open_time[-1]) if len(c) else None,
            "ts": time.time()}
        out = []
        for s in sigs:
            out.append({"market": market, "symbol": symbol, "timeframe": tf, "signal": s,
                        "candle_open": int(c.open_time[-1])})
        return out

    async def scan(self) -> list[dict]:
        sc = self.cfg.scanner
        jobs = self.plan()
        if not jobs:
            self.done("No deployed strategies for this mode", activity="Idle: autopilot has nothing deployed")
            self.log("scan_skipped", f"No autopilot deployment may trade in {self._mode().upper()} mode "
                     "(none has passed validation"
                     + (" and incubation" if self._mode() != "paper" else "") + "); nothing to scan",
                     level="warning")
            return []
        self.busy(f"Scanning {len(jobs)} market/timeframe combinations")
        t0 = time.time()
        sem = asyncio.Semaphore(4)
        results = await asyncio.gather(*(self._scan_one(j, sem) for j in jobs), return_exceptions=True)
        cands, failures = [], []
        for j, r in zip(jobs, results):
            if isinstance(r, Exception):
                failures.append(f"{j['market']}:{j['symbol']}:{j['tf']} {r}")
            else:
                cands.extend(r)
        cands = [c for c in cands if c["signal"].score >= sc.min_score]
        below = sum(1 for r in results if not isinstance(r, Exception) for c in r) - len(cands)
        cands.sort(key=lambda c: c["signal"].score, reverse=True)
        cands = cands[: sc.max_signals_per_cycle]
        self.metrics["cycles"] += 1
        self.metrics["markets_scanned"] = len(jobs)
        self.metrics["signals"] += len(cands)
        self.metrics["last_cycle_ms"] = int((time.time() - t0) * 1000)
        self.metrics["top_no_trade_reasons"] = self.no_trade_reasons.most_common(5)
        summary = (f"Scanned {len(jobs)} markets: {len(cands)} opportunit{'y' if len(cands) == 1 else 'ies'}"
                   + (f", {below} below min score {sc.min_score}" if below else "")
                   + (f", {len(failures)} data errors" if failures else ""))
        self.log("scan_cycle", summary, data={"failures": failures[:10], "jobs": len(jobs)},
                 level="warning" if failures else "info")
        if failures and len(failures) == len(jobs) and jobs:
            self.fail(f"all scans failed: {failures[0]}")
        else:
            self.done("No trade - conditions not met" if not cands else
                      f"{cands[0]['symbol']} {cands[0]['signal'].direction} ({cands[0]['signal'].strategy})",
                      activity="Waiting for next scan cycle")
        return cands

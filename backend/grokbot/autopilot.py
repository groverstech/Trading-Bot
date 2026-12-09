"""AUTOPILOT: automated strategy, timeframe, market and parameter selection.

On a schedule (``research_interval_hours``) the autopilot refreshes Binance
price history, runs the walk-forward study over its whole search space
(every strategy x timeframe x market on the symbol universe) and manages
*deployments*: the only things the Scanner is allowed to trade.

  CANDIDATE  passed every FIXED walk-forward promotion criterion. Trades in
             PAPER only while its forward record (signals on price data that
             did not exist when it was selected) is collected.
  PROMOTED   finished incubation: at least ``incubation_min_trades`` forward
             trades over at least ``incubation_days``, with results not
             significantly worse than its out-of-sample research record.
             Eligible for paper, testnet and live.
  RETIRED    failed the criteria in two consecutive research runs, failed
             incubation, hit the kill switch (forward or actual results far
             below research, or a drawdown beyond the worst research
             drawdown), or left the search space. It cannot come back before
             ``cooldown_days`` and must then pass research and incubation again.

Parameters are chosen exactly as in each walk-forward fold (best on the
latest train window) and kept for one test window before being chosen again:
the deployment trades the same procedure whose results were validated.

Nothing here places orders, changes risk limits or bypasses a safeguard. A
deployment only decides which signals the Scanner produces; every signal
still passes Rug Check, the Sizer, the central Risk engine and, for real
money, the live-activation workflow. When nothing passes, nothing trades.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import multiprocessing
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any, Callable

from .db import Database, dumps, loads
from .market.data import TF_SECONDS
from .research import history
from .research import walkforward as wf

log = logging.getLogger("grokbot.autopilot")

ACTIVE = ("candidate", "promoted")
# Incubation passes if the forward mean R is no more than 1 standard error
# (of the research R distribution) below the research expectancy.
INCUBATION_Z = -1.0
# Kill switch: forward or actual mean R this many standard errors below research.
KILL_Z = -2.5
KILL_MIN_TRADES = 10
# Consecutive research runs failing the criteria before an active deployment retires.
FAIL_STREAK_RETIRE = 2
# Symbols need this fraction of the requested history to join a study.
MIN_HISTORY_FRACTION = 0.8
RETRY_FAILED_RUN_SECONDS = 1800
FORWARD_KEEP = 1000
HISTORY_KEEP = 60


def dep_id(strategy: str, tf: str, market: str) -> str:
    return f"{strategy}:{tf}:{market}"


def allowed_statuses(mode: str) -> tuple[str, ...]:
    """PAPER trades candidates (forward test) and promoted deployments.
    TESTNET and LIVE trade promoted deployments only."""
    return ACTIVE if mode == "paper" else ("promoted",)


def record_stats(rs: list[float]) -> dict:
    n = len(rs)
    if not n:
        return {"n": 0, "net_r": 0.0, "mean_r": None, "win_rate": None, "max_dd_r": 0.0}
    return {"n": n, "net_r": round(sum(rs), 4), "mean_r": round(sum(rs) / n, 4),
            "win_rate": round(100 * sum(1 for r in rs if r > 0) / n, 1), "max_dd_r": round(wf.max_drawdown_r(rs), 4)}


def quality(r: dict) -> float:
    """t-statistic of the out-of-sample expectancy; ranks competing candidates."""
    o = r["oos"]
    sd, n = o.get("std_r") or 0.0, o.get("trades") or 0
    return (o.get("expectancy_r") or 0.0) / (sd / math.sqrt(n)) if sd and n else 0.0


def z_vs_research(stats: dict, ev: dict) -> float | None:
    """How many standard errors the observed mean R is from the research mean."""
    o = ev.get("oos", {})
    mu, sd, n = o.get("expectancy_r"), o.get("std_r"), stats.get("n", 0)
    if mu is None or not sd or not n or stats.get("mean_r") is None:
        return None
    return (stats["mean_r"] - mu) / (sd / math.sqrt(n))


def evidence_of(r: dict, run_id: Any = None) -> dict:
    o = r["oos"]
    return {"run_id": run_id, "ts": time.time(),
            "oos": {k: o.get(k) for k in ("trades", "net_r", "pf", "win_rate", "expectancy_r", "std_r", "max_dd_r",
                                          "max_dd_pct", "return_pct", "avg_cost_r")},
            "checks": r["checks"], "promote": bool(r["promote"]), "positive_folds": r.get("positive_folds"),
            "positive_symbols": r.get("positive_symbols"), "positive_symbols_required": r.get("positive_symbols_required"),
            "n_symbols": r.get("n_symbols"), "concentration": r.get("concentration"),
            "deploy_params": r.get("deploy_params"), "latest_params": r.get("latest_params"),
            "data_end_ms": r.get("data_end_ms"), "quality_t": round(quality(r), 2)}


# --------------------------------------------------------------- worker processes
def _nice() -> None:
    try:
        os.nice(10)  # research yields the CPU to the trading process (POSIX only)
    except (AttributeError, OSError):
        pass


def load_universe(cache_dir: str, symbols: list[str], tf: str, min_fraction: float = 0.0) -> dict:
    need = int(history.HISTORY_BARS[tf] * min_fraction)
    out = {}
    for s in symbols:
        c = history.load(s, tf, Path(cache_dir) / f"{s}_{tf}.npz")
        if c is not None and len(c) and len(c) >= need:
            out[s] = c
    return out


def research_job(job: dict) -> dict:
    t0 = time.time()
    base = {"strategy": job["strategy"], "timeframe": job["tf"], "scenario": job["scenario"]}
    data = load_universe(job["cache"], job["symbols"], job["tf"], job.get("min_fraction", MIN_HISTORY_FRACTION))
    if len(data) < 2:
        return {**base, "error": f"not enough symbols with history ({len(data)})"}
    r = wf.walk_forward(data, job["tf"], job["strategy"], job["scenario"], sc=job["sc"],
                        min_score=job["min_score"], min_net_rr=job["min_net_rr"])
    r["runtime_s"] = round(time.time() - t0, 1)
    r["data"] = {s: [int(c.open_time[0]), int(c.close_time[-1]), len(c)] for s, c in data.items()}
    return r


def forward_job(job: dict) -> list[dict]:
    data = load_universe(job["cache"], job["symbols"], job["tf"])
    return wf.forward_trades(data, job["tf"], job["strategy"], job["params"], job["sc"], job["since_ms"],
                             job["min_score"], job["min_net_rr"])


async def run_in_processes(fn: Callable, jobs: list, workers: int,
                           on_done: Callable[[int, int], None] | None = None) -> list:
    """Run CPU-heavy research jobs in separate processes so the trading event
    loop never waits on them. A failing job yields {"error": ...}."""
    if not jobs:
        return []
    loop = asyncio.get_running_loop()
    ex = ProcessPoolExecutor(max_workers=max(1, min(workers, len(jobs))),
                             mp_context=multiprocessing.get_context("spawn"), initializer=_nice)
    try:
        futs = [loop.run_in_executor(ex, fn, j) for j in jobs]
        out = []
        for i, f in enumerate(futs):
            try:
                out.append(await f)
            except Exception as e:  # noqa: BLE001 - one bad job never stops the run
                out.append({"error": f"{type(e).__name__}: {e}"})
            if on_done:
                on_done(i + 1, len(jobs))
        return out
    finally:
        await loop.run_in_executor(None, lambda: ex.shutdown(wait=True, cancel_futures=True))


async def run_inline(fn: Callable, jobs: list, workers: int = 1,
                     on_done: Callable[[int, int], None] | None = None) -> list:
    """Same contract as run_in_processes, in-process (tests, tiny studies)."""
    out = []
    for i, j in enumerate(jobs):
        try:
            out.append(fn(j))
        except Exception as e:  # noqa: BLE001
            out.append({"error": f"{type(e).__name__}: {e}"})
        if on_done:
            on_done(i + 1, len(jobs))
    return out


# --------------------------------------------------------------- deployment store
class Deployments:
    """Deployment rows and their lifecycle. Synchronous; shared by the server
    (Autopilot) and the research CLI. Rows are written only from here."""

    def __init__(self, db: Database, cfg, notify: Callable[..., None] | None = None):
        self.db, self.cfg = db, cfg
        self.notify = notify or (lambda event, message, data=None, level="info": None)

    # ----------------------------------------------------------- queries
    @staticmethod
    def _decode(r: dict) -> dict:
        for k, empty in (("params", {}), ("symbols", []), ("evidence", {}), ("forward", None), ("actual", None),
                         ("history", [])):
            r[k] = loads(r[k]) if r.get(k) else empty
        return r

    def all(self, statuses: tuple[str, ...] | list[str] | None = None) -> list[dict]:
        q, args = "SELECT * FROM deployments", ()
        if statuses:
            q += f" WHERE status IN ({','.join('?' * len(statuses))})"
            args = tuple(statuses)
        return [self._decode(r) for r in self.db.all(q + " ORDER BY id", args)]

    def get(self, did: str) -> dict | None:
        r = self.db.one("SELECT * FROM deployments WHERE id=?", (did,))
        return self._decode(r) if r else None

    def for_mode(self, mode: str) -> list[dict]:
        return self.all(allowed_statuses(mode))

    # ----------------------------------------------------------- writes
    def _upsert(self, d: dict) -> None:
        cols = ("id", "strategy", "timeframe", "market", "status", "params", "params_since", "symbols", "evidence",
                "forward", "actual", "candidate_since", "promoted_at", "retired_at", "reason", "fail_streak",
                "history", "created_at", "updated_at")
        enc = {k: dumps(d[k]) if k in ("params", "symbols", "evidence", "history") or
               (k in ("forward", "actual") and d.get(k) is not None) else d.get(k) for k in cols}
        self.db.execute(
            f"INSERT INTO deployments({','.join(cols)}) VALUES({','.join('?' * len(cols))}) "
            f"ON CONFLICT(id) DO UPDATE SET {','.join(f'{c}=excluded.{c}' for c in cols if c != 'id')}",
            tuple(enc[c] for c in cols))

    def _event(self, d: dict, event: str, reason: str, now: float, actor: str, level: str = "info",
               detail: dict | None = None) -> dict:
        entry = {"ts": now, "event": event, "reason": reason, **(detail or {})}
        d["history"] = (d.get("history") or [])[-(HISTORY_KEEP - 1):] + [entry]
        d["updated_at"] = now
        self._upsert(d)
        self.cfg.audit(actor, f"autopilot.{event}", {"deployment": d["id"], "status": d["status"], "reason": reason,
                                                    "params": d["params"], **(detail or {})})
        self.notify(event, f"Autopilot {event.replace('_', ' ')}: {d['id']} - {reason}",
                    {"deployment": d["id"], "status": d["status"], **(detail or {})}, level)
        return {"id": d["id"], "action": event, "reason": reason}

    def _retire(self, d: dict, reason: str, now: float, actor: str) -> dict:
        d.update(status="retired", retired_at=now, reason=reason)
        return self._event(d, "retired", reason, now, actor, "warning")

    # ----------------------------------------------------------- research decisions
    def apply(self, results: list[dict], actor: str = "autopilot", run_id: Any = None,
              space: set[str] | None = None, now: float | None = None) -> dict:
        """Apply one research run. ``space``: every deployment id the run was
        meant to cover; active deployments outside it are retired. Ids that
        errored (no result) are left unchanged."""
        now = now or time.time()
        ap = self.cfg.autopilot
        res = {dep_id(r["strategy"], r["timeframe"], r["scenario"]): r for r in results
               if not r.get("error") and r.get("scenario") in ("spot", "futures")}
        existing = {d["id"]: d for d in self.all()}
        decisions: list[dict] = []

        # 1. Deployments already trading (candidate or promoted).
        for did, d in existing.items():
            if d["status"] not in ACTIVE:
                continue
            r = res.get(did)
            if r is None:
                if space is not None and did not in space:
                    decisions.append(self._retire(d, "removed from the autopilot search space", now, actor))
                continue
            d["evidence"] = evidence_of(r, run_id)
            if r["promote"]:
                d["fail_streak"], d["symbols"] = 0, r["symbols"]
                due = now >= (d["params_since"] or 0) + wf.WINDOWS[d["timeframe"]][1] * TF_SECONDS[d["timeframe"]]
                new_p = r.get("deploy_params")
                if due and new_p:
                    changed = new_p != d["params"]
                    old_p, d["params"], d["params_since"] = d["params"], new_p, now
                    decisions.append(self._event(
                        d, "params_refreshed" if changed else "params_confirmed",
                        "parameters re-chosen on the latest train window (one test window elapsed)", now, actor,
                        detail={"old_params": old_p, "new_params": new_p}))
                else:
                    d["updated_at"] = now
                    self._upsert(d)
                    decisions.append({"id": did, "action": "kept", "reason": "still passes every criterion"})
            else:
                d["fail_streak"] = int(d.get("fail_streak") or 0) + 1
                failed = [k for k, v in r["checks"].items() if not v]
                if d["fail_streak"] >= FAIL_STREAK_RETIRE:
                    decisions.append(self._retire(
                        d, f"failed the walk-forward criteria in {d['fail_streak']} consecutive research runs "
                           f"({', '.join(failed)})", now, actor))
                else:
                    decisions.append(self._event(d, "criteria_warning",
                                                 f"failed {', '.join(failed)} in this research run; retires if it "
                                                 f"fails again", now, actor, "warning"))

        # 2. New candidates, strongest first, up to the deployment cap.
        active = sum(1 for d in self.all(ACTIVE))
        eligible = []
        for did, r in res.items():
            d = existing.get(did)
            if not r["promote"] or (d and d["status"] in ACTIVE):
                continue
            if d and d["status"] == "retired" and now < (d["retired_at"] or 0) + ap.cooldown_days * 86400:
                left = ((d["retired_at"] or 0) + ap.cooldown_days * 86400 - now) / 86400
                decisions.append({"id": did, "action": "cooldown",
                                  "reason": f"passes again but was retired; cooldown has {left:.1f} days left"})
                continue
            if not (r.get("deploy_params") or r.get("latest_params")):
                continue
            eligible.append(r)
        eligible.sort(key=quality, reverse=True)
        for k, r in enumerate(eligible):
            did = dep_id(r["strategy"], r["timeframe"], r["scenario"])
            if active >= ap.max_deployments:
                decisions.append({"id": did, "action": "deferred",
                                  "reason": f"passes, but {ap.max_deployments} deployments are already active"})
                continue
            d = existing.get(did) or {"id": did, "strategy": r["strategy"], "timeframe": r["timeframe"],
                                      "market": r["scenario"], "history": [], "created_at": now}
            d.update(status="candidate", params=r.get("deploy_params") or r["latest_params"], params_since=now,
                     symbols=r["symbols"], evidence=evidence_of(r, run_id), forward=None, actual=None,
                     candidate_since=now, promoted_at=None, retired_at=None, fail_streak=0,
                     reason="passed every walk-forward promotion criterion; paper forward test (incubation) started")
            o = r["oos"]
            decisions.append(self._event(
                d, "candidate", d["reason"], now, actor,
                detail={"oos_trades": o["trades"], "pf": o["pf"], "expectancy_r": o["expectancy_r"],
                        "max_dd_pct": o["max_dd_pct"], "quality_t": round(quality(r), 2)}))
            active += 1
        return {"decisions": decisions, "passed": sorted(did for did, r in res.items() if r["promote"]),
                "evaluated": len(res)}

    # ----------------------------------------------------------- forward / actual evaluation
    def actual_record(self, d: dict, include_paper: bool = True) -> list[float]:
        """R multiples of trades this deployment actually closed (paper/live;
        testnet prices are not real market prices and are excluded)."""
        modes = ("paper", "live") if include_paper else ("live",)
        rows = self.db.all(
            "SELECT p.realized_pnl, p.closed_at, t.sizing FROM positions p JOIN trades t ON t.id = p.trade_id "
            f"WHERE p.status='CLOSED' AND p.strategy=? AND t.timeframe=? AND p.market=? AND p.opened_at >= ? "
            f"AND p.mode IN ({','.join('?' * len(modes))}) ORDER BY p.closed_at",
            (d["strategy"], d["timeframe"], d["market"], d["candidate_since"] or 0, *modes))
        out = []
        for row in rows:
            risk = (loads(row["sizing"]) or {}).get("risk_usdt") or 0
            if risk > 0:
                out.append(float(row["realized_pnl"]) / float(risk))
        return out

    def evaluate(self, d: dict, fwd: dict, act: dict, now: float) -> tuple[str, str] | None:
        """Incubation and kill-switch decision: ('promoted'|'retired', reason) or None."""
        ap = self.cfg.autopilot
        ev = d.get("evidence") or {}
        o = ev.get("oos", {})
        dd_limit = ap.kill_dd_multiple * (o.get("max_dd_r") or 0)
        for name, s in (("forward", fwd), ("actual", act)):
            if not s or not s.get("n"):
                continue
            if dd_limit > 0 and s["max_dd_r"] > dd_limit:
                return "retired", (f"kill switch: {name} drawdown {s['max_dd_r']:.1f}R exceeds {dd_limit:.1f}R "
                                   f"(worst research drawdown x {ap.kill_dd_multiple:g})")
            z = z_vs_research(s, ev)
            if s["n"] >= KILL_MIN_TRADES and z is not None and z <= KILL_Z:
                return "retired", (f"kill switch: {name} expectancy {s['mean_r']:+.2f}R over {s['n']} trades is far "
                                   f"below research {o.get('expectancy_r', 0):+.2f}R (z {z:.1f})")
        # Turning the autopilot off freezes the selection: no promotion while it
        # is off (the kill switch above keeps protecting either way).
        if d["status"] == "candidate" and ap.enabled:
            age_days = (now - (d["candidate_since"] or now)) / 86400
            n = (fwd or {}).get("n", 0)
            if n >= ap.incubation_min_trades and age_days >= ap.incubation_days:
                z = z_vs_research(fwd, ev)
                summary = (f"{n} forward trades over {age_days:.0f} days, expectancy {fwd['mean_r']:+.2f}R vs research "
                           f"{o.get('expectancy_r', 0):+.2f}R (z {z:+.1f})")
                if z is not None and z >= INCUBATION_Z:
                    return "promoted", f"incubation passed: {summary}"
                return "retired", f"incubation failed: {summary}"
        return None

    def update_forward(self, d: dict, new_trades: list[dict], actual_rs: list[float], now: float,
                       actor: str = "autopilot") -> dict | None:
        """Merge newly simulated forward trades, refresh stats and apply the
        incubation / kill-switch decision. Returns the decision, if any."""
        known = {(t["symbol"], t["entry_t"]) for t in (d.get("forward") or {}).get("trades", [])}
        trades = list((d.get("forward") or {}).get("trades", []))
        trades += [t for t in new_trades if (t["symbol"], t["entry_t"]) not in known]
        trades.sort(key=lambda t: t["entry_t"])
        trades = trades[-FORWARD_KEEP:]
        fwd = {**record_stats([t["r"] for t in trades]), "trades": trades, "updated": now}
        act = {**record_stats(actual_rs), "updated": now}
        d["forward"], d["actual"], d["updated_at"] = fwd, act, now
        dec = self.evaluate(d, fwd, act, now)
        if not dec:
            self._upsert(d)
            return None
        status, reason = dec
        if status == "promoted":
            d.update(status="promoted", promoted_at=now, reason=reason)
            return self._event(d, "promoted", reason, now, actor, "warning",
                               detail={"forward_n": fwd["n"], "forward_mean_r": fwd["mean_r"]})
        return self._retire(d, reason, now, actor)


# --------------------------------------------------------------- scheduler
class Autopilot:
    def __init__(self, engine):
        from .exchange.client import BinanceClient
        from .exchange.spot import SpotAdapter
        self.e = engine
        self.db, self.cfg = engine.db, engine.cfg
        self.store = Deployments(self.db, self.cfg, self._notify)
        self.client = BinanceClient(engine.settings.research_data_url, "spot", transport=engine._transport)
        self.cache = history.HistoryCache(engine.settings.data_dir / "history", SpotAdapter(self.client))
        self.run_jobs: Callable = run_in_processes   # tests substitute run_inline
        self.running: str | None = None
        self.progress: dict = {}
        self.last_monitor: float | None = None
        self.last_error: str | None = None
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._requested: str | None = None
        self._stream_tfs: tuple = tuple(sorted(self.stream_timeframes()))

    # ----------------------------------------------------------- helpers
    def _notify(self, event: str, message: str, data: dict | None = None, level: str = "info") -> None:
        self.e.logger.record("autopilot", event, message, None, data, level)

    def universe(self) -> list[str]:
        sc = self.cfg.scanner
        return list(self.cfg.autopilot.symbols or dict.fromkeys(sc.spot_symbols + sc.futures_symbols))

    def markets(self) -> list[str]:
        return [m for m in self.cfg.autopilot.markets if m in self.cfg.scanner.markets]

    def strategies(self) -> list[str]:
        """Strategies the research covers: those the operator has not disabled."""
        return [st for st in wf.GRIDS if st in self.cfg.strategies and self.cfg.strategies[st].enabled]

    def space(self) -> set[str]:
        """Every deployment id the search space covers. Disabled strategies stay
        in it (their deployments are frozen, not retired), but are not researched."""
        ap = self.cfg.autopilot
        return {dep_id(st, tf, m) for tf in ap.timeframes for st in wf.GRIDS for m in self.markets()}

    def stream_timeframes(self) -> list[str]:
        tfs = []
        for d in self.store.all(ACTIVE):
            tfs += [d["timeframe"], *wf.confirm_timeframes(d["timeframe"])]
        return list(dict.fromkeys(tfs))

    def _sync_streams(self) -> None:
        tfs = tuple(sorted(self.stream_timeframes()))
        if tfs != self._stream_tfs:
            self._stream_tfs = tfs
            if getattr(self.e, "streams", None):
                self.e.streams.resubscribe()

    def _workers(self) -> int:
        return self.cfg.autopilot.workers or max(1, (os.cpu_count() or 2) - 1)

    def last_run(self, ok_only: bool = False) -> dict | None:
        q = "SELECT * FROM research_runs" + (" WHERE status='ok'" if ok_only else "") + " ORDER BY id DESC LIMIT 1"
        r = self.db.one(q)
        if r:
            r["summary"] = loads(r["summary"])
        return r

    def next_research_at(self) -> float | None:
        ap = self.cfg.autopilot
        if not ap.enabled:
            return None
        last, ok = self.last_run(), self.last_run(ok_only=True)
        if last and last["status"] == "running":
            return None
        if last and last["status"] == "error" and last["finished_at"]:
            retry = last["finished_at"] + RETRY_FAILED_RUN_SECONDS
            regular = (ok["finished_at"] + ap.research_interval_hours * 3600) if ok and ok["finished_at"] else retry
            return min(retry, regular)
        if ok and ok["finished_at"]:
            return ok["finished_at"] + ap.research_interval_hours * 3600
        return time.time()

    # ----------------------------------------------------------- scheduling
    def request_run(self, trigger: str = "operator") -> bool:
        if self.running == "research" or self._requested:
            return False
        self._requested = trigger
        self._wake.set()
        return True

    async def loop(self, stop: asyncio.Event) -> None:
        # Only the process running this loop runs research, so a run still marked
        # 'running' was interrupted by a restart and can never finish: close it so
        # scheduling resumes. (Command-line tools that open the database never run it.)
        self.db.execute("UPDATE research_runs SET status='error', finished_at=?, error=? WHERE status='running'",
                        (time.time(), "interrupted by a restart"))
        await self._sleep(stop, 20)  # let market data warm up first
        while not stop.is_set():
            self._wake.clear()
            try:
                ap = self.cfg.autopilot
                now = time.time()
                nxt = self.next_research_at()
                if self._requested or (nxt is not None and now >= nxt):
                    trigger, self._requested = self._requested or "schedule", None
                    await self.run_research(trigger)
                elif self.store.all(ACTIVE) and (self.last_monitor is None or
                                                 now - self.last_monitor >= ap.monitor_interval_minutes * 60):
                    await self.monitor()
            except Exception as e:  # noqa: BLE001 - the scheduler never dies
                log.exception("autopilot loop")
                self.last_error = str(e)[:300]
            await self._sleep(stop, 30, self._wake)

    @staticmethod
    async def _sleep(stop: asyncio.Event, seconds: float, wake: asyncio.Event | None = None) -> None:
        waits = [asyncio.create_task(stop.wait())] + ([asyncio.create_task(wake.wait())] if wake else [])
        _, pending = await asyncio.wait(waits, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()

    # ----------------------------------------------------------- research
    async def run_research(self, trigger: str = "schedule") -> dict:
        async with self._lock:
            self.running = "research"
            t0 = time.time()
            run_id = self.db.execute("INSERT INTO research_runs(started_at,trigger,status) VALUES(?,?,?)",
                                     (t0, trigger, "running")).lastrowid
            self._notify("research_started", f"Autopilot research run #{run_id} started ({trigger})",
                         {"run_id": run_id})
            try:
                summary = await self._research(run_id)
                summary["runtime_s"] = round(time.time() - t0, 1)
                self.db.execute("UPDATE research_runs SET finished_at=?, status='ok', summary=? WHERE id=?",
                                (time.time(), dumps(summary), run_id))
                self.last_error = None
                acts = [x for x in summary["decisions"] if x["action"] not in ("kept",)]
                self._notify("research_finished",
                             f"Autopilot research run #{run_id}: {summary['evaluated']} configurations evaluated, "
                             f"{len(summary['passed'])} pass every criterion"
                             + ("" if summary["applied"] else "; report only (autopilot off)")
                             + (f"; {len(acts)} decision(s)" if acts else "; no change"), {"run_id": run_id,
                                                                                            "passed": summary["passed"]})
            except Exception as e:  # noqa: BLE001
                log.exception("autopilot research")
                self.last_error = f"{type(e).__name__}: {e}"[:300]
                self.db.execute("UPDATE research_runs SET finished_at=?, status='error', error=? WHERE id=?",
                                (time.time(), self.last_error, run_id))
                self._notify("research_failed", f"Autopilot research run #{run_id} failed: {self.last_error}",
                             {"run_id": run_id}, "error")
                summary = {"error": self.last_error}
            finally:
                self.running, self.progress = None, {}
        if self.store.all(ACTIVE):
            await self.monitor()
        return summary

    async def _research(self, run_id: int) -> dict:
        ap, cfg = self.cfg.autopilot, self.cfg
        t_start = time.time()
        symbols, markets = self.universe(), self.markets()
        if not markets:
            raise ValueError("no market is both in the autopilot search space and enabled in the scanner")
        if not self.strategies():
            raise ValueError("every strategy is disabled")
        total = len(symbols) * len(ap.timeframes)
        self.progress = {"stage": "downloading price history", "done": 0, "total": total, "started": time.time()}
        usable: dict[str, list[str]] = {}
        excluded: dict[str, dict[str, str]] = {}
        for tf in ap.timeframes:
            for s in symbols:
                try:
                    c = await self.cache.update(s, tf)
                    if len(c) >= history.HISTORY_BARS[tf] * MIN_HISTORY_FRACTION:
                        usable.setdefault(tf, []).append(s)
                    else:
                        excluded.setdefault(tf, {})[s] = f"only {len(c)} bars of history"
                except Exception as e:  # noqa: BLE001
                    excluded.setdefault(tf, {})[s] = f"download failed: {e}"[:200]
                self.progress["done"] += 1
        jobs = [{"tf": tf, "strategy": st, "scenario": m, "sc": wf.scenario_for(m, cfg.fees),
                 "cache": str(self.cache.dir), "symbols": usable.get(tf, []), "min_score": cfg.scanner.min_score,
                 "min_net_rr": cfg.risk.min_reward_risk}
                for tf in ap.timeframes for st in self.strategies() for m in markets if len(usable.get(tf, [])) >= 2]
        if not jobs:
            raise RuntimeError("no price history available for any timeframe")
        self.progress = {"stage": "walk-forward study", "done": 0, "total": len(jobs), "started": time.time()}

        def tick(done: int, n: int) -> None:
            self.progress["done"] = done

        results = await self.run_jobs(research_job, jobs, self._workers(), tick)
        errors = [{"job": {k: j[k] for k in ("tf", "strategy", "scenario")}, "error": r.get("error")}
                  for j, r in zip(jobs, results) if not isinstance(r, dict) or r.get("error")]
        ok = [r for r in results if isinstance(r, dict) and not r.get("error")]
        self._write_report(ok, symbols, jobs, time.time() - t_start)
        if ap.enabled:
            applied = self.store.apply(ok, actor="autopilot", run_id=run_id, space=self.space())
            self._sync_streams()
        else:   # off = selection frozen: an operator-requested run only reports
            applied = {"decisions": [], "evaluated": len(ok), "passed": sorted(
                dep_id(r["strategy"], r["timeframe"], r["scenario"]) for r in ok if r["promote"])}
        return {"evaluated": applied["evaluated"], "configurations": len(jobs), "passed": applied["passed"],
                "applied": ap.enabled,
                "decisions": applied["decisions"], "errors": errors[:20], "universe": usable, "excluded": excluded,
                "markets": markets, "timeframes": ap.timeframes,
                "top": sorted(({"id": dep_id(r["strategy"], r["timeframe"], r["scenario"]),
                                "expectancy_r": r["oos"]["expectancy_r"], "pf": r["oos"]["pf"],
                                "trades": r["oos"]["trades"], "max_dd_pct": r["oos"]["max_dd_pct"],
                                "failed": [k for k, v in r["checks"].items() if not v]} for r in ok),
                              key=lambda x: (x["expectancy_r"] is not None, x["expectancy_r"] or 0), reverse=True)[:10]}

    def _write_report(self, results: list[dict], symbols: list[str], jobs: list[dict], runtime: float) -> None:
        from .research.report import render
        out = {"generated": time.time(), "runtime_s": round(runtime, 1), "promotion_criteria": wf.PROMOTION,
               "windows": {tf: wf.WINDOWS[tf] for tf in self.cfg.autopilot.timeframes},
               "scenarios": {j["scenario"]: j["sc"] for j in jobs}, "grids": wf.GRIDS, "symbols": symbols,
               "results": results, "source": "autopilot", "min_score": self.cfg.scanner.min_score,
               "min_net_rr": self.cfg.risk.min_reward_risk}
        d = self.e.settings.data_dir
        try:
            (d / "walkforward.json").write_text(json.dumps(out, default=str), encoding="utf-8")
            (d / "strategy_report.md").write_text(render(out), encoding="utf-8")
        except Exception:  # noqa: BLE001 - reporting never blocks decisions
            log.exception("writing research report")

    # ----------------------------------------------------------- monitoring
    async def monitor(self) -> list[dict]:
        """Refresh the forward record of every active deployment and apply the
        incubation and kill-switch rules."""
        async with self._lock:
            deps = self.store.all(ACTIVE)
            self.last_monitor = time.time()
            if not deps:
                return []
            self.running = "monitor"
            try:
                for tf, s in {(d["timeframe"], s) for d in deps for s in d["symbols"]}:
                    try:
                        await self.cache.update(s, tf)
                    except Exception as e:  # noqa: BLE001 - stale forward data only delays decisions
                        log.warning("history update %s %s failed: %s", s, tf, e)
                cfg = self.cfg
                jobs = [{"strategy": d["strategy"], "tf": d["timeframe"], "params": d["params"],
                         "sc": wf.scenario_for(d["market"], cfg.fees), "cache": str(self.cache.dir),
                         "symbols": d["symbols"], "since_ms": int((d["candidate_since"] or 0) * 1000),
                         "min_score": cfg.scanner.min_score, "min_net_rr": cfg.risk.min_reward_risk} for d in deps]
                results = await self.run_jobs(forward_job, jobs, self._workers())
                include_paper = self.e.settings.profile != "testnet"   # testnet-profile paper uses testnet prices
                out = []
                for d, trades in zip(deps, results):
                    if isinstance(trades, dict):   # job error: keep the previous record, decide nothing
                        log.warning("forward evaluation %s failed: %s", d["id"], trades.get("error"))
                        continue
                    dec = self.store.update_forward(d, trades, self.store.actual_record(d, include_paper), time.time())
                    if dec:
                        out.append(dec)
                self._sync_streams()
                return out
            finally:
                self.running = None

    # ----------------------------------------------------------- reporting
    def status(self) -> dict:
        ap = self.cfg.autopilot
        deps = []
        for d in self.store.all():
            fwd = d.get("forward") or {}
            deps.append({**{k: d[k] for k in ("id", "strategy", "timeframe", "market", "status", "params",
                                              "params_since", "symbols", "evidence", "actual", "candidate_since",
                                              "promoted_at", "retired_at", "reason", "fail_streak", "updated_at")},
                         "forward": {k: v for k, v in fwd.items() if k != "trades"} if fwd else None,
                         "forward_recent": fwd.get("trades", [])[-20:] if fwd else [],
                         "history": d["history"][-20:],
                         "params_refresh_at": (d["params_since"] or 0) + wf.WINDOWS[d["timeframe"]][1]
                         * TF_SECONDS[d["timeframe"]]})
        runs = self.db.all("SELECT * FROM research_runs ORDER BY id DESC LIMIT 10")
        for r in runs:
            r["summary"] = loads(r["summary"])
        return {
            "config": ap.model_dump(), "running": self.running, "progress": self.progress,
            "last_error": self.last_error, "next_research_at": self.next_research_at(),
            "last_monitor": self.last_monitor, "deployments": deps, "runs": runs,
            "search_space": {"strategies": self.strategies(), "timeframes": ap.timeframes, "markets": self.markets(),
                             "symbols": self.universe(),
                             "configurations": len(self.strategies()) * len(ap.timeframes) * len(self.markets())},
            "rules": {"promotion": wf.PROMOTION, "incubation_min_trades": ap.incubation_min_trades,
                      "incubation_days": ap.incubation_days, "incubation_z": INCUBATION_Z, "kill_z": KILL_Z,
                      "kill_min_trades": KILL_MIN_TRADES, "kill_dd_multiple": ap.kill_dd_multiple,
                      "fail_streak_retire": FAIL_STREAK_RETIRE, "cooldown_days": ap.cooldown_days,
                      "max_deployments": ap.max_deployments},
        }

    def summary(self) -> dict:
        """Small status block for the live snapshot."""
        counts = {"candidate": 0, "promoted": 0}
        for r in self.db.all("SELECT status, COUNT(*) n FROM deployments WHERE status IN ('candidate','promoted') "
                             "GROUP BY status"):
            counts[r["status"]] = r["n"]
        last = self.last_run()
        return {"enabled": self.cfg.autopilot.enabled, "running": self.running,
                "progress": self.progress, **counts, "next_research_at": self.next_research_at(),
                "last_run": {k: last[k] for k in ("id", "status", "started_at", "finished_at")} if last else None}

    async def close(self) -> None:
        await self.client.close()

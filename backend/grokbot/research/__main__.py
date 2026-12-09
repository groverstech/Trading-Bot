"""Run walk-forward research:  python -m grokbot.research [--apply]

Downloads history from Binance public market data (cached, updated
incrementally), runs the walk-forward grid in parallel and writes JSON + a
Markdown report. With --apply it records the results through the same
deployment lifecycle the autopilot uses: configurations that pass every
fixed criterion become CANDIDATES (paper forward test), and must finish
incubation before they can trade on testnet or live.

The defaults reproduce the documented study (5 symbols; 15m, 1h, 4h; spot,
futures and the zero-cost diagnostic). The running terminal's autopilot does
the same automatically on its own schedule and search space.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from ..exchange.client import BinanceClient
from ..exchange.spot import SpotAdapter
from ..settings import load_settings
from . import walkforward as wf
from .history import HISTORY_BARS, HistoryCache
from .report import render

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT"]
TIMEFRAMES = ["15m", "1h", "4h"]


async def download(cache_dir: Path, base_url: str, symbols: list[str], timeframes: list[str]) -> None:
    ad = SpotAdapter(BinanceClient(base_url, "spot"))
    cache = HistoryCache(cache_dir, ad)
    try:
        for tf in timeframes:
            for s in symbols:
                c = await cache.update(s, tf, HISTORY_BARS[tf])
                print(f"history {s} {tf}: {len(c)} bars", flush=True)
    finally:
        await ad.data.close()


def _job(args):
    from ..autopilot import research_job
    tf, strategy, scenario, cache, symbols = args
    return research_job({"tf": tf, "strategy": strategy, "scenario": scenario, "sc": wf.SCENARIOS[scenario],
                         "cache": cache, "symbols": symbols, "min_score": 0.55, "min_net_rr": 1.5,
                         "min_fraction": 0.0})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true",
                    help="record the results as deployment decisions (candidates must still finish incubation)")
    ap.add_argument("--out", default=None)
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 2)
    ap.add_argument("--symbols", default=",".join(SYMBOLS), help="comma-separated USDT pairs")
    ap.add_argument("--timeframes", default=",".join(TIMEFRAMES), help=f"comma-separated, from {wf.RESEARCH_TIMEFRAMES}")
    ap.add_argument("--report", default=None, help="Markdown report path (default docs/strategy_report.md)")
    a = ap.parse_args()
    symbols = [x.strip().upper() for x in a.symbols.split(",") if x.strip()]
    tfs = [x.strip() for x in a.timeframes.split(",") if x.strip()]
    bad = [t for t in tfs if t not in wf.RESEARCH_TIMEFRAMES]
    if bad:
        raise SystemExit(f"unsupported timeframes {bad}; allowed {wf.RESEARCH_TIMEFRAMES}")
    s = load_settings()
    cache = s.data_dir / "history"
    cache.mkdir(parents=True, exist_ok=True)
    asyncio.run(download(cache, s.research_data_url, symbols, tfs))
    jobs = [(tf, st, sc, str(cache), symbols) for tf in tfs for st in wf.GRIDS for sc in wf.SCENARIOS]
    t0 = time.time()
    results = []
    with ProcessPoolExecutor(a.workers) as ex:
        for r in ex.map(_job, jobs):
            if r.get("error"):
                print(f"{r['timeframe']:>3} {r['strategy']:<10} {r['scenario']:<7} ERROR {r['error']}", flush=True)
                continue
            results.append(r)
            o = r["oos"]
            print(f"{r['timeframe']:>3} {r['strategy']:<10} {r['scenario']:<7} OOS trades {o['trades']:>4} "
                  f"netR {o['net_r']:+7.1f} PF {o['pf'] if o['pf'] is None else round(o['pf'], 2)} "
                  f"promote={r['promote']} ({r['runtime_s']}s)", flush=True)
    out = {"generated": time.time(), "runtime_s": round(time.time() - t0, 1), "promotion_criteria": wf.PROMOTION,
           "windows": {tf: wf.WINDOWS[tf] for tf in tfs}, "scenarios": wf.SCENARIOS, "grids": wf.GRIDS,
           "symbols": symbols, "results": results}
    path = Path(a.out or (s.data_dir / "walkforward.json"))
    path.write_text(json.dumps(out, default=str), encoding="utf-8")
    md = render(out)
    docs = Path(a.report) if a.report else Path(__file__).resolve().parents[3] / "docs" / "strategy_report.md"
    docs.write_text(md, encoding="utf-8")
    print(f"wrote {path} and {docs}")
    if a.apply:
        from ..autopilot import Deployments
        from ..config_store import ConfigStore
        from ..db import Database
        db = Database(s.db_path)
        cfg = ConfigStore(db)
        store = Deployments(db, cfg, lambda event, message, data=None, level="info": print(message))
        res = store.apply(results, actor="walk-forward")
        print(f"{res['evaluated']} configurations evaluated; passing: {res['passed'] or 'none'}")
        for d in res["decisions"]:
            print(f"  {d['id']}: {d['action']} - {d['reason']}")


if __name__ == "__main__":
    main()

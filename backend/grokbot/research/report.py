"""Markdown rendering of walk-forward results."""
from __future__ import annotations

import datetime as dt


def _f(v, d=2, pct=False):
    if v is None:
        return "—"
    return f"{v:.{d}f}{'%' if pct else ''}"


def _d(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%d")


def _need(pc: dict, n: int) -> int:
    import math
    return max(1, math.ceil(pc["min_positive_symbol_ratio"] * n - 1e-9))


def _scenario_text(name: str, sc: dict) -> str:
    if name == "nocost":
        return "**nocost** (diagnostic only: zero fees, never promotable)"
    fee = (f"{sc['taker'] * 100:.3g}% taker/maker" if sc["taker"] == sc["maker"]
           else f"{sc['taker'] * 100:.3g}% taker / {sc['maker'] * 100:.3g}% maker")
    fund = f", ≈{sc['funding_8h'] * 100:.3g}% funding per 8 h" if sc.get("funding_8h") else ""
    return f"**{name}** ({fee}, {'long+short' if sc.get('allow_short') else 'long-only'}{fund})"


def render(out: dict) -> str:
    res = out["results"]
    pc = out["promotion_criteria"]
    scen = out.get("scenarios") or {}
    used = list(dict.fromkeys(r["scenario"] for r in res)) or list(scen)
    L = ["# Strategy walk-forward report", "",
         f"Generated {dt.datetime.fromtimestamp(out['generated'], dt.timezone.utc):%Y-%m-%d %H:%M UTC} · "
         f"runtime {out['runtime_s']}s · symbols {', '.join(out['symbols'])} · source: Binance Spot public klines", ""]
    n_sym = len(out["symbols"])
    any_r = res[0] if res else None
    if any_r:
        L.append("Data ranges (UTC): " + "; ".join(
            f"{r['timeframe']} {_d(min(v[0] for v in r['data'].values()))} → {_d(max(v[1] for v in r['data'].values()))}"
            for r in {r['timeframe']: r for r in res}.values()))
        L.append("")
    L += ["## Method", "",
          "* Signals use closed candles only; entry at the next bar's open with 3 bps adverse slippage.",
          "* Mirrors the live pipeline: higher-timeframe confirmation (timeframes above the entry timeframe), "
          f"minimum score {out.get('min_score', 0.55)}, and the Sizer gate (net reward:risk after fees and slippage "
          f"≥ {out.get('min_net_rr', 1.5)}).",
          "* Stop first when a bar touches both levels; stop fills at the stop or a worse gap-open.",
          "* Rolling walk-forward: parameters are selected on the train window only (max total net R, ≥ 10 trades) "
          "and scored on the next unseen test window. Windows (train/test bars): "
          + ", ".join(f"{k} {v[0]}/{v[1]}" for k, v in out["windows"].items()) + ".",
          "* Cost scenarios: " + ", ".join(_scenario_text(n, scen[n]) for n in used if n in scen) + ".",
          "* Results are in R (1R = planned risk incl. costs). Equity statistics assume 0.5% risk per trade.", "",
          "**Promotion criteria (fixed before results were generated, all required):** "
          f"OOS trades ≥ {pc['min_trades']}, profit factor ≥ {pc['min_pf']}, expectancy ≥ {pc['min_expectancy_r']} R, "
          f"positive in ≥ {int(pc['min_positive_fold_ratio'] * 100)}% of traded folds, positive on ≥ "
          f"{int(pc['min_positive_symbol_ratio'] * 100)}% of the symbols ({_need(pc, n_sym)} of {n_sym}), "
          f"max drawdown ≤ {pc['max_drawdown_pct']}%.", ""]
    passed = [r for r in res if r["promote"] and r["scenario"] != "nocost"]
    L += ["## Verdict", ""]
    if passed:
        for r in passed:
            L.append(f"* **PASSES** {r['strategy']} {r['timeframe']} ({r['scenario']}): {r['oos']['trades']} OOS trades, "
                     f"PF {_f(r['oos']['pf'])}, expectancy {_f(r['oos']['expectancy_r'], 3)} R")
        L.append("* A passing configuration becomes an autopilot **candidate**: it forward-tests in paper only and can "
                 "trade on testnet/live only after it passes incubation.")
    else:
        L.append("* **No strategy/timeframe/market combination met the promotion criteria. Nothing is deployed**: "
                 "the autopilot trades none of these configurations on paper, testnet or live.")
    L.append("")
    L += ["## Out-of-sample results", "",
          "| Strategy | TF | Scenario | OOS trades | Win % | Breakeven win % | PF | Expectancy R | Net R | Return % | Max DD % | +Folds | +Symbols | Pass |",
          "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:-:|"]
    for r in sorted(res, key=lambda r: (r["strategy"], r["timeframe"], r["scenario"])):
        o = r["oos"]
        L.append(f"| {r['strategy']} | {r['timeframe']} | {r['scenario']} | {o['trades']} | {_f(o['win_rate'], 1)} | "
                 f"{_f(r['breakeven_win_rate'], 1)} | {_f(o['pf'])} | {_f(o['expectancy_r'], 3)} | {_f(o['net_r'], 1)} | "
                 f"{_f(o['return_pct'], 1)} | {_f(o['max_dd_pct'], 1)} | {r['positive_folds']} | {r['positive_symbols']}/{r.get('n_symbols', n_sym)} | "
                 f"{'✅' if r['promote'] and r['scenario'] != 'nocost' else '❌'} |")
    idx = {(r["strategy"], r["timeframe"], r["scenario"]): r for r in res}
    cols = [sc for sc in ("nocost", "futures", "spot") if any(r["scenario"] == sc for r in res)]
    L += ["", f"## Cost drag (net R: {' → '.join(cols)})", "",
          "| Strategy | TF | " + " | ".join(cols) + " | avg cost per trade (R, spot) |",
          "|---|---|" + "---:|" * (len(cols) + 1)]
    for st in out["grids"]:
        for tf in out["windows"]:
            g = lambda sc, k="net_r": (idx[(st, tf, sc)]["oos"][k] if (st, tf, sc) in idx else None)  # noqa: E731
            if not any((st, tf, sc) in idx for sc in cols):
                continue
            L.append(f"| {st} | {tf} | " + " | ".join(_f(g(sc), 1) for sc in cols)
                     + f" | {_f(g('spot', 'avg_cost_r'), 3)} |")
    L += ["", "## Signal funnel (first parameter set, all history, spot scenario)", "",
          f"| Strategy | TF | raw signals | blocked: spot long-only | blocked: score < {out.get('min_score', 0.55)} | "
          f"blocked: net R:R < {out.get('min_net_rr', 1.5)} |",
          "|---|---|---:|---:|---:|---:|"]
    for st in out["grids"]:
        for tf in out["windows"]:
            r = idx.get((st, tf, "spot"))
            if r:
                f = r["signal_funnel_first_combo"]
                L.append(f"| {st} | {tf} | {f['signals']} | {f['gated_short']} | {f['gated_score']} | {f['gated_rr']} |")
    L += ["", "## Regime breakdown (OOS, futures scenario)", "",
          "| Strategy | TF | trend_up R (n) | trend_down R (n) | range R (n) | high_vol R (n) | low_vol R (n) | LONG R (n) | SHORT R (n) |",
          "|---|---|---|---|---|---|---|---|---|"]
    for st in out["grids"]:
        for tf in out["windows"]:
            r = idx.get((st, tf, "futures"))
            if not r:
                continue
            cell = lambda m: f"{_f(m['net_r'], 1)} ({m['trades']})"
            g, v, d = r["oos_by_regime"], r["oos_by_volatility"], r["oos_by_direction"]
            L.append(f"| {st} | {tf} | {cell(g['trend_up'])} | {cell(g['trend_down'])} | {cell(g['range'])} | "
                     f"{cell(v['high_vol'])} | {cell(v['low_vol'])} | {cell(d['LONG'])} | {cell(d['SHORT'])} |")
    L += ["", "## In-sample vs out-of-sample (overfitting check, futures scenario)", "",
          "| Strategy | TF | best in-sample net R (full history, hindsight) | walk-forward OOS net R |", "|---|---|---:|---:|"]
    for st in out["grids"]:
        for tf in out["windows"]:
            r = idx.get((st, tf, "futures"))
            if r:
                L.append(f"| {st} | {tf} | {_f(r['best_in_sample']['net_r'], 1)} | {_f(r['oos']['net_r'], 1)} |")
    L += ["", "## Concentration (futures scenario)", "",
          "| Strategy | TF | OOS net R | best symbol | its net R | net R without it |", "|---|---|---:|---|---:|---:|"]
    for st in out["grids"]:
        for tf in out["windows"]:
            r = idx.get((st, tf, "futures"))
            if r and r.get("concentration"):
                cc = r["concentration"]
                L.append(f"| {st} | {tf} | {_f(r['oos']['net_r'], 1)} | {cc['top_symbol']} | {_f(cc['top_symbol_net_r'], 1)} | "
                         f"{_f(cc['net_r_excluding_top'], 1)} |")
    L += ["", "## Parameter stability (futures scenario): parameter set chosen in each fold", ""]
    for st in out["grids"]:
        for tf in out["windows"]:
            r = idx.get((st, tf, "futures"))
            if r:
                ps = [",".join(f"{k}={v:g}" for k, v in f["params"].items() if k in out["grids"][st]) if f["params"] else "none"
                      for f in r["folds"]]
                L.append(f"* {st} {tf}: {len(set(ps))} distinct sets over {len(ps)} folds")
    L += ["", "## Per-symbol OOS net R (futures scenario)", "",
          "| Strategy | TF | " + " | ".join(out["symbols"]) + " |", "|---|---|" + "---:|" * len(out["symbols"])]
    for st in out["grids"]:
        for tf in out["windows"]:
            r = idx.get((st, tf, "futures"))
            if r:
                L.append(f"| {st} | {tf} | " + " | ".join(
                    (f"{_f(r['oos_by_symbol'][s]['net_r'], 1)} ({r['oos_by_symbol'][s]['trades']})" if s in r['oos_by_symbol']
                     else "—") for s in out["symbols"]) + " |")
    L.append("")
    return "\n".join(L)

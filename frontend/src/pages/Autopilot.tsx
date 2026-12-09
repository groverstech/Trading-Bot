import { useEffect, useState } from "react";
import { api } from "../api";
import { Mkt, Panel } from "../components/ui";
import { ago, datetime, num, pnlClass } from "../fmt";
import type { AutopilotSummary } from "../types";

type Stats = { n: number; net_r: number; mean_r: number | null; win_rate: number | null; max_dd_r: number };
type Oos = { trades: number; net_r: number; pf: number | null; win_rate: number | null; expectancy_r: number | null;
  std_r: number | null; max_dd_r: number | null; max_dd_pct: number };
type Dep = {
  id: string; strategy: string; timeframe: string; market: string; status: "candidate" | "promoted" | "retired";
  params: Record<string, number>; params_since: number; symbols: string[];
  evidence: { run_id: number | null; oos: Oos; positive_folds: string; positive_symbols: number; n_symbols: number; quality_t: number };
  forward: Stats | null; actual: Stats | null;
  candidate_since: number | null; promoted_at: number | null; retired_at: number | null; reason: string | null;
  fail_streak: number; params_refresh_at: number;
};
type Decision = { id: string; action: string; reason: string };
type Top = { id: string; expectancy_r: number | null; pf: number | null; trades: number; max_dd_pct: number; failed: string[] };
type Run = {
  id: number; started_at: number; finished_at: number | null; trigger: string; status: "running" | "ok" | "error"; error: string | null;
  summary: null | { evaluated: number; configurations: number; passed: string[]; decisions: Decision[]; runtime_s?: number; top: Top[];
    applied?: boolean;
    errors: { job: Record<string, string>; error: string }[]; excluded: Record<string, Record<string, string>> };
};
type Status = {
  config: { enabled: boolean; research_interval_hours: number };
  running: "research" | "monitor" | null; progress: AutopilotSummary["progress"]; last_error: string | null;
  next_research_at: number | null; last_monitor: number | null; deployments: Dep[]; runs: Run[];
  search_space: { strategies: string[]; timeframes: string[]; markets: string[]; symbols: string[]; configurations: number };
  rules: { promotion: Record<string, number>; incubation_min_trades: number; incubation_days: number; incubation_z: number;
    kill_z: number; kill_min_trades: number; kill_dd_multiple: number; fail_streak_retire: number; cooldown_days: number;
    max_deployments: number };
};

const STATUS_LABEL: Record<Dep["status"], [string, string]> = {
  promoted: ["PROMOTED", "pos"], candidate: ["INCUBATING", "warn"], retired: ["RETIRED", "muted"],
};
const ACTION_CLASS: Record<string, string> = { candidate: "pos", promoted: "pos", retired: "neg", criteria_warning: "warn", deferred: "warn", cooldown: "muted" };

function until(ts: number | null) {
  if (!ts) return "—";
  const s = ts - Date.now() / 1000;
  if (s <= 0) return "due now";
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h >= 48 ? `in ${Math.round(h / 24)}d` : h ? `in ${h}h ${m}m` : `in ${m}m`;
}
const r = (v: number | null | undefined, d = 2) => (v === null || v === undefined ? "—" : `${v > 0 ? "+" : ""}${num(v, d)}R`);
const stats = (s: Stats | null) => (s && s.n ? <>
  {s.n} tr · <span className={pnlClass(s.mean_r)}>{r(s.mean_r)}</span> avg · net <span className={pnlClass(s.net_r)}>{r(s.net_r, 1)}</span> · DD {num(s.max_dd_r, 1)}R
</> : <span className="muted">no trades yet</span>);

export function Autopilot({ live, toast }: { live?: AutopilotSummary; toast: (m: string, e?: boolean) => void }) {
  const [s, setS] = useState<Status | null>(null);
  const [busy, setBusy] = useState(false);
  const load = () => api.get<Status>("/api/autopilot").then(setS).catch(() => {});
  // reload whenever the live snapshot reports a state change, and every 30 s for forward stats
  const key = live ? [live.enabled, live.running, live.last_run?.id, live.last_run?.status, live.candidate, live.promoted].join("|") : "";
  useEffect(() => { load(); }, [key]);
  useEffect(() => { const t = setInterval(load, 30000); return () => clearInterval(t); }, []);
  if (!s) return null;

  const enabled = live ? live.enabled : s.config.enabled;
  const running = live ? live.running : s.running;
  const prog = (live ? live.progress : s.progress) ?? {};
  const active = s.deployments.filter((d) => d.status !== "retired")
    .sort((a, b) => Number(b.status === "promoted") - Number(a.status === "promoted") || a.id.localeCompare(b.id));
  const retired = s.deployments.filter((d) => d.status === "retired").sort((a, b) => (b.retired_at ?? 0) - (a.retired_at ?? 0));
  const last = s.runs[0];
  const lastOk = s.runs.find((x) => x.status === "ok");
  const sum = lastOk?.summary;
  const ru = s.rules;
  const sp = s.search_space;

  const toggle = async (on: boolean) => {
    try {
      await api.put("/api/config/autopilot", { enabled: on });
      toast(on ? "Autopilot on" : "Autopilot off: current selection frozen, kill switch still active"); load();
    } catch (e) { toast((e as Error).message, true); }
  };
  const runNow = async () => {
    setBusy(true);
    try { await api.post("/api/autopilot/run"); toast("Research run queued"); setTimeout(load, 1500); }
    catch (e) { toast((e as Error).message, true); } finally { setBusy(false); }
  };

  return (
    <Panel title="Autopilot · automatic strategy, timeframe, market & parameter selection" accent="var(--purple)"
      right={<div className="row" style={{ gap: 10 }}>
        <label className="check"><input type="checkbox" checked={enabled} onChange={(e) => toggle(e.target.checked)} />autopilot {enabled ? "on" : "off"}</label>
        <button className="btn sm primary" disabled={busy || running === "research"} onClick={runNow}>
          {running === "research" ? "Researching…" : enabled ? "Run research now" : "Run research (report only)"}</button></div>}>
      <div className="grid-3" style={{ gridTemplateColumns: "repeat(4, minmax(0,1fr))", marginBottom: 10 }}>
        <div className="kv">
          <span>Status</span>
          <span className={running ? "warn" : enabled ? "pos" : "muted"}>{running === "research" ? "researching" : running === "monitor" ? "forward check" : enabled ? "idle" : "off · frozen"}</span>
          {running === "research" && <><span>Stage</span><span>{prog.stage ?? "—"} {prog.total ? `${prog.done ?? 0}/${prog.total}` : ""}</span></>}
          {running === "research" && <><span>Elapsed</span><span>{prog.started ? ago(prog.started).replace(" ago", "") : "—"}</span></>}
          <span>Last forward check</span><span>{ago(s.last_monitor)}</span>
        </div>
        <div className="kv">
          <span>Last research</span>
          <span className={last?.status === "error" ? "neg" : ""}>{last ? `#${last.id} ${last.status} · ${ago(last.finished_at ?? last.started_at)}` : "never"}</span>
          {sum && <><span>Configurations</span><span>{sum.evaluated} tested · <b className={sum.passed.length ? "pos" : "neg"}>{sum.passed.length} pass</b></span></>}
          {sum?.runtime_s != null && <><span>Runtime</span><span>{Math.round(sum.runtime_s / 60)} min</span></>}
          <span>Next research</span><span title={datetime(s.next_research_at)}>{enabled ? (running === "research" ? "running" : until(s.next_research_at)) : "off"}</span>
        </div>
        <div className="kv">
          <span>Promoted</span><span className="pos">{active.filter((d) => d.status === "promoted").length} <small className="muted">testnet/live eligible</small></span>
          <span>Incubating</span><span className="warn">{active.filter((d) => d.status === "candidate").length} <small className="muted">paper only</small></span>
          <span>Cap</span><span>{ru.max_deployments} deployments</span>
          <span>Retired</span><span>{retired.length}</span>
        </div>
        <div className="kv">
          <span>Strategies</span><span>{sp.strategies.join(", ") || "none enabled"}</span>
          <span>Timeframes</span><span>{sp.timeframes.join(", ")}</span>
          <span>Markets</span><span>{sp.markets.join(", ") || "none"}</span>
          <span>Symbols</span><span title={sp.symbols.join(", ")}>{sp.symbols.length} · {sp.configurations} configurations</span>
        </div>
      </div>
      {s.last_error && <div className="banner red" style={{ margin: "0 0 10px" }}>Last research run failed: {s.last_error}. It is retried automatically.</div>}
      {!active.length && lastOk && (
        <div className="banner orange" style={{ margin: "0 0 10px" }}>
          No strategy × timeframe × market passes walk-forward validation after costs, so the autopilot deploys nothing and the bot
          does not trade validated strategies. This is deliberate: an edge that fails out-of-sample is expected to lose money.
          Research repeats every {s.config.research_interval_hours} h and deploys automatically when something passes.</div>
      )}

      <div className="scroll"><table className="t"><thead><tr><th>Deployment</th><th>Status</th><th>Since</th><th>Parameters (walk-forward)</th>
        <th>Research (OOS)</th><th>Forward (simulated)</th><th>Actual (closed trades)</th><th>Params refresh</th><th>Note</th></tr></thead>
        <tbody>{active.map((d) => {
          const o = d.evidence.oos;
          const days = d.candidate_since ? (Date.now() / 1000 - d.candidate_since) / 86400 : 0;
          return (<tr key={d.id}>
            <td><b>{d.strategy}</b> · {d.timeframe} <Mkt m={d.market} /></td>
            <td className={STATUS_LABEL[d.status][1]}>● {STATUS_LABEL[d.status][0]}</td>
            <td>{d.status === "promoted" ? `promoted ${ago(d.promoted_at)}` : <>
              {ago(d.candidate_since)}<br /><small className="muted">{d.forward?.n ?? 0}/{ru.incubation_min_trades} trades · {Math.floor(days)}/{ru.incubation_days} days</small></>}</td>
            <td className="mono" style={{ whiteSpace: "normal", maxWidth: 220, fontSize: 10.5 }}>
              {Object.entries(d.params).map(([k, v]) => `${k}=${v}`).join(" · ")}</td>
            <td>{o.trades} tr · <span className="pos">{r(o.expectancy_r, 3)}</span> · PF {num(o.pf)} · DD {num(o.max_dd_r, 1)}R
              <br /><small className="muted">folds {d.evidence.positive_folds} · symbols {d.evidence.positive_symbols}/{d.evidence.n_symbols} · t {num(d.evidence.quality_t, 1)}</small></td>
            <td>{stats(d.forward)}</td><td>{stats(d.actual)}</td>
            <td>{datetime(d.params_refresh_at)}</td>
            <td style={{ whiteSpace: "normal", maxWidth: 260 }} className={d.fail_streak ? "warn" : "muted"}>
              {d.fail_streak ? `failed the last research run (${d.fail_streak}/${ru.fail_streak_retire})` : d.reason}</td>
          </tr>);
        })}
          {!active.length && <tr><td colSpan={9} className="empty">No active deployments.</td></tr>}</tbody></table></div>

      {sum && sum.decisions.filter((x) => x.action !== "kept").length > 0 && (<>
        <h4 className="mono muted" style={{ margin: "14px 0 6px", fontSize: 10, letterSpacing: ".14em" }}>DECISIONS · RUN #{lastOk!.id}</h4>
        <div className="col" style={{ gap: 3 }}>{sum.decisions.filter((x) => x.action !== "kept").map((x) => (
          <div key={x.id + x.action} className="note"><b className={ACTION_CLASS[x.action] ?? ""}>{x.action.replace("_", " ")}</b> {x.id}: {x.reason}</div>))}</div></>)}

      {sum && sum.top.length > 0 && (<>
        <h4 className="mono muted" style={{ margin: "14px 0 6px", fontSize: 10, letterSpacing: ".14em" }}>
          BEST CONFIGURATIONS IN RUN #{lastOk!.id} · {sum.passed.length ? "PASSING AND CLOSEST" : "NONE PASS; CLOSEST SHOWN"}
          {sum.applied === false ? " · REPORT ONLY (AUTOPILOT WAS OFF)" : ""}</h4>
        <div className="scroll"><table className="t"><thead><tr><th>Configuration</th><th className="r">OOS trades</th><th className="r">Exp. R</th>
          <th className="r">PF</th><th className="r">Max DD</th><th>Failed checks</th></tr></thead>
          <tbody>{sum.top.map((t) => (<tr key={t.id}><td>{t.id.replace(/:/g, " · ")}</td><td className="r">{t.trades}</td>
            <td className={`r ${pnlClass(t.expectancy_r)}`}>{num(t.expectancy_r, 3)}</td><td className="r">{num(t.pf)}</td>
            <td className="r">{num(t.max_dd_pct, 1)}%</td>
            <td className={t.failed.length ? "neg" : "pos"} style={{ whiteSpace: "normal" }}>{t.failed.join(", ") || "passes every criterion"}</td></tr>))}</tbody></table></div></>)}

      {sum && (Object.keys(sum.excluded).length > 0 || sum.errors.length > 0) && (
        <div className="note" style={{ marginTop: 8 }}>
          {Object.entries(sum.excluded).map(([tf, m]) => <div key={tf}>Excluded on {tf}: {Object.entries(m).map(([sym, why]) => `${sym} (${why})`).join(", ")}</div>)}
          {sum.errors.map((x, i) => <div key={i} className="neg">Job {Object.values(x.job).join(" · ")} failed: {x.error}</div>)}
        </div>)}

      {retired.length > 0 && (
        <details style={{ marginTop: 10 }}><summary className="mono muted" style={{ cursor: "pointer" }}>Retired deployments ({retired.length})</summary>
          <table className="t"><tbody>{retired.slice(0, 30).map((d) => (<tr key={d.id}><td>{d.id.replace(/:/g, " · ")}</td><td>{ago(d.retired_at)}</td>
            <td className="muted">cooldown ends {datetime((d.retired_at ?? 0) + ru.cooldown_days * 86400)}</td>
            <td style={{ whiteSpace: "normal" }}>{d.reason}</td></tr>))}</tbody></table></details>)}

      <details style={{ marginTop: 10 }}><summary className="mono muted" style={{ cursor: "pointer" }}>Research runs</summary>
        <table className="t"><thead><tr><th>#</th><th>Trigger</th><th>Started</th><th>Status</th><th className="r">Tested</th><th className="r">Pass</th><th>Error</th></tr></thead>
          <tbody>{s.runs.map((x) => (<tr key={x.id}><td>{x.id}</td><td>{x.trigger}</td><td>{datetime(x.started_at)}</td>
            <td className={x.status === "ok" ? "pos" : x.status === "error" ? "neg" : "warn"}>{x.status}</td>
            <td className="r">{x.summary?.evaluated ?? "—"}</td><td className="r">{x.summary?.passed.length ?? "—"}</td>
            <td className="neg" style={{ whiteSpace: "normal" }}>{x.error ?? ""}</td></tr>))}</tbody></table></details>

      <div className="note" style={{ marginTop: 10 }}>
        <b>How it decides.</b> Every {s.config.research_interval_hours} h the autopilot refreshes Binance price history and walk-forward tests
        every enabled strategy on every timeframe and market above, with your fees, minimum score and minimum net reward:risk. A configuration is
        deployed only if it passes every out-of-sample criterion (≥{ru.promotion.min_trades} trades, PF ≥ {ru.promotion.min_pf}, expectancy
        ≥ {ru.promotion.min_expectancy_r}R, ≥{Math.round(ru.promotion.min_positive_fold_ratio * 100)}% positive folds,
        ≥{Math.round(ru.promotion.min_positive_symbol_ratio * 100)}% positive symbols, max DD ≤ {ru.promotion.max_drawdown_pct}%). These criteria are
        fixed in code. A new deployment is a <b>candidate</b> that trades in <b>paper only</b>. After ≥{ru.incubation_min_trades} forward trades
        over ≥{ru.incubation_days} days that agree with the research (z ≥ {ru.incubation_z}), it is <b>promoted</b> and may trade on testnet. Live
        trading still requires the live activation workflow. The <b>kill switch</b> retires a deployment when its forward or actual drawdown
        exceeds {ru.kill_dd_multiple}× its worst research drawdown, or when its results fall far below research (z ≤ {ru.kill_z} after
        {" "}{ru.kill_min_trades} trades). Failing {ru.fail_streak_retire} research runs in a row also retires it, followed by a
        {" "}{ru.cooldown_days}-day cooldown. Parameters are re-chosen once per test window. The strongest {ru.max_deployments} run at once.
        Risk limits, halts and the emergency stop always apply. Past results do not guarantee future profit.
      </div>
    </Panel>
  );
}

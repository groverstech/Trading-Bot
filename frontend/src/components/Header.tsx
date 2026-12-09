import { useEffect, useState } from "react";
import { api } from "../api";
import { duration, inr, num } from "../fmt";
import type { AutopilotSummary, Snapshot } from "../types";
import { ConfirmModal } from "./ui";

export type Page = "terminal" | "analytics" | "strategies" | "logs" | "settings" | "live";
const PAGES: [Page, string][] = [["terminal", "◧"], ["analytics", "◔"], ["strategies", "⚙"], ["logs", "☰"], ["settings", "⛭"], ["live", "⚠"]];

function FeedBadge({ label, f }: { label: string; f?: Snapshot["feed"]["spot"] }) {
  const st = f?.state ?? "DISCONNECTED";
  const title = f ? `${label}: ${st} via ${f.source}${f.stream ? ` · ${f.stream.messages.toLocaleString()} msgs · lag ${Math.round(f.stream.lag_ms)} ms · ${f.stream.reconnects} reconnects` : ""}${f.age != null ? ` · last update ${f.age}s ago` : ""}` : label;
  return (
    <span className={`feed ${st.toLowerCase()}`} title={title}>
      <span className="dot" />{label}<b>{st}</b>
    </span>
  );
}

/** Autopilot status as a small badge on the Strategies tab (the header has no room for another pill). */
function autoBadge(ap?: AutopilotSummary): { text: string; title: string; cls: string } | null {
  if (!ap) return null;
  const p = ap.progress ?? {};
  const n = ap.promoted + ap.candidate;
  if (!ap.enabled) return { text: "off", cls: "off", title: "Autopilot off: selection frozen, kill switch still active" };
  if (ap.running === "research") return { text: p.total ? `${Math.floor((100 * (p.done ?? 0)) / p.total)}%` : "…", cls: "busy",
    title: `Autopilot research running: ${p.stage ?? ""} ${p.done ?? 0}/${p.total ?? "?"}` };
  if (n) return { text: String(n), cls: ap.promoted ? "ok" : "inc",
    title: `Autopilot: ${ap.promoted} promoted (may trade testnet/live) · ${ap.candidate} incubating (paper forward test only)` };
  if (ap.last_run?.status === "error") return { text: "!", cls: "warn", title: "Autopilot: the last research run failed; it is retried automatically" };
  if (ap.last_run?.status === "ok") return { text: "0", cls: "none",
    title: "Autopilot: no strategy × timeframe × market passes walk-forward validation, so nothing is deployed" };
  return { text: "…", cls: "none", title: "Autopilot: first research run pending" };
}

export function Header({ snap, page, setPage, connected, toast }: {
  snap: Snapshot | null; page: Page; setPage: (p: Page) => void; connected: boolean; toast: (m: string, e?: boolean) => void;
}) {
  const [, tick] = useState(0);
  const [estop, setEstop] = useState(false);
  useEffect(() => {
    const t = setInterval(() => tick((x) => x + 1), 1000);
    return () => clearInterval(t);
  }, []);
  const sys = snap?.system;
  const p = snap?.portfolio;
  const halted = sys?.halt?.halted;
  const mode = sys?.mode ?? "paper";
  const sessionSecs = sys?.session_started ? Date.now() / 1000 - sys.session_started : null;
  const badge = autoBadge(snap?.autopilot);

  const run = async (path: string, label: string) => {
    try { await api.post(path); toast(label); } catch (e) { toast((e as Error).message, true); }
  };

  return (
    <header className="header">
      <div className="brand">
        <div className="brand-mark">G</div>
        <div><h1>GROK BOT TERMINAL</h1><small>6-AGENT AUTONOMOUS · BINANCE</small></div>
      </div>
      <nav className="nav">
        {PAGES.map(([x, icon]) => (
          <button key={x} className={page === x ? "active" : ""} onClick={() => setPage(x)} title={x === "strategies" ? badge?.title : undefined}>
            <span className="nav-i">{icon}</span><span className="nav-t">{x}</span>
            {x === "strategies" && badge && <span className={`nav-badge ${badge.cls}`}>{badge.text}</span>}
          </button>
        ))}
      </nav>
      <span className="grow" />
      <span className={`pill ${halted ? "halt" : sys?.running ? "run" : "stop"}`}>
        <span className="dot" />{halted ? "HALTED" : sys?.running ? "RUNNING" : "STOPPED"}
      </span>
      <span className={`pill ${mode}`} title={mode === "paper" ? "Simulated capital on real market data" : undefined}>
        {mode === "live" ? "● LIVE · REAL MONEY" : mode === "testnet" ? "TESTNET" : "PAPER"}
      </span>
      <div className="hsep" />
      <div className="hstat hide-sm"><label>Session</label><b>{duration(sessionSecs)}</b></div>
      <div className="hstat"><label>Equity</label>
        <b>{num(p?.total_equity)} <span className="dim" style={{ fontSize: 10 }}>USDT</span></b></div>
      <div className="hstat hide-sm"><label>≈ INR</label><b>{inr(p?.inr.total_equity)}</b></div>
      <div className="hstat hide-sm"><label>Trades</label><b>{sys?.total_trades ?? "—"}</b></div>
      <div className="hstat feeds"><label>Market data {connected ? "" : "· UI OFFLINE"}</label>
        <span className="row" style={{ gap: 4 }}>
          <FeedBadge label="SPOT" f={connected ? snap?.feed?.spot : undefined} />
          <FeedBadge label="PERP" f={connected ? snap?.feed?.futures : undefined} />
        </span></div>
      <div className="hsep" />
      {sys?.running ? (
        <button className="btn" onClick={() => run("/api/system/stop", "System stopped: no new scans")}>Stop</button>
      ) : (
        <button className="btn go" disabled={!!halted} onClick={() => run("/api/system/start", "System started")}>Start</button>
      )}
      <button className="estop" onClick={() => setEstop(true)} title="Emergency stop"><span>⏻</span><span className="estop-t"> EMERGENCY STOP</span></button>
      {estop && (
        <ConfirmModal danger title="EMERGENCY STOP" confirmLabel="Halt trading now"
          body={<>Immediately halts all new trading, cancels pending entries and applies the configured emergency
            policy (<b>{String(snap?.risk.config.emergency_policy ?? "keep_protected")}</b>) to open positions.
            Positions are never closed blindly while the exchange is unreachable. Resuming requires your password.</>}
          extraField={{ label: "Reason (recorded in the incident log)", min: 3 }}
          onConfirm={async ({ extra }) => { await api.post("/api/emergency/stop", { reason: extra }); toast("Trading halted", true); }}
          onClose={() => setEstop(false)} />
      )}
    </header>
  );
}

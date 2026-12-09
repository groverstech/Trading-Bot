# Autopilot: automatic strategy, timeframe, market and parameter selection

The autopilot decides **what** the bot trades: which strategy, on which timeframe, in which market (spot or futures), with which parameters and on which symbols. It only deploys what passes out-of-sample validation after costs. If nothing passes, nothing is deployed and the bot does not trade.

It does **not** remove any safety control. The risk engine, sizing, rug checks, daily-loss and drawdown halts, the emergency stop and the live activation workflow all still apply. The autopilot never changes the operating mode and never activates live trading.

Code: `backend/grokbot/autopilot.py` (lifecycle and scheduler), `backend/grokbot/research/` (walk-forward study and history cache). UI: **Strategies → Autopilot**, settings under **Settings → Autopilot**.

## What it does

Every `research_interval_hours` (default 24 h), and whenever you press **Run research now**:

1. **Refresh price history** for the research universe on 15m, 1h, 4h and 1d. The universe is the scanner's spot and futures symbols unless `autopilot.symbols` is set. The cache in `data/history/` is incremental. The first run downloads 1 year of 15m bars, 2 years of 1h, 3 years of 4h and up to 2,000 days of 1d bars per symbol; later runs fetch only new candles. Symbols with less than 80% of that history are excluded for that timeframe.
2. **Walk-forward test** every enabled strategy × timeframe × market. That is 5 × 4 × 2 = 40 configurations by default. Each configuration runs on every symbol with:
   * your configured fees, minimum score and minimum net reward:risk;
   * the same higher-timeframe confirmation the live scanner uses.

   The study runs in separate low-priority processes, so the trading loop never waits on it.
3. **Apply the decisions** (below) and write `data/walkforward.json` and `data/strategy_report.md`.

Every `monitor_interval_minutes` (default 60), it rebuilds the **forward record** of each active deployment and applies incubation and the kill switch. The forward record simulates the deployment's trades on candles that closed after it was deployed. Its **actual** closed trades are also recorded.

## What it decides

| Decision | Rule |
|---|---|
| Strategy × timeframe × market | Deployed only if it passes **every** promotion criterion out-of-sample:<br>• ≥ 60 trades<br>• profit factor ≥ 1.20<br>• expectancy ≥ 0.05 R<br>• positive in ≥ 60% of folds<br>• positive on ≥ 60% of symbols<br>• max drawdown ≤ 10%<br>The criteria are fixed in code (`research/walkforward.py`, `PROMOTION`) and cannot be changed from the UI or API. |
| Parameters | The best parameter set on the latest training window (≥ 10 trades). This is the same rule the walk-forward applied in every fold. It is re-chosen once per test window: about 30 days on 15m, 60 days on 1h and 4h, 90 days on 1d. That matches the cadence that was validated. |
| Symbols | Every universe symbol with enough history. |
| How many | At most `max_deployments` (6) at once. The strongest are taken first, ranked by the t-statistic of the out-of-sample expectancy. Passing configurations beyond the cap are deferred. |

## Lifecycle

```
              passes every criterion                    incubation passed
 (nothing) ────────────────────────────► CANDIDATE ─────────────────────────► PROMOTED
                                          paper only                          paper + testnet + live*
                                              │                                   │
                                              └──── kill switch / incubation ─────┴──── kill switch /
                                                    failed / 2 failed runs              2 failed runs ──► RETIRED (cooldown)
```
\* live only after the live activation workflow.

* **Candidate (incubation).** Trades in **paper only**. It is promoted once all three hold:
  * ≥ `incubation_min_trades` (10) forward trades;
  * ≥ `incubation_days` (14) days have passed;
  * the forward expectancy is not significantly below the research figure (z ≥ −1).

  This is a single test, applied once when the trade count and minimum age are first met. If it fails, the deployment is retired.
* **Promoted.** May trade on testnet and, after the live activation workflow, live.
* **Retired.** A retired configuration cannot come back for `cooldown_days` (30). Any of these retires a deployment:
  * **Kill switch**, checked on every monitor run for candidates and promoted deployments alike. It fires when the forward or actual drawdown (in R) exceeds `kill_dd_multiple` × the worst out-of-sample drawdown. It also fires when the expectancy falls far below research (z ≤ −2.5 after ≥ 10 trades). Actual trades from testnet are excluded, because testnet prices are not market prices.
  * **Failing the criteria in 2 consecutive research runs.** The first failure is only a warning, so noise does not cause flip-flopping.
  * **Leaving the search space**, for example when you remove its timeframe or market in settings.

| Mode | What the scanner trades |
|---|---|
| Paper | Candidates and promoted deployments. Unvalidated strategies also trade on the scanner timeframes, but only if paper research mode is on. |
| Testnet | Promoted deployments only |
| Live | Promoted deployments only, after live activation |

Each deployment trades with its own walk-forward parameters, on its validated timeframe, with the confirmation timeframes used in research (15m→1h+4h, 1h→4h+1d, 4h→1d). Signals are labelled `autopilot candidate deployment …` or `autopilot promoted deployment …`.

## What you control

* **On/off.** Off freezes the selection: no scheduled research, no new deployments and no promotions, but the kill switch keeps running. **Run research now** then only produces a report. Existing deployments keep trading. To stop one, disable its strategy on the Strategies page or stop the system.
* **Search space:** timeframes, markets (they must also be enabled in the scanner), symbols, and which strategies are enabled.
* **Pace and limits:**
  * research interval, maximum deployments, kill-switch multiple, cooldown, monitor interval, research worker processes;
  * incubation length, with enforced minimums of 5 trades and 7 days.

You **cannot**:
* create or promote a deployment by hand;
* loosen the promotion criteria;
* skip incubation.

Every decision is written to the audit log (`autopilot.*` events) and to the event log, and shown on the Strategies page.

API: `GET /api/autopilot` (status), `POST /api/autopilot/run` (queue a research run), `PUT /api/config/autopilot` (settings). The CLI `python -m grokbot.research --apply` feeds the same lifecycle. Configurations that pass become candidates and still need incubation.

## First real run (9 December 2026)

Binance Spot klines for BTC, ETH, SOL, BNB, XRP, DOGE, ADA, AVAX and LINK. Four timeframes, both markets: 40 configurations. It took 3 minutes on 4 CPUs, including the first history download.

**Result: no configuration passed, so the autopilot deploys nothing.** Full tables: [`autopilot_report.md`](autopilot_report.md). The closest:

| Configuration | OOS trades | Expectancy | PF | Max DD | + folds | + symbols | Fails |
|---|---:|---:|---:|---:|---:|---:|---|
| volume · 1d · spot | 109 | +0.265 R | 1.44 | 9.1% | 7/14 | 8/9 | positive folds (50%, needs 60%) |
| breakout · 1d · futures | 299 | +0.194 R | 1.29 | 10.7% | 7/15 | 6/9 | positive folds, max drawdown |
| volatility · 1d · futures | 153 | +0.119 R | 1.18 | 8.6% | 10/15 | 6/9 | profit factor (1.18, needs 1.20) |
| momentum · 1d · futures | 292 | +0.114 R | 1.17 | 11.8% | 9/15 | 6/9 | profit factor, max drawdown |

On 15m and 1h, 17 of 20 configurations lose money after costs. The other three earn at most +0.044 R per trade. On 1d, 8 of 10 configurations are profitable out-of-sample, but none clears every criterion. The daily timeframe is clearly the most promising. If a configuration starts to pass as new data arrives, the autopilot deploys it automatically as a paper candidate.

## What to expect

* **Long periods with nothing deployed are normal and intended.** Trading configurations that fail out-of-sample is the main way to lose money.
* **Incubation takes time on slow timeframes.** The best daily configurations trade about 2.5–7 times a month across 9 symbols. Ten forward trades can therefore take 1.5–4 months before a deployment may trade on testnet.
* **No guarantee of profit.** Passing validation and incubation lowers the chance that an edge is noise or has already decayed. It does not remove that chance. The kill switch limits the damage when an edge disappears.

## Limitations

* The research uses Binance **Spot** klines for both markets. The futures scenario applies futures fees, allows shorts and charges an approximate funding cost (0.01% per 8 h). Basis and actual funding rates are not modelled.
* Forward trades are simulated on closed candles with the research cost model. Execution differences show up in the actual record, which also feeds the kill switch.
* Research uses `GROK_RESEARCH_DATA_URL` (default `https://data-api.binance.vision`, Binance's public market-data mirror). Point it at another official Binance host if that one is unreachable.

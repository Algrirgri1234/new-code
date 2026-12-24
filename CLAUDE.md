# CLAUDE.md — project brief (read by Claude in any session on this repo)

## The owner and how to talk to him
- Saudi Arabic speaker, mostly on his phone. **Always reply in Arabic (Saudi dialect is fine), never in English.**
  Keep replies phone-sized: lead with the result, short lists, no walls of text.
- He usually answers "سويه" / "كمل" to go ahead and likes work done end to end, including deployment.
- He has some cybersecurity background. Explain trade-offs plainly and honestly; never oversell.

## Hard rules (do not break)
1. **Paper / testnet only.** The engine refuses any mode but `paper`. Never place real orders, never enable real
   trading, never move real money. Live trading, if ever, is switched on by the owner himself behind an explicit
   two-step confirmation that still has to be built.
2. **Secrets:** never ask for, type, print or log passwords, API keys or tokens. They live in the server's `.env`
   (git-ignored). Binance keys must have **no withdrawal permission**; ideally IP-restricted to the server.
3. **Tests:** `python -m pytest -q tests` must pass before anything reaches `main`. New logic gets tests,
   especially risk math, exchange rounding, crash recovery and no-lookahead.
4. **Golden rule from his spec:** for every module, write in `engine/RISKS.md` (Arabic) how it could lose money and
   what prevents it.
5. **Honesty:** no strategy goes live (even paper) without walk-forward, out-of-sample results after fees.
   Never fabricate or round up results, never claim profitability. Report failures as clearly as successes.
6. Don't stop or replace the old bot (`perps-desk`) or change the paper engine's strategy without telling him.

## Where it runs and how changes reach it
- Repo: `Algrirgri1234/new-code`. Server: Oracle Cloud Always Free VM (2 vCPU x86_64, ~1 GB RAM, Ubuntu,
  region me-jeddah-1), checkout at `~/new-code`, Python venv at `~/new-code/venv`.
- systemd services on the server:
  - `md-collector`: market-data recorder (Phase 1). Hyperliquid WS: bbo, 5-level book, 20-level book, trades; REST
    cross-checks; Parquet for finished days; 14-day retention.
  - `quant-engine`: paper trading engine, **1h trend strategy** (settings from `engine_data/recommended_1h.env`,
    merged into `.env`; previous settings in `.env.bak`).
  - `risk-watchdog`: independent kill switch (daily loss, max drawdown, loss streak, orphan guard). Writes `HALT`.
  - `quant-dashboard`: read-only web page on 127.0.0.1, exposed through a Cloudflare quick tunnel; the secret
    login link goes only to his Telegram.
  - `perps-desk`: the old bot (paper, losing strategy, kept running).
  - `autodeploy.timer`: **written but NOT installed.** If the owner installs it himself
    (`bash engine_deploy.sh autodeploy-install` from Cloud Shell), the server fetches `main` every 5 minutes, runs
    all tests in a separate checkout, deploys only if they pass, restarts only the services whose code changed, and
    reports to Telegram; then merging into `main` = deploying, and `bash engine.sh rollback` undoes the last one.
    Until he does, deployment is manual (below). He chose to keep working in his Claude chat, where the agreed
    flow is: tests pass -> commit to `main` -> deploy from Cloud Shell. In other environments (e.g. Claude Code
    cloud sessions), work on a branch and open a PR unless he says otherwise.
- The server is ~4-5x slower than a dev machine (full test suite ~60 s there) and RAM is tight: never run heavy jobs
  next to the services. Research there: `bash engine.sh screen ...` (fast) or `research-bg` with `WF_PROCS=1`.
- Manual control from Oracle Cloud Shell: `cd new-code && bash engine_deploy.sh <engine.sh command>`
  (e.g. `status`, `collect-status`, `trades`, `dashboard-link`, `autodeploy-status`). All commands are listed at the
  top of `engine.sh`.
- Cloud sessions need these hosts in the environment's **Allowed domains** for research and data:
  `api.binance.com`, `fapi.binance.com`, `data-api.binance.vision`, `api.hyperliquid.xyz` (and `api.telegram.org`
  only if testing alerts with a test bot).

## Code map (`engine/`)
- `core/`: events (9-state orders, three timestamps, unified `Signal`/SignalEvent), exact `Decimal` ledger
  (`num.py`), instruments/rounding, portfolio, journal + snapshots (`store.py`), bus, clock.
- `data/`: Hyperliquid REST/WS, Binance history (klines, funding, exchange info), recorder, book checks, Parquet.
- `signals/`: features, trend strategy, regime (TRENDING / MEAN_REVERTING / HIGH_VOL_CHOP / ILLIQUID_SHOCK),
  microstructure feature store, alpha combiner.
- `analysis/`: indicator library (EMA/RSI/MACD/Bollinger/ATR/ADX/StochRSI/VWAP/volume profile/Fibonacci) and SMC
  structure (swings, BOS, CHOCH, order blocks, FVG, sweeps, equal highs/lows, S/R). Not used by any strategy yet.
- `risk/`: sizing (vol target, fractional Kelly), portfolio constructor, pre-trade risk engine (caps, depth vs
  edge, latency, data gaps).
- `oms/`, `venues/paper.py`: order management (post-only/TWAP/Iceberg/IOC, idempotent ids, reconciliation, Safe
  Mode) and the paper exchange (fees, slippage, latency, queue position).
- `backtest/`: event-driven backtest, walk-forward, Monte Carlo + cost stress, experiment registry, **fast screen**
  (`fast.py`, validated against the full backtest on 4h).
- `obs/`: audit log (hash-chained), alerts, Arabic trade feed to Telegram, daily report, live state for the dashboard.
- `app.py` (paper engine), `collector.py`, `watchdog.py`, `dashboard/`, `research.py`, `research_fast.py`,
  `research_micro.py`, `autodeploy.sh`.
- Old bot at the repo root (`bot.py`, `strategy.py`, `venues.py`, ...): Binance futures via ccxt, demo by default.

## What we know (results so far, honest)
- 4h trend: full walk-forward out-of-sample +1.5%, Sharpe 0.12 → no real edge.
- 1h trend (fast screen, out of sample, after costs): 3 years → +29.4% over 2.1 years, Sharpe 0.95, Monte Carlo
  loss chance 9%, but fees were 22% of equity; with costs at 10 bps per side → +17.5%. Now running on paper as the
  real confirmation. Funding is not in the fast screen.
- Order-book imbalance on our own recorded data: right 54-61% of the time, but the move is ~1 bps vs ≥9 bps cost.
- The old "stop-sweep / liquidity sweep" strategy lost in every variant tested.
- Hyperliquid's public order-book feed is throttled; documented in `engine/RISKS.md`.

## What's next
- Plan and checklist: `engine/ROADMAP.md`. His specs, verbatim: `docs/specs/` (v2 institutional engine,
  v3 Binance AI system, v4 Binance upgrades).
- **Next up (v4, in his order):** Binance risk engine (ATR-based risk-% sizing with LOT_SIZE/MIN_NOTIONAL,
  correlation limiter, post-only GTX / LIMIT_MAKER execution, weekly profit sweeper off by default and
  paper/testnet only) + Telegram command center (inline buttons, **only the owner's chat id may command it**:
  PANIC CLOSE ALL, pause futures / spot, daily report). Then the regime router + BTC correlation guard,
  futures filters (funding, open interest, 24h volume), and the ML meta-labeling filter (LightGBM, chronological
  walk-forward, calibrated, used only if it improves out-of-sample results).

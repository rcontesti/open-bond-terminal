# ADR 0002 — Read-Only IBKR TWS Socket + Local SQLite Cache

**Status:** Accepted  
**Date:** 2026-12-10 *(expanded 2026-12-17)*

## Context
We needed live and historical bond quotes from Interactive Brokers across hundreds of international bonds while keeping the repository safe to publish publicly and staying well within IBKR's live market-data line limits (~100 lines) and historical pacing limits (60 requests / 10 minutes).

## Decision
1. Use the **IBKR Trader Workstation (TWS) Socket API** (`ib_async` on loopback `127.0.0.1:7497` Paper / `7496` Live) as the primary live provider instead of the Client Portal Web API Gateway, because TWS supports native bond contract resolution by ISIN (`Bond(secIdType="ISIN", secId=...)`) without browser 2FA gateway keepalives.
2. Enforce strict security controls: `readonly=True`, `fetchFields=ib_async.StartupFetchNONE` (never fetches account balances, positions, or orders), and loopback-only host guards.
3. Introduce a gitignored local SQLite store ([`src/market_cache.py`](../../src/market_cache.py) → `data/market_cache.db`) for persistent `conId` caching (+ 24h negative cache), daily static precomputation, EOD OHLC + solved YTM/ModDur bars, 52W High/Low stats, and `< 2 ms` universe screening.
4. Keep live TWS subscriptions strictly ref-counted to the active UI tab (`<= 80` lines) with immediate `cancelMktData`, solving only `bid`, `ask`, and `last` via a single warm-started QuantLib hot path (`solve_price_fast`).

## Consequences
- Scales comfortably from 2 bonds to 500–5,000+ bonds on a standard IBKR account without blowing live line limits.
- Supports offline development and automated tests via the built-in `Mock` feed simulator (`FEED_MODE=mock`).
- The Client Portal Web API prototype (`scripts/ibkr_ws_stream.py`) remains paused and optional for future headless OAuth deployments.

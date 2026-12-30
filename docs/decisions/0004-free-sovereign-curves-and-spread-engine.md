# ADR 0004 — Free Official Sovereign Yield Curves & Client-Side Portfolio Analytics

**Status:** Accepted & Implemented (Phases 6.1–6.4)  
**Date:** 2026-12-23

## Context
To add institutional-grade credit spreads (live & historical **G-Spread**, **T-Spread**, **Z-Spread**, and **Key-Rate Durations**) plus **Portfolio Risk** without introducing paid market-data subscriptions (Bloomberg, Refinitiv, ICE swap feeds) or violating our read-only IBKR security posture, we need reliable, historically complete sovereign benchmark curves and a privacy-preserving holdings model.

## Decision
1. **Free Official Sovereign Curves in `FixingStore` (`data/fixings.db`):**
   - **USD:** Extend `FixingStore.fetch_ust_cmt()` to load full 2-year rolling daily U.S. Treasury Par Yield Curves (`1M`–`30Y`) from `home.treasury.gov` (removing the single-year early break) and bootstrap exact semi-annual zero-coupon curves (`ORE.ZeroCurve`) in Python/QuantLib (verified `1.0000000000` par repricing across `2Y–30Y`).
   - **EUR:** Extend `FixingStore` to batch-fetch full Euro Area AAA curves (`3M`–`30Y`, `SR_*` continuously compounded spot rates and `PY_*` par yields) from the official ECB Data Portal (`YC` dataset, `SV_C_YM`) in a single HTTP request.
   - **Optional Intraday Overlay:** Allow live T-Spread/G-Spread to optionally use IBKR TWS streaming quotes on the 7 On-the-Run U.S. Treasuries (`2Y–30Y`), cleanly falling back to the latest daily Treasury.gov curve.
2. **Bloomberg-Aligned Z-Spread Compounding + Continuous Internal Curve Representation:**
   - Expose coupon-frequency compounded Z-Spread (`ORE.BondFunctions.zSpread` with `ORE.BondPrice(..., Clean)`) as the primary user-facing metric so it aligns directly with Street G-Spread and Bloomberg `YAS`.
   - Always use continuously compounded `z_cont` when constructing `ORE.ZeroSpreadedTermStructure` for repricing and Key-Rate Duration tent bumps (avoiding the ~50–60 bps high-yield compounding mismatch verified on `XS2385150334`).
3. **Zero Extra IBKR Historical Pacing for Spread History:**
   - Compute historical daily `g_spread_bps` and `z_spread_bps` offline in SQLite by joining existing `bond_eod_bars` (`data/market_cache.db`) with daily sovereign curves in `data/fixings.db` (cached per `(currency, curve_date)`).
4. **Strictly Local Client-Side Portfolio Holdings:**
   - Store optional tab position sizes and average costs strictly in browser `localStorage` (with local JSON/CSV export) and pass them ephemerally to `POST /v1/portfolio/analyze` — preserving `readonly=True` and `StartupFetchNONE` on IBKR TWS so the service never reads live broker accounts or positions.

## Consequences
- Unlocks live & 1Y+ historical G-Spread, Z-Spread, T-Spread, 1Y Spread Z-Scores, Key-Rate Durations, and Curve Monitor (`CRV`) across USD and EUR bonds with **zero paid data subscriptions** and **zero extra IBKR API quota**.
- Keeps `open-bond-terminal` 100% open-source friendly, offline-testable, and safe for public repositories.
- True stochastic OAS for callable bonds remains an optional advanced mode requiring a user-supplied volatility input (e.g., normal vol slider in YAS), since swaption volatility surfaces are not freely available via official central-bank APIs.

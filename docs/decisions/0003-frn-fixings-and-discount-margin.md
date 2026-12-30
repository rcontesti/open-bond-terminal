# ADR 0003 — FRN Benchmark Fixing Store, Discount Margin & IBKR Futures Curves

**Status:** Accepted  
**Date:** 2026-12-21

## Context
Extending the service to Floating-Rate Notes (SOFR, 3M EURIBOR, 13W US Treasury FRNs) introduced two data requirements IBKR TWS does not satisfy directly:
1. TWS streams FRN bond prices by ISIN, but does **not** expose raw official daily cash benchmark fixings (`USD-SOFR`, `EUR-EURIBOR-3M`, `EUR-ESTR`, `13W T-Bill` auction rate) required for exact accrued interest and current coupon rates.
2. Fixed-bond YTM and single Modified Duration are insufficient for FRNs, which trade on **Discount Margin (DM)** / **Z-DM** and separate **Spread Duration (`CS01`)** from **Interest Rate Duration (`DV01`)**.

## Decision
1. Add a lightweight, gitignored SQLite **Fixing & Forward Curve Store** ([`src/fixing_store.py`](../../src/fixing_store.py) → `data/fixings.db`) that fetches official daily fixings from **free, zero-API-key central-bank & Treasury endpoints** (NY Fed for `USD-SOFR`, Bundesbank/ECB for `EUR-EURIBOR` & `EUR-ESTR`, U.S. Treasury Fiscal Data for `USD-TBILL-13W`), with built-in offline fallbacks.
2. Support **two FRN valuation modes** in [`src/bond_parser.py`](../../src/bond_parser.py):
   - **Flat-Index DM (default):** Zero yield curve required; projects unfixed coupons at the latest index fixing (or caller override) and solves DM via Brent root-finding.
   - **Forward-Curve Z-DM (optional):** Projects coupons off `ORE.ForwardCurve` and discounts via `ORE.ZeroSpreadedTermStructure`, fed by IBKR TWS quarterly rate futures (`SR3` CME SOFR, `FEU`/`ER` EURIBOR) via `POST /v1/rates/forward-curves/refresh`.
3. Attach `ORE.ConstantOptionletVolatility(..., 0.0, dc, ORE.Normal)` to `BlackIborCouponPricer` so `0%` floors on positive-spread IBOR FRNs never fail on negative optionlet strikes, and cache synced fixings per `(thread_id, index_name)` for ORE 1.8.18's thread-local `IndexManager` (`QL_ENABLE_SESSIONS`).

## Consequences
- Zero paid CME/CBOE/Eurex data subscriptions required to price and stream SOFR, EURIBOR, and US Treasury FRNs with exact accruals.
- Callers with TWS futures permissions can optionally upgrade to full forward-curve Z-DM with one API call.
- Fixed and floating bonds coexist seamlessly in the same watchlists, screener, and REST/WebSocket contracts.

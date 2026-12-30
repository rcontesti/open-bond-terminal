# Floating-Rate Bonds (FRNs) — Implementation & Analytics Guide

Floating-rate note (FRN) support is built natively on top of standard ORE `<FloatingLegData>` XML, QuantLib's `ORE.IborCoupon` / `ORE.CappedFlooredIborCoupon` / `ORE.OvernightIndexedCoupon`, a local SQLite **Fixing & Forward Curve Store**, and optional IBKR TWS rate-futures curves.

---

## 1. Supported FRN Families & Sample Universe

Nine validated FRNs across three benchmark families live in `bond-data/bonds/`:

| Benchmark Index | Reset & Accrual Convention | Official Fixing Source | Sample ISINs in Repository |
|---|---|---|---|
| **`USD-SOFR`** | Daily **Compounded in arrears**, 5-USBD observation shift, quarterly `ACT/360`, `0%` floor | **NY Fed Markets Data API** (free, no key, daily) | `US459058LG65` (IBRD +30bp 2028), `US459058KX08` (IBRD +46bp 2030), `US459058LX98` (IBRD +50bp 2032) |
| **`EUR-EURIBOR-3M`** | **In advance** (2 TARGET fixing days), quarterly `ACT/360`, `0%` floor | **Bundesbank / ECB Data Portal API** (free, no key) | `XS2804483381` (Intesa +60bp 2027), `DE000A460NY9` (Clearstream +20bp 2027), `XS3480669517` (GSK +30bp 2028) |
| **`USD-TBILL-13W`** | Weekly 13W T-Bill auction high discount rate, **Simple daily averaging**, quarterly EOM `ACT/360`, `0%` floor | **U.S. Treasury Fiscal Data API** (free, no key, weekly) | `US91282CNQ05` (UST +19.5bp 2027), `US91282CPG05` (UST +19.0bp 2027), `US91282CPX38` (UST +9.9bp 2028) |

Additional indices supported out of the box in [`src/fixing_store.py`](../../src/fixing_store.py) and [`src/bond_parser.py`](../../src/bond_parser.py): `EUR-EURIBOR-6M`, `EUR-ESTR`, and `GBP-SONIA`.

---

## 2. Two Valuation Modes: Flat-Index DM vs. Forward-Curve Z-DM

### Mode 1 — Flat-Index Discount Margin (`DM`, Default)
Matches Bloomberg `YAS` FRN convention with **zero yield curve required**:
1. Projects all unfixed future coupons off a flat curve at `index_rate` (defaulting to the latest fixing in `data/fixings.db`, or caller-supplied `index_rate`).
2. Discounts all remaining cashflows at `FlatForward(settle, index_rate + dm, dc, Compounded, freq)`.
3. Solves for scalar `dm` via pure-Python Brent root-finding (`[-25%, +200%]`, tolerance `1e-10`).

### Mode 2 — Forward-Curve Zero-Discount Margin (`Z-DM`, Optional)
When `use_forward_curve: true` is requested and forward-curve pillars exist for that index in `data/fixings.db`:
1. Projects each future coupon off `ORE.ForwardCurve(pillar_dates, forward_rates, dc)`.
2. Discounts via `ORE.ZeroSpreadedTermStructure(forward_curve, dm)` and solves for parallel credit spread `Z-DM`.
3. Forward-curve strips can be populated directly from IBKR TWS rate futures via `POST /v1/rates/forward-curves/refresh` (**CME `SR3` 3M SOFR futures** and **Eurex `FEU` / ICE `ER` 3M EURIBOR futures**).

---

## 3. FRN Risk & Return Metrics

Unlike fixed bonds, FRNs separate credit spread risk from benchmark interest-rate risk:

| Metric | Key(s) | Definition | Typical Behavior |
|---|---|---|---|
| **Discount Margin** | `discount_margin_bps`, `bid_dm`, `ask_dm`, `last_dm` | Constant spread over index equating model dirty NPV to market dirty price | Equals `quoted_margin_bps` when trading at par |
| **Simple Margin** | `simple_margin_bps` | $\text{QM} + \frac{100 - P_{\text{clean,curr}}}{\text{WAL}} \times 100$ | Fast linear approximation of DM |
| **All-In Effective Yield** | `ytm_street_bond_functions_pct`, `ytm_annual_icma_pct` | `index_rate + DM` (and annualized equivalent) | Allows sorting FRNs alongside fixed bonds in watchlists |
| **Spread Duration & CS01** | `spread_duration`, `spread_dur`, `cs01_per_100_curr`, `cs01` | Central finite difference ($\pm 1\text{ bp}$) bumping `DM` only while holding `index_rate` & projected coupons fixed | Large ($\approx \text{WAL}$, e.g. `3.45` on 2030 IBRD SOFR) |
| **Rate Duration & DV01** | `rate_duration`, `rate_dur`, `dv01_per_100_curr`, `dv01` | Central finite difference ($\pm 1\text{ bp}$) bumping `index_rate` simultaneously on both forward & discount curves | Tiny ($\approx 0.00$ on daily SOFR/UST FRNs; $\approx 0.07\text{–}0.20$ on 3M EURIBOR) |

---

## 4. Verified ORE 1.8.18 / QuantLib 1.44 Engineering Gotchas

Documented here so future changes do not re-introduce subtle runtime failures:

1. **Negative Optionlet Strike on `0%` Floors (`CappedFlooredIborCoupon`):**
   A `0%` coupon floor on `EURIBOR + 60 bps` implies an index strike of `-0.60%`. QuantLib's default lognormal `BlackIborCouponPricer` crashes with `strike + displacement must be non-negative` (or `missing optionlet volatility`).
   - **Fix:** Attach `ORE.BlackIborCouponPricer` with a zero-volatility **Normal (Bachelier)** handle: `ORE.ConstantOptionletVolatility(0, cal, ORE.Following, 0.0, dc, ORE.Normal)`. Evaluates `max(index + spread, floor)` deterministically even for deeply negative rates.
2. **Thread-Local `IndexManager` (`QL_ENABLE_SESSIONS`):**
   `open-source-risk-engine==1.8.18.0` is compiled with `QL_ENABLE_SESSIONS`, making `ORE.IndexManager` and `ORE.Settings.instance()` **thread-local**. Syncing fixings on a background `asyncio.to_thread` worker does not populate the event-loop thread.
   - **Fix:** `_SYNCED_FIXINGS_STATE` in [`src/bond_parser.py`](../../src/bond_parser.py) is keyed by `(threading.get_ident(), index_name)` so every thread lazily syncs its own `IndexManager` once.
3. **Simple Averaging Lookback/Lockout Constraint:**
   QuantLib's `ORE.OvernightIndexedCoupon` with `ORE.RateAveraging.Simple` (used for US Treasury 13W T-Bill FRNs) throws if `lookbackDays > 0` or `lockoutDays > 0`.
   - **Fix:** Preserve contractual `<RateCutoff>2</RateCutoff>` verbatim in XML while passing `eff_lb = 0, eff_rc = 0, eff_sh = False` when `is_averaged=True` (< 0.01 bp impact over a 90-day quarter).
4. **`EUR-ESTR` Index Factory Alias:**
   `ORE.parseIborIndex("EUR-ESTR")` raises an error in ORE 1.8.18 even though `ORE.Estr(handle)` exists natively. `_build_floating_index` maps canonical names explicitly (`USD-SOFR`, `EUR-ESTR`, `GBP-SONIA`, `EUR-EURIBOR-3M/6M`, `USD-TBILL-13W`).
5. **macOS Python TLS Certificates:**
   `urllib.request` on macOS Python 3.11 requires `certifi`'s CA bundle (`ssl.create_default_context(cafile=certifi.where())`) for full TLS verification against NY Fed, ECB, Bundesbank, and US Treasury APIs.
6. **Amortizing FRNs Work Automatically:**
   Because both `CappedFlooredIborCoupon` and `OvernightIndexedCoupon` are wrapped directly in `ORE.Bond(settlementDays, cal, issueDate, coupons)`, stepped `<Notionals>` auto-generate `AmortizingPayment` and `Redemption` cashflows identically to fixed amortizers.

---

## 5. Automated Verification

Run the dedicated FRN test suite anytime:
```bash
.venv/bin/python tests/test_floating_rate_bonds.py
```
Covers ORE XSD + Layer 2 validation for all 9 FRNs, `DM ↔ price` round-trip accuracy, negative-rate `0%` floor safety, forward-curve Z-DM vs flat DM, fixed-amortizer regression (`XS2385150334`), and full FastAPI REST + WebSocket FRN streaming.

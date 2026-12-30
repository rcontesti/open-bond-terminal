# CMT / CMS Fixed-to-Fixed Reset Bonds (Extension Yield & Call Economics)

This document explains how `open-bond-terminal` projects post-reset coupons, computes **Extension Yield** beyond first call, and evaluates **Call vs. Extension Economics** for `PerpNC` bank AT1s and dated corporate hybrids (`60NC5` / `10NC5`).

---

## 1. Benchmark Yield Ingestion (`src/fixing_store.py`)
- **Official U.S. Treasury Daily Par Yield Curve (`home.treasury.gov`):** `FixingStore.fetch_ust_cmt()` downloads the zero-auth official daily Treasury yield curve CSV and upserts **`USD-CMT-2Y`**, **`USD-CMT-5Y`**, **`USD-CMT-7Y`**, and **`USD-CMT-10Y`** into `data/fixings.db`.
- **Eurozone Par/Spot Yields (`EUR-CMS-5Y`, `EUR-CMS-10Y`):** Supported via ECB Data Portal (`fetch_ecb_yc_tenor`) with safe offline fallback and manual override.
- Exposed automatically via `GET /v1/rates/fixings` and `POST /v1/rates/fixings/refresh`.

---

## 2. ORE XML Metadata Convention (100% XSD Valid)
Resettable fixed-rate bonds retain standard `<CallableBondReferenceData>` XML and declare contractual reset terms in a structured header comment inside `<BondData>`:
```xml
<!-- RESET-CMT: index=USD-CMT-5Y first_reset=2029-05-02 spread_bps=322.0 tenor=5Y -->
```
Optional corporate-hybrid step-ups are supported via `step_up_bps=75.0 step_up_date=2049-04-04`.

---

## 3. Post-Reset Valuation Math (`src/bond_parser.py`)
Let $c_{\text{reset}} = \max(0,\, r_{\text{CMT}} + s_{\text{reset}} / 10000)$:

- **Perpetual `PerpNC` AT1s (Exact Two-Phase Perpetuity):**
  $$P_{\text{dirty}}(y) = \text{NPV}_{\text{pre-reset}}(y) + \frac{100\,c_{\text{reset}}}{y}\cdot \text{DF}(y;\, t_{\text{settle}} \to t_{\text{reset}})$$
  Solved via Brent root-finding (`_brentq`) to `1e-11` for exact `extension_yield_street_pct`, `extension_yield_icma_pct`, and central-FD `mod_dur_extension` (with zero 100-year truncation error; collapses identically to static Yield-to-Perpetuity when $c_{\text{reset}} = c_0$).
- **Dated Corporate Hybrids (`Braskem 2081`, `Vodafone 2079`):**
  Constructs an exact QuantLib `ORE.Bond` with contractual coupons prior to `first_reset_date`, `c_reset` from `first_reset_date` onward, and `c_reset + step_up_bps` after `step_up_date`, solving exact post-reset YTM and `mod_dur_extension`.
- **Call vs. Extension Economics:**
  - `reset_coupon_delta_bps = (reset_coupon_pct - current_coupon_pct) * 100`
  - `extension_pickup_bps = (extension_yield_icma_pct - ytc_icma_pct) * 100`
  - `call_economics`: **`High Call Incentive`** (`> +25 bps` coupon step-up), **`Extension Risk`** (`< -25 bps` step-down), or **`Neutral / Borderline`**.
- **Interactive Stress Testing:** Pass `cmt_rate` (decimal) to `POST /v1/analytics/calculate` or enter a rate in the YAS Inspector's **CMT Override (%)** box to test parallel Treasury rate shifts instantaneously.

---

## 4. Upgraded Resettable Catalog (12 Bonds)
- **10 `PerpNC` AT1s / Perpetual Hybrids:** `USP1027DHQ71` (BancoEstado), `US05890PAC05` (BCI), `USP0R11WAG52` (Davivienda), `USP5041CAA47` (Nutresa), `USP1400MAC21` (Banorte), `USH42097FV46` (UBS), `US404280DT33` (HSBC), `US06738ECN31` (Barclays), `US05946KAS06` (BBVA), `USG84228GE26` (Standard Chartered).
- **2 Dated Corporate Hybrids:** `USN15516AF97` (Braskem 2081, +25 bps step-up 2046), `US92857WBQ24` (Vodafone 2079, +75 bps step-up 2049).
- **Tests:** [`tests/test_cmt_cms_reset_bonds.py`](../../tests/test_cmt_cms_reset_bonds.py).

# Pass-Through ABS & Dynamic-Prepayment MBS (`CPR` / `PSA` & Pool Factors)

## Overview

Agency Mortgage-Backed Securities (**FNMA UMBS**) and future-flow Asset-Backed Securities (**Chile Electricity PEC**, **Rio Oil Finance Trust**) amortize dynamically based on trustee pool factors and borrower prepayments (`PSA` / `CPR`).

This service combines **100% XSD-compliant ORE XML** (`<!-- PASS-THROUGH: ... -->`), a dynamic SQLite **Pool Factor Store** (`data/fixings.db` → `pool_factors`), a monthly SIFMA **PSA / CPR / SMM amortization & payment-delay engine**, and live matched-WAL **I-Spread** vs. the U.S. Treasury CMT Par Yield Curve.

---

## Prepayment & Amortization Engine (`src/bond_parser.py`)

- **SIFMA PSA Ramp:** For loan age $a$ (months), $\text{CPR}(a) = \frac{\text{PSA}}{100} \cdot \min(6\%,\ 6\% \cdot \frac{a}{30})$.
- **Single Monthly Mortality:** $\text{SMM}_m = 1 - (1 - \text{CPR}_m)^{1/12}$.
- **Monthly Level-Pay MBS Waterfall (at collateral `WAC`):**
  $$\text{SchedPrin}_m = \text{Pmt}_m - B_{m-1}\frac{\text{WAC}}{12}, \qquad \text{Prepay}_m = (B_{m-1} - \text{SchedPrin}_m)\cdot \text{SMM}_m$$
- **Payment Delay (`delay_days`, e.g., 24d UMBS):** Shifts projected cashflow receipt dates before solving exact **Bond-Equivalent Yield (`CBE`)**, **WAL**, **Modified Duration**, **Convexity**, **DV01**, and matched-WAL **I-Spread (`CBE - UST(WAL)`)**.
- **Trustee Pool Factors:** Live factors can be updated anytime via `POST /v1/pools/factor` (or overridden per request via `psa_speed`, `cpr_pct`, and `pool_factor` in `POST /v1/analytics/calculate` and YAS Inspector).

---

## Curated Pass-Through Catalog (`bond-data/bonds/`)

| Security | Kind | Coupon | Maturity | Collateral / Speed |
|---|---|---|---|---|
| FNMA UMBS Pool `MA5138` (`31418EV80`) | `MBS` | 5.500% | `2053-09-01` | WAC 6.35%, 24d delay, 150% PSA |
| FNMA UMBS Pool `MA5328` (`31418E4N7`) | `MBS` | 6.000% | `2054-04-01` | WAC 6.85%, 24d delay, 175% PSA |
| Chile Electricity Lux MPC II (`US16882LAA08`) | `ABS` | 5.580% | `2035-10-20` | Semi-annual PEC pass-through |
| Rio Oil Finance Trust (`USU76673AC39`) | `ABS` | 8.200% | `2028-04-06` | Quarterly royalty future-flow ABS |

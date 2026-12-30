# Fixed Income Analytics & Market Conventions

This document defines the exact financial conventions, QuantLib mappings, settlement rules, and golden reference snapshots used across the analytics engine ([`src/bond_parser.py`](../../src/bond_parser.py)).

---

## 1. Zero-Ambiguity Conventions (Fixed, Step-Up & Amortizing Bonds)

Three convention mismatches routinely cause apparent discrepancies between Bloomberg `YAS`, Eurobond/ICMA screens, local EM screens, and raw QuantLib calls. Our API **always returns both sides explicitly** so callers never have to guess.

### 1.1 Yield Compounding: Street vs. ICMA Effective Annual
- **Street Yield (`ytm_street_bond_functions_pct` / `ytm_street`):** Compounded at the bond's contractual coupon frequency (e.g., `ORE.Compounded` + `ORE.Semiannual` for semi-annual bonds), matching Bloomberg `YAS`.
- **ICMA Effective Annual Yield (`ytm_annual_icma_pct` / `ytm_icma`):** Compounded annually (`ORE.Compounded` + `ORE.Annual`), matching ICMA Eurobond convention, local EM `TIR`, and closely tracking spreadsheet `XIRR`. For a semi-annual bond:
  $$y_{\text{annual}} = \left(1 + \frac{y_{\text{semi}}}{2}\right)^2 - 1$$
- **Why both matter:** At high EM yields (~16%), the compounding difference exceeds `+65 bps` (`16.2638%` Street vs. `16.9251%` ICMA Annual).

### 1.2 Accrued Interest on Amortizing Bonds: Current Face vs. Original Face
- **`accrued_curr` (`bond.accruedAmount(d)`):** Normalized per **100 of Current (Remaining) Face**. Matches `clean_price_curr` so `dirty_price_curr = clean_price_curr + accrued_curr`.
- **`accrued_orig` (`ORE.CashFlows.accruedAmount(leg, False, d)`):** **Actual monetary accrued cash** per **100 of Original Face**, where `accrued_orig = accrued_curr * principal_factor`.

### 1.3 Price Face Basis: `CurrentFace` vs. `OriginalFace`
- **`CurrentFace` (Default — Euroclear / Bloomberg `YAS` / IBKR):** Quote is per 100 of remaining outstanding principal (`bond.notional(settle_date)`). Cash settlement per 100 original face = `dirty_price_curr * principal_factor`.
- **`OriginalFace` (Optional — Local EM / BYMA):** Quote is per 100 of original face (normalized internally via `price_curr = quote / principal_factor`).
- Every API response returns `principal_factor` alongside both `*_curr` and `*_orig` prices and accruals.

---

## 2. QuantLib Engine Mapping & Verified Pitfalls

### 2.1 `BondFunctions::yield` vs. `CashFlows::yield`
Every fixed bond is compiled into a single coupon leg wrapped in `ORE.Bond`:
- **`ORE.BondFunctions.bondYield`:** Primary production solver (accepts `ORE.BondPrice(price, Clean|Dirty)`, `settlementDate`, and warm-started `guess=0.10`).
- **`ORE.CashFlows.yieldRate`:** Independent cashflow-leg solver used in `analyze_from_price` for cross-verification (`solver_diff == 0.0` across all golden snapshots).

> **Critical QuantLib Pitfall — Double Redemptions:**
> `ORE.Bond(settlementDays, calendar, issueDate, coupons)` **automatically generates** `AmortizingPayment` and final `Redemption` cashflows whenever `coupon.nominal()` drops from one period to the next. Passing explicit principal cashflows into `ORE.Bond(...)` doubles every amortization payment. Always pass **only coupon objects** to `ORE.Bond(...)` and assert `sum(cf.amount() for cf in bond.redemptions()) == initial_notional`.

### 2.2 Day-Count Mappings
| Controlled / Prospectus Label | ORE / QuantLib `DayCounter` | Notes |
|---|---|---|
| `30/360 (Bond Basis)` / `ISMA-30/360` | `Thirty360(BondBasis)` | `ISMA-30/360` is aliased in `DAY_COUNTER_ALIASES` because `ORE.parseDayCounter("ISMA-30/360")` raises an error. Standard for NY-law USD bonds. |
| `30E/360` | `Thirty360(EurobondBasis)` | European 30E/360. |
| `A360` / `ACT/360` | `Actual360()` | Standard for USD SOFR, EUR EURIBOR, and US Treasury FRNs. |
| `ACT/365` / `ACT/365.FIXED` | `Actual365Fixed()` | Aliased in `DAY_COUNTER_ALIASES`. |
| `ACT/ACT` / `ACT/ACT (ICMA)` | `ActualActual(ISMA)` | Standard for EUR fixed Eurobonds. |

---

## 3. Verified Golden Reference Snapshots

Used as regression anchors in automated tests (`solver_diff == 0.0` on every snapshot):

| Bond (ISIN) | Settle Date | Quote (`Clean`, `CurrentFace`) | Factor | `accrued_curr` / `accrued_orig` (`days`) | Street YTM (Semi) | ICMA Annual YTM | `ModDur` / `WAL` |
|---|---|---:|---:|---|---:|---:|---|
| `BUEPRO 5.25 2037` (`XS2385150847`) | `2026-12-09` | `59.40` | `1.0000` | `1.4292` / `1.4292` (`98d`) | `15.4575%` | `16.0548%` | `4.5505` / `6.8181y` |
| `BUEPRO 6.625 2037` (`XS2385150334`) | `2026-12-08` | `67.50` | `0.8604` | `1.7851` / `1.5359` (`97d`) | `16.2638%` | `16.9251%` | `3.5200` / `5.8750y` |
| `ARGENT 3.5 2041` (`US040114HV54`) | `2026-12-11` | `60.00` | `1.0000` | `1.4778` / `1.4778` (`152d`) | `13.3705%` | `13.8174%` | `4.8752` / `7.8278y` |

---

## 4. Settlement Date & Holiday Calendar Rules

All fixed-income analytics are evaluated on the **Settlement Date**. Because broker APIs (including IBKR TWS) do not expose `settlementDays`, settlement cycles follow market clearing rules:

| Market / Clearing Venue | Typical ISIN Prefix | Cycle | `ORE.parseCalendar` Name |
|---|---|---|---|
| **Eurobonds (Euroclear / Clearstream)** | `XS*` | **T+2** *(moving to **T+1 on Oct 11, 2027**)* | `US,TARGET` |
| **US Treasuries, Agencies & Corporates (DTC / Fedwire)** | `US*`, NY-law `USP*`/`USL*`/`USG*` | **T+1** *(effective May 28, 2024)* | `US-GOV` / `US` |
| **EU / UK / Switzerland Domestic Bonds** | `DE*`, `FR*`, `GB*`, `CH*` | **T+2** *(UK Gilts **T+1**; EU/UK/CH **T+1 Oct 11, 2027**)* | `TARGET` / `UK` |
| **Argentina Local Market (BYMA)** | `AR*` | **T+1** (*Contado Normal*) / **T+0** | `AR` |

**Resolution Priority:** Explicit `settlement_date` in API request → Bond XML `<SettlementDays>` + `<Calendar>` (falling back to `US,TARGET` when `XS*` uses `NullCalendar` for unadjusted coupons) → global `T+2` fallback.

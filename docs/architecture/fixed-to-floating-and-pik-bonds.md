# Fixed-to-Floating Multi-Leg & PIK / PIK-Toggle Bonds

This document describes the final two instrument classes completing **Phase 5 Bucket 1** (self-contained ORE XML + QuantLib analytics using zero new external data feeds).

---

## 1. Fixed-to-Floating Multi-Leg Bonds (Bank TLAC `6NC5` / `11NC10` / `4NC3`)

### 1.1 Native Multi-`<LegData>` ORE XML Representation
ORE `referencedata.xsd` defines `<LegData maxOccurs="unbounded"/>` inside `<BondReferenceData>` and `<CallableBondReferenceData><BondData>`. A Fixed-to-Floating senior bank note is encoded with **two sequential `<LegData>` blocks**:

1. **Leg 1 (`<LegType>Fixed</LegType>`):** Accrues from `IssueDate` to `FlipDate` (typically semi-annual `30/360`).
2. **Leg 2 (`<LegType>Floating</LegType>`):** Accrues from `FlipDate` to `MaturityDate` (typically quarterly `A360` Compounded `USD-SOFR` or `EUR-EURIBOR-3M` + quoted spread).
3. **`<CallData>`:** Par call (`1.00000`) on `FlipDate` (matching standard bank TLAC call conventions).

[`src/bond_parser.py`](../../src/bond_parser.py) validates boundary contiguity (`fixed_dates[-1] == floating_dates[0]`) and currency match, compiles both legs into a single `ORE.Bond` (`leg_type = "FixedToFloating"`, `is_fixed_to_floating = True`, `flip_date`), and attaches the floating leg's relinkable `FixingStore` handle.

### 1.2 Lifecycle Valuation (Pre-Flip vs. Post-Flip)
- **Before `flip_date` (Fixed Period):**
  - `_prepare_floating_bond()` projects post-flip floating coupons using the latest `FixingStore` benchmark fixing (or IBKR rate-futures forward curve when `use_forward_curve=true`).
  - Solves full multi-leg **YTM (Street & ICMA)** (`solver_diff == 0.0`), Duration, Convexity, and DV01, **plus** exact **Yield-to-Call (`YTC`)** and **`YTW = min(YTM, YTC)`** to the par call on `flip_date` (where truncated cashflows are purely fixed-rate).
- **On/After `flip_date` (Floating Period):**
  - Automatically transitions to the full FRN **Discount Margin (`DM` / `Z-DM`)** solver and dual **Spread Duration (`CS01`) / Rate Duration (`DV01`)** engine.

### 1.3 Initial Validated Fixed-to-Floating Catalog (6 Bonds)
- `US38141GB292` — Goldman Sachs 5.049% `6NC5` (`SOFR + 121 bps`, flip/call `2029-07-23`, mat `2030-07-23`)
- `US46647PBE51` — JPMorgan Chase 2.739% `11NC10` (`SOFR + 151 bps`, flip/call `2029-10-15`, mat `2030-10-15`)
- `US06051GNA30` — Bank of America 4.695% `6NC5` (`SOFR + 104 bps`, flip/call `2031-04-23`, mat `2032-04-23`)
- `US61747YFE05` — Morgan Stanley 5.250% `11NC10` (`SOFR + 187 bps`, flip/call `2033-04-21`, mat `2034-04-21`)
- `US06738ECK91` — Barclays PLC 6.490% `6NC5` (`SOFR + 222 bps`, flip/call `2028-09-13`, mat `2029-09-13`)
- `US06738ECP88` — Barclays PLC 5.674% `4NC3` (`SOFR + 149 bps`, flip/call `2027-03-12`, mat `2028-03-12`)

---

## 2. PIK & PIK-Toggle Bonds *(Contractual Capitalizing Notional)*

### 2.1 Native QuantLib Capitalization Mechanics
When ORE `<Notionals>` increases across coupon dates ($N_{t+1} = N_t(1 + r_{\text{PIK}}\alpha)$), QuantLib `ORE.Bond` automatically inserts a negative `AmortizingPayment` of $-(N_{t+1} - N_t)$ on each PIK date that **exactly nets against the positive coupon**, leaving `0.0` net interim cashflow (or partial cash coupon on hybrid Cash/PIK structures) while redeeming the full accreted principal at maturity (or on an early call date):

- **Principal Factor (`>= 1.0`):** `current_notional / initial_notional` (e.g., `1.022537` for Light SESA after 2025 PIK capitalization).
- **WAL Accuracy:** Weighted Average Life sums strictly positive principal repayments (`amt > 0`), avoiding negative-redemption distortion.
- **Cashflow Transparency (`GET /v1/bonds/{isin}`):** Separates `coupon` (gross accrued), `pik_capitalized` (amount added to principal), `cash_coupon` (actual cash paid), and positive `principal` redemptions.

### 2.2 Dynamic PIK-Toggle Election (`pik_election`)
PIK-Toggle XMLs remain 100% ORE XSD valid while declaring optional toggle rates in a structured header comment:
```xml
<!-- PIK-TOGGLE: cash_rate=0.086250 pik_rate=0.093750 -->
```
In `POST /v1/analytics/calculate`, `GET /v1/bonds/{isin}?pik_election=...`, and the **YAS Inspector** dropdown, users can toggle dynamically between:
- **`contractual`** — exact XML `<Notionals>` & `<Rates>` schedule,
- **`cash`** — holds current accreted principal flat from `settle_date` forward at `cash_rate`,
- **`pik`** — capitalizes every future coupon from `settle_date` forward at `pik_rate` into growing principal and reports `final_accreted_factor`, PIK-elected YTM, and extended duration.

### 2.3 Initial Validated PIK / PIK-Toggle Catalog (5 Bonds)
- `US12878AAA97` — Calderys Financing II 11.750% Cash / 12.500% PIK Toggle due `2028-06-01` (`USD`)
- `XS3049411971` — LHMC Finco 2 S.à r.l. 8.625% Cash / 9.375% PIK Toggle due `2030-05-15` (`EUR`)
- `XS2905387697` — IHO Verwaltungs GmbH 7.000% Cash / 7.750% PIK Toggle due `2031-11-15` (`EUR`)
- `US00191AAD81` — ARD Finance S.A. 6.500% Cash / 7.250% PIK Toggle due `2027-06-30` (`USD`)
- `US53222MAC64` — Light Serviços de Eletricidade 2.260% 2nd Lien Restructuring PIK/Cash + Amortizer due `2037-12-16` (`USD`, contractual PIK capitalization through Dec 2025 → `1.022537` factor)

---

## 3. Terminal UI & Verification
- **Terminal UI:** Adds `F2F` and `PIK` / `PIK-T` micro-badges, `Flip Date` / `PIK Cpn%` / `Final Fac` columns (`86/86` field help coverage), inspector chips, and the YAS **PIK Election** selector.
- **Automated Tests:** [`tests/test_f2f_and_pik_bonds.py`](../../tests/test_f2f_and_pik_bonds.py).

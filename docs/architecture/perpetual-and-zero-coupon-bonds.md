# Perpetual (`PerpNC` / AT1) & Zero-Coupon / Treasury Bill Bonds

This document explains how `open-bond-terminal` represents, validates, prices, and streams two self-contained fixed-income instrument classes using native **ORE XML/XSD** and **QuantLib (`ORE`)** with zero external data feeds.

---

## 1. Perpetual Fixed-for-Life & `PerpNC` AT1 Bonds *(Static / Yield-to-First-Call View)*

### 1.1 Native ORE XML Representation
Rather than fabricating an artificial `2099` or `2125` maturity date, perpetual bonds use native ORE XSD support (`ore_types.xsd` defines `<EndDate minOccurs="0"/>` inside `<ScheduleData><Rules>`):

- **Omitted `<EndDate>`:** Signals an open-ended perpetual coupon stream (`is_perpetual = True`, `maturity_date = None`).
- **Optional `<FirstDate>`:** Supported cleanly inside `<ScheduleData><Rules>` for perpetuals with short/long first coupons (e.g., Grupo Nutresa `USP5041CAA47` issued `2026-04-21` with short first coupon `2026-07-21`, Barclays `US06738ECN31` issued `2023-11-22` with short first coupon `2023-12-15`).
- **Embedded Call Dates (`<CallableBondReferenceData>`):** All `PerpNC` AT1s and callable corporate perpetuals wrap `<BondData>` + `<CallData>` inside standard `<Type>CallableBond</Type>`.
- **Filename Convention:** `[IssuerTicker]_[CouponWithP]_PERP_[CORP|GOVT]-[ISIN].xml` (e.g., `UBS_6p875_PERP_CORP-USH42097FV46.xml`, `CSANBZ_8p25_PERP_CORP-XS0556373347.xml`).

Internally, [`src/bond_parser.py`](../../src/bond_parser.py) constructs a 100-year rolling QuantLib coupon schedule solely for exact accrued interest (`Bond::accruedAmount`, `BondFunctions::accruedDays`), period fraction $\alpha$, and call-date cashflow truncation; the synthetic 100Y terminal principal redemption is suppressed in API cashflow tables and never enters Yield-to-Perpetuity pricing.

### 1.2 Perpetual Analytics & Exact Closed-Form / Brent Math
Let $c$ be the annual coupon rate (decimal), $f \in \{1, 2, 4, 12\}$ the contractual coupon frequency per year, and $\alpha \in [0, 1)$ the fraction of the current coupon period elapsed from the previous coupon date to settlement:

- **Current Yield (Running Income):**
  $$\text{Current Yield} = \frac{100\,c}{P_{\text{clean}}}$$
- **Exact Perpetuity Dirty Price at Street Yield $y$ (compounded $f$ times/year):**
  $$P_{\text{dirty}}(y) = \frac{100\,c}{y}\left(1 + \frac{y}{f}\right)^{1 - \alpha}$$
  - On a coupon payment date ($\alpha = 0$), this simplifies identically to $y_{\text{street}} = 100\,c / P_{\text{clean}} = \text{Current Yield}$.
  - Mid-period ($\alpha > 0$), `src/bond_parser.py` solves $P_{\text{dirty}}(y) = P_{\text{clean}} + \text{Accrued}$ via Brent root-finding (`_brentq`) to machine precision (`1e-10`), then converts $y_{\text{street}}$ to ICMA Annual via $(1 + y_{\text{street}}/f)^f - 1$.
- **Exact Perpetuity Duration, Convexity & DV01:**
  - Differentiating $\ln P_{\text{dirty}}(y)$ yields the closed-form Modified Duration:
    $$\text{ModDur}_{\text{perp}} = -\frac{1}{P_{\text{dirty}}}\frac{dP_{\text{dirty}}}{dy} = \frac{1}{y} - \frac{1 - \alpha}{f + y}$$
    *(On a coupon date $\alpha = 0$ with $f \to \infty$ or annual compounding, $\text{ModDur} = 1/y$.)*
  - Convexity and `DV01` are computed via exact central finite differences on $P_{\text{dirty}}(y \pm 1\,\text{bp})$.
- **Yield-to-First-Call (`YTC`) & Yield-to-Worst (`YTW`):**
  - Every future call date in `<CallData>` (including 30-day active American par calls such as Cosan `XS0556373347`) is evaluated on its exact QuantLib truncated cashflow leg (`_build_truncated_leg`), returning `ytc_street_pct` and `ytc_icma_pct`.
  - $\text{YTW} = \min(y_{\text{perp}}, \{y_{\text{call}, i}\})$, setting `workout_type = "Perpetuity"` (with `workout_date = null`, `workout_price = null`) at discount prices and `workout_type = "Call"` with compressed `mod_dur_worst` / `dv01_worst` at premium prices.
- **Scope Boundary:** For resettable `PerpNC` AT1s (5Y/10Y UST + spread resets), this static view projects the initial contractual coupon cleanly through first call and perpetuity; full post-reset cashflow projection beyond first call requires Bucket 2 CMT curves.

### 1.3 Initial Validated Perpetual Catalog (11 Bonds)
- **Fixed-for-Life Corporate Perpetual:** `XS0556373347` (Cosan Overseas 8.250%, quarterly, active par call)
- **LatAm Bank AT1 & Corporate Hybrid:** `USP1027DHQ71` (BancoEstado 7.950% PerpNC5), `US05890PAC05` (Banco BCI 8.750% PerpNC5), `USP0R11WAG52` (Banco Davivienda 6.650% PerpNC10), `USP5041CAA47` (Grupo Nutresa 7.875% PerpNC5.5), `USP1400MAC21` (Banorte 8.375% PerpNC10)
- **Global G-SIB AT1 CoCos:** `USH42097FV46` (UBS 6.875% PerpNC6), `US404280DT33` (HSBC 8.000% PerpNC5), `US06738ECN31` (Barclays 9.625% PerpNC6), `US05946KAS06` (BBVA 7.750% PerpNC7), `USG84228GE26` (Standard Chartered 7.875% PerpNC6)

---

## 2. Zero-Coupon Bonds, US Treasury Bills & Discount Instruments

### 2.1 Native ORE XML & QuantLib `ZeroCouponBond`
Zero-coupon securities use native ORE `instruments.xsd` `<LegType>ZeroCouponFixed</LegType>` with `<ZeroCouponFixedLegData>` (`<Rate>0.0</Rate>`, `<Compounding>Compounded</Compounding>`, `<SubtractNotional>true</SubtractNotional>`).

- [`src/bond_parser.py`](../../src/bond_parser.py) instantiates native `ORE.ZeroCouponBond(settlement_days, calendar, initial_notional, maturity_date, payment_conv, initial_notional, issue_date)`, ensuring `accrued_curr == 0.0`, `accrued_days == 0`, exact `BondFunctions::bondYield == CashFlows::yieldRate` (`solver_diff == 0.0`), and exact single-redemption cashflow schedules.
- Fixed-leg bullets with all rates equal to `0.0` are also automatically detected as `is_zero_coupon = True`.
- **Filename Convention:** `[IssuerTicker]_0p00_[YYYYMMDD]_[GOVT|CORP]-[ISIN].xml` (e.g., `USTB_0p00_20270318_GOVT-US912797UD79.xml`, `DBR_0p00_20500815_GOVT-DE0001102481.xml`).

### 2.2 Money-Market & U.S. Treasury 31 CFR § 356 Appendix B Formulas
For any zero-coupon bond with clean price $P$ (per 100 face) and $d = \text{Maturity Date} - \text{Settlement Date} > 0$ actual calendar days:

1. **Bank Discount Rate (`ACT/360`, `discount_rate_pct`):**
   $$d_{\text{rate}} = \frac{100 - P}{100} \cdot \frac{360}{d}$$
2. **Money-Market / CD-Equivalent Yield (`ACT/360`, `money_market_yield_pct`):**
   $$y_{\text{MM}} = \frac{100 - P}{P} \cdot \frac{360}{d}$$
3. **Bond-Equivalent Yield (`BEY`, U.S. Treasury 31 CFR § 356 Appendix B, `bey_pct`):**
   - **Short Bills ($d \le 182$ days):**
     $$\text{BEY} = \frac{100 - P}{P} \cdot \frac{365}{d}$$
   - **Long Bills ($183 \le d \le 365$ days, quadratic semi-annual convention):**
     Solving $P = \frac{100}{(1 + \text{BEY}/2)(1 + (t - 0.5)\,\text{BEY})}$ with $t = d / 365$:
     $$\text{BEY} = \frac{-2t + 2\sqrt{t^2 - (2t - 1)(1 - 100/P)}}{2t - 1}$$
   - **Long-Dated Zero-Coupon Bonds & STRIPS ($d > 365$ days):**
     Semi-annual compounded yield using `Actual/Actual (ICMA)` year fraction $t_{\text{act}}$:
     $$\text{BEY} = 2\left[\left(\frac{100}{P}\right)^{\frac{1}{2 t_{\text{act}}}} - 1\right]$$
4. **Forward Pricing from Discount Rate or BEY:**
   - `POST /v1/analytics/calculate` accepts `"quote_type": "discount_rate"` ($P = 100(1 - d_{\text{rate}} \cdot d / 360)$) and `"quote_type": "bey"` (exact analytical inversion across all three regimes) alongside `"clean_price"`, `"dirty_price"`, and `"yield"`.

### 2.3 Initial Validated Zero-Coupon / T-Bill Catalog (15 Bonds)
- **8 U.S. Treasury Bills (`USD`, `A360`, `US-GOV` T+1):** `US912797VS30` (Jan 2027), `US912797TV96` (Feb 2027), `US912797UD79` (Mar 2027), `US912797WM50` (Apr 2027), `US912797XE26` (May 2027), `US912797XN25` (Jun 2027, 182d boundary), `US912797WJ22` (Sep 2027, quadratic BEY), `US912797XL68` (Dec 2027, 364d quadratic BEY)
- **5 German Federal 0% Bunds (`EUR`, `Actual/Actual (ICMA)`, `TARGET` T+2):** `DE0001102523` (2027), `DE0001102507` (2030), `DE0001102564` (2031), `DE0001102580` (2032), `DE0001102481` (2050)
- **2 U.S. Treasury Principal STRIPS (`USD`, `Actual/Actual (ICMA)`, `US-GOV` T+1):** `US912803CK74` (2031), `US912803DJ92` (2039)

---

## 3. Terminal UI, SQLite Cache & Verification

- **SQLite Migration (`src/market_cache.py`):** `bond_static_daily.wal_years` is nullable (`REAL`) so perpetuals persist with `maturity_date = 'PERP'` and `wal_years = NULL` while existing SQLite databases auto-migrate `bond_static_daily` seamlessly without touching `conid_cache` or `bond_eod_bars`.
- **Terminal UI (`static/terminal.html`, `static/terminal.css`, `static/help_content.js`):**
  - Adds `PERP` and `ZERO` row/inspector micro-badges, two new presets (`PERP / AT1` and `T-BILL / ZERO`), six new columns (`current_yield_pct`, `bid_disc_rate`, `ask_disc_rate`, `bid_bey`, `ask_bey`, `days_to_maturity`), YAS `discount_rate` / `bey` forward-pricing quote modes, and 100% inline hover + `?` Help Center coverage (`83/83` fields).
- **Automated Tests:** [`tests/test_perpetual_and_zero_coupon_bonds.py`](../../tests/test_perpetual_and_zero_coupon_bonds.py) validates all 26 new XMLs, closed-form on-coupon-date perpetuity identities, discount/premium `YTW` switching, American 30-day call shifting, all three 31 CFR § 356 `BEY` regimes, forward-pricing round-trips, and full REST + WebSocket streaming.

---

## 4. Live U.S. Treasury Auto-Sync, Safe Pruning & Default `US TREASURIES` Tab

Because U.S. Treasury Bills roll weekly (~250–300 auctions/year), [`src/treasury_sync.py`](../../src/treasury_sync.py) automates US Treasury lifecycle management without polluting Git:

- **Zero-Auth Official Source:** Queries `api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/auctions_query` for active marketable Bills, Notes, Bonds, and FRNs, deduplicating reopenings by CUSIP while preserving earliest `dated_date`/`original_issue_date`.
- **Clean Separation (`data/treasuries/`, gitignored):** Auto-generated ORE XMLs and `manifest.json` live in `data/treasuries/` and are loaded by `BondRepository` alongside curated `bond-data/bonds/` (curated XMLs always take precedence on ISIN collision).
- **Safe Grace-Period Pruner:** Removes only auto-synced XMLs in `data/treasuries/` whose `maturity_date < today - prune_after_days` (default `7` days; never touches curated `bond-data/bonds/`).
- **Default `US TREASURIES` Terminal Tab:** Created automatically with the `T-BILL / ZERO` column preset, seeded from `GET /v1/bonds/us-treasuries` (falling back to curated `USGOV` bonds when offline), and equipped with a one-click **`SYNC US-T`** button (`POST /v1/bonds/sync/us-treasuries`) that syncs fresh auctions, prunes matured bills, and rolls the tab to the active On-the-Run curve (`4W` → `30Y` + `2Y FRN`).
- **Tests:** [`tests/test_treasury_sync.py`](../../tests/test_treasury_sync.py).

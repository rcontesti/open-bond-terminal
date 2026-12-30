# Inflation-Linked Bonds (U.S. TIPS & Eurozone Bund€i)

## Overview

Inflation-linked sovereign bonds (**U.S. TIPS** and **Eurozone Bund€i / OAT€i**) protect principal and coupons against consumer price inflation using the **Canadian-model 3-month-lag daily indexation** framework (31 CFR Part 356 Appendix B for U.S. TIPS; Deutsche Finanzagentur / AFT for Bund€i and OAT€i).

This service models inflation-linked bonds using **100% native ORE XML (`<LegType>CPI</LegType>` + `<CPILegData>`)**, zero-auth official monthly CPI feeds (**BLS CPI-U NSA** and **Eurostat HICP ex-Tobacco**), exact daily Reference CPI interpolation, real yield & duration solving via QuantLib, and live matched-maturity **Breakeven Inflation (`BEI`)** against the U.S. Treasury CMT Par Yield Curve.

---

## Native ORE XML Schema (`<LegType>CPI</LegType>`)

Every inflation-linked bond validates cleanly against `bond-data/schema/ore/input.xsd` (`instruments.xsd` → `CPILegData`):

```xml
<LegData>
  <Payer>false</Payer>
  <LegType>CPI</LegType>
  <Currency>USD</Currency>
  <PaymentConvention>Unadjusted</PaymentConvention>
  <DayCounter>Actual/Actual (ICMA)</DayCounter>
  <Notionals>
    <Notional>100.00</Notional>
  </Notionals>
  <ScheduleData>
    <Rules>
      <StartDate>2026-07-15</StartDate>
      <EndDate>2036-07-15</EndDate>
      <Tenor>6M</Tenor>
      <Calendar>NullCalendar</Calendar>
      <Convention>Unadjusted</Convention>
      <TermConvention>Unadjusted</TermConvention>
      <Rule>Backward</Rule>
      <EndOfMonth>false</EndOfMonth>
    </Rules>
  </ScheduleData>
  <CPILegData>
    <Index>USCPI</Index> <!-- or EUHICPXT -->
    <Rates>
      <Rate>0.023750</Rate> <!-- Real annual coupon rate -->
    </Rates>
    <BaseCPI>333.96974</BaseCPI>
    <ObservationLag>3M</ObservationLag>
    <Interpolation>Linear</Interpolation>
    <SubtractInflationNotional>false</SubtractInflationNotional>
    <FinalFlowFloor>100.0</FinalFlowFloor> <!-- Statutory 100 par deflation floor -->
  </CPILegData>
</LegData>
```

---

## Free Official CPI & Nominal Benchmark Feeds (`src/fixing_store.py`)

Monthly CPI series are stored in the dedicated `cpi_fixings` table inside `data/fixings.db` (separate from decimal interest-rate `benchmark_fixings`):

| Index Name | Official Source | Base Period | Series / Endpoint |
|---|---|---|---|
| `USCPI` | U.S. Bureau of Labor Statistics (BLS) | `1982-1984=100` | `CUUR0000SA0` (CPI-U All Items, NSA, zero-auth JSON) |
| `EUHICPXT` | Eurostat Dissemination API | `2025=100` | `prc_hicp_minr` (`geo=EA`, `coicop18=TOT_X_TBC`, `unit=I25`, ECOICOP v2) |
| `USD-CMT-1Y..30Y` | U.S. Treasury Daily Par Yield Curve | `%` semi-annual | `home.treasury.gov` daily CSV (`1Y, 2Y, 3Y, 5Y, 7Y, 10Y, 20Y, 30Y`) |

> [!NOTE]
> Starting in early 2026, Eurostat migrated HICP from `prc_hicp_midx` (`2015=100`) to `prc_hicp_minr` (`2025=100`, ECOICOP ver. 2), and Deutsche Finanzagentur & AFT rebased all outstanding Bund€i / OAT€i Base Indices to `2025=100`. All curated Bund€i XMLs store the official `2025=100` rebased `BaseCPI`.

---

## Analytics Formulas (`src/bond_parser.py`)

### 1. Daily Reference CPI & Index Ratio (3-Month Lag Canadian Model)

For settlement date $D = (y, m, d)$ with $N_m$ calendar days in month $m$:

$$\text{RefCPI}(D) = \text{CPI}(m - 3) + \frac{d - 1}{N_m} \cdot \bigl(\text{CPI}(m - 2) - \text{CPI}(m - 3)\bigr)$$

$$\text{IndexRatio}(D) = \operatorname{round}\!\left(\frac{\text{RefCPI}(D)}{\text{BaseCPI}},\ 5\right)$$

Verified to **`0.000000`** error across 6 live U.S. Treasury Fiscal Data published TIPS reference CPIs.

### 2. Real Yield, Inflation-Adjusted Settlement Cash & DV01

Market quotes (IBKR TWS / Bloomberg) are **Real Clean Prices** per 100 unadjusted par:
- **Real Yield (`real_yield_street_pct`, `real_yield_icma_pct`)** and **Real Modified Duration / Convexity / DV01**: solved directly on the unadjusted real `ORE.Bond` at the real clean price.
- **Inflation-Adjusted Settlement Cash (per 100 original face):**
  - $\text{Adj. Clean} = P_{\text{clean,real}} \times \text{IndexRatio}$
  - $\text{Adj. Accrued} = \text{Accrued}_{\text{real}} \times \text{IndexRatio}$
  - $\text{Adj. Dirty} = (P_{\text{clean,real}} + \text{Accrued}_{\text{real}}) \times \text{IndexRatio}$
  - $\text{Adj. DV01} = \text{DV01}_{\text{real}} \times \text{IndexRatio}$
- **Deflation Floor:** `deflation_floor_active = True` whenever $\text{IndexRatio} < \text{FinalFlowFloor} / 100$ (e.g., `< 1.00000` for TIPS and Bund€i).

### 3. Matched-Maturity Breakeven Inflation (`BEI`)

Linearly interpolates the matched-maturity nominal sovereign par yield $y_{\text{nom}}$ from `FixingStore` (`USD-CMT-1Y..30Y` for USD TIPS; `EUR-CMS-5Y/10Y` for EUR linkers):

$$\text{BEI} = y_{\text{nom}} - y_{\text{real}} \qquad \text{and} \qquad \text{BEI}_{\text{Fisher}} = \frac{1 + y_{\text{nom}}}{1 + y_{\text{real}}} - 1$$

USD TIPS compare semi-annual CMT nominal yields against semi-annual Street real yields; EUR linkers compare annual nominal yields against annual ICMA real yields. Both `index_ratio` and `nominal_yield` can be overridden per request in `POST /v1/analytics/calculate` and in the YAS Inspector.

---

## Auto-Sync Integration (`src/treasury_sync.py`)

`POST /v1/bonds/sync/us-treasuries` (`SYNC US-T` button) now syncs active On-the-Run **5Y, 10Y, and 30Y U.S. TIPS** directly from Fiscal Data `auctions_query` (`inflation_index_security=Yes`, reading `ref_cpi_on_dated_date` as `<BaseCPI>`) alongside Bills, Notes, Bonds, and FRNs.

---

## Curated Inflation-Linked Catalog (`bond-data/bonds/`)

- **7 Active U.S. TIPS (5Y, 10Y, 30Y):** `US91282CQP94`, `US91282CPH87`, `US91282CNB36`, `US91282CRE39`, `US91282CPU98`, `US91282CNS60`, `US912810US59`
- **3 Active German Bund€i (`2025=100` rebased):** `DE0001030559` (0.50% Apr 2030), `DE0001030583` (0.10% Apr 2033), `DE0001030575` (0.10% Apr 2046)

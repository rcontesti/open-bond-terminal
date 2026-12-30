# Dual-Currency / FX-Linked Eurobonds (Local Cashflows Settled in USD)

## Overview

Supranational and emerging-market FX-linked Eurobonds (such as World Bank **IBRD**, **CAF**, and **EBRD** notes denominated in `BRL`, `IDR`, or `INR` but settled exclusively in `USD`) allow global investors to access local-currency yields through Euroclear/Clearstream without onshore local custody accounts.

This service models dual-currency bonds using **100% native ORE XML (`<LegData><Indexings><Indexing>`)**, zero-auth official central-bank FX feeds (**Banco Central do Brasil PTAX** and **ECB Daily FX Reference XML**), exact local-currency QuantLib yield solving, USD settlement proceeds conversion, and **FX Breakeven Depreciation** against the live U.S. Treasury CMT Par Yield Curve.

---

## Native ORE XML Schema (`<LegData><Indexings>`)

```xml
<LegData>
  <Payer>false</Payer>
  <LegType>Fixed</LegType>
  <Currency>BRL</Currency> <!-- Cashflow denomination currency -->
  ...
  <Indexings>
    <Indexing>
      <Index>FX-BCB-USD-BRL</Index> <!-- FX-<SRC>-<SETTLE>-<DENOM> -->
      <FixingDays>5</FixingDays>
      <FixingCalendar>US</FixingCalendar>
    </Indexing>
  </Indexings>
</LegData>
```

---

## Official Free FX Feeds (`src/fixing_store.py`)

Stored in `fx_fixings` inside `data/fixings.db` (exposed via `GET /v1/fx/fixings`):
- **BCB PTAX (`USD-BRL`):** Official Banco Central do Brasil Olinda OData API (`CotacaoDolarPeriodo`, zero API key).
- **ECB Daily FX Reference XML (`USD-IDR`, `USD-INR`, `USD-MXN`, `USD-ZAR`, `USD-EUR`):** Official `eurofxref-daily.xml` cross rates (`EUR/<CCY> ÷ EUR/USD`).

---

## Analytics Formulas (`src/bond_parser.py`)

- **Local-Currency Yield (`ytm_annual_icma_pct`):** Exact QuantLib yield on local-currency cashflows at quoted clean % of local par.
- **USD Settlement Proceeds (per 1,000 local face):** $\text{USD Dirty} = \frac{\text{Dirty}_{\text{local}} \times 10}{\text{FX}_{\text{spot}}}$
- **USD-Equivalent Annual Yield** under assumed annual local depreciation $d_{\text{fx}}$: $y_{\text{USD}} = \frac{1 + y_{\text{local}}}{1 + d_{\text{fx}}} - 1$
- **FX Breakeven Annual Depreciation vs. Matched-Maturity U.S. Treasury ($y_{\text{UST}}$):**
  $$d_{\text{BE}} = \frac{1 + y_{\text{local}}}{1 + y_{\text{UST}}} - 1, \qquad \text{FX}_{\text{BE,mat}} = \text{FX}_{\text{spot}} \cdot (1 + d_{\text{BE}})^T$$

---

## Curated Dual-Currency Catalog (`bond-data/bonds/`)

| ISIN | Issuer | Coupon | Maturity | Denom → Settle | FX Fixing |
|---|---|---|---|---|---|
| `XS2285181074` | IBRD (World Bank) | 5.750% | `2028-01-14` | `BRL → USD` | `FX-BCB-USD-BRL` |
| `XS2439526547` | IBRD (World Bank) | 5.350% | `2029-02-09` | `IDR → USD` | `FX-ECB-USD-IDR` |
| `XS2798262999` | CAF | 7.500% | `2030-04-08` | `INR → USD` | `FX-ECB-USD-INR` |
| `XS2783648012` | EBRD | 6.750% | `2031-03-14` | `INR → USD` | `FX-ECB-USD-INR` |

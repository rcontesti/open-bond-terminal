# Convertible Bonds (`Parity`, `Bond Floor`, Tsiveriotis-Fernandes Greeks & IBKR Equity Feed)

## Overview

Convertible senior notes combine a straight fixed- or zero-coupon credit bond with an embedded American option to convert principal into shares of the issuer's common stock (or ADSs), frequently paired with an issuer **130% soft-call** provision.

This service models convertibles using **100% native ORE XML (`<ConvertibleBondReferenceData>`)**, automatic ref-counted **IBKR TWS live underlying equity streams**, an exact QuantLib straight-credit **Bond Floor**, and a fast **Tsiveriotis-Fernandes (1998) CRR binomial lattice** with **Pelsser-Vorst (1994) in-tree Greeks** and Brent-solved **Implied Volatility**.

---

## Native ORE XML Schema (`<ConvertibleBondReferenceData>`)

Every convertible bond validates cleanly against `bond-data/schema/ore/input.xsd` (`referencedata.xsd` → `convertibleBondReferenceDatum` & `instruments.xsd` → `cbConversionData` / `cbCallData`):

```xml
<ReferenceDatum id="US01609WBF86">
  <Type>ConvertibleBond</Type>
  <ConvertibleBondReferenceData>
    <BondData>
      <!-- Standard fixed-coupon or 0%-coupon bond leg (Notional = 100.00) -->
    </BondData>
    <CallData> <!-- Optional 130% 20/30-day soft call -->
      <ScheduleData><Dates><Calendar>US</Calendar><Dates><Date>2029-06-08</Date></Dates></Dates></ScheduleData>
      <Styles><Style>American</Style></Styles>
      <Prices><Price>1.00</Price></Prices>
      <PriceTypes><PriceType>Clean</PriceType></PriceTypes>
      <IncludeAccruals><IncludeAccrual>true</IncludeAccrual></IncludeAccruals>
      <Soft><Soft>true</Soft></Soft>
      <TriggerRatios><TriggerRatio>1.30</TriggerRatio></TriggerRatios>
      <NOfMTriggers><NOfMTrigger>20/30</NOfMTrigger></NOfMTriggers>
    </CallData>
    <ConversionData>
      <Styles><Style>American</Style></Styles>
      <ConversionRatios>
        <!-- Shares per 100 face notional (0.95202 = 9.5202 shares per $1,000) -->
        <ConversionRatio>0.95202</ConversionRatio>
      </ConversionRatios>
      <Underlying>
        <Type>Equity</Type>
        <Name>BABA</Name>
        <Currency>USD</Currency>
        <Exchange>NYSE</Exchange>
      </Underlying>
    </ConversionData>
  </ConvertibleBondReferenceData>
</ReferenceDatum>
```

---

## Live Underlying Equity Feed & Storage

- **SQLite Cache (`data/fixings.db` → `equity_quotes`):** Persists `symbol`, `exchange`, `currency`, `price`, `div_yield`, `hist_vol`, `credit_spread_bps`, `source`, and `updated_at`, seeded with offline fallback defaults for curated tickers.
- **Ref-Counted IBKR TWS Equity Stream (`src/api_server.py`):** Whenever a user subscribes to a convertible bond on TWS, `StreamHub._reconcile_tws_subscriptions()` automatically subscribes to `ib_async.Stock(symbol, "SMART", currency)` (deduplicated across multiple tranches of the same issuer, e.g., both Coinbase convertibles share a single `COIN` line) and cancels it immediately via `cancelMktData` when unwatched. Every equity tick updates `equity_quotes`, invalidates stale price memos, and pushes refreshed `Parity`, `Conv Prem%`, `Delta`, `Fair Value`, and `Implied Vol` over WebSocket within 150 ms.
- **Manual / API Push:** `GET /v1/equities/quotes` and `POST /v1/equities/quote` allow inspecting or overriding any underlying spot price, volatility, or credit spread on the fly.

---

## Valuation & Greeks (`src/bond_parser.py`)

### 1. Model-Free Market Ratios
- **Conversion Price:** $K = 100 / \text{CR}_{100} = 1000 / \text{CR}_{1000}$
- **Parity (Conversion Value per 100 face):** $\text{Parity} = \text{CR}_{100} \times S$
- **Conversion Premium (%):** $\text{ConvPrem\%} = \bigl(\frac{P_{\text{clean}}}{\text{Parity}} - 1\bigr) \times 100$
- **Straight Credit Bond Floor:** Exact QuantLib `ORE.BondFunctions.cleanPrice` discounted at live interpolated U.S. Treasury CMT risk-free yield $r_f$ + issuer credit spread $s_{\text{credit}}$.
- **Investment Premium (%):** $\text{InvPrem\%} = \bigl(\frac{P_{\text{clean}}}{\text{Bond Floor}} - 1\bigr) \times 100$

### 2. Tsiveriotis-Fernandes (1998) Binomial Lattice & Pelsser-Vorst (1994) In-Tree Greeks
- Splits every lattice node into **Equity ($E$, discounted at $r_f$)** and **Debt ($D$, discounted at $r_f + s_{\text{credit}}$)** over `N = 64` steps (`< 0.5 ms` per evaluation), enforcing American conversion and optional 130% soft-call triggers at every node.
- Computes **Delta** ($\Delta = \frac{\partial P / \partial S}{\text{CR}_{100}} \in [0, 1]$) and **Gamma** directly from steps `i = 1` and `i = 2` of the **same lattice** (Pelsser-Vorst 1994), eliminating discrete-barrier finite-difference grid-shift noise while running 3× faster.
- Solves **Implied Volatility (`cb_implied_vol_pct`)** via Brent's method whenever $P_{\text{mkt}} > \max(\text{Bond Floor}, \text{Parity})$.
- Classifies each convertible by Delta regime: `Equity-Like` ($\Delta \ge 0.80$), `Balanced` ($0.40 \le \Delta < 0.80$), or `Bond-Like / Busted` ($\Delta < 0.40$).

---

## Curated SEC-Verified Convertible Catalog (`bond-data/bonds/`)

| ISIN | Issuer & Underlying | Coupon | Maturity | Conv Rate (sh / \$1k) | Conv Price | Soft Call (130%) |
|---|---|---|---|---|---|---|
| `US01609WBF86` | Alibaba (`BABA`, NYSE) | 0.500% | `2031-06-01` | `9.5202` | \$105.04 | `2029-06-08` |
| `US19260QAE70` | Coinbase (`COIN`, NASDAQ) | 0.250% | `2030-04-01` | `2.9981` | \$333.54 | `2027-04-01` |
| `US19260QAH02` | Coinbase (`COIN`, NASDAQ) | 0.000% | `2029-10-01` | `2.2005` | \$454.44 | — |
| `US594972AR21` | Strategy (`MSTR`, NASDAQ) | 0.000% | `2029-12-01` | `1.4872` | \$672.40 | `2026-12-04` |
| `US90353TAM27` | Uber (`UBER`, NYSE) | 0.875% | `2028-12-01` | `13.7848` | \$72.54 | `2026-12-05` |
| `US76954AAC71` | Rivian (`RIVN`, NASDAQ) | 3.625% | `2030-10-15` | `42.9290` | \$23.29 | — |

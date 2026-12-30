<p align="center">
  <img src="docs/assets/hero-banner.png" alt="Open Bond Terminal — Market Feeds + ORE XML + QuantLib" width="100%" />
</p>

# open-bond-terminal

**An open-source (MIT) fixed-income analytics terminal and API service. Connects to Interactive Brokers TWS by default, with additional broker adapters planned.**

> *Independent open-source project — completely unrelated to Interactive Brokers, Open Source Risk Engine (ORE), or QuantLib.*

---

## The Problem

Retail and independent brokerage platforms — including [Interactive Brokers](https://www.interactivebrokers.com/), which provides access to more than **175 markets** worldwide across sovereign, quasi-sovereign, and corporate bonds — offer very limited fixed-income analytics once you move past simple bullet bonds into step-up coupons, amortizing schedules, callables, or floating-rate notes.

- **Missing bond parameters & cash flows:** Broker quote feeds rarely expose structured contractual terms — coupon schedules, step-ups, amortization factors, day-count conventions, call tables, or FRN reset rules — making it hard to see what a bond actually pays and when.
- **No transparent quant engine:** Fundamental metrics such as Yield to Maturity (Street vs. ICMA Annual), Modified Duration, DV01, Accrued Interest on amortizing Current vs. Original Face, Credit Spreads (`G-Spread`, `T-Spread`, `Z-Spread`), Key-Rate Durations, or Discount Margin (`DM` / `Z-DM`) are either missing, inconsistent across conventions, or locked behind expensive institutional terminals.

---

## The Solution

Institutional fixed-income terminals are fundamentally three building blocks wired together: **market prices** + **contractual cashflow metadata** + **a fixed-income analytics library**.

`open-bond-terminal` combines three decoupled, transparent components you control:

- **Broker Market Data Feed ([Interactive Brokers TWS](https://www.interactivebrokers.com/) by default)** — Live and historical bond quotes (plus rate futures and convertible underlying equities) streamed over a local, read-only loopback socket connection, with an adapter architecture designed for additional brokers later (plus an offline `FEED_MODE=mock` simulator and external dealer CSV EOD import).
- **[Open Source Risk Engine (ORE)](https://opensourcerisk.org/)** ([GitHub](https://github.com/OpenSourceRisk/Engine)) — Standardized XML/XSD schema (`<BondData>` / `<LegData>`) for portable, version-controlled bond parameters and cashflow schedules (`bond-data/bonds/`), plus an optional **Remote Bond XML Service** bridge (`XML_SERVICE_URL`) that fetches additional validated bond XMLs strictly into process RAM for the active session.
- **[QuantLib](https://www.quantlib.org/)** ([GitHub](https://github.com/lballabio/QuantLib)) — The widely used open-source quantitative finance library (bundled natively via `open-source-risk-engine`) powering cashflow generation, Street & ICMA YTM solvers, Modified Duration, DV01/CS01, Key-Rate Durations, Credit Spreads, and FRN Discount Margin / Z-DM analytics.

Built on **FastAPI**, **SQLite**, and a zero-build **multi-tab institutional web terminal**, `open-bond-terminal` currently ships with **582 starter validated bond XMLs** (plus live U.S. Treasury Fiscal Data auto-sync including OTR Bills, Notes, Bonds, FRNs, and TIPS) across all **11 fixed-income structures**:

- Fixed-rate bullets, step-up coupons & amortizing schedules (`CurrentFace` / `OriginalFace` accruals & `WAL`)
- Callable & puttable bonds (`YTW` / `YTC` / `YTP` & workout durations)
- Perpetual & `PerpNC` AT1 bonds (`Current Yield` / `Y-Perp` / `YTC`)
- `CMT` / `CMS` fixed-to-fixed reset hybrids (`Extension Yield` & Call Economics)
- Inflation-linked bonds (`TIPS` & `Bund€i` with live BLS/Eurostat CPI & Breakeven Inflation)
- Convertible senior notes (`Parity`, `Bond Floor`, Tsiveriotis-Fernandes Greeks & live equity streaming)
- Dual-currency FX-linked Eurobonds (`BRL/IDR/INR → USD` via live BCB PTAX & ECB FX)
- Pass-through `ABS` & dynamic-prepayment `MBS` (`PSA`/`CPR`, Pool Factors & `I-Spread`)
- Zero-coupon bonds & U.S. Treasury Bills (`ACT/360` Discount Rate & 31 CFR § 356 `BEY`)
- Fixed-to-floating bank TLAC multi-leg notes & `PIK` / `PIK-Toggle` bonds
- Floating-rate notes (`USD-SOFR`, `EUR-EURIBOR-3M/6M`, `EUR-ESTR`, `USD-TBILL-13W`, `GBP-SONIA`)

**Institutional Workstation Tools Included:**
- **Sovereign Yield Curves & Credit Spreads (`CRV` / `K`):** Free official USD CMT (`1M–30Y`) & EUR ECB AAA curves, `G-Spread`, `T-Spread`, `Z-Spread`, `1Y Spread Z-Score`, and additive `KRD` buckets (`0.5Y–30Y`).
- **Relative-Value Pair / Switch Analyzer (`SWITCH` / `P`):** Original-Face DV01-neutral, CS01-neutral, and Cash-Neutral switch sizing with `±1σ / ±2σ` historical pair spread charts.
- **Horizon & Scenario Total-Return (`HORIZON`):** Exact 4-way P&L decomposition (Carry + Pull-to-Par, Reinvestment, Curve Roll-Down, Yield/Spread Shock) & Breakeven Widening.
- **Local Portfolio Risk, Cashflow Ladder & Ephemeral Trade Ledger (`PORT` / `O`):** Browser-local position risk (`$DV01`, KRDs, 24M cashflow ladder) plus strictly ephemeral IBKR Flex XML/CSV FIFO P&L (`Ann %` RoAIC, `XIRR`, PME Risk-Free Excess Return).
- **Universe Screener (`S`), Local Live Alerts (`A`), Dealer CSV EOD Importer, & Optional Remote XML Service (`X`).**

---

## Quick Start

Requires **[`uv`](https://docs.astral.sh/uv/getting-started/installation/)** (`uv` automatically provisions a clean Python 3.11 runtime and locked dependencies from `pyproject.toml` + `uv.lock`).

```bash
# 1. Install dependencies into .venv (zero manual Python/pip setup)
uv sync

# 2. Configure local broker / optional XML service settings (loopback-only, read-only)
cp .env.example .env

# 3. Start the API server + Terminal UI (connects to TWS on 127.0.0.1:7497)
uv run open-bond-terminal

# Or try immediately offline with simulated quotes (no TWS required):
uv run open-bond-terminal --mock
```

Open in your browser:
- **Bond Terminal:** `http://127.0.0.1:8000/` (multi-tab watchlists, universe screener, cashflow inspector, YTM & curve scatter charts, `XML SVC` remote catalog bridge, inline field hover help & `?` Help Center)
- **OpenAPI Docs:** `http://127.0.0.1:8000/docs`

---

## Documentation

All architecture specs, guides, API references, and decision records live in [`docs/`](docs/index.md):

- **[Documentation Index](docs/index.md)** — Full map of all docs
- **[System Overview](docs/architecture/system-overview.md)** — Architecture, SQLite cache, scaling, remote XML service & security
- **[Analytics & Market Conventions](docs/architecture/analytics-conventions.md)** — Street vs. ICMA YTM, Current/Original Face accruals, settlement cycles & golden snapshots
- **[Floating-Rate Bonds (FRNs)](docs/architecture/floating-rate-bonds.md)** — SOFR, EURIBOR & US Treasury FRNs, Fixing Store, IBKR futures curves & DM/Z-DM
- **[Callable & Puttable Bonds (YTW)](docs/architecture/callable-puttable-bonds.md)** — ORE `<CallData>`/`<PutData>`, deterministic `YTW`/`YTC`/`YTP` & workout durations
- **[Perpetual & Zero-Coupon / T-Bill Bonds](docs/architecture/perpetual-and-zero-coupon-bonds.md)** — Omitted-`<EndDate>` perpetuals, `ZeroCouponFixed`, ACT/360 Discount Rate, 31 CFR § 356 BEY & live US Treasury sync
- **[Fixed-to-Floating Multi-Leg & PIK Bonds](docs/architecture/fixed-to-floating-and-pik-bonds.md)** — Multi-`<LegData>` bank TLAC notes, capitalizing PIK notionals & Cash/PIK toggle election
- **[CMT / CMS Reset Bonds](docs/architecture/cmt-cms-reset-bonds.md)** — Live U.S. Treasury CMT Par Yield Curve ingestion, Extension Yield & Call Economics
- **[Inflation-Linked Bonds (TIPS & Bund€i)](docs/architecture/inflation-linked-bonds.md)** — Native ORE `<LegType>CPI</LegType>`, BLS CPI-U & Eurostat HICP, Daily Index Ratio, Real Yield & Breakeven Inflation (`BEI`)
- **[Convertible Bonds](docs/architecture/convertible-bonds.md)** — Native ORE `<ConvertibleBondReferenceData>`, Tsiveriotis-Fernandes lattice & Pelsser-Vorst Greeks
- **[Dual-Currency / FX-Linked Eurobonds](docs/architecture/dual-currency-fx-linked-bonds.md)** — Native ORE `<LegData><Indexings>`, live BCB PTAX & ECB FX feeds & FX Breakeven Depreciation
- **[Pass-Through ABS & Dynamic-Prepayment MBS](docs/architecture/pass-through-abs-mbs.md)** — Trustee Pool Factor store, SIFMA `PSA`/`CPR`/`SMM` waterfall & matched-WAL `I-Spread`
- **[Credit Spreads, Sovereign Curves & KRDs](docs/architecture/credit-spreads-and-curves.md)** — Free USD CMT & EUR ECB AAA curves, `G`/`T`/`Z`-Spreads, 1Y Z-Scores & additive KRDs
- **[Relative-Value Pairs, Horizon Total Return & Portfolio Analytics](docs/architecture/relative-value-horizon-and-portfolio.md)** — RV Switches, 4-way Horizon P&L, local Portfolio Risk & ephemeral Trade Ledger
- **[API Reference](docs/reference/api-reference.md)** — REST & WebSocket endpoints (including `/v1/xml-service/*` & `/v1/bonds/validate`)
- **[Complex Bonds User Guide](docs/guides/complex-bonds-user-guide.md)** — Plain-English handbook for all 11 complex bond types (also built into `?` → `BOND GUIDES`)
- **[Credit Spreads, RV & Portfolio Guide](docs/guides/spreads-rv-and-portfolio-guide.md)** — Trader handbook for Spreads, Switches, Horizon & Portfolio workflows
- **[IBKR Market Data Notes](docs/guides/ibkr-market-data.md)** — Why `Last`, `Bid`/`Ask`, `Prev Close`, and historical `TRADES` vs. `MIDPOINT` behave differently across TRACE vs. OTC Eurobonds
- **[Roadmap](docs/roadmap/plan.md)** — Completed milestones & next phases

---

## License & Third-Party Notices

- **License:** Released under the **[MIT License](LICENSE)**.
- **Third-Party Open-Source Components:**
  - **[Open Source Risk Engine (ORE)](https://github.com/OpenSourceRisk/Engine)** — Modified BSD License (3-Clause).
  - **[QuantLib](https://github.com/lballabio/QuantLib)** — Modified BSD License (3-Clause).
  - **[ib_async](https://github.com/ib-api-reloaded/ib_async)** — Simplified BSD License (2-Clause).
  - **[FastAPI](https://github.com/fastapi/fastapi)** — MIT License.

---

## Disclaimer

- **No Affiliation:** `open-bond-terminal` is an independent open-source project and is completely unrelated to Interactive Brokers. We hold no affiliation with, endorsement by, or sponsorship from Interactive Brokers, Open Source Risk Engine (ORE), or QuantLib.
- **Beta Software — Use at Your Own Risk:** This project is in active **beta** and is provided *"as is"*, without warranty of any kind, strictly for informational and educational purposes. It does not constitute financial, investment, or trading advice. Bond metadata, cashflow schedules, and analytics calculations may contain errors or differ from official prospectuses and broker conventions — always verify independently before making any trading or investment decisions.

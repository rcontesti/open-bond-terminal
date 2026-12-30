# Roadmap & Project Milestones

> **Last synchronized:** 2026-12-29 · **Core Thesis:** Live Broker Prices (`IBKR TWS` read-only by default, additional broker adapters planned) + Contractual Cashflow Metadata (`ORE XML/XSD` local starter pack + optional Remote XML Service) + Fixed-Income Engine (`QuantLib` / `ORE`) + Free Official Macro/Curve APIs.

---

## Current System Snapshot

| Dimension | Current State |
|---|---|
| **Starter Bond Universe** | **582** validated ORE XMLs in `bond-data/bonds/` + live official U.S. Treasury Fiscal Data auto-sync (`data/treasuries/`, including OTR Bills, Notes, Bonds, FRNs & TIPS) + optional RAM-only Remote Bond XML Service (`XML_SERVICE_URL`) |
| **Instrument Coverage** | **11 / 11** fixed-income structures: Fixed Bullet, Step-Up, Amortizing, Floating-Rate (`FRN`), Callable/Puttable (`YTW`), Perpetual & `PerpNC` AT1, Zero-Coupon / T-Bills / STRIPS, Fixed-to-Floating Multi-Leg (`F2F`), `PIK` / `PIK-Toggle`, `CMT`/`CMS` Reset Hybrids, Inflation-Linked (`TIPS` / `Bund€i`), Convertibles, Dual-Currency `FX→USD`, and Pass-Through `ABS`/`MBS` |
| **Institutional Analytics** | Live & historical `G-Spread`, `T-Spread`, `Z-Spread`, `Spread-to-Worst`, `1Y Z-Scores`, additive `KRD` (`0.5Y–30Y`), RV Pair/Switch (`FIHG`), 4-way Horizon Total-Return (`TRA`), Local Portfolio Risk, Cashflow Ladder & Ephemeral Trade Ledger (`PORT`), Screener quant signals & local live alerts, External Dealer CSV EOD Importer, and Remote Bond XML Service bridge |
| **Free Official Data Feeds** | NY Fed (`SOFR`), ECB / Bundesbank (`EURIBOR`, `€STR`, `EUR AAA YC`, Daily FX), U.S. Treasury (`CMT 1M–30Y`, `13W T-Bill`, Fiscal Data Auctions), BLS (`USCPI`), Eurostat (`EUHICPXT`), BCB (`PTAX USD/BRL`), and read-only `IBKR TWS` (`127.0.0.1`) |
| **API & Terminal UI** | Core Python modules under `src/`, REST + `WS /v1/stream/analytics`, multi-tab Terminal (`/`), full field help coverage, **12** presets, **11** interactive Bond Playbooks, **3** themes (`Navy` / `OLED` / `Light`) |
| **Automated Verification** | Standalone unit & isolated FastAPI `TestClient` suites under `tests/` |

---

## Completed Roadmap

### Phases 1–3 — Core Engine, Streaming Service, Terminal UI & Help System

| Phase | Milestone | Key Deliverables | Docs & Tests |
|---|---|---|---|
| **Phase 1** | **ORE Data Standard & QuantLib Core** | Vendored ORE XSD bundle (24 schemas), curve-free ORE → QuantLib parser (`src/bond_parser.py`), golden reference snapshots (`XS2385150847`, `XS2385150334`, `US040114HV54`) with `0.0` `BondFunctions` vs. `CashFlows` diff, Street vs. ICMA Annual YTM, CurrentFace vs. OriginalFace accruals, and settlement calendar rules. | [analytics-conventions.md](../architecture/analytics-conventions.md) · [ADR 0001](../decisions/0001-ore-xml-standard.md) |
| **Phase 2** | **FastAPI Service & Read-Only IBKR TWS** | REST (`/v1/analytics/calculate`, `/v1/analytics/historical`, `/v1/bonds`) + WebSocket (`/v1/stream/analytics`), loopback-only read-only TWS adapter (`ib_async`, `readonly=True`, `StartupFetchNONE`), and public-repo security hygiene (`.gitignore`, `.env.example`). | [system-overview.md](../architecture/system-overview.md) · [api-reference.md](../reference/api-reference.md) · [ADR 0002](../decisions/0002-tws-readonly-and-sqlite-cache.md) |
| **Phase 3** | **Universe Scale, SQLite Cache, Screener & Terminal** | Local SQLite cache (`src/market_cache.py`), lean single-solver hot path (`solve_price_fast`), ref-counted TWS `cancelMktData` (`<= 80` lines), paced EOD sweeper & 1Y historical backfill (`AUTO`: `MIDPOINT → BID → ASK → TRADES`), `< 2 ms` SQL Screener, multi-tab Terminal (`/`), bulk issuer add, interactive GP charts, and CRVF curve scatter. | [system-overview.md](../architecture/system-overview.md) · [ibkr-market-data.md](../guides/ibkr-market-data.md) |
| **Phase 3.5** | **Floating-Rate Bonds (`FRN`) & Fixing Store** | ORE `<FloatingLegData>` (`USD-SOFR`, `EUR-EURIBOR-3M/6M`, `EUR-ESTR`, `USD-TBILL-13W`, `GBP-SONIA`), SQLite `FixingStore` (`src/fixing_store.py`) with NY Fed / ECB / Bundesbank / US Treasury fetchers, optional IBKR rate-futures forward curves (`SR3`/`FEU`), Discount Margin & Z-DM solver, dual durations (`spread_dur`/`CS01` + `rate_dur`/`DV01`), and `FRN` preset. | [floating-rate-bonds.md](../architecture/floating-rate-bonds.md) · [ADR 0003](../decisions/0003-frn-fixings-and-discount-margin.md) · `tests/test_floating_rate_bonds.py` |
| **Phase 3.6** | **Docs-as-Code, Built-In Help & 1D Movers** | Structured `docs/` (`architecture/`, `guides/`, `reference/`, `decisions/`, `roadmap/`), `AGENTS.md`, contextual hover help + `?` Help Center (`static/help_content.js`), 1D price/yield change pills, diverging bps micro-bars, KPI breadth, Inspector delta strip, and removal of deprecated `/sheet` UI. | [index.md](../index.md) |
| **Phase 3.7** | **Terminal UI Polish & Design System** | Externalized stylesheet (`static/terminal.css`), 3 themes (`Navy` / `OLED` / `Light`), compact/normal row density, collapsible KPI strip, segmented presets, sticky left column, clickable structure micro-badges, 52W range bars, inspector quote strip, stacked cashflow timeline, right-click row context menu, and interactive 11-structure Bond Guides & YAS quick-tips. | [complex-bonds-user-guide.md](../guides/complex-bonds-user-guide.md) |

---

### Phase 5 — Full 11-Instrument Fixed-Income Coverage *(Complete)*

Every fixed-income structure from Bucket 1 (self-contained ORE XML) and Bucket 2 (external free official feeds) is implemented, documented, and regression-tested:

| Phase | Milestone | Key Deliverables | Docs & Tests |
|---|---|---|---|
| **Phase 5.0a** | **Callable & Puttable Bonds (`YTW` / `YTC` / `YTP`)** *(Bucket 1)* | Standard ORE `<CallableBondReferenceData>` (`<CallData>`/`<PutData>`), deterministic truncated-leg `YTW`/`YTC`/`YTP` & workout duration/DV01 engine, American notice-window handling, and `CALL / YTW` Terminal preset + Inspector breakdown. | [callable-puttable-bonds.md](../architecture/callable-puttable-bonds.md) · `tests/test_callable_puttable_bonds.py` |
| **Phase 5.0b** | **Perpetuals, Zero-Coupon / T-Bills & US Treasury Sync** *(Bucket 1)* | Native ORE omitted-`<EndDate>` perpetuals (`Current Yield`, `Y-Perp`, `YTC`, `YTW`), native `ZeroCouponFixed` / `ORE.ZeroCouponBond` (`ACT/360` Bank Discount Rate, 3-regime 31 CFR § 356 `BEY`, forward pricing), official U.S. Treasury Fiscal Data auto-sync (`src/treasury_sync.py`) with 7-day maturity pruner & `US TREASURIES` tab, and `PERP / AT1` + `T-BILL / ZERO` presets. | [perpetual-and-zero-coupon-bonds.md](../architecture/perpetual-and-zero-coupon-bonds.md) · `tests/test_perpetual_and_zero_coupon_bonds.py` · `tests/test_treasury_sync.py` |
| **Phase 5.0c** | **Fixed-to-Floating Multi-Leg & `PIK` / `PIK-Toggle`** *(Bucket 1)* | Native ORE dual `<LegData>` (`Fixed → Floating` bank TLAC notes with pre-flip YTM/YTC and automatic post-flip FRN DM transition), contractual capitalizing `PIK` `<Notionals>` (`factor >= 1.0`, positive-only WAL, separated cash vs. capitalized coupons), dynamic `pik_election` (`contractual`/`cash`/`pik`) in API & YAS, and `F2F`/`PIK` badges. | [fixed-to-floating-and-pik-bonds.md](../architecture/fixed-to-floating-and-pik-bonds.md) · `tests/test_f2f_and_pik_bonds.py` |
| **Phase 5.1** | **`CMT` / `CMS` Fixed-to-Fixed Reset Bonds** *(Bucket 2)* | Daily U.S. Treasury CMT Par Yield ingestion (`USD-CMT-2Y/5Y/7Y/10Y`) + `EUR-CMS-5Y/10Y` in `FixingStore`, exact two-phase perpetuity & dated-hybrid Extension Yield engine, Call vs. Extension Economics, `cmt_rate` stress-test override, 12 upgraded AT1/hybrid XMLs, and `RST` badges (`Reset Cpn%`, `Ext Yld%`). | [cmt-cms-reset-bonds.md](../architecture/cmt-cms-reset-bonds.md) · `tests/test_cmt_cms_reset_bonds.py` |
| **Phase 5.2** | **Inflation-Linked Bonds (`TIPS` & `Bund€i`)** *(Bucket 2)* | Native ORE `<LegType>CPI</LegType>`, zero-auth monthly CPI feeds (`USCPI` via BLS `CUUR0000SA0`, `EUHICPXT` via Eurostat `prc_hicp_minr`), exact 31 CFR § 356 3-month-lag Daily Reference CPI & Index Ratio, Real Yield & Inflation-Adjusted DV01, live matched-maturity Breakeven Inflation (`BEI`), OTR TIPS auto-sync, and `ILB / TIPS` preset. | [inflation-linked-bonds.md](../architecture/inflation-linked-bonds.md) · `tests/test_inflation_linked_bonds.py` |
| **Phase 5.3** | **Convertible Bonds (`Parity`, `Bond Floor`, Greeks)** *(Bucket 2)* | Native ORE `<ConvertibleBondReferenceData>` (`<ConversionData>` + 130% soft-call), ref-counted IBKR TWS live underlying equity stream + `equity_quotes` store, QuantLib straight-credit Bond Floor, Tsiveriotis-Fernandes binomial lattice with zero-noise Pelsser-Vorst Greeks (`Delta`, `Gamma`, `Vega`, Brent `Implied Vol`), `CONV` preset, and `/v1/equities/quote`. | [convertible-bonds.md](../architecture/convertible-bonds.md) · `tests/test_convertible_bonds.py` |
| **Phase 5.4** | **Dual-Currency / FX-Linked Eurobonds (`Local → USD`)** *(Bucket 2)* | Native ORE `<LegData><Indexings>`, live zero-auth central-bank FX feeds (`BCB PTAX` `USD/BRL` + `ECB Daily FX XML` `USD/IDR`, `USD/INR`, `USD/MXN`, `USD/ZAR`), exact local-currency QuantLib yield + USD settlement proceeds + FX Breakeven Depreciation vs. live UST curve, `FX→USD` badges, and `GET /v1/fx/fixings`. | [dual-currency-fx-linked-bonds.md](../architecture/dual-currency-fx-linked-bonds.md) · `tests/test_dual_currency_fx_bonds.py` |
| **Phase 5.5** | **Pass-Through `ABS` & Dynamic-Prepayment `MBS`** *(Bucket 2)* | Dynamic `pool_factors` SQLite store (`GET /v1/pools/factors`, `POST /v1/pools/factor`), SIFMA `PSA`/`CPR`/`SMM` monthly mortgage & periodic ABS cashflow waterfall with payment delay, prepayment-adjusted `CBE` yield, WAL/Duration contraction, matched-WAL `I-Spread`, `MBS`/`ABS` badges, and YAS prepayment overrides. | [pass-through-abs-mbs.md](../architecture/pass-through-abs-mbs.md) · `tests/test_pass_through_abs_mbs.py` |

---

### Phase 6 — Institutional Terminal Analytics Suite *(Complete)*

Upgrades the terminal from single-security pricing into an institutional credit, relative-value, scenario, portfolio, and self-service onboarding workstation — strictly using free official APIs + read-only IBKR TWS data:

| Phase | Milestone | Key Deliverables | Docs & Tests |
|---|---|---|---|
| **Phase 6.1** | **Sovereign Curves, Credit Spreads & `KRD`** | 2Y rolling **USD CMT `1M–30Y`** + batched **EUR ECB AAA `YC`** (`SR_3M–30Y` & `PY_1Y–30Y`), exact Par-to-Zero bootstrap (`ORE.ZeroCurve`), live & historical `G-Spread`, `T-Spread`, `Z-Spread`, `Spread-to-Worst`, `1Y Spread Z-Score` (0 extra IBKR historical requests), additive Ho (1992) `KRD` (`0.5Y–30Y`), Sovereign Curve Monitor (`CRV` / `K`), `SPREADS` preset, GP/CRVF spread modes, and YAS KRD bars. | [credit-spreads-and-curves.md](../architecture/credit-spreads-and-curves.md) · [spreads-rv-and-portfolio-guide.md](../guides/spreads-rv-and-portfolio-guide.md) · [ADR 0004](../decisions/0004-free-sovereign-curves-and-spread-engine.md) · `tests/test_credit_spreads.py` |
| **Phase 6.2** | **Relative-Value Pair / Switch Analyzer (`FIHG`)** | `POST /v1/analytics/pair`: Yield/Spread pickup, amortizer-safe Original-Face **DV01-neutral**, **CS01-neutral**, **Cash-Neutral**, and **Equal-Face** hedge ratios, executable (`Bid`/`Ask`) net cash outlay, annual coupon delta, aligned 1Y pair spread chart (`±1σ / ±2σ` bands, percentile, Pair Z-Score), and `SWITCH` (`P`) modal + row context menu. | [relative-value-horizon-and-portfolio.md](../architecture/relative-value-horizon-and-portfolio.md) · `tests/test_rv_pair_switch.py` |
| **Phase 6.3** | **Horizon & Scenario Total-Return (`TRA`)** | `POST /v1/analytics/horizon`: exact Original-Face 4-way P&L identity (`< 1e-12` residual across bullets, amortizers & perpetuals) — **Carry + Pull-to-Par**, **Reinvestment (`SOFR`/`€STR`)**, **Curve Roll-Down**, and **Shock** (`-100` to `+100 bps`), Brent **Breakeven Widening (`+X bps`)**, and Inspector **`HORIZON`** tab + context menu. | [relative-value-horizon-and-portfolio.md](../architecture/relative-value-horizon-and-portfolio.md) · `tests/test_horizon_total_return.py` |
| **Phase 6.4** | **Local Tab Portfolio Risk, Cashflow Ladder & IBKR Trade Ledger (`PORT`)** | 100% browser `localStorage` Face Amount & Avg Cost (JSON export/import — zero IBKR account access), `POST /v1/portfolio/analyze` (`$DV01`/`$CS01`, MV-weighted Dur/WAL/KRDs, DV01-weighted YTM/Spreads, 24M monthly + annual cashflow ladder), plus ephemeral **IBKR Flex Trade Ledger & FIFO P&L** (`src/trade_pnl.py`, `/v1/portfolio/trades/analyze` & `/evolution`) supporting `<Trades>`, `<CorporateActions>` (tenders, early calls, maturities, default guard), and `<CashTransactions>` (actual coupons, partial principal payments, withholding taxes), additive RoAIC `Ann %`, `XIRR`, and currency-matched PME Risk-Free Excess Return. | [relative-value-horizon-and-portfolio.md](../architecture/relative-value-horizon-and-portfolio.md) · `tests/test_portfolio_analytics.py` · `tests/test_trade_pnl.py` |
| **Phase 6.5** | **Quantitative Screener Signals & Local Alerts** | `1Y YTM Z-Score`, `Z-Spread / ModDur` (`bps/yr`), and exact `12M Carry + Roll-Down (%)` persisted in `bond_latest_summary`, exposed in Screener, `SPREADS` preset & live WS stream; local browser alerts (`localStorage`, `ALERTS` / `A` + right-click *"Set Alert..."*) evaluating live `Bid`, `Ask`, `Bid YTM`, `G-Spread`, `Z-Spread` with cooldown/One-Shot, row highlight, toast & optional Desktop Notifications. | [relative-value-horizon-and-portfolio.md](../architecture/relative-value-horizon-and-portfolio.md) · `tests/test_signals_and_alerts.py` |
| **Phase 6.6** | **External Dealer CSV EOD Importer & Remote XML Service Bridge** | External dealer-run CSV/TSV EOD price importer (`src/eod_csv_importer.py`, `POST /v1/eod/import-csv`) with automatic QuantLib solving & SQLite persistence, plus optional RAM-only Remote Bond XML Service bridge (`src/xml_service_client.py`, `XML SVC` modal `X`, search-bar `CLOUD` / `REQ XML` integration, per-ISIN fetch locks, HTTPS enforcement, and stateless `/v1/bonds/validate` + `src/mcp_server.py`). | [relative-value-horizon-and-portfolio.md](../architecture/relative-value-horizon-and-portfolio.md) · [api-reference.md](../reference/api-reference.md) · `tests/test_eod_csv_importer.py` · `tests/test_ephemeral_xml_service.py` |

---

## Active Next Phase

### Phase 4 — Public Release Polish, Packaging & Multi-Broker Adapters *(Up Next)*

With full 11-instrument coverage (Phase 5), the Institutional Terminal Analytics Suite (Phase 6), the optional Ephemeral Remote XML Service Bridge (`src/xml_service_client.py` + `POST /v1/bonds/validate` + `src/mcp_server.py`), and MIT licensing in place, the next priority is packaging and multi-broker extensibility:

- [x] **MIT License, `open-bond-terminal` Rebrand & Consumer-Only Boundary:** Added MIT `LICENSE` + third-party notices, adopted the broker-agnostic `open-bond-terminal` identity, separated dealer CSV EOD import into `src/eod_csv_importer.py`, and wired the Terminal UI directly to the Remote XML Service (`XML SVC` / `X`).
- [x] **Refresh public-facing `README.md`:** Updated feature highlights, license/attribution notices, non-affiliation disclaimer, and quickstart for all 11 bond structures and Phase 6 workstation tools.
- [ ] **XML Source Preference & Unified Runtime Settings Toggles (UI + API):**
  - Add an explicit `XML_SOURCE_PREFERENCE` mode (`local_only` | `local_first` [default] | `remote_first`) via env var and `POST /v1/xml-service/session`. In `remote_first` mode, freshly maintained XMLs from a remote XML Service override local files *in RAM for the active session only* (never overwriting disk) while falling back seamlessly to local `bond-data/bonds/` if offline, unauthorized, or quota-exhausted.
  - Expose runtime environment settings (`IBKR_TWS_HOST`, `IBKR_TWS_PORT`, `IBKR_TWS_CLIENT_ID`, `IBKR_MKT_DATA_TYPE`, `XML_SERVICE_URL`, `XML_SERVICE_API_KEY`, `XML_SOURCE_PREFERENCE`, feed mode, etc.) through an in-app **Settings / Toggle Panel** in `static/terminal.html` so users never need to hand-edit `.env` files (keeping sensitive API keys strictly ephemeral in RAM).
- [x] **Python packaging (`pyproject.toml`):** Added standard PEP 621 `pyproject.toml` declaring all runtime dependencies, optional dev tools (`pytest`, `ruff`), and `src/` module metadata.
- [ ] **Full-universe XML & smoke validation test:** Add a dedicated regression test validating Layer-1 XSD + Layer-2 QuantLib loading across all curated XMLs in `bond-data/bonds/`, plus zero-leak public-repo checks.
- [ ] **Externalize settlement calendar rules:** Move market settlement conventions (including the Oct 11, 2027 `XS*` `T+2 → T+1` transition) into `config/settlement_rules.yaml`.
- [ ] **Additional Broker Feed Adapters:** Abstract the quote-provider interface beyond Interactive Brokers TWS so additional brokerage feeds can plug into the same QuantLib analytics & terminal stack.
- [ ] **Optional API & package polish:** Add `POST /v1/analytics/batch` for bulk one-off pricing, and evaluate splitting `src/` into a clean `src/open_bond_terminal/` package layout.

---

## Future Ideas *(Unscheduled Backlog)*

- **Stochastic OAS for Callable Bonds:** Optional user-supplied normal volatility slider in YAS (`Hull-White` / `Black-Karasinski` short-rate tree in QuantLib) for option-adjusted spread and effective convexity.
- **Historical Curve & Portfolio Snapshots:** Optional saved local portfolio snapshots over time (`localStorage` / local JSON) to track portfolio `$DV01` and spread carry attribution week-over-week.

# Documentation Index

Welcome to the documentation for **Open Bond Terminal** (`open-bond-terminal`) — Fixed-Income Analytics Terminal & API Service (Broker Prices + ORE Bond Metadata + QuantLib Analytics).

---

## Architecture *(How the System Works Today)*
- [System Overview](architecture/system-overview.md) — Core 3-pillar thesis, data flow, module map, SQLite caching/scaling, and public-repo security rules.
- [Analytics & Market Conventions](architecture/analytics-conventions.md) — Street vs. ICMA Annual YTM, CurrentFace vs. OriginalFace accruals, golden reference snapshots, QuantLib pitfalls, and settlement calendar rules.
- [Floating-Rate Bonds (FRNs)](architecture/floating-rate-bonds.md) — `USD-SOFR`, `EUR-EURIBOR-3M`, and `USD-TBILL-13W` implementation, central-bank Fixing Store, IBKR futures forward curves, DM/Z-DM math, dual durations, and ORE 1.8.18 gotchas.
- [Callable & Puttable Bonds (YTW)](architecture/callable-puttable-bonds.md) — Standard ORE `<CallableBondReferenceData>` (`<CallData>`/`<PutData>`), deterministic `YTW`/`YTC`/`YTP` rules, American notice windows, truncated amortizing cashflows, and workout durations.
- [Perpetual & Zero-Coupon / T-Bill Bonds](architecture/perpetual-and-zero-coupon-bonds.md) — Native ORE omitted-`<EndDate>` perpetuals (`Current Yield`, `Y-Perp`, `YTC`, `YTW`), `ZeroCouponFixed` / `ORE.ZeroCouponBond`, ACT/360 Bank Discount Rate, 3-regime 31 CFR § 356 BEY, and live US Treasury Fiscal Data sync.
- [Fixed-to-Floating Multi-Leg & PIK / PIK-Toggle Bonds](architecture/fixed-to-floating-and-pik-bonds.md) — Native multi-`<LegData>` bank TLAC `Fixed -> Floating` (`USD-SOFR` / `EUR-EURIBOR`), pre-flip YTM/YTC vs. post-flip DM transition, contractual capitalizing PIK notionals, and dynamic Cash/PIK election.
- [CMT / CMS Fixed-to-Fixed Reset Bonds](architecture/cmt-cms-reset-bonds.md) — Daily U.S. Treasury CMT Par Yield ingestion (`USD-CMT-2Y/5Y/7Y/10Y`), exact two-phase perpetuity & dated-hybrid Extension Yield, and Call vs. Extension Economics.
- [Inflation-Linked Bonds (U.S. TIPS & Eurozone Bund€i)](architecture/inflation-linked-bonds.md) — Native ORE `<LegType>CPI</LegType>`, zero-auth BLS CPI-U & Eurostat HICP ex-Tobacco feeds, exact 31 CFR § 356 3M-lag Daily Index Ratio, Real Yield, Inflation-Adjusted Settlement Cash, live Breakeven Inflation (`BEI`), and TIPS auto-sync.
- [Convertible Bonds (Parity, Bond Floor & TF Greeks)](architecture/convertible-bonds.md) — Native ORE `<ConvertibleBondReferenceData>`, ref-counted IBKR TWS live underlying equity stream, Tsiveriotis-Fernandes binomial valuation, zero-noise Pelsser-Vorst Greeks (`Delta`, `Gamma`, `Vega`, `Implied Vol`), and 130% soft-call triggers.
- [Dual-Currency / FX-Linked Eurobonds](architecture/dual-currency-fx-linked-bonds.md) — Native ORE `<LegData><Indexings>`, live BCB PTAX & ECB Daily FX Reference feeds, USD settlement proceeds, and FX Breakeven Depreciation vs. live UST curve.
- [Pass-Through ABS & Dynamic-Prepayment MBS](architecture/pass-through-abs-mbs.md) — Trustee Pool Factor store (`POST /v1/pools/factor`), SIFMA `PSA`/`CPR`/`SMM` monthly mortgage waterfall, payment delay, WAL/Duration contraction, and matched-WAL `I-Spread`.
- [Credit Spreads, Sovereign Curves & Key-Rate Durations *(Phase 6.1)*](architecture/credit-spreads-and-curves.md) — Free USD Treasury (`1M–30Y`) & EUR ECB AAA (`YC`) curves, exact par-to-zero bootstrapping, live & historical `G-Spread`/`T-Spread`/`Z-Spread`, 1Y Spread `Z-Score`, and additive `KRD` buckets.
- [Relative-Value Pairs, Horizon Total Return & Portfolio Analytics *(Phases 6.2–6.6 Complete)*](architecture/relative-value-horizon-and-portfolio.md) — Original-Face DV01-neutral Pair Switches (`FIHG`), 4-way Horizon Total-Return decomposition (`TRA`), local-only Portfolio Risk & Cashflow Ladder (`PORT`), Screener signals/alerts, and External Dealer CSV EOD importer.

## Guides *(Operational Playbooks)*
- [Complex Bonds User Guide](guides/complex-bonds-user-guide.md) — Plain-English trader handbook covering all 11 bond structures (TIPS, Convertibles, CMT Resets, Dual-Currency FX, MBS/ABS, FRNs, F2F, PIK, Callables, Perpetuals, T-Bills) with presets, watch-outs & YAS workflows.
- [Credit Spreads, Relative Value & Portfolio Guide *(Phase 6 Handbook)*](guides/spreads-rv-and-portfolio-guide.md) — Plain-English user guide & in-terminal help text covering G/Z/T-Spreads, historical spread Z-Scores, KRDs, RV Pair Switches, Horizon Carry + Roll-Down, and Portfolio `$DV01`.
- [IBKR Bond Market Data Notes](guides/ibkr-market-data.md) — Why `Last`, `Bid`/`Ask`, `Prev Close`, and historical `TRADES` vs. `MIDPOINT` behave differently across TRACE vs. OTC Eurobonds.

## Reference *(Contracts & Schemas)*
- [API Reference](reference/api-reference.md) — Complete REST (`/v1/*`) and WebSocket (`/v1/stream/analytics`) endpoints, Remote XML Service bridge, request/response schemas, and live tick fields.

## Architecture Decision Records (ADRs) *(Why We Chose X)*
- [ADR 0001 — Standard ORE XML/XSD & Curve-Free QuantLib Parsing](decisions/0001-ore-xml-standard.md)
- [ADR 0002 — Read-Only IBKR TWS Socket & Local SQLite Cache](decisions/0002-tws-readonly-and-sqlite-cache.md)
- [ADR 0003 — FRN Benchmark Fixing Store, Discount Margin & IBKR Futures Curves](decisions/0003-frn-fixings-and-discount-margin.md)
- [ADR 0004 — Free Official Sovereign Yield Curves & Client-Side Portfolio Analytics](decisions/0004-free-sovereign-curves-and-spread-engine.md)

## Roadmap
- [Roadmap & Milestones](roadmap/plan.md) — Current system snapshot (**582** starter validated bonds + live US Treasury sync + optional Remote XML Service), completed Phases 1–3, 5 (all 11 structures), and 6 (full institutional analytics suite), and upcoming Phase 4 release polish.

---

## Documentation Policy
- **Docs-as-Code:** Update the relevant file in `docs/` (and add an ADR in `docs/decisions/` for major architectural choices) on the same feature branch before merging into `main`.
- **Public-Repo Ready:** Use relative links (`../../src/...`), `kebab-case.md` filenames inside `docs/`, and never include local filesystem paths, account numbers, or secrets.

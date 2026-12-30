# System Overview & Architecture

## Core Thesis

Institutional fixed-income analytics platforms (such as Bloomberg `YAS` or fixed-income monitors) are fundamentally the composition of **three independent pillars**:

1. **Market Prices** — live quotes (`Bid`, `Ask`, `Last`) and historical daily bars → supplied by **Interactive Brokers (IBKR TWS)**.
2. **Bond Cashflow Metadata** — contractual coupon schedules, step-ups, amortizations, floating indices, and conventions → stored as one-bond-per-file **ORE XML/XSD** (`bond-data/bonds/`).
3. **Fixed Income Analytics Engine** — curve-free yield/DM root-finding, accruals, durations, convexity, and risk → computed by **QuantLib** (bundled natively via `open-source-risk-engine`).

Keeping those three pillars strictly decoupled makes every layer inspectable, testable offline, and swappable independently.

---

## High-Level Data Flow

```mermaid
flowchart LR
    subgraph Metadata["1. Bond Metadata (ORE XML/XSD)"]
        XML["bond-data/bonds/*.xml + data/treasuries/*.xml<br/>578+ Fixed, Callable, Perp, Zero/T-Bill, F2F, PIK, ILB, CB, FX, MBS/ABS & FRN"]
        XSD["bond-data/schema/ore/input.xsd"]
        XML --> XSD
    end

    subgraph Prices["2. Market Prices & Rates"]
        TWS["IBKR TWS (Read-Only Socket)<br/>Live Bond & Equity Ticks, EOD Sweep,<br/>1Y History & Rate Futures"]
        CB["Official Central-Bank / Statistical APIs<br/>NY Fed SOFR · ECB/Bundesbank EURIBOR & FX<br/>UST CMT/T-Bill · BLS CPI-U · Eurostat HICP · BCB PTAX"]
    end

    subgraph Engine["3. Analytics & Cache (FastAPI + QuantLib)"]
        Parser["src/bond_parser.py<br/>ORE/QuantLib Solver<br/>YTM · DM/Z-DM · Dual Durations"]
        Cache["SQLite Cache (gitignored)<br/>data/market_cache.db & fixings.db"]
        API["src/api_server.py<br/>REST + Coalesced WebSocket"]
        Parser --> API
        Cache <--> API
    end

    subgraph UI["Clients & Dashboards"]
        Term["Terminal Monitor (/)<br/>Multi-Tab · Screener · YTM & Curve Charts · Help (?)"]
        Clients["REST / WebSocket API Clients"]
    end

    XSD --> Parser
    TWS --> API
    CB --> Cache
    API --> Term
    API --> Clients
```

---

## Core Modules

| Path | Responsibility |
|---|---|
| [`src/bond_parser.py`](../../src/bond_parser.py) | Validates ORE XML against vendored `input.xsd` (Layer 1) + financial invariants (Layer 2); compiles `ORE.Bond` / `ORE.ZeroCouponBond` objects for Fixed, Step-Up, Amortizing, Callable/Puttable, Perpetual/AT1, CMT/CMS Reset, Inflation-Linked (`CPI`: TIPS & Bund€i), Convertible (`ConvertibleBondReferenceData`), Zero-Coupon/T-Bill, Fixed-to-Floating Multi-Leg, PIK/PIK-Toggle, and Floating-Rate bonds; computes YTM, Real Yield & Breakeven Inflation (`BEI`), Daily Index Ratio, Convertible Parity / Bond Floor / Tsiveriotis-Fernandes Greeks & Implied Vol, YTW/YTC/YTP, Current Yield / Y-Perp, Reset Coupon & Extension Yield / Call Economics, Bank Discount Rate / 31 CFR § 356 BEY, Discount Margin / Z-DM, PIK elections, accruals, durations, convexity, DV01/CS01, and WAL. |
| [`src/fixing_store.py`](../../src/fixing_store.py) | Thread-safe SQLite store (`data/fixings.db`) for daily benchmark fixings (`USD-SOFR`, `EUR-EURIBOR-3M/6M`, `EUR-ESTR`, `USD-TBILL-13W`, `GBP-SONIA`, `USD-CMT-1Y..30Y`, `EUR-CMS-5Y/10Y`), monthly CPI index levels (`USCPI` via BLS, `EUHICPXT` via Eurostat `2025=100`), 3M-lag Daily RefCPI interpolation, nominal yield curve interpolation, convertible underlying equity quotes (`equity_quotes`), and optional forward-curve points from IBKR TWS rate futures. |
| [`src/treasury_sync.py`](../../src/treasury_sync.py) | Zero-auth U.S. Treasury Fiscal Data API (`auctions_query`) sync, reopening deduplicator, ORE XML generator (`data/treasuries/`, gitignored) for Bills, Notes, Bonds, FRNs, and TIPS (`<LegType>CPI</LegType>`), On-the-Run (`4W`–`30Y`, `2Y FRN`, `5Y/10Y/30Y TIPS`) manifest builder, and safe grace-period maturity pruner. |
| [`src/market_cache.py`](../../src/market_cache.py) | Thread-safe SQLite store (`data/market_cache.db`) persisting `ISIN -> IBKR conId` mappings (+ 24h negative cache), daily precomputed static invariants, daily OHLC + solved YTM/ModDur bars, 52W High/Low stats, and a `< 2 ms` SQL universe screener. |
| [`src/api_server.py`](../../src/api_server.py) | FastAPI REST + WebSocket server managing incremental XML hot-reload, ref-counted TWS subscriptions (`<= 80` active lines with immediate `cancelMktData`), 150 ms coalesced WebSocket fan-out, paced EOD sweeps & 1Y historical backfills, stateless XML validation oracle, ephemeral remote XML session bridge, and an offline `Mock` feed simulator. |
| [`src/xml_service_client.py`](../../src/xml_service_client.py) | Optional, crash-proof HTTP client for an external Bond XML Service (RAM-only session credentials, HTTPS enforced for non-loopback hosts, clean local-only fallback). |
| [`src/mcp_server.py`](../../src/mcp_server.py) | Thin stdio JSON-RPC MCP server bridging external AI agents/pipelines to `/v1/bonds/validate`, `/v1/analytics/calculate`, `/v1/bonds/{isin}`, and `/v1/health`. |
| [`src/trade_pnl.py`](../../src/trade_pnl.py) | Stateless IBKR Flex Query XML/CSV Fixed-Income FIFO Trade Ledger & P&L engine (CorporateActions, CashTransactions, ORE-inferred coupons/maturities, Dollar-Years RoAIC, XIRR, and PME risk-free alpha). |
| [`src/eod_csv_importer.py`](../../src/eod_csv_importer.py) | External dealer-run CSV/TSV EOD price parser feeding `POST /v1/eod/import-csv` so illiquid off-broker bond quotes solve through QuantLib and persist into local SQLite history. |
| [`static/terminal.html`](../../static/terminal.html) + [`static/terminal.css`](../../static/terminal.css) | Primary multi-tab institutional terminal monitor (`/`): 3 themes (`Navy`, `OLED`, `Light`), compact/normal row density, default `MAIN DESK` + `US TREASURIES` (auto-sync & roll) tabs, collapsible KPI strip with 1D market breadth & average yield move, segmented column presets (`DESK`, `QUOTES`, `YIELD & RISK`, `FRN`, `CALL / YTW`, `PERP / AT1`, `T-BILL / ZERO`, `ILB / TIPS`, `CONV`, `ACCRUAL`, `ALL`), sortable 1D price/yield change pills & diverging bps micro-bars, sticky left column, structure micro-badges (`FRN`, `F2F`, `PIK`, `PERP`, `RST`, `ILB`, `CV`, `FX`, `MBS`/`ABS`, `ZERO`, `AMORT`, `CALL`, `PUT`), inline 52W range bars, Screener modal, Remote XML Service modal (`X`) & inline `CLOUD` / `REQ XML` search bar, External Dealer CSV EOD importer, YAS inspector with live quote + 1D delta strip, CMT Reset, Inflation/BEI, Convertible Spot/Vol/Spread, Dual-Currency FX & MBS/ABS PSA/CPR stress-test overrides, PIK Election toggle, stacked cashflow bar chart, interactive YTM/price charts, tab curve scatter, row context menu, and contextual hover help / `?` Help Center. |
| [`static/help_content.js`](../../static/help_content.js) | Single-source-of-truth help registry powering column header popovers, `FIELDS` manager subtitles, contextual `—` / feed-status hints, and the Help Center modal (Field Dictionary, Calculations, Common IBKR Issues, Shortcuts). |

---

## Performance & Scaling Design (500–5,000+ Bonds)

- **Daily Static Precomputation:** `principal_factor`, `accrued_curr`, `accrued_orig`, `accrued_days`, `wal_years`, and `current_coupon_pct` are calculated **once per trading day** in `BondRepository.refresh_daily_static()`.
- **Lean Live Hot Path (`solve_price_fast`):** Live ticks solve `bid`, `ask`, and `last` individually with per-price memoization, warm-started initial guesses, one single `BondFunctions.bondYield` call + algebraic `InterestRate.equivalentRate` ICMA conversion (verified `<= 2e-10` vs direct root-finding), and zero QuantLib work on size-only ticks.
- **Ref-Counted TWS Subscriptions:** Only the active UI tab's watchlist consumes live TWS streaming lines (hard cap `IBKR_MAX_LIVE_LINES=80`), freeing lines immediately via `cancelMktData` on tab switch or disconnect.
- **QuantLib Thread Safety:** `ORE` 1.8.18 is compiled with `QL_ENABLE_SESSIONS` (thread-local `Settings` and `IndexManager`). All QuantLib calls are serialized under `QL_LOCK`, and FRN fixings are synced per thread key `(thread_id, index_name)`.

---

## Security & Public-Repository Hygiene

1. **Zero secrets in Git:** `.gitignore` excludes `.env`, `.env.*` (except `.env.example`), `.venv/`, `data/*.db*`, `config/local*.yaml`, certificates/keys, logs, and local gateway folders.
2. **Public security metadata only:** Bond XMLs (`bond-data/bonds/`) and [`config/provider_mappings.yaml`](../../config/provider_mappings.yaml) hold strictly public identifiers (ISINs, public IBKR `conId`s) — never account numbers, cookies, or positions.
3. **Read-only loopback TWS access:** `api_server.py` enforces `readonly=True`, `fetchFields=ib_async.StartupFetchNONE`, and loopback-only host binding (`127.0.0.1` / `localhost`) for both FastAPI and TWS.
4. **Ephemeral remote XML sessions & transport safety:** Optional remote XML Service credentials and fetched XMLs exist strictly in process RAM (never persisted to disk or SQLite), clear on session switch/logout/shutdown, and require `https://` for any non-loopback host.

# API Reference (REST & WebSocket)

Base URL (loopback-only by default): `http://127.0.0.1:8000`  
Interactive OpenAPI docs: `http://127.0.0.1:8000/docs`

---

## 1. UI & Health Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/` *(alias `/terminal`)* | Multi-Tab Fixed-Income Terminal Monitor (`static/terminal.html`) |
| `GET` | `/v1/health` | Loaded bond counts, TWS connection & line cap status, SQLite `conId` and EOD cache stats |

---

## 2. Bond Catalog, Cashflows, History & Screener

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/bonds` | Cached daily static catalog for all loaded bonds + latest EOD / 52W High-Low overlay (zero QuantLib calls) |
| `GET` | `/v1/bonds/{isin}` | Full bond summary + complete contractual/projected cashflow schedule (`date`, `notional`, `rate_pct`, `coupon`, `principal`, `total`, `is_past`) + `call_schedule` / `put_schedule` |
| `GET` | `/v1/bonds/{isin}/history` | Daily OHLC + solved YTM, ModDur, `g_spread_bps`, `z_spread_bps`, and `gov_bench_ytm` bars for charts (`?days=365&refresh=false&duration=1%20Y`) |
| `POST` | `/v1/bonds/history/snapshot` | Cross-sectional historical snapshot across a list of ISINs on/near `target_date` (powers historical curve compare scatter, including `g_spread_bps` & `z_spread_bps`) |
| `POST` | `/v1/bonds/reload` | Incremental hot-reload of added/modified XML files in `bond-data/bonds/` and `data/treasuries/` (`?force=false`) |
| `GET` | `/v1/bonds/us-treasuries` | Active On-the-Run U.S. Treasury ISINs & synced manifest (falls back to curated `USGOV` bonds when unsynced/offline) |
| `POST` | `/v1/bonds/sync/us-treasuries` | Sync active U.S. Treasuries from official Fiscal Data API into `data/treasuries/`, prune matured synced bills (`prune_after_days=7`), and hot-reload catalog |
| `POST` | `/v1/bonds/screen` | `< 2 ms` SQL screener filtering by `min/max_ytm`, `min/max_g_spread`, `min/max_z_spread`, `min/max_spread_zscore`, `min/max_ytm_zscore`, `min/max_spread_per_dur`, `min/max_carry_rolldown`, `min/max_mod_dur`, `min/max_wal`, `min/max_coupon`, `min/max_price`, `currencies`, `sub_types`, and `query` |
| `POST` | `/v1/eod/import-csv` | Import external dealer-run CSV/TSV EOD quotes (`isin, date, close[, open, high, low, source]`), solve QuantLib YTM/ModDur/Spreads per bar, and persist into SQLite (`src/eod_csv_importer.py`) |
| `POST` | `/v1/bonds/validate` | Stateless Layer-1 XSD + Layer-2 QuantLib validator for raw ORE XML across all 11 supported structures (in-memory only, zero disk writes, optional `preview_price`/`preview_settle_date`; also exposed via `src/mcp_server.py`) |
| `GET` | `/v1/xml-service/status` | Optional external paid XML Service connection state (`unconfigured` / `connected` / `unreachable` / `unauthorized`) and count of RAM-only `ephemeral_bonds_loaded` (`?probe=true` checks live health) |
| `POST` | `/v1/xml-service/session` | Configure `{ base_url, api_key }` for the external XML Service strictly in process RAM for the active session (never persisted to disk) |
| `DELETE` | `/v1/xml-service/session` | End remote XML Service session: wipe credentials and immediately evict all ephemeral remote bonds from RAM |
| `GET` | `/v1/xml-service/catalog` | Search remote XML Service metadata catalog (`?q=...`); degrades gracefully (`available: false`) when unconfigured, offline, or unauthorized without crashing |
| `POST` | `/v1/xml-service/fetch/{isin}` | Fetch a single bond XML from the external XML Service into **RAM only** (`ephemeral: true`, never written to `bond-data/bonds/` or SQLite; disappears when session ends) |
| `POST` | `/v1/xml-service/request` | Submit an asynchronous missing-ISIN request to the external XML Service (`202 Accepted`; clean `503`/`401` when unconfigured or unauthorized) |
| `GET` | `/v1/xml-service/request/{request_id}` | Check status of a missing-ISIN request submitted to the external XML Service |

---

## 3. One-Off & Historical Analytics

### `POST /v1/analytics/calculate`
Synchronous QuantLib calculation for any Fixed, Step-Up, Amortizing, or Floating-Rate bond at any settlement date.

**Fixed Bond Request:**
```json
{
  "isin": "XS2385150334",
  "date": "2026-12-08",
  "quote": 67.50,
  "quote_type": "clean_price",
  "face_basis": "CurrentFace",
  "initial_guess": 0.10
}
```

**Floating-Rate Bond Request (Price → Discount Margin, or Discount Margin → Price):**
```json
{
  "isin": "US459058KX08",
  "date": "2026-12-22",
  "quote": 99.60,
  "quote_type": "clean_price",
  "index_rate": 0.0418,
  "use_forward_curve": false
}
```
- `quote_type`: `"clean_price"` | `"dirty_price"` | `"yield"` (Street `%`) | `"yield_icma"` (ICMA Effective Annual `%`) | `"discount_margin"` (in bps, FRN forward pricing) | `"discount_rate"` (ACT/360 `%`, T-Bill/zero-coupon forward pricing) | `"bey"` (31 CFR § 356 `%`, T-Bill/zero-coupon forward pricing).
- Optional FRN fields: `index_rate` (decimal override), `fixing_overrides` (`{"YYYY-MM-DD": decimal_rate}`), `use_forward_curve` (`true` for Z-DM over stored forward curve).
- Optional PIK field: `pik_election` (`"contractual"` | `"cash"` | `"pik"`) — dynamically switches PIK-Toggle cashflows from `settle_date` forward (also supported as `?pik_election=` on `GET /v1/bonds/{isin}`).
- Optional CMT/CMS reset field: `cmt_rate` (decimal override, e.g. `0.0425`) to stress-test post-reset coupon & Extension Yield.
- Optional Inflation-Linked (`CPI`) fields: `index_ratio` (e.g. `1.05000`) and `nominal_yield` (decimal override, e.g. `0.0485`) to stress-test settlement cash and Breakeven Inflation (`BEI`).
- Optional Convertible (`ConvertibleBondReferenceData`) fields: `stock_price`, `equity_vol` (decimal, e.g. `0.42`), `credit_spread_bps` (e.g. `200`), and `div_yield` (decimal).
- Optional Dual-Currency (`Indexings`) fields: `fx_spot` (local per 1 settle USD) and `fx_depreciation_pct` (assumed annual local depreciation `%`).
- Optional Pass-Through ABS/MBS fields: `psa_speed` (e.g. `150`), `cpr_pct` (flat annual `%`), and `pool_factor` in `(0, 1]`.
- Optional Phase 6.1 Key-Rate Duration flag: `include_krd` (`true` computes 9-bucket Ho triangular `krds` across `0.5Y–30Y`, `krd_sum`, and parallel `eff_dur_zero`).
- **Credit Spread & KRD outputs (Phase 6.1):** `gov_bench_ytm_pct`, `g_spread_bps` (`g_spread`), `t_spread_bps` (`t_spread`), `t_benchmark` (nearest OTR e.g. `"UST 5Y"`, `"EUR AAA 7Y"`), `z_spread_bps` (`z_spread`), `z_spread_cont_dec`, `g_spread_worst_bps` (`g_spread_worst`), `z_spread_worst_bps` (`z_spread_worst`), `spread_curve_date`, plus `krds`, `krd_sum`, and `eff_dur_zero` when `include_krd=true`.
- **Pass-Through ABS/MBS outputs:** `is_pass_through`, `pass_through_kind`, `prepay_model`, `pool_factor`, `psa_speed`, `cpr_pct`, `smm_pct`, `wac_pct`, `wam_months`, `wala_months`, `delay_days`, `wal_years`, `i_spread_bps`, and `ust_wal_ref_pct`.
- **Dual-Currency / FX-Linked outputs:** `is_fx_linked`, `fx_index`, `fx_pair`, `denomination_currency`, `settlement_currency`, `fx_spot`, `fx_source`, `usd_yield_pct`, `usd_ref_yield_pct`, `fx_breakeven_dep_pct`, `fx_breakeven_rate`, and `settle_dirty_per_1k_local`.
- **Inflation-Linked (`TIPS` / `Bund€i`) outputs:** `is_inflation_linked`, `cpi_index_name`, `base_cpi`, `ref_cpi`, `index_ratio`, `cpi_source`, `deflation_floor_pct`, `deflation_floor_active`, `real_coupon_pct`, `accrued_real`, `infl_adj_clean`, `infl_adj_accrued`, `infl_adj_dirty`, `real_yield_street_pct`, `real_yield_icma_pct`, `nominal_ref_yield_pct`, `breakeven_infl_pct`, `fisher_breakeven_pct`, `real_dv01_per_100`, and `infl_adj_dv01_per_100`.
- **Convertible Bond outputs:** `is_convertible`, `underlying_symbol`, `stock_price`, `conversion_ratio_per_100`, `conversion_ratio_per_1000`, `conversion_price`, `parity`, `conv_premium_pct`, `bond_floor`, `inv_premium_pct`, `cb_fair_value`, `cb_rich_cheap_pts`, `cb_delta`, `shares_delta_per_1000`, `cb_gamma`, `cb_vega`, `cb_implied_vol_pct`, `cb_profile`, `soft_call_date`, `soft_call_trigger_px`, and `soft_call_active`.
- **Fixed-to-Floating, PIK & CMT Reset outputs:** `is_fixed_to_floating`, `flip_date`, `in_floating_period`, `is_pik`, `is_pik_toggle`, `pik_election`, `pik_cash_rate_pct`, `pik_rate_pct`, `pik_stepup_bps`, `final_accreted_factor`, `is_cmt_reset`, `cmt_index_name`, `cmt_rate_pct`, `first_reset_date`, `reset_spread_bps`, `reset_coupon_pct`, `reset_coupon_delta_bps`, `extension_yield_street_pct`, `extension_yield_icma_pct`, `extension_pickup_bps`, `mod_dur_extension`, and `call_economics`.
- **Callable / Puttable & Perpetual outputs:** `is_callable`, `is_puttable`, `is_perpetual`, `current_yield_pct` (`current_yield`), `ytw_street_pct` (`ytw_street`), `ytw_icma_pct` (`ytw_icma`), `workout_type` (`"Maturity"` | `"Perpetuity"` | `"Call"`), `workout_date`, `workout_price`, `ytc_street_pct` / `ytc_icma_pct`, `ytp_street_pct` / `ytp_icma_pct`, `mod_dur_worst`, `dv01_worst`, and the full `option_yields` breakdown table.
- **Zero-Coupon & T-Bill outputs:** `is_zero_coupon`, `days_to_maturity` (`days_to_mat`), `discount_rate_pct` (`disc_rate`), `money_market_yield_pct` (`mm_yield`), and `bey_pct` (`bey`). Live WebSocket ticks also stream `current_yield_pct`, `bid_disc_rate`/`ask_disc_rate`, `bid_bey`/`ask_bey`, and `days_to_maturity`.

### `POST /v1/analytics/historical`
Fetches a historical daily bar on/before `date` from IBKR TWS (`AUTO` order: `MIDPOINT -> BID -> ASK -> TRADES`) and computes full QuantLib analytics on the resolved settlement date.

### `POST /v1/analytics/pair` *(Phase 6.2 — RV Pair / Switch Analyzer)*
Evaluates switching from **Sell Leg A (`sell_isin`)** into **Buy Leg B (`buy_isin`)** with amortizer-safe Original-Face hedge ratios (`DV01_orig = DV01_curr × Factor`), executable `Bid`/`Ask` (or `mid`/`eod`/manual) cash flows, and aligned historical pair spread series (`M_B − M_A`) with `±1σ / ±2σ` bands and Z-Score:
- Request fields: `sell_isin`, `buy_isin`, `face_a` (default `100000`), `sizing_mode` (`"dv01_neutral"` | `"cs01_neutral"` | `"cash_neutral"` | `"equal_face"`), `quote_mode` (`"executable"` | `"mid"` | `"eod"`), optional `sell_price` / `buy_price` / `settle_date`, `metric` (`"ytm_icma"` | `"ytm_street"` | `"g_spread"` | `"z_spread"` | `"price"`), `days` (default `365`), `max_align_gap_days` (default `2`).
- Response fields: `sell`, `buy`, `sizing` (all 4 hedge ratios + `face_b`), `cash_and_risk` (`sell_proceeds`, `buy_cost`, `net_cash`, `$DV01`, `$CS01`, annual coupon delta), `pickup` (ICMA/Street YTM, YTW, G-Spread, Z-Spread, ModDur, WAL, price), `warnings`, and `history` (`series` + `stats`).

### `POST /v1/analytics/horizon` *(Phase 6.3 — Horizon & Scenario Total-Return `TRA`)*
Computes exact **Original-Face 4-way Total-Return attribution** (`Carry + Pull-to-Par`, `Reinvestment Income`, `Curve Roll-Down`, and `Yield/Spread Shock`) across a holding horizon (`3M / 6M / 12M / 24M` or custom `horizon_date`) plus Brent-solved **Breakeven Yield/Spread Widening (`bps`)**:
- Request fields: `isin`, optional `quote` (Clean Current Face, auto-resolved if omitted), `settle_date`, `horizon_months` (default `12`), optional `horizon_date`, `reinv_rate_pct` (defaults to live `USD-SOFR` / `EUR-ESTR`), `include_rolldown` (default `true`), `shocks_bps` (default `[-100, -50, -25, 0, +25, +50, +100]`), `pik_election`.
- Response fields: `initial`, `horizon_state` (interim coupons/principal, reinvestment income, `rolldown_bps`, factor/WAL progression), `matured_before_horizon`, `breakeven_widening_bps`, `identity_max_residual` (`< 1e-12`), `base_scenario`, `scenarios`, and `interim_flows`.

### `POST /v1/portfolio/analyze` *(Phase 6.4 — Local Portfolio Risk & Cashflow Ladder `PORT`)*
Stateless client-supplied portfolio risk engine (strict read-only TWS isolation — holdings live solely in browser `localStorage` and are never read from IBKR):
- Request fields: `positions` (`[{ isin, face_amount, quote?, avg_cost?, settle_date? }]`), `base_currency` (`"USD"` | `"EUR"`), `quote_mode` (`"mid"` | `"bid"` | `"eod"`), `include_krd` (`true`).
- Response fields: `summary` (Total MV, Clean MV, Accrued, Unrealized Clean P&L, Total `$DV01` / `$CS01`, MV-weighted `mod_dur` / `wal_years` / `convexity`, DV01-weighted & MV-weighted YTM/G-Spread/Z-Spread, Next-12M cash inflows), `krds` & `krd_dollars` (`0.5Y–30Y`), `allocations` (`currency`, `issuer`, `sub_type`), `cashflow_ladder` (`monthly` 24M & `annual` full), `positions`, and `skipped`.

### `POST /v1/portfolio/trades/analyze` *(PORT — IBKR Flex XML/CSV Fixed-Income FIFO Trade Ledger & P&L)*
Stateless, strictly ephemeral fixed-income trade P&L engine (uploaded files live solely in browser RAM for the active session — never stored in `localStorage`, disk, or server cache, and never read from TWS):
- Request fields: `files` (`[{ filename, content }]`, 1–20 IBKR Flex Query XML or CSV/TSV files — supporting `<Trades>` only, `<Trades>` + `<CorporateActions>`, `<Trades>` + `<CashTransactions>`, or all three combined/separate), `base_currency` (`"USD"` | `"EUR"`), `quote_mode` (`"mid"` | `"bid"` | `"eod"`), `rf_mode` (`"tbill_3m"` | `"matched_tbill"` | `"overnight"`), `from_date` (optional `YYYY-MM-DD` timeframe start), `as_of_date` (`YYYY-MM-DD`, defaults to today; historical dates resolve EOD snapshots from SQLite `bond_eod_bars`).
- Processing: Filters strictly to `AssetClass ∈ {"BOND", "BILL"}`, skips IBKR `<AssetSummary>` / `<SymbolSummary>` / `<Order>` & trade-linked `PURCHASE ACCRUED INT` cash rows, deduplicates overlapping multi-file uploads via Counter union, consolidates `TradeCancel` + Rebook triplets without losing commissions, resolves IBKR `<CorporateActions>` (`TM` T-Bill maturities, `BM` early calls/maturities, 2-step `TO → contra ISIN → BM` cash tenders, and unpaid `PAST_MATURITY` default warnings inside statement windows), applies actual `<CashTransactions>` (`Bond Interest Received`, `Partial Principal Payment`, bond `Withholding Tax`, contra-ISIN tender coupon re-homing, suppressing ORE-inferred coupons inside cash windows so missed coupons = `$0`), falls back seamlessly to ORE XML / QuantLib (`ORE`), `TBILL_PARSED`, and `EST_DESC` schedules outside broker windows, runs strict FIFO lot matching, and computes additive Dollar-Years RoAIC annualized returns (`ann_return_pct`, `contrib_ann_pct`), exact `xirr_pct`, and currency-matched Kaplan-Schoar / Direct Alpha PME risk-free excess returns (`rf_pnl`, `rf_ann_return_pct`, `excess_pnl`, `excess_ann_pct`).
- Response fields: `parse_summary` (including `corporate_actions_parsed`, `ca_tenders_resolved`, `ca_early_calls`, `ca_maturities`, `cash_transactions_parsed`, `cash_coupons_resolved`, `cash_amorts_resolved`, `cash_contra_rehomed`), `rf_mode`, `rf_benchmarks`, `grand_total`, `accounts`, `securities`, `securities_combined` (cross-account ISIN rollup), `trades` (executions + `CA_TENDER`/`CA_CALL`/`CA_MATURITY`/`CA_DEFAULT` + inferred maturities), `closed_lots`, `open_lots`, `coupon_payments` (`IBKR_CASH` + `ORE`/`EST_DESC`), `corporate_actions`, `corporate_action_warnings`, `unmatched_sells`, and `missing_xml_isins`.

### `POST /v1/portfolio/trades/evolution` *(PORT — Daily Trade & Group P&L, Risk-Free & Price Evolution)*
Computes daily cumulative P&L (`total_pnl_base`, `realized_pnl_base`, `unrealized_pnl_base`, `price_pnl_base`, `carry_pnl_base`, `fees_pnl_base`, `rf_pnl_base`, `excess_pnl_base`, `open_mv_base`) honoring `<CorporateActions>` and `<CashTransactions>` windows, and — when filtered to a single security — daily cached EOD `clean_price` + `avg_cost` series with `BUY`, `SELL`, `COUPON`, `MATURITY`, `TENDER`, `CALL`, and `DEFAULT` chart markers:
- Request fields: `files`, `base_currency`, `quote_mode`, `rf_mode`, optional `account_id`, `isin`, `asset_class`, `from_date`, `as_of_date`.

---

## 4. Benchmark Fixings, Forward Curves & EOD Background Jobs

| Method | Path | Description |
|---|---|---|
| `GET` | `/v1/curves/sovereign` | Return sovereign Par (`USD` CMT `1M–30Y` or `EUR` ECB AAA `1Y–30Y`) & bootstrapped continuous/semi-annual Zero curves, key slopes (`2s10s_bps`, `5s30s_bps`, `3m10y_bps`, `2s30s_bps`), and optional historical comparison (`?currency=USD&as_of=YYYY-MM-DD&compare=1M`) |
| `POST` | `/v1/curves/sovereign/refresh` | Refresh rolling 2Y `USD` Treasury CMT (`1M–30Y`) & `EUR` ECB AAA (`SR_3M..30Y` + `PY_1Y..30Y`) curves from free official APIs and optionally backfill `g_spread_bps` / `z_spread_bps` onto cached SQLite `bond_eod_bars` (`0` IBKR requests) |
| `GET` | `/v1/rates/fixings` | Latest benchmark fixings, observation counts, sources, stored forward-curve points (`USD-SOFR`, `EUR-EURIBOR-3M/6M`, `EUR-ESTR`, `USD-TBILL-13W`, `GBP-SONIA`, `USD-CMT-1M..30Y`, `EUR-AAA-SPOT/PAR-*`, `EUR-CMS-5Y/10Y`), and monthly CPI index series (`USCPI`, `EUHICPXT`) |
| `POST` | `/v1/rates/fixings/refresh` | Live refresh from free official NY Fed / ECB / Bundesbank / US Treasury / BLS / Eurostat APIs + re-sync static cache |
| `POST` | `/v1/rates/forward-curves/refresh` | Pull front quarterly rate futures strips from connected IBKR TWS (`SR3` CME SOFR, `FEU`/`ER` EURIBOR) into `forward_curve_points` |
| `GET` | `/v1/equities/quotes` | Return cached/live underlying equity spot prices, vols & credit spreads for convertible bonds |
| `POST` | `/v1/equities/quote` | Push/update an underlying equity spot price, vol, or credit spread and live-broadcast refreshed convertible snapshots |
| `GET` | `/v1/fx/fixings` | Return latest official FX settlement fixings (`USD-BRL` via BCB PTAX; `USD-IDR/INR/MXN/ZAR/EUR` via ECB Daily FX XML) |
| `GET` | `/v1/pools/factors` | Return latest stored trustee pool factors & prepayment speeds for ABS/MBS |
| `POST` | `/v1/pools/factor` | Update a trustee pool factor / CPR / PSA / WAC / WAM record and refresh static cache |
| `POST` | `/v1/eod/sweep` | Start paced TWS `snapshot=True` EOD sweep across universe and persist `prev_close` + solved YTM/ModDur to SQLite |
| `POST` | `/v1/eod/backfill` | Start paced 1Y daily history backfill (strictly respects IBKR's 60 req / 10 min sliding window) |
| `GET` | `/v1/eod/status` | Live progress of active EOD sweep / backfill job + SQLite cache stats |
| `POST` | `/v1/eod/cancel` | Cancel any running background EOD or backfill job |
| `POST` | `/v1/eod/import-csv` | *(Phase 6.6)* Import external dealer-run EOD price CSV/TSV (`isin,date,close[,open,high,low,source]` or 2-col `date,close` + `default_isin`), solve QuantLib YTM/ModDur/Spreads per bar, upsert into SQLite, refresh Phase 6.5 signals, and push live WS updates |

---

## 5. Stateless ORE Validation Oracle & Optional Remote XML Service

Allows external services (or the stdio MCP bridge [`src/mcp_server.py`](../../src/mcp_server.py)) to validate candidate ORE XMLs with zero disk writes, and lets users optionally connect to a remote Bond XML Service in **strictly ephemeral RAM-only session mode** (never written to `bond-data/bonds/` or SQLite; wiped on `DELETE /v1/xml-service/session`, session reconfiguration, or server shutdown). Plain `http://` is permitted only for loopback (`127.0.0.1` / `localhost`); non-loopback URLs require `https://`.

| Method | Path | Description |
|---|---|---|
| `POST` | `/v1/bonds/validate` | Stateless Layer-1 XSD + Layer-2 QuantLib oracle (`xml`, optional `filename`, `preview_price`, `preview_settle_date`); zero disk writes |
| `GET` | `/v1/xml-service/status` | Connection state, configured base URL, and currently loaded ephemeral RAM ISINs (`?probe=true` checks remote `/v1/health`) |
| `POST` | `/v1/xml-service/session` | Configure remote XML Service `base_url` + `api_key` in RAM, evicting any previously loaded ephemeral session bonds, and probe health |
| `DELETE` | `/v1/xml-service/session` | Sign out: wipe in-memory credentials and evict all ephemeral remote bonds from RAM and live snapshot caches |
| `GET` | `/v1/xml-service/catalog` | Search remote XML catalog (`?q=...&limit=50`); degrades cleanly with `available: false` when unconfigured, offline, or unauthorized |
| `POST` | `/v1/xml-service/fetch/{isin}` | Fetch a single remote bond's ORE XML into RAM (deduplicated via per-ISIN fetch lock to avoid quota double-spend) |
| `POST` | `/v1/xml-service/request` | Submit an async missing-ISIN onboarding request (`202 Accepted`) to the remote XML Service |
| `GET` | `/v1/xml-service/request/{request_id}` | Poll status of a previously submitted missing-ISIN request |

When connected to a remote XML Service, `GET /v1/bonds/{isin}`, `GET /v1/bonds/{isin}/history`, `POST /v1/analytics/calculate`, `/historical`, `/pair`, `/horizon`, `POST /v1/portfolio/analyze`, and `WS /v1/stream/analytics` seamlessly auto-resolve missing ISINs into RAM on demand.

---

## 6. Live WebSocket Stream (`WS /v1/stream/analytics`)

1. Client connects and receives an initial `status` message (`feed_status`, `mode`, `tws_lines_used`, `tws_lines_cap`).
2. Client sends subscription command:
   ```json
   { "action": "subscribe", "isins": ["XS2385150334", "US459058KX08", "XS2804483381"] }
   ```
3. Server immediately sends cached EOD/static snapshots, subscribes active ISINs on TWS (ref-counted across clients, auto-cancelling unused lines), and pushes 150 ms coalesced `analytics_update` frames (including live `bid_g_spread`, `ask_g_spread`, `last_g_spread`, `bid_z_spread`, `ask_z_spread`, `t_spread_bps`, `t_benchmark`, `g_spread_worst`, `z_spread_worst`, `prev_close_g_spread`, `prev_close_z_spread`, `high_52w_g_spread`, `low_52w_g_spread`, and `spread_zscore_1y` for fixed-rate USD/EUR bonds):
   ```json
   {
     "type": "analytics_update",
     "isin": "US459058KX08",
     "fields": {
       "description": "IBRD SOFR+46 10/04/2030 GOVT",
       "leg_type": "Floating",
       "index_name": "USD-SOFR",
       "index_rate": 4.18,
       "quoted_margin_bps": 46.0,
       "bid": 99.625,
       "ask": 99.780,
       "bid_dm": 56.8,
       "ask_dm": 52.3,
       "bid_ytm_icma": 4.83,
       "bid_ytw_icma": 4.83,
       "workout_type": "Maturity",
       "workout_date": "2030-10-04",
       "mod_dur_worst": 3.45,
       "spread_dur": 3.45,
       "rate_dur": -0.02,
       "accrued_curr": 1.12,
       "updated_at": "11:42:15"
     }
   }
   ```

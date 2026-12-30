# Relative-Value Pairs, Horizon Total Return & Portfolio Analytics — Architecture & Math Spec

**Status:** Complete — Phases 6.2–6.6 Implemented  
**Scope:** Pair / Switch Trade Analyzer (`FIHG`), Horizon Scenario Total-Return (`TRA`), Local Tab Portfolio Risk & Cashflow Ladder (`PORT`), Screener Signals & Alerts, and External Dealer CSV EOD Importer (`src/eod_csv_importer.py`).

---

## 1. Phase 6.2 — Relative-Value Pair / Switch Analyzer (`FIHG`)

Credit and EM desks routinely evaluate switching from **Bond A (Sell)** into **Bond B (Buy)** (e.g., `YPFDAR 2034` vs `YPFDAR 2031`, `BUEPRO 6.625` vs `BUEPRO 5.25`, `GD35` vs `GD30`). Every calculation below works on **zero new market feeds**, reusing live quotes + cached 1Y `bond_eod_bars`.

### 1.1 Exact Trade Metrics & Amortizing-Safe DV01 Hedge Ratio

**CRITICAL Amortizing Bond Trap:**  
Our `dv01_per_100_curr` is expressed per **100 Current Face**, whereas bond positions and settlement tickets are sized in **Original Face** ($\text{Face}_A$, $\text{Face}_B$). Always convert to **Original-Face DV01** before computing hedge ratios:

$$\text{DV01}_{\text{orig}, i} = \text{DV01}_{\text{curr}, i} \times \text{Factor}_i$$

Given Sell Face $\text{Face}_A$ (default `100,000` USD/EUR):

1. **DV01-Neutral Buy Face (Rate-Neutral Switch):**
   $$\text{Face}_B^{(\text{DV01-neutral})} = \text{Face}_A \times \frac{\text{DV01}_{\text{orig}, A}}{\text{DV01}_{\text{orig}, B}}$$
   *(For FRNs, also compute CS01-neutral ratio using $\text{CS01}_{\text{orig}} = \text{CS01}_{\text{curr}} \times \text{Factor}$.)*
2. **Cash-Neutral Buy Face (Zero Net Cash Outlay):**
   $$\text{Face}_B^{(\text{cash-neutral})} = \text{Face}_A \times \frac{\text{Dirty}_{\text{orig}, A}}{\text{Dirty}_{\text{orig}, B}}$$
3. **Net Cash Proceeds / Outlay (at chosen $\text{Face}_B$):**
   $$\text{Net Cash} = \text{Face}_A \cdot \frac{\text{Dirty}_{\text{orig}, A}}{100} - \text{Face}_B \cdot \frac{\text{Dirty}_{\text{orig}, B}}{100}$$
   *(Positive = cash freed; Negative = additional cash required. Uses `Bid` on Sell leg A and `Ask` on Buy leg B in `Executable` mode, or `Mid/Prev` in `Indicative` mode!)*
4. **Pickup Metrics:**
   - **Yield Pickup (bps):** $(y_B - y_A) \times 100$ *(both ICMA and Street)*
   - **Spread Pickup (bps):** $\text{G-Spread}_B - \text{G-Spread}_A$ and $\text{Z-Spread}_B - \text{Z-Spread}_A$
   - **Duration / WAL Extension:** $\text{ModDur}_B - \text{ModDur}_A$, $\text{WAL}_B - \text{WAL}_A$
   - **Price Difference:** $P_{\text{clean}, B} - P_{\text{clean}, A}$

### 1.2 Historical Pair Spread & Statistical Bands
Given daily cached bars for Bond A and Bond B on intersecting trading dates $t \in \mathcal{T}_A \cap \mathcal{T}_B$ (or forward-filled within $\le 2$ business days):

$$D_t = M_B(t) - M_A(t), \quad M \in \{\text{YTM}_{\text{ICMA}}, \text{YTM}_{\text{Street}}, \text{G-Spread}, \text{Z-Spread}, \text{Clean Price}\}$$

Compute rolling / window statistics over the selected range (`1M / 3M / 6M / 1Y / ALL`):
- Mean $\mu_D = \frac{1}{N} \sum D_t$, Sample StdDev $\sigma_D = \sqrt{\frac{1}{N-1}\sum (D_t - \mu_D)^2}$
- Bands: $\mu_D \pm 1\sigma_D$, $\mu_D \pm 2\sigma_D$, Min/Max, Percentile rank, and current **Pair Z-Score** $Z_D = (D_{\text{now}} - \mu_D)/\sigma_D$.

### 1.3 API & UI
- `POST /v1/analytics/pair`: Accepts `{ sell_isin, buy_isin, face_a, sizing_mode: "dv01_neutral"|"cash_neutral"|"equal_face", quote_mode: "executable"|"mid"|"eod", metric: "ytm_icma"|"g_spread"|"z_spread"|"price", days: 365 }` and returns switch economics + aligned historical series + stats.
- Terminal UI: **Pair / RV Switch Modal** (accessible from top toolbar, row context menu *"Compare in RV Switch..."*, or shortcut `P`) with interactive SVG spread chart + `±1σ / ±2σ` shaded bands.

---

## 2. Phase 6.3 — Horizon & Scenario Total-Return Analysis (`TRA`)

Static YTM assumes you hold the bond to maturity and reinvest every coupon at YTM. Institutional desks evaluate **Total Return over a finite holding horizon $t_H$** (e.g., 3M, 6M, 12M, 24M) across yield or spread shocks.

### 2.1 Exact Original-Face Accounting Identity (Amortizer-Safe!)

**CRITICAL Convention:** Because amortizing bonds return principal between $t_0$ and $t_H$ (reducing $\text{Factor}(t_0) \to \text{Factor}(t_H)$), **every valuation MUST be evaluated in Original-Face cash units (`dirty_price_orig`)** so returned principal is neither double-counted nor dropped!

Let:
- $V_0 = P_{\text{dirty, orig}}(t_0, y_0)$ = initial cash outlay per 100 original face on settlement date $t_0$.
- $\mathcal{C} = \{ (d_i, CF_i) : t_0 < d_i \le t_H \}$ = **all** contractual cashflows strictly after $t_0$ and on/before $t_H$ (coupons **plus** scheduled principal amortizations).
- $r_{\text{reinv}}$ = annualized reinvestment rate (default: latest `USD-SOFR` or `EUR-ESTR` from `FixingStore`, user-overrideable).
- Cash received & reinvestment income compounded to horizon $t_H$ (on `ACT/365`):
  $$C_{\text{cash}} = \sum_{i \in \mathcal{C}} CF_i, \qquad C_{\text{reinv}} = \sum_{i \in \mathcal{C}} CF_i \left[\left(1 + \frac{r_{\text{reinv}}}{2}\right)^{2 \cdot \Delta t_i} - 1\right], \qquad \Delta t_i = \frac{d_H - d_i}{365}$$

Let the yield at horizon $t_H$ be composed into:
- Constant starting yield $y_0$,
- **Curve Roll-Down** $\Delta y_{\text{roll}} = y_{\text{gov, par}}(\text{WAL}(t_H)) - y_{\text{gov, par}}(\text{WAL}(t_0))$ *(holding credit spread constant as the bond ages down an unchanged sovereign curve; `0` if flat/disabled)*,
- **User Scenario Shock** $\Delta y_{\text{shock}}$ (parallel yield or credit-spread shift, e.g. `-100, -50, -25, 0, +25, +50, +100 bps`).

Evaluating QuantLib `price_from_yield(parsed, t_H, y)['dirty_price_orig']` at three points gives an **exact, zero-residual 4-way P&L attribution**:

1. **Carry + Pull-to-Par (Constant-Yield Roll):**
   $$\Delta V_{\text{carry}} = \left( P_{\text{dirty, orig}}(t_H, y_0) + C_{\text{cash}} \right) - V_0$$
2. **Reinvestment Income:**
   $$\Delta V_{\text{reinv}} = C_{\text{reinv}}$$
3. **Curve Roll-Down P&L:**
   $$\Delta V_{\text{roll}} = P_{\text{dirty, orig}}(t_H, y_0 + \Delta y_{\text{roll}}) - P_{\text{dirty, orig}}(t_H, y_0)$$
4. **Yield / Spread Shock P&L:**
   $$\Delta V_{\text{shock}} = P_{\text{dirty, orig}}(t_H, y_0 + \Delta y_{\text{roll}} + \Delta y_{\text{shock}}) - P_{\text{dirty, orig}}(t_H, y_0 + \Delta y_{\text{roll}})$$

**Exact Identity (Verified to `7.11e-15` in QuantLib on Amortizing `XS2385150334`):**

$$\Delta V_{\text{total}} = \Delta V_{\text{carry}} + \Delta V_{\text{reinv}} + \Delta V_{\text{roll}} + \Delta V_{\text{shock}} \equiv \left( P_{\text{dirty, orig}}(t_H, y_{\text{final}}) + C_{\text{cash}} + C_{\text{reinv}} \right) - V_0$$

- **Unannualized Horizon Return:** $R_H = \frac{\Delta V_{\text{total}}}{V_0}$
- **Annualized Horizon Return (when $t_H - t_0 \ne 1\text{Y}$):** $R_{\text{ann}} = (1 + R_H)^{365 / (t_H - t_0)} - 1$
- **Breakeven Yield/Spread Widening ($\Delta y_{\text{BE}}$):** Solved via `_brentq` where $\Delta V_{\text{total}}(\Delta y_{\text{shock}}) = 0$ — answers *"how many bps can yields widen over the next 12 months before I lose money?"*
- **Matured-before-horizon safeguard:** If $t_H \ge T_{\text{maturity}}$, all remaining cashflows including final redemption are collected into $C_{\text{cash}} + C_{\text{reinv}}$ and $P_{\text{dirty, orig}}(t_H) = 0$ cleanly!

### 2.2 API & UI
- `POST /v1/analytics/horizon`: Accepts `{ isin, quote, settle_date, horizon_months: 12, reinv_rate, include_rolldown: true, shocks_bps: [-100, -50, -25, 0, 25, 50, 100] }`.
- UI: Add a **`HORIZON` (TRA)** tab inside the Bond Inspector (right next to `YAS`, `CHART`, `HIST`, `CASHFLOWS`) showing the scenario return table, stacked attribution bars, and **Breakeven Widening (`+X bps`)** badge.

---

## 3. Phase 6.4 — Local Tab Portfolio Risk & Cashflow Ladder (`PORT`)

Turns any watchlist tab into an optional **Position & Risk Monitor** while preserving strict public-repo security: holdings (`face_amount`, optional `avg_cost`) live **only in browser `localStorage`** (with JSON/CSV import-export) and **never** touch IBKR TWS (`readonly=True`, `StartupFetchNONE`).

### 3.1 Exact Portfolio Aggregation Math

For each holding $i$ with Original Face $F_i$ (in bond currency, converted via `FixingStore` FX spot if multi-currency):

1. **Position Market Value (Dirty Cash Value):**
   $$\text{MV}_i = F_i \cdot \frac{\text{Dirty}_{\text{orig}, i}}{100}, \qquad \text{MV}_{\text{total}} = \sum_i \text{MV}_i, \qquad w_i^{\text{MV}} = \frac{\text{MV}_i}{\text{MV}_{\text{total}}}$$
2. **Position Unrealized P&L (when `avg_cost` provided as clean Current Face price):**
   $$\text{Clean P\&L}_i = F_i \cdot \text{Factor}_i \cdot \frac{P_{\text{clean}, i} - P_{\text{cost}, i}}{100}$$
3. **Exact Dollar Risk (`$DV01` & `$CS01`):**
   $$\$ \text{DV01}_i = F_i \cdot \frac{\text{DV01}_{\text{orig}, i}}{100}, \qquad \$ \text{DV01}_{\text{port}} = \sum_i \$ \text{DV01}_i$$
   $$\$ \text{CS01}_i = F_i \cdot \frac{\text{CS01}_{\text{orig}, i}}{100} \quad (\text{where } \text{CS01}_{\text{orig}} = \text{DV01}_{\text{orig}} \text{ for fixed bonds})$$
4. **Portfolio Modified Duration, WAL & Key-Rate Durations (MV-Weighted — Exact):**
   $$\text{ModDur}_{\text{port}} = \sum_i w_i^{\text{MV}} \cdot \text{ModDur}_i, \qquad \text{KRD}_{k,\text{port}} = \sum_i w_i^{\text{MV}} \cdot \text{KRD}_{k, i}$$
   *(Check: $\text{MV}_{\text{total}} \cdot \text{ModDur}_{\text{port}} \cdot 10^{-4} \equiv \$ \text{DV01}_{\text{port}}$!)*
5. **Portfolio Yield & Credit Spread (Institutional DV01-Weighted vs. MV-Weighted):**
   - **Why DV01-weighting matters:** A portfolio's true internal yield/spread sensitivity weights each bond by its **contribution to total `$DV01`** ($w_i^{\text{DV01}} = \$ \text{DV01}_i / \$ \text{DV01}_{\text{port}}$), NOT purely by market value (a 30Y bond has ~15× the rate impact of a 2Y bond of equal MV!).
   - Display **DV01-weighted YTM / G-Spread / Z-Spread** as primary institutional portfolio yield (with MV-weighted clearly noted in tooltip/detail so users never get confused).
6. **Aggregated Cashflow & Maturity Ladder:**
   - Calls `POST /v1/portfolio/analyze` with `[{ isin, face_amount, quote, avg_cost }]`:
   - Sums all future scheduled `coupon` and `principal` cashflows across all positions, bucketed by **month** (next 24 months) and by **year** (full ladder), rendering a stacked bar chart of upcoming coupons vs. amortizations/maturities.

### 3.2 Fixed-Income Trade Ledger & FIFO P&L Engine (`src/trade_pnl.py` / `POST /v1/portfolio/trades/analyze`)

Extends `PORT` with a **strictly ephemeral, zero-storage** **Trade Ledger & FIFO P&L** tab (uploaded files exist solely in browser RAM for the active session — never persisted to `localStorage`, `sessionStorage`, SQLite, or disk, and wiped on `pagehide`/`beforeunload`) supporting **IBKR Flex Query XML** (`<FlexQueryResponse>` / `<Trade>`) and **CSV / TSV** trade exports across multiple accounts (`ClientAccountID` / `AccountAlias`) and multiple merged files:

1. **IBKR Flex Filtering & Lossless `TradeCancel` Consolidation:**
   - Filters strictly to Fixed Income (`AssetClass ∈ {BOND, BILL}`), ignoring equities/ETFs/options and IBKR summary/order rollup rows (`<AssetSummary>`, `<SymbolSummary>`, `<Order>`, or blank `TransactionType` in CSV).
   - **Multi-File Counter Union:** Merges overlapping files via per-key max multiplicity so re-uploading overlapping date ranges never double-counts trades while preserving legitimate same-second partial fills within one file.
   - **Cancel + Rebook Triplets:** IBKR frequently emits 3-row sub-cent rounding corrections sharing `(accountId, isin, dateTime)` (`ExchTrade +Q` with commission `-C`, `TradeCancel -Q` with commission `0`, `ExchTrade +Q` with corrected proceeds and commission `0`). Summing the group reproduces IBKR's exact net quantity, final proceeds, and preserved commission `-C`, while 2-row full busts neutralize cleanly to `0`.
2. **Terminal-Inferred Coupons, Amortizations & Maturities:**
   - Because IBKR `<Trades>` omits coupon payments and maturity redemptions, contractual cashflows are inferred directly from the terminal's **ORE XML / QuantLib** catalog (`schedule_source = "ORE"`).
   - Pruned/matured T-Bills (`BILL`) infer their exact par-100 maturity redemption from IBKR's description (`B MM/DD/YY`, `TBILL_PARSED`); uncataloged coupon bonds fall back to semi-annual 30/360 estimation (`EST_DESC`) and expose a 1-click `REQ XML` shortcut to the Remote XML Service modal.
   - **Settlement-Date Entitlement Boundary:** Using event priority `0: COUPON/AMORT`, `1: BUY`, `2: SELL`, `3: MATURITY` on settlement dates, a FIFO lot receives a contractual coupon/amortization on date $d$ if and only if $t_{\text{open,settle}} < d \le t_{\text{close,settle}}$.
   - **Inferred Maturity Redemption:** Any remaining open FIFO lot with $T_{\text{mat}} \le t_{\text{as\_of}}$ automatically redeems at par `100.00` (times remaining `current_factor`) on $T_{\text{mat}}$ after collecting any final coupon — **unless** the uploaded IBKR Flex XML includes `<CorporateActions>` covering $T_{\text{mat}}$.
3. **Optional IBKR `<CorporateActions>` & `<CashTransactions>` Lifecycle Support (All Combinations Supported):**
   - Users can upload **Trades only**, **Trades + CorporateActions**, **Trades + CashTransactions**, or **all three** (in one combined Activity Flex XML or as separate XML/CSV files dropped together). Actual broker events automatically override contractual ORE assumptions inside each account's `<FlexStatement fromDate="..." toDate="...">` coverage window while keeping Trades-only uploads 100% backward-compatible:
     - **T-Bill Maturities (`type="TM"`)** & **Bond Maturities / Early Full Calls (`type="BM"`)** settle FIFO lots on `reportDate` at actual `proceeds` (crediting QuantLib stub accrued interest on early calls when `<CashTransactions>` does not cover the call date).
     - **2-Step Cash Tender Offers (`type="TO"` → contra `- TENDER` ISIN → `type="BM"`):** Pairs outgoing `-Q` and incoming `+Q` legs by `(accountId, actionID)` in either row order and re-homes the subsequent `BM` cash payout back onto the original bond ISIN (`close_type = "TENDER"`), capturing exact tender premiums (e.g. `101.00`, `101.75`) with zero orphan contra ISINs.
     - **Default / Unpaid Maturity Guard:** When a bond's maturity date falls inside a `<FlexStatement>` Corporate Actions coverage window and no `BM`/`TM` redemption occurred, automatic par-100 maturity is suppressed (`status = "PAST_MATURITY"`) and flagged in `corporate_action_warnings`.
     - **Actual `<CashTransactions>` Coupons, Amortizations & Taxes (`schedule_source = "IBKR_CASH"`):** Filters strictly to `assetCategory ∈ {BOND, BILL}`, skips trade-linked accrued rows (`tradeID != ""` / `PURCHASE ACCRUED INT` to prevent double-counting with `<Trade accruedInt>`), aggregates same-day split coupon legs (`Bond Interest Received`), parses IBKR amortizing **Partial Principal Payments** (`type="Dividends"`, `dividendType="Partial Principal Payment"`, updating `current_factor`), books bond `Withholding Tax` / `Other Fees` into `fees_pnl`, re-homes contra `- TENDER` coupon payouts back onto the original bond ISIN (suppressing inferred stub accrued on that tender for zero double-counting), and suppresses ORE-inferred coupons inside the account's `<CashTransactions>` window so **missed coupons on defaults automatically equal `$0.00`**.
4. **Exact FIFO Fixed-Income P&L Decomposition:**
   - Note that in IBKR Flex exports, `NetCash = Proceeds + IBCommission + Taxes` **excludes** `AccruedInterest` (signed `< 0` on buys, `> 0` on sells).
   - For every matched closed/matured lot slice (and open lot marked at live/EOD Clean Price + QuantLib `accrued_orig`):
     $$\text{P\&L}_{\text{price}} = \text{Exit Proceeds} + \text{Buy Proceeds} + \text{Amortization Pull-to-Par P\&L}$$
     $$\text{P\&L}_{\text{carry}} = \text{Buy Accrued}_{<0} + \text{Inferred Coupons While Held}_{\ge 0} + \text{Exit / Current Accrued}_{\ge 0}$$
     $$\text{P\&L}_{\text{fees}} = \text{Buy Comm/Tax} + \text{Sell Comm/Tax}$$
     $$\text{P\&L}_{\text{total}} \equiv \text{P\&L}_{\text{price}} + \text{P\&L}_{\text{carry}} + \text{P\&L}_{\text{fees}}$$
   - Sells with no prior buy in the uploaded file(s) are isolated into `unmatched_sells` rather than distorting realized P&L. Open ORE-backed positions for any account can be pushed into **Risk & Cashflow Ladder** with one click.
4. **Additive Annualized Return (RoAIC / Modified Dietz Dollar-Years), `XIRR`, and Currency-Matched PME Risk-Free Excess Return:**
   - **Why Simple Return Fails Across Horizons & Sequential Rolls:** Earning `10%` in `10` days is not comparable to `10%` in `10` years, and rolling `$100k` across four consecutive 3-month T-Bills inflates naive summed buy costs by `4×`. Meanwhile, geometrically compounding sub-year trades (`(1+R)^(365/d)-1`) explodes on short windows and cannot be summed across securities.
   - **Effective Dollar-Years (Capital-Time Employed):** For each FIFO lot $i$ deploying dirty capital $C_i$ over $d_i = \max(1, t_{\text{end},i} - t_{\text{open},i})$ days with interim cashflows $CF_{i,m}$ returned on $t_{i,m}$:
     $$Y_i = \max\!\left(C_i \frac{d_i}{365} - \sum_m CF_{i,m} \frac{t_{\text{end},i} - t_{i,m}}{365},\ 0.15 \cdot C_i \frac{d_i}{365}\right)$$
   - **100% Additive Annualized Return (`Ann %` — RoAIC) & Contributions:**
     $$r_{\text{ann}, \mathcal{S}} = \frac{\sum_{i \in \mathcal{S}} \text{P\&L}_i}{\sum_{i \in \mathcal{S}} Y_i} \equiv \sum_{k \in \mathcal{S}} \underbrace{\frac{\text{P\&L}_k}{Y_{\mathcal{S}}}}_{\text{Contrib}_k}$$
     Complemented by exact dated-cashflow money-weighted **`XIRR %`** on accounts/portfolios with span $\ge 30$ days.
   - **Currency-Matched Risk-Free Excess Return (Kaplan-Schoar / Direct Alpha PME):** Every lot is benchmarked strictly in its **native currency** against official historical rates stored in `FixingStore` (`tbill_3m`: rolling `USD-CMT-3M` / `EUR-AAA-SPOT-3M` / `GBP-SONIA`; `matched_tbill`: entry-date locked `1M/3M/6M/1Y` T-Bill; `overnight`: compounded `USD-SOFR` / `EUR-ESTR` / `GBP-SONIA`):
     $$\text{RF\_P\&L}_i = C_i\bigl(G(t_{\text{open},i}, t_{\text{end},i}) - 1\bigr) - \sum_m CF_{i,m}\bigl(G(t_{i,m}, t_{\text{end},i}) - 1\bigr)$$
     $$\text{Excess\$}_i = \text{P\&L}_i - \text{RF\_P\&L}_i, \qquad \text{Excess\_Ann\%}_{\mathcal{S}} = \frac{\sum_{i \in \mathcal{S}} \text{Excess\$}_i}{\sum_{i \in \mathcal{S}} Y_i} \equiv r_{\text{ann}, \mathcal{S}} - r_{\text{rf}, \mathcal{S}}$$
     Both $\text{Excess\$}$ and $\text{Excess\_Ann\%}$ (via Dollar-Years weights) are **exact and additive** across lots, securities, and accounts, and are plotted daily alongside Actual P&L in `POST /v1/portfolio/trades/evolution`.

---

## 4. Phase 6.5 — Cheap/Rich Signals & Local Watchlist Alerts

1. **Screener Quantitative Signals (`POST /v1/bonds/screen`):**
   - `1Y YTM Z-Score` and `1Y G-Spread Z-Score` (from cached `bond_eod_bars`).
   - `12M Carry + Roll-Down (%)` (precomputed daily alongside static invariants for instant sorting).
   - `Spread per Unit of Duration` (`Z-Spread / ModDur` in bps/yr — classic credit efficiency ratio!).
2. **Local Client-Side Alerts:**
   - Right-click any bond row → **"Set Alert..."** (`Bid >= X`, `Ask <= X`, `Bid YTM >= X%`, `G-Spread >= X bps`).
   - Persisted in `localStorage`, evaluated inside the WebSocket tick handler with a cooldown + visual row highlight + toast/optional Web Notification API ping.

---

## 5. Phase 6.6 — External Dealer CSV EOD Price Importer (`src/eod_csv_importer.py`)

Allows users to ingest off-broker EOD pricing for illiquid securities:
- **`POST /v1/eod/import-csv`:** Accepts pasted or uploaded dealer runs (`isin, date, close[, open, high, low, source]` or 2-column `date, close` with `default_isin`), resolves each ISIN against the local catalog or active ephemeral Remote XML Service, solves QuantLib YTM, ModDur, and Credit Spreads per bar, persists into `bond_eod_bars`, and refreshes 52W/Z-Score screener signals immediately.

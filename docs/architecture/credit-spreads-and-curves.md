# Credit Spreads, Sovereign Yield Curves & Key-Rate Durations — Architecture & Math Spec

**Status:** Implemented (Phase 6.1)  
**Scope:** Free daily & intraday sovereign benchmark curves (`USD` & `EUR`), live & historical **G-Spread**, **T-Spread**, **Z-Spread**, **Spread-to-Worst**, **1Y Spread Z-Score**, **Key-Rate Durations (`KRD`)**, and the **Sovereign Curve Monitor (`CRV`)**.

---

## 1. Core Thesis: Zero-Paid-Data Credit Spreads

A bond's Yield to Maturity mixes two distinct risks: **risk-free interest rates** and **issuer credit spread**. To track pure credit tightening or widening—both live and historically over 1Y+—we pair our existing bond analytics with **100% free, official sovereign yield curves**:

| Currency | Primary Daily Curve Source (Free, Zero API Key) | Tenors & Compounding | Optional Intraday Live Overlay |
|---|---|---|---|
| **USD** | **U.S. Department of the Treasury** Daily Par Yield Curve CSV (`home.treasury.gov`, already partially integrated in `FixingStore.fetch_ust_cmt()`) | `1M`, `3M`, `6M`, `1Y`, `2Y`, `3Y`, `5Y`, `7Y`, `10Y`, `20Y`, `30Y` — published as **semi-annual bond-equivalent par yields** (short end $\le 6\text{M}$ on money-market BEY) | Live TWS quotes on the **7 On-the-Run US Treasuries** (`2Y/3Y/5Y/7Y/10Y/20Y/30Y`, already synced by `src/treasury_sync.py`) |
| **EUR** | **European Central Bank (ECB)** Data Portal `YC` dataset (`data-api.ecb.europa.eu/service/data/YC/...`, AAA-rated Euro Area `G_N_A`, Svensson `SV_C_YM`) | `3M`, `6M`, `1Y`, `2Y`, `3Y`, `5Y`, `7Y`, `10Y`, `20Y`, `30Y` — `SR_*` published as **continuously compounded zero-coupon spot rates**; `PY_*` published as **par yields** | Optional live TWS quotes on German Bund benchmarks (`DE*`) |

### Key Implementation Fixes & Upgrades to `src/fixing_store.py`

1. **Full 2-Year Rolling USD Par Curve (`fetch_ust_cmt`):**
   - Add short-end columns (`"1 Mo" -> "USD-CMT-1M"`, `"3 Mo" -> "USD-CMT-3M"`, `"6 Mo" -> "USD-CMT-6M"`) from the exact same U.S. Treasury CSV.
   - **Remove the early `if any(by_idx.values()): break`** in `fetch_ust_cmt()` so it always fetches **both** `target_year` and `target_year - 1` (2 HTTP requests total), guaranteeing a full rolling 1Y–2Y daily history even in January.
2. **Single-Request Full EUR AAA Curve (`fetch_ecb_yc_curve`):**
   - ECB SDMX REST supports `+`-delimited multi-key batching in one CSV download:
     - Spot rates: `https://data-api.ecb.europa.eu/service/data/YC/B.U2.EUR.4F.G_N_A.SV_C_YM.SR_3M+SR_6M+SR_1Y+SR_2Y+SR_3Y+SR_5Y+SR_7Y+SR_10Y+SR_20Y+SR_30Y?lastNObservations=400&format=csvdata`
     - Par yields: same key with `PY_1Y+PY_2Y+PY_3Y+PY_5Y+PY_7Y+PY_10Y+PY_20Y+PY_30Y`
   - Store under canonical keys `EUR-AAA-SPOT-{TENOR}` and `EUR-AAA-PAR-{TENOR}` in the existing `fixings` table of `data/fixings.db` (zero new SQLite tables required).
3. **Zero Extra IBKR Historical Pacing Burden:**
   - Daily bond closes (`close`, `close_ytm_street`, `close_ytm_icma`) already live in `bond_eod_bars` (`data/market_cache.db`).
   - Historical spread series simply join `bond_eod_bars(bar_date)` against `fixings(bar_date)` (nearest prior business day `<= bar_date` to absorb US/EU holiday mismatches).

---

## 2. Exact Mathematical Definitions & Verified Formulas

All spread outputs are reported in **basis points (`bps`, i.e., $\times 10{,}000$)** alongside decimal internal representations.

### 2.1 G-Spread (Interpolated Government Par Spread)

Measures the bond's Street YTM over the linearly interpolated sovereign par yield at the bond's **Weighted Average Life (`WAL`)** (standard institutional convention for both bullets and amortizers; for bullets, $\text{WAL} = \text{Years to Maturity}$):

$$\text{G-Spread}_{\text{bps}} = \left( y_{\text{street}} - y_{\text{gov, par}}(\text{WAL}) \right) \times 10{,}000$$

where $y_{\text{gov, par}}(T)$ is linearly interpolated between adjacent par pillars $(T_i, r_i)$ and $(T_{i+1}, r_{i+1})$ bracketing $T = \text{WAL}$:

$$y_{\text{gov, par}}(T) = r_i + \frac{T - T_i}{T_{i+1} - T_i} (r_{i+1} - r_i)$$

- **Compounding alignment:** For USD semi-annual bonds, both $y_{\text{street}}$ and U.S. Treasury CMT par yields are **semi-annual bond-equivalent yields** (exact apples-to-apples match). For EUR annual bonds, $y_{\text{street}}$ is annual and compared against ECB AAA annual par yields (converting continuously compounded `PY_*` if needed via $e^{r_c} - 1$).
- **Clamping:** If $T < T_{\min}$ (e.g. `< 1M`), clamp to $r_{\min}$; if $T > T_{\max}$ (`> 30Y`), clamp to $r_{\max}$.
- **Edge cases:**
  - *Perpetual bonds:* No finite WAL — G-Spread is computed **to First Call** (`G-Spread to Call` using years-to-call) when callable, else `null`.
  - *Callable bonds:* Compute both `g_spread_bps` (at WAL to maturity) and **`g_spread_worst_bps`** (using `ytw_street` and `years_to_workout`!).

---

### 2.2 T-Spread (Benchmark On-the-Run Treasury Spread)

Measures the bond's Street YTM against the **single nearest On-the-Run (OTR) benchmark tenor** $T^* \in \{2\text{Y}, 3\text{Y}, 5\text{Y}, 7\text{Y}, 10\text{Y}, 20\text{Y}, 30\text{Y}\}$ minimizing $|T^* - \text{WAL}|$:

$$\text{T-Spread}_{\text{bps}} = \left( y_{\text{street}} - y_{\text{OTR}}(T^*) \right) \times 10{,}000$$

- Always returns both the spread and the benchmark label (e.g., `t_spread_bps: 313.8`, `t_benchmark: "UST 7Y"`).
- When live OTR U.S. Treasury quotes are available from TWS (optional live mode), T-Spread updates tick-by-tick intraday; otherwise falls back cleanly to the latest U.S. Treasury CMT pillar.

---

### 2.3 Par-to-Zero Sovereign Curve Bootstrapping

To compute **Z-Spread** and **Key-Rate Durations**, we need a continuous **Zero-Coupon Spot Curve** $z(t)$ (discount factor $DF(t) = e^{-z(t) \cdot t}$).

#### USD: Exact Semi-Annual Recursive Stripping from U.S. Treasury Par Curve
1. Linearly interpolate the U.S. Treasury par curve on a uniform **0.5-year semi-annual grid** $T_n = 0.5 n$ for $n = 1, 2, \dots, 60$ ($0.5\text{Y}$ to $30\text{Y}$), plus short-end money-market pillars $t \in \{1/12, 3/12, 0.5\}$.
2. **Short end ($t \le 0.5\text{Y}$):** Treasury bills / sub-6M par yields are simple bond-equivalent yields:
   $$DF(t) = \frac{1}{1 + c(t) \cdot t}$$
3. **Semi-annual par bonds ($T_n = 0.5 n$, $n = 2, \dots, 60$):** A par bond priced at $1.00$ with semi-annual coupon $c_n / 2$ satisfies:
   $$1 = \sum_{j=1}^{n} \frac{c_n}{2} DF(T_j) + DF(T_n)$$
   Solving recursively for $DF(T_n)$:
   $$DF(T_n) = \frac{1 - \frac{c_n}{2} \sum_{j=1}^{n-1} DF(T_j)}{1 + \frac{c_n}{2}}$$
4. Convert each discount factor to a continuously compounded zero rate on `Actual/365 (Fixed)`:
   $$z_{\text{cont}}(T_n) = -\frac{\ln DF(T_n)}{T_n}$$
5. Construct `ORE.ZeroCurve(dates, z_cont_rates, ORE.Actual365Fixed())` with `.enableExtrapolation()`.

**Numerical Verification (Verified in ORE 1.8.18):**
With sample CMT pillars (`1M=4.35%`, `3M=4.32%`, `6M=4.25%`, `1Y=4.10%`, `2Y=3.90%`, `3Y=3.95%`, `5Y=4.10%`, `7Y=4.25%`, `10Y=4.40%`, `20Y=4.70%`, `30Y=4.75%`), every par bond at `2Y`, `5Y`, `10Y`, and `30Y` reprices to **`1.0000000000`** (exact machine precision).

#### EUR: Direct Continuously Compounded Zero Curve from ECB `YC`
ECB `SV_C_YM` spot rates (`SR_3M` through `SR_30Y`) are **already published as continuously compounded Svensson zero-coupon rates** ($P(t) = \exp(-z(t) \cdot t)$). They feed directly into `ORE.ZeroCurve` with zero stripping step.

---

### 2.4 Z-Spread (Zero-Volatility Spread)

Unlike G-Spread (which compares a single YTM to a single tenor), **Z-Spread** is the constant parallel spread $z$ added to **every point** on the sovereign zero-coupon spot curve such that the present value of all future contractual cashflows (coupons, step-ups, and principal amortizations) equals the bond's market dirty price:

$$P_{\text{dirty, orig}} = \sum_{i=1}^{N} CF_i \cdot DF_{\text{gov}}(t_i) \cdot \left(1 + \frac{z_{\text{semi}}}{f}\right)^{-f \cdot t_i}$$

#### Exact ORE 1.8.18 / QuantLib Implementation & Critical Gotchas

Verified directly against `open-source-risk-engine==1.8.18.0`:

1. **Primary Solver (`ORE.BondFunctions.zSpread`):**
   - **Signature Gotcha:** Must pass `ORE.BondPrice(clean_price_curr, ORE.BondPrice.Clean)`, **not** a bare `float` (which raises `TypeError`):
     ```python
     bp = ORE.BondPrice(clean_price_curr, ORE.BondPrice.Clean)
     z_semi = ORE.BondFunctions.zSpread(
         parsed.bond, bp, zero_curve, parsed.day_counter,
         ORE.Compounded, parsed.frequency, ql_settle
     )
     ```
   - Independent cross-check via `ORE.CashFlows.zSpread(parsed.bond.cashflows(), dirty_orig, zero_curve, parsed.day_counter, ORE.Compounded, parsed.frequency, False, ql_settle, ql_settle)` agrees to **`<= 0.000012 bps`** on both amortizers (`XS2385150334`) and bullets (`USP7464EAT30`).
2. **CRITICAL Compounding Gotcha (`ZeroSpreadedTermStructure`):**
   - Bloomberg `YAS` reports **coupon-frequency compounded Z-Spread** (`ORE.Compounded`, `ORE.Semiannual` for USD bonds), which stays directly comparable to Street G-Spread.
   - However, QuantLib's `ORE.ZeroSpreadedTermStructure(handle, QuoteHandle(SimpleQuote(z)))` applies `z` as a **continuously compounded** spread!
   - On high-yield EM bonds (e.g., `XS2385150334` at 16.26% YTM), continuous vs. semi-annual Z-Spread differs by **58 bps** (`1147.27 bps` vs. `1205.59 bps`)!
   - **Rule:** Always display & return **coupon-frequency compounded `z_spread_bps`** (Bloomberg convention), and solve/use **`z_spread_cont`** (`ORE.Continuous, ORE.NoFrequency`) whenever constructing `ORE.ZeroSpreadedTermStructure` for repricing or Key-Rate Duration bumps!
3. **Z-Spread to Worst (`z_spread_worst_bps`):**
   - For callable/puttable bonds whose binding workout date is a Call or Put date, solve `ORE.CashFlows.zSpread` on the **truncated workout cashflow leg** (already built by our Phase 3.7 YTW engine!).

#### Verified Golden Reference Snapshots (Sample CMT Curve, `settle = 2026-12-08`)

| Bond (ISIN) | Factor | WAL | Street YTM | G-Spread (WAL) | Z-Spread (Semi, BF) | Z-Spread (Semi, CF) | Diff | Z-Spread (Cont) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `BUEPRO 6.625 2037` (`XS2385150334`) | `0.8604` | `5.875y` | `16.2638%` | `1209.82 bps` | `1205.59 bps` | `1205.59 bps` | `0.000012 bps` | `1147.27 bps` |
| `PAMPAR 7.875 2034` (`USP7464EAT30`) | `1.0000` | `8.022y` | `7.5377%` | `323.66 bps` | `325.55 bps` | `325.55 bps` | `0.000000 bps` | `316.22 bps` |

---

### 2.5 Historical Spread Series & 1Y Spread Z-Score

For every cached daily bar $d_t$ in `bond_eod_bars`:
1. Compute `g_spread_bps(d_t)` from `close_ytm_street(d_t)` and the stored sovereign par curve as of `d_t` (using the bond's WAL as of `d_t`).
2. Compute `z_spread_bps(d_t)` using an in-memory LRU cache of bootstrapped daily zero curves keyed by `(currency, curve_date)` — 250 daily curves bootstrap once in **< 15 ms total**!
3. Persist `g_spread_bps` and `z_spread_bps` directly into `bond_eod_bars` (nullable `ALTER TABLE` migration in `MarketCache`) and roll up `52W High/Low Spread` + **1Y Spread Z-Score** into `bond_latest_summary`:

$$\text{Z-Score}_{1\text{Y}} = \frac{S_{\text{current}} - \mu_{1\text{Y}}}{\sigma_{1\text{Y}}}, \quad \sigma_{1\text{Y}} = \sqrt{\frac{1}{N - 1} \sum_{t=1}^{N} (S_t - \mu_{1\text{Y}})^2}$$

*(Computed only when $N \ge 20$ daily observations exist and $\sigma_{1\text{Y}} > 0.1\text{ bps}$, preventing spurious signals on stale/flat series. Positive Z-Score $\ge +1.5$ = historically **wide / cheap**; negative Z-Score $\le -1.5$ = historically **tight / rich**.)*

---

### 2.6 Key-Rate Durations (`KRD`)

Standard Modified Duration assumes a **parallel** shift across the entire yield curve. **Key-Rate Durations** measure sensitivity to a $\pm 1\text{ bp}$ ($h = 0.0001$) localized shift at each key tenor $T_k \in \{0.5\text{Y}, 1\text{Y}, 2\text{Y}, 3\text{Y}, 5\text{Y}, 7\text{Y}, 10\text{Y}, 20\text{Y}, 30\text{Y}\}$ using standard Ho (1992) **piecewise-linear triangular tent weights** $w_k(t)$:

- $w_k(T_k) = 1$, linearly decaying to $0$ at adjacent pillars $T_{k-1}$ and $T_{k+1}$ (flat $1$ for $t < T_1$ on the first pillar and $t > T_M$ on the last pillar).
- Because $\sum_{k=1}^{M} w_k(t) \equiv 1$ everywhere on $[0, \infty)$, the individual key-rate bumps partition a parallel zero-curve shift cleanly!
- Holding the bond's continuous Z-Spread $z_{\text{cont}}$ constant, reprice via `ORE.ZeroSpreadedTermStructure`:

$$\text{KRD}_k = \frac{P(z - h \cdot w_k) - P(z + h \cdot w_k)}{2 \cdot h \cdot P_0}$$

**Exact Additivity Check (Verified in ORE 1.8.18):**
- `XS2385150334` (amortizer): $\sum_k \text{KRD}_k = 3.791045$ vs. parallel `EffDur(zero)` $= 3.791045$ (**`diff = 1.20e-7`**), showing risk distributed smoothly across `2Y (0.30)`, `3Y (0.54)`, `5Y (0.82)`, `7Y (1.02)`, `10Y (0.89)`.
- `USP7464EAT30` (8Y bullet): $\sum_k \text{KRD}_k = 5.893716$ vs. parallel `EffDur(zero)` $= 5.893717$ (**`diff = 3.45e-7`**), concentrated at `7Y (3.37)` and `10Y (1.52)`.

*(Note: For callable bonds, KRD is evaluated on the workout leg or with a clear `To Maturity` / `To Workout` label. KRD is computed on-demand in `GET /v1/bonds/{isin}` / YAS / Portfolio risk—not on every live tick—to keep the live hot path sub-millisecond.)*

---

## 3. API, Storage & Terminal UI Integration

### SQLite Schema Additions (`src/market_cache.py`)
Safe idempotent `ALTER TABLE` migrations on `data/market_cache.db`:
- `bond_eod_bars`: add `g_spread_bps REAL`, `z_spread_bps REAL`, `gov_bench_ytm REAL`.
- `bond_latest_summary`: add `prev_close_g_spread REAL`, `prev_close_z_spread REAL`, `high_52w_g_spread REAL`, `low_52w_g_spread REAL`, `spread_zscore_1y REAL`.

### New & Extended REST / WS Endpoints (`src/api_server.py`)
- `GET /v1/curves/sovereign?currency=USD&as_of=YYYY-MM-DD&compare=1M`: Returns Par & bootstrapped Zero curves + slope metrics (`2s10s`, `5s30s`, `3M10Y`) + optional historical comparison curve.
- `POST /v1/curves/sovereign/refresh`: Refreshes full 2-year `USD` Treasury (`1M`–`30Y`) + `EUR` ECB AAA (`3M`–`30Y`) curves and optionally backfills `g_spread_bps` / `z_spread_bps` onto all cached `bond_eod_bars` in SQLite.
- `POST /v1/analytics/calculate` & live WS `analytics_update`: Adds `bid_g_spread`, `ask_g_spread`, `last_g_spread`, `prev_close_g_spread`, `bid_z_spread`, `ask_z_spread`, `t_spread_bps`, `t_benchmark`, `g_spread_worst`, `z_spread_worst`, `spread_zscore_1y`.
- `GET /v1/bonds/{isin}/history`: Returns `g_spread_bps` and `z_spread_bps` alongside `close` and `close_ytm_icma` for every bar.
- `POST /v1/bonds/screen`: Adds `min/max_g_spread`, `min/max_z_spread`, and `min/max_spread_zscore` SQL filters.

### Terminal UI Upgrades (`static/terminal.html` + `static/help_content.js`)
1. **New `SPREADS` Column Group & Preset:** `Bid G-Sprd`, `Ask G-Sprd`, `Bid Z-Sprd`, `Ask Z-Sprd`, `T-Sprd`, `Bench`, `Prev G-Sprd`, `1Y Sprd Z-Scr`, `52W Hi/Lo Sprd`.
2. **GP Chart Metric Selector:** Add **`G-SPREAD (bps)`** and **`Z-SPREAD (bps)`** right next to `YTM ICMA`, `YTM STREET`, `CLEAN PX`, and `MOD DUR` (with 20D SMA, 1Y Avg, and High/Low overlays!).
3. **CRVF Curve Scatter Y-Axis:** Add **`G-Spread (bps)`** and **`Z-Spread (bps)`** to the scatter Y-axis selector (including historical date compare!).
4. **Sovereign Curve Monitor Modal (`CRV` button / shortcut `K`):** Interactive Par & Zero curve plot for `USD` and `EUR` with `1W / 1M / 3M / YTD / 1Y` overlay and `2s10s` / `5s30s` / `3M10Y` KPI tiles.
5. **YAS Inspector KRD Bar Chart:** Clean horizontal bar chart of `KRD` buckets (`0.5Y`–`30Y`) inside the YAS Inspector tab.

---

## 4. Verification & Test Plan (`tests/test_credit_spreads.py`)
1. **Par-to-Zero Exactness:** Assert bootstrapped USD zero curve reprices `2Y`, `5Y`, `10Y`, `30Y` par bonds to `1.00000000 ± 1e-8`.
2. **Z-Spread Cross-Solver Match:** Assert `BondFunctions.zSpread == CashFlows.zSpread` within `1e-3 bps` on both `XS2385150334` (amortizing) and `USP7464EAT30` (bullet), and verify `ZeroSpreadedTermStructure(z_cont)` reprices `dirty_orig` to `1e-5`.
3. **G-Spread vs. Z-Spread Flat-Curve Equivalence:** On a completely flat par curve, assert `G-Spread == Z-Spread` (to `< 0.5 bps` due to day-count convention) for a par bullet bond.
4. **KRD Additivity:** Assert $\left|\sum_k \text{KRD}_k - \text{EffDur}_{\text{zero}}\right| < 10^{-5}$ for both bullet and amortizing bonds.
5. **Historical Spread & Z-Score:** Verify SQLite backfill populates `g_spread_bps` / `z_spread_bps` across multi-month bars, respects holiday fallback (`<= bar_date`), and computes exact `N-1` sample Z-Score.
6. **Callable Spread-to-Worst:** Verify a high-coupon callable trading above par shows `z_spread_worst_bps != z_spread_bps` matching its `CALL` workout leg.

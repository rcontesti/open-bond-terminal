# Credit Spreads, Relative Value & Portfolio Analytics — User Guide

> Plain-English desk handbook explaining **credit spreads (G-Spread, Z-Spread, T-Spread)**, **historical spread charts & Z-Scores**, **Key-Rate Durations**, **RV Pair Switches**, **Horizon Total-Return scenarios**, and **Portfolio Risk**. Designed to double as the in-terminal `?` Help Center reference once Phase 6 ships.

---

## 1. Credit Spreads: Separating Credit Risk from Interest Rates

When a bond's YTM jumps from `7.50%` to `8.00%`, **why did it move?** Either U.S. Treasury yields rose `+50 bps` (macro rate move) or investors demanded `+50 bps` more compensation for that specific issuer's credit risk. **Credit spreads strip out the risk-free government curve** so you see pure credit valuation.

### Which Spread Should You Look At?

| Spread | Plain-English Meaning | Best Used For | Watch-Out |
|---|---|---|---|
| **T-Spread** *(Benchmark)* | `Bond YTM − Nearest On-the-Run Treasury` (e.g. `+245 bps vs UST 10Y`) | Quick desk quoting & comparing bonds quoted against the same OTR Treasury | Can jump slightly when a bond's WAL crosses the midpoint between two OTR benchmarks (e.g. 7Y → 5Y) |
| **G-Spread** *(Interpolated Gov)* | `Bond YTM − Interpolated Gov Par Yield at Bond WAL` | Smooth daily tracking across all maturities without OTR jumps | Uses only **one** point on the curve (WAL); slightly approximate on steep curves or heavy amortizers |
| **Z-Spread** *(Zero-Volatility)* | Constant spread added to **every tenor** on the sovereign zero-coupon spot curve so discounted cashflows equal market Dirty Price | **Gold standard** for **amortizing, step-up, and high-coupon EM bonds** | Assumes no embedded option volatility; for callables trading above par, check **Z-Spread to Worst** |
| **Spread-to-Worst** | G-Spread or Z-Spread calculated to the binding **Workout Date** (Call/Put/Maturity) | **Callable corporate bonds** trading near or above their call price | Always compare `Z-Spread` vs. `Z-Spread (W)` when `Workout = CALL` |

### Why G-Spread and Z-Spread Differ on Amortizers & Steep Curves
- On a **flat** yield curve, G-Spread and Z-Spread are nearly identical.
- On an **upward-sloping** curve, an amortizing bond receives heavy early cashflows discounted at lower short-term Treasury rates—Z-Spread captures every single cashflow date accurately, while G-Spread compresses them into a single WAL point.

---

## 2. Reading Historical Spread Charts & 1Y Z-Scores

In the **GP Chart** (`G`), switching the metric from `YTM ICMA` to **`G-SPREAD (bps)`** or **`Z-SPREAD (bps)`** lets you see whether a bond is truly cheap or rich *on credit*, independent of Fed/ECB rate moves.

- **1Y Spread Z-Score** measures how many standard deviations today's spread sits from its 1-year average:
  - **`Z-Score >= +1.5` (Historically Wide / Cheap):** Credit spread is unusually wide vs. its own 1Y history — potential buying opportunity (or fundamental credit deterioration; check news!).
  - **`-1.0 to +1.0` (Fair / Neutral):** Trading inside its normal 1Y range.
  - **`Z-Score <= -1.5` (Historically Tight / Rich):** Credit spread is unusually compressed — potential trim/switch candidate.
- **CRVF Scatter on Spread:** Plotting **`Z-Spread` vs. `Mod Dur`** across an issuer's curve (e.g. all `YPFDAR`, `PETBRA`, or `COLOM` bonds) immediately highlights bonds sitting **above the curve** (cheap) vs. **below the curve** (rich), even when the Treasury curve is steeply sloped.

---

## 3. Key-Rate Durations (`KRD`): Where Is Your Rate Risk?

Modified Duration tells you how much a bond moves if *all* interest rates shift by `+100 bps` together. In reality, yield curves **steepen, flatten, and twist**.

**Key-Rate Durations** split Modified Duration into individual buckets (`0.5Y`, `1Y`, `2Y`, `3Y`, `5Y`, `7Y`, `10Y`, `20Y`, `30Y`) that **add up exactly to Effective Duration**:
- A **bullet 8Y bond** (e.g., `PAMPAR 7.875% 2034`) concentrates almost all its KRD in the `7Y` and `10Y` buckets.
- An **amortizing bond** (e.g., `BUEPRO 6.625% 2037`) spreads its KRD smoothly across `2Y`, `3Y`, `5Y`, `7Y`, and `10Y` because principal comes back every 6 months.

---

## 4. Relative-Value Pair / Switch Analyzer (`FIHG`)

When rotating out of **Bond A (Sell)** into **Bond B (Buy)** within the same issuer or sector:

- **DV01-Neutral Sizing:** Sizes the buy leg so your portfolio's dollar interest-rate risk (`$DV01`) stays **unchanged** ($\text{Face}_B = \text{Face}_A \times \text{DV01}_{\text{orig}, A} / \text{DV01}_{\text{orig}, B}$).
  - *Amortizer watch-out:* Always uses **Original-Face DV01** (`DV01_curr × Factor`), so switching between an amortizing bond (`factor = 0.65`) and a bullet (`factor = 1.00`) hedges true dollar risk accurately.
- **Cash-Neutral Sizing:** Sizes the buy leg so net cash outlay is `$0` ($\text{Face}_B = \text{Face}_A \times \text{Dirty}_{\text{orig}, A} / \text{Dirty}_{\text{orig}, B}$).
- **Historical Pair Spread Chart (`B − A`):** Shows whether today's yield/spread pickup is near the top of its 1Y range (`> +1σ / +2σ` → attractive switch) or near the bottom.

---

## 5. Horizon Scenario Total-Return (`TRA`)

YTM only tells you your return if you hold to maturity and reinvest at YTM. The **Horizon (`TRA`)** tab answers: *"What is my actual 6M or 12M total return if yields/spreads move by `-100` to `+100 bps`?"*

Every scenario breaks total return into **4 exact, additive pieces**:
1. **Carry + Pull-to-Par:** Coupons received plus deterministic price accretion/amortization toward par at unchanged yield.
2. **Reinvestment Income:** Interest earned by reinvesting coupons and scheduled principal amortizations received during the horizon at the money-market rate (`SOFR` / `€STR` by default).
3. **Curve Roll-Down:** Extra price gain from the bond aging into a shorter, lower-yielding part of an upward-sloping sovereign curve (holding credit spread constant).
4. **Yield / Spread Shock:** Mark-to-market price impact (duration + convexity) from the scenario shift.

- **Breakeven Widening (`+X bps`):** How many basis points yields/spreads can widen over the holding period before carry + roll-down is completely wiped out (`0%` total return). Higher cushion = safer carry trade.

---

## 6. Portfolio Risk, Cashflow Ladder & IBKR Trade Ledger (`PORT`)

Press **`O`** (or click **`PORT`**) to open the 100% browser-local portfolio workstation (never accessing your IBKR account via TWS):

### Mode 1 — Risk & Cashflow Ladder
- **Total `$DV01` & `$CS01`:** Exact dollar gain/loss for a `1 bp` parallel move in interest rates or credit spreads.
- **Why Portfolio YTM / Spread Is DV01-Weighted:** Market-value weighting understates the rate impact of long-duration bonds. Weighting YTM and spreads by each bond's share of total `$DV01` gives the true portfolio-level yield/spread sensitivity.
- **Cashflow Ladder:** Aggregates every coupon and scheduled principal amortization across all positions by month and year so you can see upcoming cash inflows and reinvestment dates at a glance.

### Mode 2 — Trade Ledger & FIFO P&L (IBKR Flex XML / CSV — Strictly Ephemeral)
- **Zero Storage / Ephemeral Session:** Uploaded trade files exist strictly in browser RAM while the page is open (never saved to `localStorage`, `sessionStorage`, disk, or server cache — closing or reloading wipes all trade data immediately).
- **Multi-File Fixed-Income Import (All Flex Combinations Supported):** Drag-and-drop one or more **IBKR Flex Query XML or CSV/TSV** files — supporting **Trades only**, **Trades + CorporateActions**, **Trades + CashTransactions**, or **all three** (combined inside one Activity Flex Query XML or uploaded as separate files, e.g., 2025 + 2026). Non-fixed-income rows (`STK`/`ETF`/`OPT`, advisor fees, deposits/withdrawals, margin interest), IBKR summary duplicates (`<AssetSummary>`, `<SymbolSummary>`, `<Order>`), trade-linked `PURCHASE ACCRUED INT` cash rows, and `TradeCancel` rebook triplets are cleaned automatically without double-counting or losing commissions.
- **Corporate Actions (`<CorporateActions>` — Tenders, Early Calls, Maturities & Defaults):**
  - Captures real **T-Bill Maturities (`TM`)**, **Bond Maturities & Early Full Calls (`BM`)** at actual `proceeds` on `reportDate` (stopping phantom post-call coupons), and **2-step Cash Tender Offers (`TO` → temporary `- TENDER` contra ISIN → `BM`)** re-homed back onto the original bond ISIN at actual tender prices (`101.00`, `101.75`, etc.) with zero orphan ISINs.
  - **Default / Unpaid Maturity Guard:** If a bond's maturity falls inside an account's `<CorporateActions>` statement window with no `BM`/`TM` redemption, automatic par-100 maturity is suppressed (`PAST_MATURITY`) and flagged in a red warning banner.
- **Actual Cash Coupons, Partial Principal & Taxes (`<CashTransactions>`):**
  - Inside an account's `<CashTransactions>` statement window (`IBKR CASH` badge), actual **Bond Interest Received** (including split same-day legs and contra `- TENDER` accrued payouts), **Partial Principal Payments** (`type="Dividends"`, `dividendType="Partial Principal Payment"`, updating `principalAdjustFactor`), and bond **Withholding Tax** override ORE-inferred schedules — automatically catching **missed coupons on defaulted bonds (`$0.00`)** and preventing stub-accrued double-counting on tenders/calls.
- **True Fixed-Income Economic P&L (FIFO):** Decomposes every Bond and T-Bill lot into **Clean Price P&L** + **Net Carry & Coupons** (`Buy Accrued + Actual/Inferred Coupons While Held + Sell/Current Accrued`) + **Commissions & Taxes**, rolled up **By Account**, **By Security** (toggleable between **Combined Across Accounts** without the Account column and **Split by Account**), **Evolution Chart**, **FIFO Lots**, **Trades & Maturities**, and **Coupons & Amort**.
- **Additive Annualized Return (RoAIC) & Currency-Matched Risk-Free Excess Return (PME Alpha):** Computes **Ann %** (`Total P&L / Effective Dollar-Years`, 100% additive across securities via **Contrib** — properly comparing 10-day vs. 10-year holds and rolled T-Bills) plus **XIRR %**, and benchmarks every lot in its native currency against official historical risk-free rates (`3M T-BILL` rolling `USD-CMT-3M` / `EUR-AAA-SPOT-3M`, `MATCHED T-BILL` entry-locked `1M–1Y`, or `SOFR / €STR`) to measure exact **Excess $** and **Excess Ann % (Alpha)**.
- **Filters, Timeframe & Widescreen:** Filter across any single **Account**, single **Security**, **Asset Class** (`BOND`/`BILL`), **Status** (`OPEN` / `PAST_MATURITY`, `CLOSED`, `MATURED` / `CALLED` / `TENDERED`), and **Timeframe** (`ALL`, `1M`, `3M`, `6M`, `YTD`, or custom `From → To` dates using historical EOD bar snapshots while keeping full FIFO cost basis intact), and expand/minimize the window with **`⛶ WIDE`**.
- **Interactive Evolution Chart:** Uses cached historical daily EOD bars (`bond_eod_bars`) to plot daily **Total P&L vs. Risk-Free Benchmark**, **Excess (Alpha $)**, **Price vs. Carry** decomposition, and — for any single security — **Clean Price vs. FIFO Avg Cost** with `BUY`, `SELL`, `COUPON`, `MATURITY`, `TENDER`/`CALL`, and `DEFAULT` markers.
- **Inferred Fallback When Trades-Only:** When `<CorporateActions>` / `<CashTransactions>` are not uploaded (or for dates outside their statement window), the terminal seamlessly falls back to ORE XML / QuantLib schedules (`ORE`), matured T-Bill descriptions (`TBILL`), or semi-annual 30/360 description estimates (`EST`, with a 1-click `REQ XML` button).
- **Load Open → Risk & Ladder:** Push any account's live open positions straight into Mode 1 to inspect `$DV01`, KRDs, and future cashflow ladders.

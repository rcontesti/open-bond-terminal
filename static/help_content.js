/* =========================================================================
   Open Bond Terminal — Unified Contextual Help & Fixed-Income Reference Data
   Single source of truth for:
     1. Column header & Inspector hover popovers
     2. Inline subtitles in the Column & Field Manager (C)
     3. Contextual "Why is this —?" cell & feed-status hints
     4. Top-bar Help Center modal (?)
   ========================================================================= */

window.FI_HELP = (() => {
  const FIELDS = {
    // ── Identity ────────────────────────────────────────────────────────────
    description: {
      short: "Desk-style bond label with structural badges.",
      detail: "Formatted issuer ticker, headline coupon, maturity date, and sector. Micro-badges flag FRN, AMORT (principal factor < 1), CALL, PUT, and non-USD currency.",
    },
    isin: {
      short: "12-character ISO 6166 International Securities ID.",
      detail: "Primary key linking ORE XML bond metadata, IBKR TWS contract resolution (conId), and SQLite EOD/history caches. Prefix hints at clearing venue (US = DTC, XS = Euroclear/Clearstream, USP/USL/USG = Reg S).",
      topic: "settlement-daycount",
    },
    issuer: {
      short: "Short issuer / ticker identifier from ORE XML.",
      detail: "Canonical issuer ID (<IssuerId> in the bond's ORE XML file), used for grouping, filtering, and relative-value curve coloring.",
    },
    currency: {
      short: "Settlement and cashflow currency (ISO 4217).",
      detail: "Contractual currency of coupons and principal redemptions (e.g., USD, EUR).",
    },
    maturity: {
      short: "Final contractual principal maturity date (YYYY-MM-DD).",
      detail: "Date of the final scheduled principal redemption. For amortizing bonds, principal begins returning earlier — check WAL (y) and the Cashflows tab.",
      topic: "amortizing-face",
    },
    settle_date: {
      short: "Standard settlement date (T+N) used for QuantLib analytics.",
      detail: "Valuation date on which accrued interest, YTM, DM, and durations are computed. Follows market clearing conventions (US/NY-law T+1; XS Eurobonds T+2) using ORE holiday calendars.",
      topic: "settlement-daycount",
    },
    day_counter: {
      short: "Contractual day-count convention for coupon accrual.",
      detail: "QuantLib DayCounter from ORE XML (e.g. 30/360 Bond Basis for NY-law USD, ACT/360 for SOFR/EURIBOR/T-Bill FRNs, ACT/ACT ICMA for EUR fixed Eurobonds).",
      topic: "settlement-daycount",
    },

    // ── Market Quotes ───────────────────────────────────────────────────────
    bid: {
      short: "Best live dealer bid clean price (per 100 Current Face).",
      detail: "Clean price (excluding accrued interest) at which dealers are bidding via IBKR SMART bond routing. Expressed per 100 of remaining principal (Current Face).",
      tip: "Cash proceeds per 100 original face = (Bid + Accr Curr) × Factor.",
      topic: "amortizing-face",
    },
    ask: {
      short: "Best live dealer ask clean price (per 100 Current Face).",
      detail: "Clean price (excluding accrued interest) at which dealers are offering via IBKR SMART bond routing. Expressed per 100 of remaining principal (Current Face).",
      topic: "amortizing-face",
    },
    last: {
      short: "Last executed trade clean price reported to IBKR.",
      detail: "Most recent printed trade price from FINRA TRACE or lit bond venues aggregated by IBKR.",
      tip: "Often '—' on OTC sovereigns and Reg S/XS Eurobonds outside TRACE, or when no trade has printed today.",
      topic: "ibkr-last-missing",
    },
    prev_close: {
      short: "Previous session closing clean price (SQLite EOD cache).",
      detail: "Composite prior-day close captured from TWS close ticks or EOD SWEEP and stored in SQLite. Powers zero-line universe screening and 1D comparison.",
      topic: "ibkr-delayed-eod",
    },
    chg_px: {
      short: "1D clean price change vs. Previous Close (points).",
      detail: "Intraday price change in points per 100 Current Face comparing the active live quote (Last → Mid → Bid → Ask) against cached Prev Close. Green ▲ = rally, Red ▼ = selloff.",
      formula: "Active Px (Last → Mid) − Prev Close",
      tip: "Uses Mid = (Bid + Ask)/2 when Last is unavailable to avoid half-spread bias.",
      topic: "ibkr-delayed-eod",
    },
    chg_pct: {
      short: "1D percentage price change vs. Previous Close.",
      detail: "Percentage intraday clean price move comparing the active live quote (Last → Mid → Bid → Ask) against cached Prev Close.",
      formula: "(Active Px − Prev Close) / Prev Close × 100",
      topic: "ibkr-delayed-eod",
    },
    spread_px: {
      short: "Bid-ask price spread in points.",
      detail: "Liquidity width between live dealer Ask and Bid quotes in price points per 100 Current Face.",
      formula: "Ask − Bid",
    },
    spread_bps: {
      short: "Bid-ask yield spread in basis points.",
      detail: "Difference between Bid YTM and Ask YTM (Street convention) expressed in basis points. Wider spreads signal lower secondary-market liquidity.",
      formula: "(Bid YTM − Ask YTM) × 100",
    },
    bid_size: {
      short: "Quoted bid size at top of book (face amount).",
      detail: "Indicative/firm par quantity available at the current Bid quote from IBKR SMART bond venues (typically shown in thousands of face value).",
    },
    ask_size: {
      short: "Quoted ask size at top of book (face amount).",
      detail: "Indicative/firm par quantity available at the current Ask quote from IBKR SMART bond venues (typically shown in thousands of face value).",
    },
    high_52w_px: {
      short: "52-week highest daily closing clean price.",
      detail: "Maximum daily close across cached 1-year historical MIDPOINT bars in SQLite (requires >= 20 cached daily bars).",
      tip: "Run '1Y HISTORY' on the active tab or '1Y BACKFILL' in Screener to populate.",
      topic: "ibkr-52w-backfill",
    },
    low_52w_px: {
      short: "52-week lowest daily closing clean price.",
      detail: "Minimum daily close across cached 1-year historical MIDPOINT bars in SQLite (requires >= 20 cached daily bars).",
      tip: "Run '1Y HISTORY' on the active tab or '1Y BACKFILL' in Screener to populate.",
      topic: "ibkr-52w-backfill",
    },
    range_52w: {
      short: "Visual position of current price within its 52W High/Low.",
      detail: "Shows where today's active price (Last → Bid → Ask → Prev Close) sits between the 52-week Low and High from cached 1Y daily bars.",
      tip: "Blank until at least 20 daily bars are backfilled into SQLite.",
      topic: "ibkr-52w-backfill",
    },
    mkt_status: {
      short: "IBKR market-data feed state for this bond.",
      detail: "Indicates whether quotes are real-time LIVE, DELAYED / DELAYED-FROZEN (MarketDataType=4), cached EOD, or offline MOCK.",
      topic: "ibkr-delayed-eod",
    },

    // ── Yields ──────────────────────────────────────────────────────────────
    bid_ytm_icma: {
      short: "Effective annual Yield to Maturity at Bid (ICMA / TIR).",
      detail: "Annual-compounded YTM solved by QuantLib from the live Bid clean price. Matches ICMA Eurobond convention, local EM TIR, and closely tracks spreadsheet XIRR.",
      formula: "(1 + y_street / freq)^freq − 1",
      tip: "On FRNs, shows all-in effective annual yield (Index + Bid DM).",
      topic: "yield-conventions",
    },
    ask_ytm_icma: {
      short: "Effective annual Yield to Maturity at Ask (ICMA / TIR).",
      detail: "Annual-compounded YTM solved by QuantLib from the live Ask clean price. Useful for comparing annual and semi-annual bonds on the same basis.",
      formula: "(1 + y_street / freq)^freq − 1",
      topic: "yield-conventions",
    },
    last_ytm_icma: {
      short: "Effective annual Yield to Maturity at Last print (ICMA).",
      detail: "Annual-compounded YTM solved from the most recent executed trade price reported by IBKR.",
      tip: "Shows '—' whenever Last trade price is unavailable.",
      topic: "ibkr-last-missing",
    },
    prev_close_ytm_icma: {
      short: "Effective annual YTM at Previous Close (SQLite EOD cache).",
      detail: "Annual-compounded YTM solved once per day from the cached EOD closing price. Used by the Screener and default scatter comparisons.",
      topic: "yield-conventions",
    },
    chg_ytm_bps: {
      short: "1D ICMA Annual YTM change vs. Previous Close (bps).",
      detail: "Intraday change in effective annual YTM in basis points comparing active live ICMA YTM (Last → Mid → Bid → Ask) against cached Prev Close YTM. Follows Bloomberg bond convention: Green ▼ (-bps) = yield fell / rally, Red ▲ (+bps) = yield rose / selloff.",
      formula: "(Active YTM_ICMA − Prev YTM_ICMA) × 100",
      tip: "The micro-bar scales symmetrically to ±50 bps so big movers stand out immediately.",
      topic: "yield-conventions",
    },
    bid_ytm_street: {
      short: "Street-convention YTM at Bid (Bloomberg YAS convention).",
      detail: "YTM compounded at the bond's contractual coupon frequency (typically semi-annual for USD bonds), matching Bloomberg YAS and QuantLib BondFunctions::yield.",
      formula: "BondFunctions::bondYield(Bid, Clean, Compounded, freq)",
      topic: "yield-conventions",
    },
    ask_ytm_street: {
      short: "Street-convention YTM at Ask (Bloomberg YAS convention).",
      detail: "YTM compounded at the bond's contractual coupon frequency from the live Ask clean price.",
      formula: "BondFunctions::bondYield(Ask, Clean, Compounded, freq)",
      topic: "yield-conventions",
    },
    last_ytm_street: {
      short: "Street-convention YTM at Last print (Bloomberg YAS).",
      detail: "Coupon-frequency YTM solved from the most recent executed trade price.",
      topic: "ibkr-last-missing",
    },
    prev_close_ytm_street: {
      short: "Street-convention YTM at Previous Close (EOD cache).",
      detail: "Coupon-frequency YTM solved from the prior-day cached closing price.",
      topic: "yield-conventions",
    },
    high_52w_ytm_icma: {
      short: "52-week highest daily ICMA YTM (corresponding to low price).",
      detail: "Peak daily closing yield (ICMA Annual) over cached 1Y history — occurs near the 52-week price low.",
      topic: "ibkr-52w-backfill",
    },
    low_52w_ytm_icma: {
      short: "52-week lowest daily ICMA YTM (corresponding to high price).",
      detail: "Trough daily closing yield (ICMA Annual) over cached 1Y history — occurs near the 52-week price high.",
      topic: "ibkr-52w-backfill",
    },

    // ── Accrual & Principal ─────────────────────────────────────────────────
    accrued_orig: {
      short: "Actual cash accrued interest per 100 Original Face.",
      detail: "Monetary accrued interest paid at settlement per 100 original notional (CashFlows::accruedAmount). Scales down automatically as an amortizing bond returns principal.",
      formula: "Accr (Curr) × Factor",
      tip: "Matches what broker screens & settlement tickets display for amortizing bonds.",
      topic: "amortizing-face",
    },
    accrued_curr: {
      short: "Accrued interest normalized per 100 Current Face.",
      detail: "QuantLib Bond::accruedAmount per 100 remaining principal. Adds directly to Clean Price (Current Face) to give Dirty (Curr).",
      formula: "Dirty (Curr) − Clean (Curr)",
      topic: "amortizing-face",
    },
    accrued_days: {
      short: "Accrued day count since last coupon date.",
      detail: "Number of days elapsed from the previous coupon date (or issue date) to the settlement date under the bond's contractual DayCounter.",
      topic: "settlement-daycount",
    },
    factor: {
      short: "Remaining principal factor (Current / Original Face).",
      detail: "Fraction of original notional still outstanding on the settlement date. Equals 1.0000 for bullets and pre-amortization bonds; drops below 1.0000 after each amortization payment.",
      formula: "Current Notional / Initial Notional",
      topic: "amortizing-face",
    },
    dirty_curr: {
      short: "Full (dirty) price per 100 Current Face.",
      detail: "Active clean price plus accrued interest per 100 remaining principal (using Last → Bid → Ask → Prev Close priority).",
      formula: "Clean (Curr) + Accr (Curr)",
      topic: "amortizing-face",
    },
    dirty_orig: {
      short: "Actual cash invoice price per 100 Original Face.",
      detail: "Total cash outlay (principal + accrued interest) required to settle 100 of original face value.",
      formula: "Dirty (Curr) × Factor",
      topic: "amortizing-face",
    },

    // ── Risk & Timing ───────────────────────────────────────────────────────
    mod_dur: {
      short: "Modified Duration to maturity (price sensitivity in years).",
      detail: "Approximate percentage change in dirty price for a 100 bps (1%) parallel move in yield to maturity. Computed using Last → Bid → Ask → Prev Close.",
      formula: "MacDur / (1 + y / freq)",
      tip: "For callable bonds trading above par, compare against ModDur (W) (duration to workout).",
      topic: "yield-conventions",
    },
    mac_dur: {
      short: "Macaulay Duration (PV-weighted time to cashflows, years).",
      detail: "Weighted average time in years until a bond's coupon and principal cashflows are received, weighted by their present value.",
      formula: "Σ [ t_i · PV(CF_i) ] / Dirty Price",
    },
    convexity: {
      short: "Second-order price curvature with respect to yield.",
      detail: "Measures how Modified Duration changes as yields move. Positive convexity means prices rise faster when yields fall than they drop when yields rise.",
      formula: "(1 / P) · d²P / dy²",
    },
    dv01: {
      short: "Dollar Value of 1 bp per 100 Current Face.",
      detail: "Absolute price change (in points per 100 Current Face) for a +1 bp (0.01%) parallel increase in yield. On FRNs, reflects benchmark interest-rate sensitivity only (see CS01 for credit spread risk).",
      formula: "Dirty (Curr) × ModDur × 0.0001",
      topic: "frn-analytics",
    },
    wal: {
      short: "Weighted Average Life of remaining principal (years).",
      detail: "Average time in years until each dollar of remaining principal is repaid. Shorter than time-to-maturity on amortizing bonds; ignores coupon payments.",
      formula: "Σ [ t_i · Principal_i ] / Σ Principal_i",
      topic: "amortizing-face",
    },
    updated_at: {
      short: "Local timestamp of latest tick (or EOD cache marker).",
      detail: "Shows local HH:MM:SS of the most recent live/delayed IBKR quote update, with a colored status dot (green = Live, amber = Delayed, muted = cached EOD).",
      topic: "ibkr-delayed-eod",
    },

    // ── Floating (FRN) ──────────────────────────────────────────────────────
    leg_type: {
      short: "Coupon structure: Fixed or Floating (FRN).",
      detail: "Derived from ORE XML <LegType>. Floating bonds use the FRN Discount Margin / Z-DM engine and central-bank Fixing Store.",
      topic: "frn-analytics",
    },
    index_name: {
      short: "FRN benchmark reference rate index.",
      detail: "Canonical ORE floating index (e.g. USD-SOFR compounded in arrears, EUR-EURIBOR-3M in advance, USD-TBILL-13W weekly auction).",
      topic: "frn-analytics",
    },
    index_rate: {
      short: "Latest benchmark fixing rate (% p.a.) from Fixing Store.",
      detail: "Most recent official daily/weekly fixing fetched from NY Fed (SOFR), ECB/Bundesbank (EURIBOR/€STR), or US Treasury (13W T-Bill) and cached in data/fixings.db.",
      topic: "frn-analytics",
    },
    quoted_margin_bps: {
      short: "Contractual spread over benchmark index (bps).",
      detail: "Fixed coupon margin (QM) stated in the bond prospectus added to the reference index each period.",
      formula: "Coupon = max(Index + QM, Floor)",
      topic: "frn-analytics",
    },
    current_coupon_pct: {
      short: "Active accrual coupon rate (% p.a.) for the current period.",
      detail: "On fixed/step-up bonds, the current scheduled coupon rate. On FRNs, the fixed or accrued-to-date rate (Index + Quoted Margin, floored if applicable).",
      topic: "frn-analytics",
    },
    bid_dm: {
      short: "Discount Margin at Bid (bps over benchmark index).",
      detail: "Constant credit spread over the reference index that equates discounted FRN cashflows to the live Bid dirty price (Bloomberg YAS flat-index DM convention).",
      formula: "NPV(Index + DM) = Dirty Bid",
      tip: "Equals Quoted Margin (QM) when trading at 100.00 par.",
      topic: "frn-analytics",
    },
    ask_dm: {
      short: "Discount Margin at Ask (bps over benchmark index).",
      detail: "Constant credit spread over the reference index solved from the live Ask dirty price.",
      formula: "NPV(Index + DM) = Dirty Ask",
      topic: "frn-analytics",
    },
    last_dm: {
      short: "Discount Margin at Last trade print (bps).",
      detail: "Constant credit spread over the reference index solved from the last executed trade price.",
      topic: "frn-analytics",
    },
    simple_margin_bps: {
      short: "Linear Simple Margin approximation of DM (bps).",
      detail: "Quick closed-form spread approximation amortizing discount/premium linearly over WAL.",
      formula: "QM + ((100 − Clean Curr) / WAL) × 100",
      topic: "frn-analytics",
    },
    spread_dur: {
      short: "FRN Credit Spread Duration (years).",
      detail: "Sensitivity of FRN dirty price to a 100 bps parallel widening in Discount Margin while holding benchmark index & projected coupons fixed. Typically close to WAL.",
      formula: "−(1/P) · ΔP / ΔDM  (±1 bp bump)",
      topic: "frn-analytics",
    },
    rate_dur: {
      short: "FRN Benchmark Interest-Rate Duration (years).",
      detail: "Sensitivity of FRN dirty price to a 100 bps shift in the benchmark index rate (bumping both forward and discount curves). Tiny (~0.00y on daily SOFR/UST FRNs; ~0.07–0.20y on 3M EURIBOR).",
      formula: "−(1/P) · ΔP / ΔIndex  (±1 bp bump)",
      topic: "frn-analytics",
    },
    cs01: {
      short: "Credit Spread 01 per 100 Current Face (FRNs).",
      detail: "Price change (in points per 100 Current Face) for a +1 bp widening in Discount Margin. Primary credit risk metric for FRNs.",
      formula: "Dirty (Curr) × Sprd Dur × 0.0001",
      topic: "frn-analytics",
    },
    next_reset_date: {
      short: "Next upcoming coupon reset / payment date for FRNs.",
      detail: "Date on which the next floating coupon period resets or fixes.",
      topic: "frn-analytics",
    },

    // ── Callable / Puttable (YTW) ───────────────────────────────────────────
    bid_ytw_icma: {
      short: "Yield to Worst at Bid (ICMA Annual %).",
      detail: "Lowest effective annual yield across maturity and all eligible call dates (capped/floored by any investor put dates). Key metric for callable corporate bonds trading near or above par.",
      formula: "min(YTM, YTC_1, YTC_2, ...)",
      topic: "callable-ytw",
    },
    ask_ytw_icma: {
      short: "Yield to Worst at Ask (ICMA Annual %).",
      detail: "Lowest effective annual yield at the live Ask price across maturity and eligible call/put dates.",
      topic: "callable-ytw",
    },
    last_ytw_icma: {
      short: "Yield to Worst at Last print (ICMA Annual %).",
      detail: "Lowest effective annual yield solved from the last executed trade price.",
      topic: "callable-ytw",
    },
    prev_close_ytw_icma: {
      short: "Yield to Worst at Previous Close (ICMA Annual %).",
      detail: "Lowest effective annual yield solved from the cached prior-day EOD close.",
      topic: "callable-ytw",
    },
    bid_ytw_street: {
      short: "Yield to Worst at Bid (Street / coupon-frequency %).",
      detail: "Lowest Street-convention yield across maturity and eligible call dates at the live Bid price (Bloomberg YAS YTW).",
      topic: "callable-ytw",
    },
    ask_ytw_street: {
      short: "Yield to Worst at Ask (Street / coupon-frequency %).",
      detail: "Lowest Street-convention yield across maturity and eligible call dates at the live Ask price.",
      topic: "callable-ytw",
    },
    last_ytw_street: {
      short: "Yield to Worst at Last print (Street %).",
      detail: "Lowest Street-convention yield solved from the most recent executed trade price.",
      topic: "callable-ytw",
    },
    bid_ytc_icma: {
      short: "Yield to Next / Best Call at Bid (ICMA Annual %).",
      detail: "Effective annual yield assuming the issuer redeems the bond on the call date producing the lowest yield at the current Bid price.",
      topic: "callable-ytw",
    },
    ask_ytc_icma: {
      short: "Yield to Next / Best Call at Ask (ICMA Annual %).",
      detail: "Effective annual yield to the worst call date solved at the current Ask price.",
      topic: "callable-ytw",
    },
    bid_ytp_icma: {
      short: "Yield to Put at Bid (ICMA Annual %).",
      detail: "Highest effective annual yield available to the holder by exercising a contractual investor put option at the current Bid price.",
      topic: "callable-ytw",
    },
    ask_ytp_icma: {
      short: "Yield to Put at Ask (ICMA Annual %).",
      detail: "Highest effective annual yield available by exercising an investor put option at the current Ask price.",
      topic: "callable-ytw",
    },
    workout_type: {
      short: "Binding redemption scenario driving YTW (MAT / CALL / PUT).",
      detail: "Shows whether Yield to Worst is realized at Maturity (MAT), an issuer Call date (CALL), or an investor Put date (PUT).",
      topic: "callable-ytw",
    },
    workout_date: {
      short: "Date of the binding YTW workout scenario.",
      detail: "Contractual date (maturity, call, or put) that produces the bond's Yield to Worst at the active quote.",
      topic: "callable-ytw",
    },
    workout_price: {
      short: "Redemption price at the binding YTW workout date.",
      detail: "Principal redemption price (e.g. 100.000 at maturity/par call, or 103.938 at first call) assumed in the YTW calculation.",
      topic: "callable-ytw",
    },
    mod_dur_worst: {
      short: "Modified Duration to the YTW workout date.",
      detail: "Duration calculated to the binding call/put/maturity date instead of final maturity. Much shorter than Mod Dur when a high-coupon callable bond trades above its call price.",
      topic: "callable-ytw",
    },
    dv01_worst: {
      short: "DV01 to the YTW workout date (per 100 Current Face).",
      detail: "Price sensitivity per +1 bp yield move evaluated to the binding workout date rather than final maturity.",
      formula: "Dirty (Curr) × ModDur (W) × 0.0001",
      topic: "callable-ytw",
    },
    next_call_date: {
      short: "Earliest upcoming issuer call date from ORE XML.",
      detail: "First future optional redemption date on which the issuer may call the bond (excluding make-whole calls).",
      topic: "callable-ytw",
    },
    next_call_price: {
      short: "Redemption price at the next issuer call date.",
      detail: "Contractual call price (% of par) effective on Next Call Date.",
      topic: "callable-ytw",
    },
    next_put_date: {
      short: "Earliest upcoming investor put date from ORE XML.",
      detail: "First future optional date on which bondholders may put the bond back to the issuer.",
      topic: "callable-ytw",
    },
    next_put_price: {
      short: "Redemption price at the next investor put date.",
      detail: "Contractual put price (% of par) effective on Next Put Date.",
      topic: "callable-ytw",
    },

    // ── Perpetual & Zero-Coupon / T-Bill ────────────────────────────────────
    current_yield_pct: {
      short: "Annual coupon divided by clean price (% p.a.).",
      detail: "Running cash income yield on a perpetual or AT1 bond (ignoring call price gain/loss). Useful alongside Yield to First Call (YTC) and Yield to Perpetuity.",
      formula: "(Annual Coupon / Clean Price) × 100",
      topic: "perpetual-at1",
    },
    bid_disc_rate: {
      short: "Bank Discount Rate at Bid (ACT/360 %) for T-Bills & zeros.",
      detail: "Standard U.S. Treasury Bill money-market discount quote measuring discount from par 100 on an ACT/360 basis.",
      formula: "((100 − Bid) / 100) × (360 / Days) × 100",
      topic: "zero-coupon-tbill",
    },
    ask_disc_rate: {
      short: "Bank Discount Rate at Ask (ACT/360 %) for T-Bills & zeros.",
      detail: "Standard U.S. Treasury Bill money-market discount quote calculated from the Ask clean price on an ACT/360 basis.",
      formula: "((100 − Ask) / 100) × (360 / Days) × 100",
      topic: "zero-coupon-tbill",
    },
    bid_bey: {
      short: "Bond-Equivalent Yield at Bid (31 CFR § 356 %) for T-Bills & zeros.",
      detail: "U.S. Treasury coupon-equivalent yield allowing apples-to-apples comparison between discount T-Bills/STRIPS and semi-annual coupon Treasury notes.",
      formula: "d ≤ 182: ((100−P)/P)×(365/d)  |  183–365: quadratic  |  >365: semi-annual",
      topic: "zero-coupon-tbill",
    },
    ask_bey: {
      short: "Bond-Equivalent Yield at Ask (31 CFR § 356 %) for T-Bills & zeros.",
      detail: "U.S. Treasury coupon-equivalent yield solved from the live Ask clean price.",
      formula: "31 CFR § 356 Appendix B (ACT/365 & semi-annual)",
      topic: "zero-coupon-tbill",
    },
    days_to_maturity: {
      short: "Actual calendar days from settlement date to maturity.",
      detail: "Exact day count used in Bank Discount Rate (ACT/360) and Bond-Equivalent Yield (BEY) formulas for US T-Bills and zero-coupon bonds.",
      formula: "Maturity Date − Settlement Date",
      topic: "zero-coupon-tbill",
    },

    // ── Fixed-to-Floating & PIK / PIK-Toggle ────────────────────────────────
    flip_date: {
      short: "Date when a Fixed-to-Floating bond switches from Fixed to Floating.",
      detail: "Exact boundary between the fixed `<LegData>` and floating `<LegData>` (e.g., 6NC5 or 11NC10 bank TLAC senior notes). Typically coincides with the par call date.",
      topic: "fixed-to-floating",
    },
    pik_rate_pct: {
      short: "Contractual or toggle Pay-in-Kind (PIK) interest rate (% p.a.).",
      detail: "Annual rate at which coupon interest capitalizes into principal on PIK and PIK-Toggle bonds (often +75 bps above the Cash coupon rate on PIK-Toggle notes).",
      topic: "pik-toggle",
    },
    final_accreted_factor: {
      short: "Projected final principal factor at maturity (including capitalized PIK).",
      detail: "Ratio of final maturity principal redemption to original face value. Equals 1.0000 for bullets and exceeds 1.0000 on capitalizing PIK bonds.",
      formula: "Final Redemption / Initial Notional",
      topic: "pik-toggle",
    },
    reset_coupon_pct: {
      short: "Projected post-reset fixed coupon (CMT/CMS benchmark + reset spread).",
      detail: "Forward coupon that takes effect on the bond's First Reset Date if not called, computed from the latest daily U.S. Treasury CMT yield (FixingStore) plus the contractual reset spread.",
      formula: "CMT_Rate + (Reset_Spread_bps / 100)",
      topic: "cmt-cms-reset",
    },
    reset_spread_bps: {
      short: "Contractual back-end reset spread over CMT/CMS benchmark (bps).",
      detail: "Fixed spread added to the 5Y or 10Y Treasury/Swap benchmark on each reset date if the issuer does not call the AT1 or corporate hybrid.",
      topic: "cmt-cms-reset",
    },
    extension_yield_icma_pct: {
      short: "Post-reset Extension Yield (ICMA Annual %) assuming the bond is NOT called.",
      detail: "Exact two-phase perpetuity yield (for PerpNC AT1s) or post-reset YTM (for dated hybrids) incorporating the projected CMT/CMS reset coupon beyond the First Reset Date.",
      formula: "NPV(Pre-Reset Fixed) + DF(Reset) × (100 × c_reset / y) = Dirty Price",
      topic: "cmt-cms-reset",
    },
    extension_pickup_bps: {
      short: "Yield pickup/give-up if extended vs. called at First Call (bps).",
      detail: "Difference between Extension Yield (ICMA) and Yield to First Call (YTC). Positive values mean extension pays more yield; negative values highlight extension risk.",
      formula: "(Ext Yld − YTC) × 100",
      topic: "cmt-cms-reset",
    },
    index_ratio: {
      short: "Daily CPI Index Ratio (Ref CPI / Base CPI) scaling principal & accrued cash.",
      detail: "Daily inflation uplift factor computed under the 3-month-lag Canadian model (31 CFR § 356 App. B for TIPS; Deutsche Finanzagentur / AFT for Bund€i & OAT€i). Multiplies clean price and real accrued interest to produce actual cash settlement proceeds.",
      formula: "Index Ratio = round(Ref_CPI(Settle) / Base_CPI, 5)",
      topic: "inflation-linked",
    },
    ref_cpi: {
      short: "Interpolated Daily Reference CPI level on the Settlement Date.",
      detail: "Linearly interpolated between the CPI index levels 3 months and 2 months prior to the settlement month using BLS CPI-U NSA (USCPI, 1982-84=100) or Eurostat HICP ex-Tobacco (EUHICPXT, 2025=100).",
      formula: "CPI(m−3) + ((d − 1) / N_m) × (CPI(m−2) − CPI(m−3))",
      topic: "inflation-linked",
    },
    infl_adj_dirty: {
      short: "Inflation-adjusted dirty settlement invoice per 100 original face.",
      detail: "Total cash paid/received at settlement for 100 original face of a TIPS or Bund€i: (Real Clean Price + Real Accrued) × Index Ratio.",
      formula: "(Clean_Real + Accrued_Real) × Index Ratio",
      topic: "inflation-linked",
    },
    breakeven_infl_pct: {
      short: "Implied Breakeven Inflation rate (BEI %) vs. matched nominal sovereign curve.",
      detail: "Spread between the matched-maturity nominal sovereign par yield (live U.S. Treasury CMT curve for TIPS, EUR CMS for Bund€i) and the linker's Real Yield. Represents the average annual inflation rate needed for the linker to match the nominal bond.",
      formula: "BEI = Nominal_Ref_Yield − Real_Yield",
      topic: "inflation-linked",
    },
    nominal_ref_yield_pct: {
      short: "Interpolated matched-maturity nominal sovereign benchmark yield (%).",
      detail: "Linearly interpolated from the live daily U.S. Treasury CMT Par Yield Curve (1Y–30Y) for USD TIPS or EUR 5Y/10Y sovereign yields for EUR linkers.",
      topic: "inflation-linked",
    },
    underlying_symbol: {
      short: "Underlying equity ticker for a Convertible Bond (e.g. BABA, COIN, MSTR, UBER, RIVN).",
      detail: "Streamed automatically via ref-counted IBKR TWS equity contracts (SMART routing) whenever a convertible bond is in the active watchlist.",
      topic: "convertible-bonds",
    },
    stock_price: {
      short: "Live or cached spot price of the convertible bond's underlying equity.",
      detail: "Updated live from IBKR TWS equity ticks (or manually via POST /v1/equities/quote or YAS Inspector override).",
      topic: "convertible-bonds",
    },
    parity: {
      short: "Conversion Value (Parity) per 100 face: Conversion Ratio × Stock Price.",
      detail: "Immediate equity value obtained by converting 100 face of the convertible bond into common shares/ADSs.",
      formula: "Parity = Conversion_Ratio_per_100 × Stock_Price",
      topic: "convertible-bonds",
    },
    conv_premium_pct: {
      short: "Conversion Premium (%): percentage excess of bond clean price over Parity.",
      detail: "Measures how much extra you pay above immediate equity conversion value for the downside protection of the bond floor.",
      formula: "((Clean_Price / Parity) − 1) × 100",
      topic: "convertible-bonds",
    },
    bond_floor: {
      short: "Straight credit Bond Floor (per 100 face) ignoring conversion optionality.",
      detail: "Exact QuantLib straight-bond clean price discounted at interpolated risk-free Treasury yield + issuer credit spread.",
      formula: "PV(Fixed Cashflows @ r_rf + credit_spread)",
      topic: "convertible-bonds",
    },
    cb_delta: {
      short: "Parity-normalized Equity Delta (0.00 to 1.00) from the Tsiveriotis-Fernandes binomial tree.",
      detail: "Sensitivity of convertible price to a 1-point move in Parity (exact in-tree Pelsser-Vorst Delta with zero barrier grid-shift noise). <0.40 = Bond-Like/Busted, 0.40–0.80 = Balanced, ≥0.80 = Equity-Like.",
      formula: "Δ = (∂P / ∂S) / Conversion_Ratio_per_100",
      topic: "convertible-bonds",
    },
    cb_implied_vol_pct: {
      short: "Implied Equity Volatility (%) backed out of the convertible bond's market price.",
      detail: "Solved via Brent root-finding on the Tsiveriotis-Fernandes binomial lattice matching the bond's quoted clean price (shown when trading above max(Bond Floor, Parity)).",
      topic: "convertible-bonds",
    },
    fx_pair: {
      short: "Dual-Currency FX settlement pair (e.g. USD-BRL, USD-IDR, USD-INR).",
      detail: "Denotes a local-currency bond whose coupons and principal are converted and settled in USD at an official central-bank FX fixing (BCB PTAX or ECB Daily Reference).",
      topic: "dual-currency-fx",
    },
    fx_spot: {
      short: "Latest official FX fixing rate (local currency units per 1 settlement USD).",
      detail: "Fetched from Banco Central do Brasil (PTAX for USD-BRL) or European Central Bank daily reference XML (USD-IDR, USD-INR, USD-MXN, USD-ZAR).",
      topic: "dual-currency-fx",
    },
    fx_breakeven_dep_pct: {
      short: "Annualized FX depreciation breakeven (%/yr) vs. matched-maturity U.S. Treasury.",
      detail: "How much the local denomination currency can weaken per year before the bond's USD return equals a matched-maturity U.S. Treasury yield.",
      formula: "((1 + y_local_ICMA) / (1 + y_UST_annual) − 1) × 100",
      topic: "dual-currency-fx",
    },
    fx_breakeven_rate: {
      short: "Maturity FX breakeven rate where USD total return matches a U.S. Treasury.",
      detail: "Spot FX rate compounded at the annual FX breakeven depreciation rate over remaining years to maturity.",
      formula: "FX_Spot × (1 + d_BE)^T",
      topic: "dual-currency-fx",
    },
    psa_speed: {
      short: "PSA prepayment speed (% of Public Securities Association benchmark) for Agency MBS.",
      detail: "100% PSA ramps CPR linearly from 0.2% in month 1 to 6.0% in month 30 and stays flat at 6.0% thereafter. Override in YAS Inspector to test contraction/extension risk.",
      formula: "CPR(age) = (PSA / 100) × min(6%, 6% × age / 30)",
      topic: "pass-through-mbs-abs",
    },
    cpr_pct: {
      short: "Conditional Prepayment Rate (% annualized unscheduled principal paydown) for ABS/MBS.",
      detail: "Annualized percentage of remaining mortgage/receivable principal prepaid each year; converted into Single Monthly Mortality SMM = 1 − (1 − CPR)^(1/12).",
      formula: "SMM = 1 − (1 − CPR)^(1/12)",
      topic: "pass-through-mbs-abs",
    },
    wac_pct: {
      short: "Weighted Average Coupon (%) of the underlying collateral mortgage pool.",
      detail: "Gross mortgage rate paid by underlying borrowers (exceeds the net MBS pass-through coupon by the servicing + guarantee fee, typically ~50–85 bps).",
      topic: "pass-through-mbs-abs",
    },
    i_spread_bps: {
      short: "Interpolated spread (bps) of prepayment-adjusted yield over matched-WAL U.S. Treasury.",
      detail: "Difference between the MBS/ABS Bond-Equivalent Yield (CBE) and the linearly interpolated live U.S. Treasury CMT yield at the security's prepayment-adjusted WAL.",
      formula: "(CBE_Yield − UST_CMT(WAL)) × 100",
      topic: "pass-through-mbs-abs",
    },

    // ── Credit Spreads (Phase 6.1) ──────────────────────────────────────────
    bid_g_spread: {
      short: "G-Spread at Bid (bps) over WAL-interpolated sovereign par curve.",
      detail: "Spread of the bond's Bid Street YTM over the linearly interpolated U.S. Treasury CMT (USD) or Euro Area AAA (EUR) par yield at the bond's Weighted Average Life (WAL).",
      formula: "(Bid YTM_Street − GovPar(WAL)) × 100",
      topic: "credit-spreads",
    },
    ask_g_spread: {
      short: "G-Spread at Ask (bps) over WAL-interpolated sovereign par curve.",
      detail: "Spread of the bond's Ask Street YTM over the linearly interpolated sovereign par yield at WAL.",
      formula: "(Ask YTM_Street − GovPar(WAL)) × 100",
      topic: "credit-spreads",
    },
    last_g_spread: {
      short: "G-Spread at Last print (bps) over WAL-interpolated sovereign par curve.",
      detail: "Spread of the bond's Last-trade Street YTM over the linearly interpolated sovereign par yield at WAL.",
      topic: "credit-spreads",
    },
    prev_close_g_spread: {
      short: "Prior-day EOD G-Spread (bps) from cached close & historical sovereign curve.",
      detail: "G-Spread computed from the bond's cached previous-close Street YTM and the sovereign par curve on that exact bar date (0 extra IBKR requests).",
      topic: "credit-spreads",
    },
    bid_z_spread: {
      short: "Zero-Volatility Spread (Z-Spread) at Bid (bps, Bloomberg convention).",
      detail: "Constant parallel spread added to every point on the bootstrapped sovereign zero-coupon spot curve such that the PV of all cashflows equals the Bid dirty price. Gold standard for amortizers & step-up bonds.",
      formula: "P_dirty = Σ CF_i · DF_gov(t_i) · (1 + z/f)^(−f·t_i)",
      topic: "credit-spreads",
    },
    ask_z_spread: {
      short: "Zero-Volatility Spread (Z-Spread) at Ask (bps, Bloomberg convention).",
      detail: "Constant coupon-frequency parallel spread over the sovereign zero curve matching the Ask dirty price.",
      topic: "credit-spreads",
    },
    last_z_spread: {
      short: "Zero-Volatility Spread (Z-Spread) at Last print (bps).",
      detail: "Constant coupon-frequency parallel spread over the sovereign zero curve matching the Last executed price.",
      topic: "credit-spreads",
    },
    prev_close_z_spread: {
      short: "Prior-day EOD Z-Spread (bps) from cached close & historical sovereign zero curve.",
      detail: "Zero-Volatility Spread computed on the bond's prior closing bar using the historical bootstrapped sovereign zero curve for that bar date.",
      topic: "credit-spreads",
    },
    t_spread_bps: {
      short: "T-Spread (bps) vs. the single nearest On-the-Run sovereign benchmark tenor.",
      detail: "Difference between the active Street YTM and the single closest OTR benchmark pillar (2Y, 3Y, 5Y, 7Y, 10Y, 20Y, 30Y) to the bond's WAL. Always read alongside the Bench column.",
      formula: "(YTM_Street − y_OTR(T*)) × 100",
      topic: "credit-spreads",
    },
    t_benchmark: {
      short: "Nearest On-the-Run sovereign benchmark tenor used for T-Spread.",
      detail: "Shows which single benchmark pillar (e.g. UST 5Y, UST 10Y, EUR AAA 7Y) is closest to the bond's WAL for T-Spread.",
      topic: "credit-spreads",
    },
    g_spread_worst: {
      short: "G-Spread to Worst (bps) evaluated to the binding YTW workout date.",
      detail: "For callable/puttable bonds priced to a Call or Put date, measures YTW (Street) minus the sovereign par yield interpolated to the workout date rather than final maturity.",
      topic: "credit-spreads",
    },
    z_spread_worst: {
      short: "Z-Spread to Worst (bps) solved on the truncated YTW workout cashflow leg.",
      detail: "Zero-Volatility Spread solved over the sovereign zero curve using the truncated cashflow schedule ending on the binding Call or Put date.",
      topic: "credit-spreads",
    },
    high_52w_g_spread: {
      short: "52-Week widest (highest) cached EOD G-Spread (bps).",
      detail: "Widest closing G-Spread observed across cached daily bars in the past 52 weeks (requires ≥20 cached bars with spreads populated).",
      topic: "credit-spreads",
    },
    low_52w_g_spread: {
      short: "52-Week tightest (lowest) cached EOD G-Spread (bps).",
      detail: "Tightest closing G-Spread observed across cached daily bars in the past 52 weeks.",
      topic: "credit-spreads",
    },
    spread_zscore_1y: {
      short: "1-Year G-Spread Z-Score (standard deviations from 1Y mean).",
      detail: "Measures how wide (cheap, positive σ) or tight (rich, negative σ) the current EOD G-Spread sits relative to its trailing 1Y daily distribution (computed when ≥20 bars exist and σ > 0.1 bps).",
      formula: "(G_now − μ_1Y) / σ_1Y   [≥ +1.5σ = Wide/Cheap, ≤ −1.5σ = Tight/Rich]",
      topic: "credit-spreads",
    },
    ytm_zscore_1y: {
      short: "1-Year YTM (ICMA) Z-Score (standard deviations from trailing 1Y mean).",
      detail: "Measures how high (cheap, positive σ) or low (rich, negative σ) the bond's current EOD ICMA YTM sits relative to its own 1-year daily yield distribution (requires ≥20 bars).",
      formula: "(YTM_now − μ_1Y) / σ_1Y",
      topic: "signals-and-alerts",
    },
    spread_per_dur: {
      short: "Credit efficiency ratio: Z-Spread (or G-Spread) per unit of Modified Duration (bps/yr).",
      detail: "Classic institutional credit efficiency metric showing how many basis points of credit spread you earn per year of interest-rate duration risk. Higher = more spread compensation per unit of duration.",
      formula: "Z-Spread (bps) / Modified Duration (yrs)",
      topic: "signals-and-alerts",
    },
    carry_rolldown_12m: {
      short: "12-Month Carry + Pull-to-Par + Sovereign Curve Roll-Down (%).",
      detail: "Expected 12-month total return assuming unchanged credit spreads and an unchanged sovereign yield curve (excluding reinvestment & rate shocks). Matches Phase 6.3 Horizon TRA (Carry + Roll-Down).",
      formula: "[(Dirty_orig(t+12M, y_0 + Δy_roll) + InterimCash) − Dirty_orig(t_0)] / Dirty_orig(t_0)",
      topic: "signals-and-alerts",
    },
  };

  // Contextual explanation when a cell is empty ('—') or shows a status pill
  function getCellHint(fieldKey, val, row) {
    if (!row) return null;

    if (fieldKey === "mkt_status" && val) {
      const s = String(val).toUpperCase();
      if (s.includes("DELAYED")) {
        return {
          title: `Feed: ${s}`,
          body: "IBKR TWS is running in MarketDataType=4 (Delayed-Frozen). Live real-time bond quotes require a paid IBKR fixed-income data subscription; otherwise IBKR serves 15-min delayed or last-frozen quotes.",
          topic: "ibkr-delayed-eod",
        };
      }
      if (s.includes("LIVE")) {
        return {
          title: "Feed: LIVE",
          body: "Receiving real-time streaming dealer quotes from IBKR TWS.",
        };
      }
      if (s.includes("MOCK")) {
        return {
          title: "Feed: MOCK",
          body: "Server started in offline simulator mode (FEED_MODE=mock). Quotes are synthetic for UI/API testing.",
        };
      }
      if (s.includes("EOD")) {
        return {
          title: "Feed: EOD (Cached)",
          body: "Showing prior-day closing price cached in SQLite (data/market_cache.db) — no live intraday tick received yet.",
          topic: "ibkr-delayed-eod",
        };
      }
    }

    const isEmpty = val === null || val === undefined || val === "";
    if (fieldKey === "chg_px" || fieldKey === "chg_pct" || fieldKey === "chg_ytm_bps") {
      if (!isEmpty) {
        const parts = [];
        if (row._chg_ref_px != null && row.prev_close != null) {
          const dp = Number(row.chg_px);
          const pct = row.chg_pct != null ? ` (${row.chg_pct >= 0 ? "+" : ""}${Number(row.chg_pct).toFixed(2)}%)` : "";
          parts.push(`Price: ${Number(row._chg_ref_px).toFixed(3)} vs Prev ${Number(row.prev_close).toFixed(3)} → ${dp >= 0 ? "+" : ""}${dp.toFixed(2)} pts${pct}`);
        }
        if (row._chg_ref_ytm != null && row.prev_close_ytm_icma != null && row.chg_ytm_bps != null) {
          const db = Number(row.chg_ytm_bps);
          parts.push(`YTM (ICMA): ${Number(row._chg_ref_ytm).toFixed(2)}% vs Prev ${Number(row.prev_close_ytm_icma).toFixed(2)}% → ${db >= 0 ? "+" : ""}${db.toFixed(1)} bp`);
        }
        if (parts.length) {
          return {
            title: `1D Move (${row._chg_src || "Live"} vs Prev Close)`,
            body: parts.join(" · "),
            topic: fieldKey === "chg_ytm_bps" ? "yield-conventions" : "ibkr-delayed-eod",
          };
        }
      } else {
        const missingPrev = row.prev_close == null;
        return {
          title: "1D Change Unavailable",
          body: missingPrev
            ? "No cached Prev Close yet. Run EOD SWEEP in Screener (S) or wait for TWS close tick."
            : "Waiting for a live intraday quote (Last, Bid, or Ask) to compare against cached Prev Close.",
          topic: "ibkr-delayed-eod",
        };
      }
    }
    if (!isEmpty) return null;

    if (fieldKey === "last" || fieldKey === "last_ytm_icma" || fieldKey === "last_ytm_street" || fieldKey === "last_dm" || fieldKey === "last_ytw_icma" || fieldKey === "last_ytw_street") {
      return {
        title: "Why is Last '—'?",
        body: "No executed trade print reported today. OTC sovereigns and Reg S / XS Eurobonds outside FINRA TRACE usually stream indicative Bid/Ask quotes without a Last print.",
        topic: "ibkr-last-missing",
      };
    }
    if (fieldKey === "high_52w_px" || fieldKey === "low_52w_px" || fieldKey === "high_52w_ytm_icma" || fieldKey === "low_52w_ytm_icma" || fieldKey === "range_52w") {
      return {
        title: "52W Data Not Cached Yet",
        body: "Requires at least 20 daily historical bars in SQLite. Click '1Y HISTORY' in the toolbar (or '1Y BACKFILL' in Screener) to fetch 1Y MIDPOINT bars from TWS.",
        topic: "ibkr-52w-backfill",
      };
    }
    const isFrn = String(row.leg_type || "").toLowerCase() === "floating";
    const frnOnly = new Set(["index_name", "index_rate", "quoted_margin_bps", "bid_dm", "ask_dm", "last_dm", "simple_margin_bps", "spread_dur", "rate_dur", "cs01", "next_reset_date"]);
    if (frnOnly.has(fieldKey) && !isFrn) {
      return {
        title: "FRN-Only Metric",
        body: "This bond has a Fixed coupon leg. Discount Margin, Spread Duration, and Benchmark Index fields apply only to Floating-Rate Notes (FRNs).",
        topic: "frn-analytics",
      };
    }
    const callOnly = new Set(["bid_ytc_icma", "ask_ytc_icma", "next_call_date", "next_call_price"]);
    if (callOnly.has(fieldKey) && !row.is_callable) {
      return {
        title: "Non-Callable Bond",
        body: "No optional issuer call schedule is encoded for this bond in ORE XML.",
        topic: "callable-ytw",
      };
    }
    const putOnly = new Set(["bid_ytp_icma", "ask_ytp_icma", "next_put_date", "next_put_price"]);
    if (putOnly.has(fieldKey) && !row.is_puttable) {
      return {
        title: "Non-Puttable Bond",
        body: "No investor put schedule is encoded for this bond in ORE XML.",
        topic: "callable-ytw",
      };
    }
    const zeroOnly = new Set(["bid_disc_rate", "ask_disc_rate", "bid_bey", "ask_bey"]);
    if (zeroOnly.has(fieldKey) && !row.is_zero_coupon) {
      return {
        title: "Zero-Coupon / T-Bill Metric",
        body: "Bank Discount Rate (ACT/360) and Bond-Equivalent Yield (BEY) apply to Zero-Coupon bonds, US Treasury Bills, and STRIPS.",
        topic: "zero-coupon-tbill",
      };
    }
    if (fieldKey === "current_yield_pct" && !row.is_perpetual) {
      return {
        title: "Perpetual Bond Metric",
        body: "Current Yield is populated primarily for Perpetual & PerpNC AT1 bonds alongside Yield to Perpetuity and YTC.",
        topic: "guide-perpetual",
      };
    }
    if (fieldKey === "flip_date" && !row.is_fixed_to_floating) {
      return {
        title: "Fixed-to-Floating Only",
        body: "Flip Date shows when a multi-leg bank TLAC note switches from Fixed coupon to Floating SOFR/EURIBOR.",
        topic: "guide-f2f",
      };
    }
    if ((fieldKey === "pik_rate_pct" || fieldKey === "final_accreted_factor") && !row.is_pik) {
      return {
        title: "PIK / PIK-Toggle Only",
        body: "This bond pays regular cash coupons rather than capitalizing interest into principal (PIK).",
        topic: "guide-pik",
      };
    }
    if (["reset_coupon_pct", "reset_spread_bps", "extension_yield_icma_pct", "extension_pickup_bps"].includes(fieldKey) && !row.is_cmt_reset) {
      return {
        title: "CMT / CMS Reset Bond Only",
        body: "Post-reset coupon and Extension Yield apply to AT1 CoCos and corporate hybrids that reset to a 5Y/10Y Treasury or Swap benchmark.",
        topic: "guide-cmt-reset",
      };
    }
    if (["index_ratio", "ref_cpi", "infl_adj_dirty", "nominal_ref_yield_pct", "breakeven_infl_pct"].includes(fieldKey) && !row.is_inflation_linked) {
      return {
        title: "Inflation-Linked (TIPS / Bund€i) Only",
        body: "Index Ratio, Ref CPI, and Breakeven Inflation apply only to CPI-indexed bonds (ORE LegType=CPI).",
        topic: "guide-ilb",
      };
    }
    if (["underlying_symbol", "stock_price", "parity", "conv_premium_pct", "bond_floor", "cb_delta", "cb_implied_vol_pct"].includes(fieldKey) && !row.is_convertible) {
      return {
        title: "Convertible Bond Only",
        body: "Parity, Bond Floor, Delta, and Implied Volatility apply only to Convertible Bonds linked to an underlying equity.",
        topic: "guide-convertible",
      };
    }
    if (["fx_pair", "fx_spot", "fx_breakeven_dep_pct", "fx_breakeven_rate"].includes(fieldKey) && !row.is_fx_linked) {
      return {
        title: "Dual-Currency / FX-Linked Only",
        body: "FX Pair, Spot Fixing, and FX Breakeven Depreciation apply to local-currency bonds that settle cashflows in USD.",
        topic: "guide-fx-linked",
      };
    }
    if (["psa_speed", "cpr_pct", "wac_pct", "i_spread_bps"].includes(fieldKey) && !row.is_pass_through) {
      return {
        title: "Pass-Through ABS / MBS Only",
        body: "PSA, CPR, Collateral WAC, and Matched-WAL I-Spread apply to Agency MBS and Pass-Through ABS securities.",
        topic: "guide-pass-through",
      };
    }
    return null;
  }

  // ── Plain-English Interactive Bond Playbooks (11 Structures) ──────────────
  const BOND_GUIDES = [
    {
      id: "guide-ilb",
      badge: "ILB",
      badgeCls: "mb-ilb",
      title: "Inflation-Linked Bonds (U.S. TIPS & Eurozone Bund€i)",
      preset: "ilb",
      presetLabel: "ILB / TIPS",
      whatItIs: "Government bonds whose principal and coupon cashflows grow automatically with consumer price inflation (U.S. CPI-U for TIPS, Eurozone HICP ex-Tobacco for Bund€i), with a statutory 100-par floor at maturity if deflation occurs.",
      howToUse: [
        "Switch to the <strong>ILB / TIPS</strong> preset to see Real Yield, matched-maturity Nominal Yield, <strong>BEI%</strong> (Breakeven Inflation), <strong>Idx Ratio</strong>, and <strong>Adj Dirty</strong> settlement cash side by side.",
        "Always quote in <strong>Real Clean Price</strong> (e.g. 98.50 — just like IBKR &amp; Bloomberg). The terminal multiplies by the live 3-month-lag Index Ratio (from official BLS / Eurostat APIs) to compute exact settlement cash.",
        "Open the right-hand <strong>YAS Calculator</strong> and override <code>Index Ratio</code> or <code>Nominal Ref %</code> to stress-test inflation scenarios or match a specific on-the-run nominal Treasury.",
      ],
      keyMetrics: ["index_ratio", "ref_cpi", "infl_adj_dirty", "breakeven_infl_pct", "nominal_ref_yield_pct"],
      watchOut: "The Yield column shows <strong>Real Yield</strong> (above inflation), not nominal yield. Add <strong>BEI%</strong> to compare apples-to-apples against a regular nominal Treasury.",
      yasTip: "Quoted in Real Clean Price (not multiplied by Index Ratio). Yield is Real Yield; override Index Ratio or Nominal Ref % below to test Breakeven Inflation (BEI).",
      examples: [
        { isin: "US91282CRE39", label: "10Y OTR TIPS 2.375% '36" },
        { isin: "DE0001030583", label: "Bund€i 0.10% '33" },
      ],
    },
    {
      id: "guide-convertible",
      badge: "CV",
      badgeCls: "mb-cv",
      title: "Convertible Bonds (Parity, Bond Floor & Greeks)",
      preset: "convertible",
      presetLabel: "CONV",
      whatItIs: "Corporate bonds that pay a low (or 0%) coupon in exchange for the right to convert principal into shares of the issuer's stock at a fixed Conversion Price — giving equity upside with a straight-bond downside floor.",
      howToUse: [
        "Click the <strong>CONV</strong> preset to watch the underlying stock price (streamed live via IBKR TWS), <strong>Parity</strong>, <strong>Conv Prem%</strong>, <strong>Bond Flr</strong>, <strong>CB Delta</strong>, and <strong>Impl Vol%</strong>.",
        "Read <strong>CB Delta</strong> (0.00–1.00) to gauge behavior: <code>&lt; 0.40</code> trades like a busted credit bond, <code>0.40–0.80</code> is balanced sweet-spot convexity, and <code>≥ 0.80</code> tracks the stock.",
        "In <strong>YAS Calculator</strong>, override <code>Stock Spot</code>, <code>Vol %</code>, or <code>Credit Spread (bps)</code> to recalculate Tsiveriotis-Fernandes Fair Value, Hedge Shares per $1k, and 130% Soft-Call status.",
      ],
      keyMetrics: ["underlying_symbol", "stock_price", "parity", "conv_premium_pct", "bond_floor", "cb_delta", "cb_implied_vol_pct"],
      watchOut: "In-the-money convertibles trading above 100 naturally show a <strong>negative straight-bond YTM</strong> — that's normal; focus on <strong>Conv Prem%</strong>, <strong>CB Delta</strong>, and <strong>Impl Vol%</strong> instead.",
      yasTip: "Underlying equity streams live on TWS. Override Stock Spot, Vol %, or Credit Spread (bps) below to see Tsiveriotis-Fernandes Fair Value, Delta & Implied Vol.",
      examples: [
        { isin: "US01609WBF86", label: "Alibaba 0.50% '31 (BABA)" },
        { isin: "US19260QAE70", label: "Coinbase 0.25% '30 (COIN)" },
      ],
    },
    {
      id: "guide-cmt-reset",
      badge: "RST",
      badgeCls: "mb-rst",
      title: "CMT / CMS Fixed-to-Fixed Reset Bonds (AT1 & Hybrids)",
      preset: "perp",
      presetLabel: "PERP / AT1",
      whatItIs: "Bank AT1 CoCos and corporate hybrids whose fixed coupon isn't fixed forever: if the issuer doesn't call on the First Reset Date, the coupon resets every 5 or 10 years to a live Treasury (CMT) or Swap (CMS) rate plus a fixed contractual spread.",
      howToUse: [
        "Use the <strong>PERP / AT1</strong> preset to compare <strong>Cpn%</strong> (today), <strong>Reset Cpn%</strong> (projected using live U.S. Treasury CMT rates), <strong>Bid YTC</strong> (if called), and <strong>Ext Yld%</strong> (if extended).",
        "Check <strong>Call vs Extension</strong> in the YAS Inspector: if <code>Reset Cpn%</code> jumps well above today's coupon, the issuer has a <strong>High Call Incentive</strong>; if it drops sharply, watch for <strong>Extension Risk</strong>.",
        "Use the <code>CMT Override %</code> input in <strong>YAS Calculator</strong> to test +100 bps or −100 bps Treasury rate moves on Extension Yield.",
      ],
      keyMetrics: ["reset_coupon_pct", "reset_spread_bps", "extension_yield_icma_pct", "extension_pickup_bps"],
      watchOut: "Never judge an AT1 solely by Yield-to-First-Call (YTC) — always compare <strong>YTC</strong> against <strong>Ext Yld%</strong> in case the issuer skips the call.",
      yasTip: "Resets to CMT + spread if not called. Override the CMT Rate % below to stress-test Reset Coupon, Extension Yield, and Call Incentive.",
      examples: [
        { isin: "USP1027DHQ71", label: "BancoEstado 7.95% Perp AT1" },
        { isin: "USN15516AF97", label: "Braskem 12.004% 2081 Hybrid" },
      ],
    },
    {
      id: "guide-fx-linked",
      badge: "FX→USD",
      badgeCls: "mb-fx",
      title: "Dual-Currency / FX-Linked Eurobonds (Local → USD)",
      preset: "all",
      presetLabel: "ALL",
      whatItIs: "Supranational Eurobonds (IBRD, CAF, EBRD) denominated in an emerging-market currency (BRL, IDR, INR) where every coupon and principal payment is converted and wired in USD using an official central bank FX fixing (BCB PTAX / ECB).",
      howToUse: [
        "Quotes are % of <strong>local-currency par</strong> (e.g. 92.50% of BRL face) and the standard YTM column shows the exact <strong>local-currency yield</strong>.",
        "Open <strong>YAS Calculator</strong> to inspect the live central-bank <strong>FX Spot</strong>, exact <strong>USD Dirty Cash per 1k local face</strong>, and the <strong>FX Breakeven</strong> cushion vs. a matched U.S. Treasury.",
        "Enter an <code>Annual FX Depr %</code> (e.g. <code>5.0</code> for 5%/yr BRL weakening) or custom <code>FX Spot</code> in YAS to see your stressed <strong>USD-Equivalent Yield</strong>.",
      ],
      keyMetrics: ["fx_pair", "fx_spot", "fx_breakeven_dep_pct", "fx_breakeven_rate"],
      watchOut: "A 13.8% BRL yield isn't a free lunch — check <strong>FX BE%/y</strong> (how much BRL can depreciate per year before you underperform a regular U.S. Treasury).",
      yasTip: "Quoted in local-currency % of par; settles in USD via BCB PTAX / ECB FX. Enter Annual FX Depr % below to compute hedged/stressed USD-equivalent yield.",
      examples: [
        { isin: "XS2285181074", label: "IBRD 5.75% '28 (BRL→USD)" },
        { isin: "XS2798262999", label: "CAF 7.50% '30 (INR→USD)" },
      ],
    },
    {
      id: "guide-pass-through",
      badge: "MBS",
      badgeCls: "mb-mbs",
      title: "Pass-Through ABS & Dynamic-Prepayment MBS",
      preset: "risk",
      presetLabel: "YIELD & RISK",
      whatItIs: "Mortgage-Backed Securities (Fannie Mae UMBS) and future-flow Asset-Backed Securities (Chile Electricity PEC, Rio Oil) that pay back principal every month/quarter according to a live trustee Pool Factor and borrower prepayment speeds (PSA / CPR).",
      howToUse: [
        "Open any MBS/ABS in <strong>YAS Calculator</strong> to see its prepayment-adjusted <strong>CBE Yield</strong>, <strong>WAL</strong>, <strong>ModDur</strong>, <strong>Pool Factor</strong>, and matched-WAL <strong>I-Spread</strong> vs. live U.S. Treasuries.",
        "Test prepayment risk right inside YAS: raise <code>PSA</code> from <code>150</code> → <code>400</code> (or enter a flat <code>CPR %</code>) to see WAL contract immediately.",
        "When monthly trustee remittance notices arrive, update any pool's live factor via <code>POST /v1/pools/factor</code> without editing XML files.",
      ],
      keyMetrics: ["psa_speed", "cpr_pct", "wac_pct", "i_spread_bps", "factor", "wal"],
      watchOut: "<strong>Negative convexity:</strong> faster prepayments <em>boost</em> yield on Discount MBS (&lt; 100) because you get par back sooner, but <em>hurt</em> yield on Premium MBS (&gt; 100)!",
      yasTip: "Enter PSA (e.g. 150, 300) or flat CPR % below to stress-test WAL contraction, negative convexity, and matched-WAL I-Spread.",
      examples: [
        { isin: "US31418EV807", label: "FNMA 5.50% '53 Pool MA5138" },
        { isin: "US16882LAA08", label: "Chile PEC 5.58% '35 ABS" },
      ],
    },
    {
      id: "guide-frn",
      badge: "FRN",
      badgeCls: "mb-frn",
      title: "Floating-Rate Notes (SOFR, EURIBOR & UST FRNs)",
      preset: "frn",
      presetLabel: "FRN",
      whatItIs: "Bonds whose coupon resets every quarter to a floating benchmark (USD SOFR, EURIBOR 3M, or 13W U.S. T-Bill) plus a fixed Quoted Margin — so they carry very low interest-rate duration while still paying credit spread.",
      howToUse: [
        "Click the <strong>FRN</strong> preset to focus on <strong>Index</strong>, live central-bank <strong>Idx Rate</strong>, <strong>QM (bps)</strong>, <strong>Bid/Ask DM</strong> (Discount Margin), and dual durations (<strong>Sprd Dur</strong> vs. tiny <strong>Rate Dur</strong>).",
        "Click <strong>FIXINGS</strong> in the toolbar (or <code>POST /v1/rates/fixings/refresh</code>) to pull fresh official NY Fed SOFR, Bundesbank/ECB EURIBOR, and US Treasury 13W T-Bill rates.",
        "In <strong>YAS Calculator</strong>, switch Quote Type to <code>Discount Margin (bps)</code> to price an FRN forward from a target spread, or check <code>Use Forward Curve (Z-DM)</code> if TWS rate futures are loaded.",
      ],
      keyMetrics: ["index_name", "index_rate", "quoted_margin_bps", "bid_dm", "spread_dur", "rate_dur"],
      watchOut: "Always separate <strong>Spread Duration</strong> (credit risk, ~years to maturity) from <strong>Rate Duration</strong> (interest-rate risk, ~time to next reset, often &lt; 0.25y).",
      yasTip: "Discount Margin (DM) is the FRN equivalent of yield spread. Spread Duration measures credit risk; Rate Duration stays tiny (~next reset).",
      examples: [
        { isin: "US459058KX08", label: "IBRD SOFR FRN '31" },
        { isin: "US91282CPX38", label: "UST 2Y FRN '28 (13W Bill)" },
      ],
    },
    {
      id: "guide-f2f",
      badge: "F2F",
      badgeCls: "mb-f2f",
      title: "Fixed-to-Floating Multi-Leg Bank TLAC Notes",
      preset: "callable",
      presetLabel: "CALL / YTW",
      whatItIs: "Senior bank notes (JPM, GS, MS, BAC, Barclays) structured as N-year Fixed-rate bonds that flip to a 1-year Floating SOFR/EURIBOR tail on the Flip Date — almost always paired with an issuer par call on that exact Flip Date.",
      howToUse: [
        "Use the <strong>CALL / YTW</strong> preset to compare <strong>Bid YTC</strong> (call at Flip Date) against full-maturity yield.",
        "Before the <strong>Flip Date</strong>, the terminal projects the floating tail at current SOFR + spread and computes exact YTM &amp; YTC; once settlement passes the Flip Date, it transitions automatically into a pure FRN Discount Margin solver.",
        "Inspect the <strong>Cashflows</strong> tab in the right-hand Inspector to see the exact Fixed leg ending and Floating leg beginning on the Flip Date.",
      ],
      keyMetrics: ["flip_date", "bid_ytc_icma", "bid_ytw_icma", "quoted_margin_bps"],
      watchOut: "Banks almost always call TLAC notes on the Flip Date because the final 1-year floating tail loses regulatory TLAC eligibility — so <strong>YTC</strong> is usually the market trading metric.",
      yasTip: "Fixed coupon flips to Floating SOFR/EURIBOR on the Flip Date (usually paired with a par Call). Compare YTC vs. YTM in the Option Yield table below.",
      examples: [
        { isin: "US46647PBE51", label: "JPM 2.739% '30 (11NC10)" },
        { isin: "US38141GB292", label: "Goldman Sachs 5.049% '30" },
      ],
    },
    {
      id: "guide-pik",
      badge: "PIK-T",
      badgeCls: "mb-pik",
      title: "PIK & PIK-Toggle Bonds (Capitalizing Principal)",
      preset: "accrual",
      presetLabel: "ACCRUAL",
      whatItIs: "High-yield or restructured bonds where the issuer can pay interest in additional bond principal ('Payment-in-Kind') instead of cash — usually at a +75 bps coupon step-up — compounding the final maturity redemption above 100.",
      howToUse: [
        "Open any <code>PIK</code> or <code>PIK-T</code> bond in <strong>YAS Calculator</strong> and use the <strong>PIK Election</strong> dropdown to switch live between <code>Contractual XML</code>, <code>Cash Election</code>, and <code>PIK Capitalize</code>.",
        "Watch how <strong>YTM</strong>, <strong>Final Accreted Factor</strong> (&gt; 1.0000), and <strong>ModDur</strong> shift instantly between Cash vs. PIK.",
        "Open the <strong>Cashflows</strong> tab to see interim cashflows drop to zero during PIK periods while the final principal redemption compounds upward.",
      ],
      keyMetrics: ["pik_rate_pct", "final_accreted_factor", "factor", "bid_ytm_icma"],
      watchOut: "PIK bonds have <strong>higher duration and convexity</strong> than cash-pay bonds of the same maturity because more total return is back-loaded into the accreted final redemption.",
      yasTip: "Use the PIK Election dropdown below to toggle between Contractual, Cash-pay, and PIK-capitalize from today forward and compare Final Accreted Factor.",
      examples: [
        { isin: "XS3049411971", label: "LHMC Finco 8.625%/9.375% PIK-T" },
        { isin: "US53222MAC64", label: "Light SA 2.26% '37 PIK" },
      ],
    },
    {
      id: "guide-callable",
      badge: "CALL",
      badgeCls: "mb-call",
      title: "Callable & Puttable Bonds (YTW / YTC / YTP)",
      preset: "callable",
      presetLabel: "CALL / YTW",
      whatItIs: "Bonds where the issuer holds the right to redeem early at preset call prices (Callable) or the investor holds the right to sell back early (Puttable).",
      howToUse: [
        "Click the <strong>CALL / YTW</strong> preset to inspect <strong>Bid YTW</strong> (Yield to Worst), <strong>Workout</strong> scenario (Call vs. Maturity), <strong>Wk Date</strong>, and <strong>Dur (W)</strong> (Workout Duration).",
        "Remember the rule: when a callable bond trades at a <strong>premium</strong> (above call price), YTC &lt; YTM so <strong>YTW = YTC</strong>; at a deep discount, <strong>YTW = YTM</strong>.",
        "Scroll to the bottom of <strong>YAS Calculator</strong> to view the complete <strong>Option &amp; Maturity Yield Breakdown</strong> table across every call/put date.",
      ],
      keyMetrics: ["bid_ytw_icma", "bid_ytc_icma", "workout_type", "workout_date", "mod_dur_worst"],
      watchOut: "Don't hedge a premium callable bond with Maturity Duration — use <strong>Dur (W)</strong> (Workout Modified Duration) to avoid over-hedging.",
      yasTip: "Check the Option & Maturity Yield Breakdown table at the bottom of the results to see which call/put date governs Yield to Worst (YTW).",
      examples: [
        { isin: "USU8531HAC44", label: "SpaceX / EchoStar Callable" },
        { isin: "US92857WBQ24", label: "Vodafone 7.00% '79 Hybrid" },
      ],
    },
    {
      id: "guide-perpetual",
      badge: "PERP",
      badgeCls: "mb-perp",
      title: "Perpetual & PerpNC AT1 Bonds (No Final Maturity)",
      preset: "perp",
      presetLabel: "PERP / AT1",
      whatItIs: "Undated bonds with no final maturity date — coupons continue forever unless the issuer exercises a Call date (e.g. PerpNC5).",
      howToUse: [
        "Click the <strong>PERP / AT1</strong> preset to view <strong>Curr Yld</strong> (Annual Coupon / Clean Price), <strong>Bid YTC</strong>, <strong>Ext Yld%</strong> (for CMT-reset AT1s), and <strong>Bid YTW</strong> (worst of Call vs. Perpetuity).",
        "Perpetual yields are solved with an <strong>exact closed-form perpetuity equation</strong> (zero 100-year truncation error).",
      ],
      keyMetrics: ["current_yield_pct", "bid_ytc_icma", "bid_ytw_icma", "workout_type"],
      watchOut: "WAL is blank (<code>—</code>) by definition because principal is never contractually required to be repaid unless called.",
      yasTip: "Undated security: Y-Perp uses an exact closed-form perpetuity solver. Compare Current Yield, YTC, and Extension Yield (if CMT-resettable).",
      examples: [
        { isin: "US404280DT33", label: "HSBC 8.00% Perp AT1" },
        { isin: "USH42097FV46", label: "UBS 6.875% Perp AT1" },
      ],
    },
    {
      id: "guide-zero",
      badge: "ZERO",
      badgeCls: "mb-zero",
      title: "Zero-Coupon Bonds, U.S. T-Bills & STRIPS",
      preset: "discount",
      presetLabel: "T-BILL / ZERO",
      whatItIs: "Securities that pay zero interim coupons and mature at 100 par — including U.S. Treasury Bills (&le; 1Y), Treasury STRIPS, and 0% German Bunds.",
      howToUse: [
        "Open the default <strong>US TREASURIES</strong> tab and click <strong>SYNC US-T</strong> anytime to pull fresh official active Bills, Notes, Bonds, FRNs, and OTR TIPS directly from the U.S. Treasury Fiscal Data API (matured bills auto-prune after 7 days).",
        "Switch to the <strong>T-BILL / ZERO</strong> preset to see <strong>Days</strong>, <strong>Bid Disc%</strong> (ACT/360 Bank Discount Rate), and <strong>Bid BEY%</strong> (31 CFR § 356 Bond-Equivalent Yield).",
        "In <strong>YAS Calculator</strong>, you can also enter a <code>Discount Rate (ACT/360 %)</code> or <code>BEY (%)</code> directly in Quote Type to solve for the exact dollar price.",
      ],
      keyMetrics: ["days_to_maturity", "bid_disc_rate", "bid_bey", "bid_ytm_icma"],
      watchOut: "U.S. T-Bills under 182 days use simple-interest 365/366-day BEY; bills over 182 days automatically switch to the exact quadratic 31 CFR § 356 semi-annual BEY formula.",
      yasTip: "Zero-coupon instrument: switch Quote Type to Discount Rate (ACT/360 %) or Bond-Equivalent Yield (%) to price forward from a yield quote.",
      examples: [
        { isin: "US912797UD79", label: "US T-Bill Mar '27" },
        { isin: "US912803CK74", label: "US Treasury STRIP '31" },
      ],
    },
  ];

  // ── Terminal Tools & Workflows Guides (PORT, SWITCH, HORIZON, CRV, ALERTS, ONBOARD) ──
  const TOOL_GUIDES = [
    {
      id: "tool-port",
      badge: "PORT · O",
      badgeCls: "mb-ilb",
      toolAction: "port",
      toolLabel: "Open PORT (O)",
      guideUrl: "/guides/port",
      guideLabel: "Full PORT Math & Handbook",
      title: "PORT — Portfolio Risk, Cashflow Ladder & IBKR Trade Ledger (FIFO P&L)",
      whatItIs: "A 100% browser-local fixed-income portfolio workstation with two integrated modes: (1) Risk & Cashflow Ladder for live $DV01, KRDs, DV01-weighted YTM/Spreads, and upcoming coupon/principal ladders; and (2) Trade Ledger & P&L for uploading IBKR Flex Query XML or CSV trade exports to calculate exact FIFO fixed-income P&L across Bonds and T-Bills.",
      howToUse: [
        "<strong>Mode 1 — Risk &amp; Ladder:</strong> Press <code>O</code> (or click <code>PORT</code>) and enter <strong>Face (Orig)</strong> and optional <strong>Avg Cost</strong> on any bonds in the active watchlist tab (or click <code>EQUAL 100K ALL</code>). Holdings persist strictly in browser <code>localStorage</code> with JSON Export/Import and never access your IBKR account.",
        "<strong>Mode 2 — Trade Ledger &amp; P&amp;L (Strictly Ephemeral):</strong> Switch to <strong>TRADE LEDGER &amp; P&amp;L</strong> inside <code>PORT</code> and drop one or more <strong>IBKR Flex Query XML or CSV/TSV</strong> files — supporting <strong>Trades only</strong>, <strong>Trades + CorporateActions</strong>, <strong>Trades + CashTransactions</strong>, or <strong>all three</strong> (combined in one Activity Flex XML or dropped as separate files). Files live <strong>strictly in RAM for your active session</strong> (never saved to <code>localStorage</code>, disk, or server cache — closing/reloading wipes everything). Non-FI rows, summary/order duplicates, and trade-linked <code>PURCHASE ACCRUED INT</code> rows are filtered automatically.",
        "<strong>Lossless Cancel &amp; Rebook Handling:</strong> IBKR <code>TradeCancel</code> adjustment triplets (original fill + cancel + rebooked fill) are consolidated automatically without double-counting quantity or losing the original commission.",
        "<strong>Actual Broker Corporate Actions &amp; Cash Override Inferred Schedules:</strong> When <code>&lt;CorporateActions&gt;</code> is provided, real T-Bill maturities (<code>TM</code>), early full calls (<code>BM</code>), and 2-step cash tenders (<code>TO</code> → contra <code>- TENDER</code> ISIN → <code>BM</code> at actual tender price, e.g. <code>101.00</code>/<code>101.75</code>) override par-100 maturity — and unpaid past-maturity bonds inside the statement window trigger a <code>PAST_MATURITY</code> default warning. When <code>&lt;CashTransactions&gt;</code> is provided, actual <code>Bond Interest Received</code>, <code>Partial Principal Payment</code> amortizations, and bond <code>Withholding Tax</code> (tagged <code>IBKR CASH</code>) override ORE-inferred coupons inside the cash window (catching missed coupons as <code>$0</code>). Outside broker windows, the engine seamlessly falls back to <code>ORE</code>, <code>TBILL</code>, or <code>EST</code> schedules.",
        "<strong>Filters, Combined-by-Security &amp; Widescreen:</strong> Toggle <strong>COMBINED ACROSS ACCTS</strong> in <em>By Security</em> to track any security's total performance across all accounts without the Account column; filter by any single <strong>Account</strong>, single <strong>Security</strong>, <strong>BOND/BILL</strong>, or <strong>Timeframe</strong> (<code>1M / 3M / 6M / YTD / From → To</code>); and expand/minimize with <strong>⛶ WIDE</strong>.",
        "<strong>Additive Annualized Return (RoAIC) &amp; Risk-Free Excess Return (PME Alpha):</strong> Because 10% in 10 days ≠ 10% in 10 years, every lot, security, and account computes <strong>Ann %</strong> = <code>Total P&amp;L / Dollar-Years</code> (Modified Dietz capital-time, 100% additive across securities via <strong>Contrib</strong> — handling rolled T-Bills without distortion) plus <strong>XIRR</strong>, and compares every lot in its <strong>native currency</strong> against a selectable historical risk-free benchmark (<code>3M T-BILL</code>, <code>MATCHED T-BILL</code>, or <code>SOFR / €STR</code>) to compute <strong>Excess $</strong> and <strong>Excess Ann % (Alpha)</strong>.",
        "<strong>Interactive P&amp;L &amp; Price Evolution Chart:</strong> Open <strong>EVOLUTION CHART</strong> (or click <strong>EVO</strong> on any account or security row) to plot daily cumulative P&amp;L vs. Risk-Free Benchmark, Excess Alpha ($), Price vs. Carry decomposition, or (for a single security) daily cached EOD <strong>Clean Price vs. FIFO Avg Cost</strong> with Buy, Sell, Coupon, and Maturity markers.",
        "<strong>Bridge Open Positions → Live Risk:</strong> Pick any account in Trade Ledger and click <strong>LOAD OPEN → RISK &amp; LADDER</strong> to populate its live open holdings directly into Risk &amp; Ladder for instant <code>$DV01</code>, KRDs, and cashflow projections.",
      ],
      watchOut: "<strong>Fixed-Income Total P&amp;L ≠ Price Difference:</strong> True economic P&amp;L equals <code>Clean Price P&amp;L + Net Carry (Sell/Cur Accrued + Interim Coupons − Buy Accrued) + Commissions/Taxes</code>. If a sell has no prior buy in the uploaded file (opened in an earlier year), it is flagged as <strong>Unmatched</strong> rather than distorting P&amp;L — upload the prior year's Flex file alongside it to complete the FIFO chain.",
      topic: "trade-ledger-fifo",
    },
    {
      id: "tool-switch",
      badge: "SWITCH · P",
      badgeCls: "mb-frn",
      toolAction: "pair",
      toolLabel: "Open SWITCH (P)",
      title: "FIHG — Relative-Value Pair / Switch Analyzer",
      whatItIs: "Evaluates rotating out of Bond A (Sell) into Bond B (Buy) using amortizer-safe Original-Face DV01/CS01 hedge ratios, executable Bid/Ask cash outlay, and 1-year historical pair spread charts with ±1σ / ±2σ statistical bands.",
      howToUse: [
        "Press <code>P</code> (or right-click any bond row → <strong>Compare in RV Switch...</strong>) and select Sell Leg A and Buy Leg B.",
        "Choose sizing mode: <strong>DV01-Neutral</strong> (keeps dollar rate risk unchanged), <strong>CS01-Neutral</strong> (for FRNs), <strong>Cash-Neutral</strong> ($0 net cash), or <strong>Equal Face</strong>.",
        "Inspect the 1Y historical spread chart (<code>YTM ICMA</code>, <code>G-Spread</code>, <code>Z-Spread</code>, or <code>Clean Price</code>) and Pair Z-Score to verify whether today's pickup is historically attractive.",
      ],
      watchOut: "Always use <strong>EXECUTABLE</strong> mode (Sell hits Bid, Buy lifts Ask) before trading so bid-ask crossing costs are included in Net Cash and Yield Pickup.",
      topic: "rv-pair-switch",
    },
    {
      id: "tool-horizon",
      badge: "HORIZON · TRA",
      badgeCls: "mb-call",
      toolAction: "horizon",
      toolLabel: "Open Inspector",
      title: "TRA — Horizon & Scenario Total-Return Analysis",
      whatItIs: "Breaks finite holding-period total return (3M / 6M / 12M / 24M) across −100 to +100 bps rate/spread shocks into 4 exact Original-Face components: Carry + Pull-to-Par, Reinvestment Income, Sovereign Curve Roll-Down, and Shock P&L.",
      howToUse: [
        "Click any bond row and switch to the <strong>HORIZON</strong> tab inside the right-hand Inspector.",
        "Adjust horizon months, reinvestment rate (defaults to live <code>USD-SOFR</code> / <code>EUR-€STR</code>), and curve roll-down toggle.",
        "Check the <strong>Breakeven Widening (+X bps)</strong> badge to see how many basis points yields can widen over the holding period before total return turns negative.",
      ],
      watchOut: "Evaluated strictly in <strong>Original Face</strong> so interim amortizations are reinvested cleanly and never double-counted or dropped.",
      topic: "horizon-tra",
    },
    {
      id: "tool-crv",
      badge: "CURVES · K / V",
      badgeCls: "mb-rst",
      toolAction: "crv",
      toolLabel: "Open CRV (K)",
      title: "CRV & CRVF — Sovereign Yield Curves & Relative-Value Scatter",
      whatItIs: "Monitors free official daily USD Treasury CMT (1M–30Y) and EUR ECB AAA Par & Zero curves (<code>K</code>) and plots your watchlist or entire catalog on an interactive scatter (<code>V</code>) of YTM, G-Spread, or Z-Spread vs. Duration/WAL.",
      howToUse: [
        "Press <code>K</code> to view the live Par and bootstrapped Zero curves, historical curve overlays (1W / 1M / 3M / 1Y), and click <strong>SYNC CURVES</strong> to refresh official feeds &amp; recompute historical spreads.",
        "Press <code>V</code> to open <strong>CRVF Scatter</strong>, switch Y-axis between <code>YTM</code>, <code>G-Spread</code>, and <code>Z-Spread</code>, and spot bonds sitting rich/cheap relative to issuer peers.",
      ],
      watchOut: "Z-Spread and Key-Rate Durations require cached sovereign curves — run <strong>SYNC CURVES</strong> once if spreads appear blank.",
      topic: "credit-spreads",
    },
    {
      id: "tool-alerts",
      badge: "ALERTS · A",
      badgeCls: "mb-pik",
      toolAction: "alerts",
      toolLabel: "Open ALERTS (A)",
      title: "ALERTS — Local Live Price, Yield & Spread Triggers",
      whatItIs: "Browser-local threshold alerts evaluated live on every WebSocket tick (<code>Bid</code>, <code>Ask</code>, <code>Bid YTM</code>, <code>G-Spread</code>, <code>Z-Spread</code>) with configurable cooldown, One-Shot mode, row pulse, and optional Desktop Notifications.",
      howToUse: [
        "Press <code>A</code> or right-click any bond row → <strong>Set Alert...</strong> to create a rule.",
        "Click <strong>DESKTOP NOTIF</strong> inside the Alerts modal if you want OS-level notifications while working in another window.",
      ],
      watchOut: "Alerts run live in your open browser tab and are stored strictly in <code>localStorage</code>.",
      topic: "signals-and-alerts",
    },
    {
      id: "tool-xml-service",
      badge: "XML SVC · X",
      badgeCls: "mb-cv",
      toolAction: "xmlsvc",
      toolLabel: "Open XML SVC (X)",
      title: "XML SVC — Remote Bond XML Service & Dealer EOD CSV Importer",
      whatItIs: "Connect to an optional external Bond XML Service to search and stream extra bonds in RAM-only ephemeral mode, request missing ISINs, or import external dealer EOD price CSVs into local SQLite.",
      howToUse: [
        "Press <code>X</code> (or click <code>XML SVC</code> in the toolbar / <code>⋮ → Remote XML Service</code>) to connect an external XML Service URL &amp; API key.",
        "Search any ISIN or ticker in the top bar — remote matches appear with a <code>CLOUD</code> badge and fetch into RAM on click, while unlisted 12-char ISINs offer an inline <code>REQ XML</code> button.",
        "Use <code>⋮ → Import EOD Prices (CSV)</code> to load dealer runs for illiquid bonds not quoted on your broker feed.",
      ],
      watchOut: "Remotely fetched XMLs and API keys stay strictly in process memory (never written to disk) and clear immediately on Sign Out or server shutdown.",
      topic: "xml-service-and-eod",
    },
  ];

  function getRowGuides(row) {
    if (!row) return [];
    const byId = Object.fromEntries(BOND_GUIDES.map(g => [g.id, g]));
    const out = [];
    const add = (id) => { if (byId[id] && !out.includes(byId[id])) out.push(byId[id]); };
    if (row.is_inflation_linked) add("guide-ilb");
    if (row.is_convertible) add("guide-convertible");
    if (row.is_fx_linked) add("guide-fx-linked");
    if (row.is_pass_through) add("guide-pass-through");
    if (row.is_cmt_reset) add("guide-cmt-reset");
    if (row.is_fixed_to_floating) add("guide-f2f");
    if (row.is_pik) add("guide-pik");
    if (String(row.leg_type || "").toLowerCase() === "floating") add("guide-frn");
    if (row.is_perpetual && !row.is_cmt_reset) add("guide-perpetual");
    if (row.is_zero_coupon) add("guide-zero");
    if ((row.is_callable || row.is_puttable) && out.length === 0) add("guide-callable");
    return out;
  }

  // ── Calculations & Conventions Guide ──────────────────────────────────────
  const CONCEPTS = [
    {
      id: "yield-conventions",
      badge: "FIXED INCOME CORE",
      title: "Street YTM vs. ICMA Effective Annual YTM",
      summary: "Why two screens can show yields 60+ bps apart on the exact same bond and price — and why Open Bond Terminal always displays both.",
      formula: "y_ICMA = (1 + y_Street / freq)^freq − 1",
      bullets: [
        "<strong>Street YTM (St%):</strong> Compounded at the bond's contractual coupon frequency (e.g. semi-annual for USD bonds). Matches <strong>Bloomberg YAS</strong> and QuantLib <code>BondFunctions::bondYield</code>.",
        "<strong>ICMA Annual YTM (ICMA%):</strong> Compounded once per year (effective annual rate). Matches <strong>ICMA Eurobond convention</strong>, local EM <code>TIR</code>, and closely tracks spreadsheet <code>XIRR</code>.",
        "<strong>Worked example (BUEPRO 6.625% 2037 @ 67.50, settle 2026-12-08):</strong> Street Semi = <code>16.2638%</code> vs. ICMA Annual = <code>16.9251%</code> (a <code>+66 bps</code> compounding gap).",
        "<strong>Live Hot Path:</strong> Live ticks solve Street YTM once via warm-started QuantLib and convert algebraically via <code>InterestRate::equivalentRate</code> (verified &le; 2e-10 error).",
      ],
    },
    {
      id: "amortizing-face",
      badge: "AMORTIZING BONDS",
      title: "Current Face vs. Original Face (Factor & Accrued)",
      summary: "Once an amortizing bond begins repaying principal, quotes and accruals split into two bases: per 100 remaining principal vs. per 100 original par.",
      formula: "Accr (Orig) = Accr (Curr) × Factor   |   Dirty (Orig) = (Clean + Accr Curr) × Factor",
      bullets: [
        "<strong>Factor:</strong> Fraction of original principal still outstanding on settlement date (<code>1.0000</code> for bullets; e.g. <code>0.8604</code> on BUEPRO 6.625 2037 after 13.96% amortized).",
        "<strong>Current Face (Default — IBKR / Bloomberg / Euroclear):</strong> Clean price and <code>Accr (Curr)</code> are quoted per 100 of <em>remaining</em> principal.",
        "<strong>Original Face (Cash Invoice / Local EM):</strong> <code>Accr (Orig)</code> and <code>Dirty (Orig)</code> show actual monetary cash per 100 original notional. Example: <code>1.7851 × 0.8604 = 1.5359</code> accrued cash.",
        "<strong>Weighted Average Life (WAL):</strong> Principal-weighted average time to repayment — much shorter than final maturity on amortizers.",
      ],
    },
    {
      id: "frn-analytics",
      badge: "FLOATING-RATE NOTES",
      title: "FRN Discount Margin (DM / Z-DM) & Dual Durations",
      summary: "Floating-rate bonds reset coupons with benchmark rates, separating credit-spread risk from interest-rate risk.",
      formula: "NPV(Index + DM) = Dirty Price   |   Simple Margin = QM + ((100 − Clean) / WAL) × 100",
      bullets: [
        "<strong>Flat-Index DM (Default):</strong> Projects unfixed coupons at the latest benchmark fixing (<code>NY Fed SOFR</code>, <code>ECB/Bundesbank EURIBOR</code>, <code>US Treasury 13W T-Bill</code>) and solves for constant spread <code>DM</code> via Brent root-finding (zero curve required).",
        "<strong>Forward-Curve Z-DM (Optional):</strong> Via <code>POST /v1/rates/forward-curves/refresh</code>, pulls IBKR TWS rate futures (CME <code>SR3</code> SOFR, Eurex <code>FEU</code>/ICE <code>ER</code> EURIBOR) to compute curve-adjusted <code>Z-DM</code>.",
        "<strong>Spread Duration &amp; CS01:</strong> Price sensitivity to a &plusmn;1 bp move in <em>credit spread (DM)</em> while holding benchmark rates fixed. Usually large (&approx; WAL).",
        "<strong>Rate Duration &amp; DV01:</strong> Price sensitivity to a &plusmn;1 bp shift in the <em>benchmark index</em>. Usually near zero (&approx; 0.00y on daily SOFR/UST FRNs; ~0.07–0.20y on 3M EURIBOR).",
      ],
    },
    {
      id: "callable-ytw",
      badge: "CALLABLE / PUTTABLE",
      title: "Yield to Worst (YTW), YTC, YTP & Workout Date",
      summary: "When a bond can be redeemed early by the issuer (Call) or holder (Put), Yield to Maturity alone can overstate expected return.",
      formula: "YTW = min(YTM, YTC_1, YTC_2, ...)   (bounded by any investor Put)",
      bullets: [
        "<strong>Yield to Call (YTC):</strong> Yield assuming early redemption at a contractual call date &amp; price (e.g. 103.938 on first call, stepping down to 100.00 par).",
        "<strong>Yield to Worst (YTW):</strong> Most conservative yield across maturity and all eligible future call dates. When a high-coupon callable bond trades well above par, <code>Workout</code> flips from <code>MAT</code> to <code>CALL</code>.",
        "<strong>ModDur (W) &amp; DV01 (W):</strong> Risk sensitivity evaluated to the binding <code>Workout Date</code> rather than final maturity.",
        "<strong>Yield to Put (YTP):</strong> Yield if bondholders exercise an investor put option — raises the floor yield when a puttable bond trades at a deep discount.",
      ],
    },
    {
      id: "perpetual-at1",
      badge: "PERPETUAL & AT1",
      title: "Perpetual Fixed-for-Life & PerpNC AT1 Bonds (Static / YTC)",
      summary: "Perpetual bonds have no final maturity date; analytics combine Current Yield, exact Yield to Perpetuity, and deterministic Yield to First Call (YTC).",
      formula: "Curr Yld = (C / P_clean) × 100   |   P_dirty = (100·c / y) · (1 + y/f)^(1 − α)",
      bullets: [
        "<strong>Standard ORE XML Encoding:</strong> Uses <code>&lt;ScheduleData&gt;&lt;Rules&gt;</code> with <code>&lt;EndDate&gt;</code> omitted (valid in ORE <code>ore_types.xsd</code>) and <code>&lt;CallData&gt;</code> for first-call / par-call dates.",
        "<strong>Current Yield (Curr Yld%):</strong> Annualized contractual coupon divided by clean price — pure running income ignoring call price pull-to-par.",
        "<strong>Yield to Perpetuity &amp; Duration:</strong> Exact infinite-stream IRR assuming static initial coupon; on a coupon date, <code>ModDur = 1 / y</code>.",
        "<strong>Yield to First Call (YTC) &amp; YTW:</strong> For <code>PerpNC</code> AT1 CoCos and callable perpetuals, <code>YTW = min(Y_perp, all future YTCs)</code>. Above par, <code>Workout</code> switches to <code>Call</code> with short call duration (<code>ModDur (W)</code>).",
      ],
    },
    {
      id: "zero-coupon-tbill",
      badge: "T-BILLS & ZEROS",
      title: "Zero-Coupon Bonds, US Treasury Bills & Discount Rate / BEY",
      summary: "Zero-coupon instruments pay 100 at maturity with zero interim coupons (accrued = 0, clean = dirty) and are quoted via Price, Bank Discount Rate, or Bond-Equivalent Yield.",
      formula: "Disc Rate = ((100−P)/100)×(360/d)   |   BEY (≤182d) = ((100−P)/P)×(365/d)",
      bullets: [
        "<strong>Standard ORE XML Encoding:</strong> Uses <code>&lt;LegType&gt;ZeroCouponFixed&lt;/LegType&gt;</code> compiled to QuantLib <code>ORE.ZeroCouponBond</code>.",
        "<strong>Bank Discount Rate (ACT/360):</strong> Standard U.S. Treasury Bill money-market discount quote based on par 100 and a 360-day year.",
        "<strong>Bond-Equivalent Yield (31 CFR § 356 Appendix B):</strong> Simple <code>ACT/365</code> for <code>d &le; 182</code> days, exact Treasury quadratic formula for <code>183–365</code> days, and semi-annual compounded yield for <code>d &gt; 365</code> days (STRIPS &amp; 0% Bunds).",
        "<strong>Forward Pricing in YAS:</strong> In the YAS Inspector, price any T-Bill or zero directly from <code>Clean Price</code>, <code>Discount Rate (ACT/360 %)</code>, <code>BEY (%)</code>, or <code>Yield (%)</code>.",
      ],
    },
    {
      id: "fixed-to-floating",
      badge: "FIXED-TO-FLOATING",
      title: "Fixed-to-Floating Multi-Leg Bonds (Bank TLAC 6NC5 / 11NC10)",
      summary: "Senior bank notes paying a fixed coupon until a Flip Date before transitioning to Compounded USD-SOFR or EUR-EURIBOR + spread (usually callable at par on the Flip Date).",
      formula: "Fixed Leg [Issue → Flip]  +  Floating Leg [Flip → Maturity]  +  CallData @ Flip",
      bullets: [
        "<strong>Native Multi-Leg ORE XML:</strong> Uses two sequential <code>&lt;LegData&gt;</code> blocks (<code>Fixed</code> followed by <code>Floating</code>) inside standard <code>&lt;CallableBondReferenceData&gt;</code>.",
        "<strong>Before Flip Date:</strong> Projects post-flip floating coupons using existing <code>FixingStore</code> SOFR/EURIBOR fixings (or optional IBKR futures forward curves), solving full multi-leg YTM plus exact <code>YTC</code> / <code>YTW</code> to the par call on the Flip Date.",
        "<strong>On/After Flip Date:</strong> Automatically transitions seamlessly into full FRN Discount Margin (<code>DM</code> / <code>Z-DM</code>) and dual Spread/Rate Duration analytics.",
      ],
    },
    {
      id: "pik-toggle",
      badge: "PIK & PIK-TOGGLE",
      title: "PIK & PIK-Toggle Bonds (Contractual Capitalizing Notional)",
      summary: "High-yield and restructured bonds where coupon interest capitalizes into growing principal rather than paying cash, often with a Cash vs. PIK (+75 bps) election.",
      formula: "Notional_{t+1} = Notional_t × (1 + r_PIK × α)   |   Factor = Current / Original Face ≥ 1.0",
      bullets: [
        "<strong>Native ORE Capitalizing Notionals:</strong> Encoded via increasing <code>&lt;Notionals&gt;</code> in standard ORE XML; QuantLib automatically nets capitalized coupons against notional growth so interim cashflow is zero (or partial cash) and maturity pays full accreted principal.",
        "<strong>PIK-Toggle Election in YAS:</strong> Switch between <code>Contractual</code>, <code>Cash</code>, and <code>PIK Capitalize</code> in the YAS Inspector to compare Cash YTM vs. PIK-elected YTM, Final Accreted Factor, and Call economics.",
        "<strong>WAL &amp; Call Accuracy:</strong> WAL sums only positive principal repayments, and callable PIK bonds redeem the exact accreted principal on the call date.",
      ],
    },
    {
      id: "cmt-cms-reset",
      badge: "CMT / CMS RESETS",
      title: "CMT / CMS Fixed-to-Fixed Reset Bonds (Extension Yield & Call Economics)",
      summary: "Bank AT1 CoCos and corporate hybrids reset their fixed coupon every 5Y/10Y to a Constant-Maturity Treasury (or Swap) benchmark plus a contractual spread.",
      formula: "c_reset = CMT_5Y/10Y + Spread   |   P_dirty = NPV(Pre-Reset) + DF(t_reset) × (100·c_reset / y)",
      bullets: [
        "<strong>Live U.S. Treasury CMT Feed:</strong> Pulls official daily U.S. Treasury Par Yield Curve rates (<code>USD-CMT-2Y/5Y/7Y/10Y</code>) from <code>home.treasury.gov</code> into <code>FixingStore</code> (zero API key).",
        "<strong>Two-Phase Perpetuity Extension Yield:</strong> For <code>PerpNC</code> AT1s, prices exact pre-reset fixed coupons plus the discounted infinite post-reset stream at <code>c_reset</code> (zero 100Y truncation error).",
        "<strong>Dated Hybrids (60NC5 / 10NC5):</strong> Projects post-reset coupons (including contractual +25/+75 bps step-ups) through maturity via QuantLib <code>ORE.Bond</code>.",
        "<strong>Call Economics &amp; Stress Testing:</strong> Compare <code>Reset Cpn%</code> vs current coupon and override <code>CMT Rate (%)</code> in the YAS Inspector to test +100 / &minus;100 bps Treasury rate shifts.",
      ],
    },
    {
      id: "inflation-linked",
      badge: "INFLATION / TIPS",
      title: "Inflation-Linked Bonds (U.S. TIPS & Eurozone Bund€i)",
      summary: "Native ORE CPI legs (<code>&lt;LegType&gt;CPI&lt;/LegType&gt;</code>) quoted in Real Clean Price, solving exact Real Yield, Daily Index Ratio, Inflation-Adjusted Settlement Cash, and Breakeven Inflation.",
      formula: "Index Ratio = RefCPI(Settle) / BaseCPI   |   Adj. Dirty = (Clean + Accr_Real) × Ratio   |   BEI = Nom − Real",
      bullets: [
        "<strong>Exact 3M-Lag Canadian Model (31 CFR § 356):</strong> Linearly interpolates monthly <code>USCPI</code> (official BLS <code>CUUR0000SA0</code>) and <code>EUHICPXT</code> (official Eurostat <code>prc_hicp_minr</code>, 2025=100) between months <code>m−3</code> and <code>m−2</code> (verified to <code>0.000000</code> error vs. U.S. Treasury published Reference CPIs).",
        "<strong>Real Yield &amp; Real Duration:</strong> Solved on the unadjusted real cashflows at the quoted Real Clean Price; Inflation-Adjusted DV01 scales by <code>Index Ratio</code>.",
        "<strong>Live Breakeven Inflation (BEI):</strong> Interpolates the matched-maturity nominal yield from the live 1Y–30Y U.S. Treasury CMT Par Yield Curve (or EUR sovereign pillars) and computes <code>BEI = Nominal − Real</code>.",
        "<strong>Deflation Floor &amp; Stress Testing:</strong> Models the statutory <code>100</code> par redemption floor (<code>&lt;FinalFlowFloor&gt;100.0&lt;/FinalFlowFloor&gt;</code>) and supports overriding <code>Index Ratio</code> or <code>Nominal Ref %</code> in the YAS Inspector.",
      ],
    },
    {
      id: "convertible-bonds",
      badge: "CONVERTIBLES",
      title: "Convertible Bonds (Parity, Bond Floor & Tsiveriotis-Fernandes Greeks)",
      summary: "Native ORE <code>&lt;ConvertibleBondReferenceData&gt;</code> securities combining a straight credit bond with an American equity conversion option and optional 130% issuer soft-call.",
      formula: "Parity = CR_100 × S   |   ConvPrem = (P/Parity − 1)   |   V_TF = E(r_f) + D(r_f + s_credit)",
      bullets: [
        "<strong>Live IBKR TWS Underlying Equity Feed:</strong> Subscribing to any convertible automatically opens a ref-counted IBKR <code>Stock</code> stream so <code>Parity</code>, <code>Conv Prem%</code>, <code>Delta</code>, and <code>Implied Vol</code> update live on every equity tick.",
        "<strong>Tsiveriotis-Fernandes (1998) Binomial Lattice:</strong> Splits every node into Equity (discounted at live UST risk-free yield) and Debt (discounted at <code>r_f + credit_spread</code>), enforcing American conversion and 130% soft-call triggers.",
        "<strong>Zero-Noise In-Tree Greeks:</strong> Uses Pelsser-Vorst (1994) lattice-node <code>Delta</code> and <code>Gamma</code> (zero barrier grid-shift oscillation) plus <code>Vega</code> and Brent-solved <code>Implied Volatility</code>.",
        "<strong>Full YAS Stress Testing:</strong> Override <code>Stock Spot</code>, <code>Vol %</code>, or <code>Credit Spread (bps)</code> in the right-hand YAS Inspector to scenario-test any convertible.",
      ],
    },
    {
      id: "dual-currency-fx",
      badge: "FX-LINKED",
      title: "Dual-Currency / FX-Linked Eurobonds (Local Cashflows Settled in USD)",
      summary: "Supranational and EM bonds (e.g., IBRD BRL/IDR, CAF/EBRD INR) using native ORE <code>&lt;LegData&gt;&lt;Indexings&gt;</code> whose local-currency cashflows settle in USD via an official FX fixing.",
      formula: "y_USD = (1 + y_local)/(1 + d_fx) − 1   |   d_BE = (1 + y_local)/(1 + y_UST) − 1",
      bullets: [
        "<strong>Official Central Bank FX Feeds:</strong> Live zero-auth <code>BCB PTAX</code> (USD/BRL) and <code>ECB Daily FX XML</code> (USD/IDR, USD/INR, USD/MXN, USD/ZAR) persisted in <code>data/fixings.db</code>.",
        "<strong>Local Yield + USD Settlement Proceeds:</strong> QuantLib solves exact local-currency YTM while converting dirty invoice proceeds per 1,000 local face into settlement USD.",
        "<strong>FX Breakeven Cushion:</strong> Measures both annual FX depreciation breakeven (<code>%/yr</code>) and maturity breakeven FX rate vs. the live matched-maturity U.S. Treasury curve.",
        "<strong>YAS FX Stress Testing:</strong> Override <code>FX Spot</code> or <code>Annual FX Depr %</code> in the YAS Inspector to view hedged/depreciated USD-equivalent yields.",
      ],
    },
    {
      id: "pass-through-mbs-abs",
      badge: "ABS / MBS",
      title: "Pass-Through ABS & Dynamic-Prepayment MBS (CPR / PSA & Pool Factors)",
      summary: "Agency MBS pass-throughs (FNMA UMBS) and future-flow ABS modeled with live trustee Pool Factors, monthly level-pay amortization, payment delay, and PSA/CPR prepayment waterfalls.",
      formula: "SMM = 1 − (1 − CPR)^(1/12)   |   Prepay = (Bal − SchedPrin) × SMM   |   I-Spread = CBE − UST(WAL)",
      bullets: [
        "<strong>Trustee Pool Factor Store:</strong> Persists dynamic remittance factors (<code>POST /v1/pools/factor</code>) in <code>data/fixings.db</code> without modifying ORE XML files.",
        "<strong>SIFMA PSA &amp; CPR Engine:</strong> Projects exact monthly scheduled amortization at <code>WAC</code> plus unscheduled <code>SMM</code> prepayments and payment delay (<code>24d</code> UMBS), solving Bond-Equivalent Yield (CBE), WAL, Modified Duration, Convexity, and matched-WAL <code>I-Spread</code>.",
        "<strong>Contraction &amp; Extension Stress Testing:</strong> Override <code>PSA</code>, <code>CPR %</code>, or <code>Pool Factor</code> in the YAS Inspector to watch WAL contract and premium/discount yields respond.",
      ],
    },
    {
      id: "credit-spreads",
      badge: "CREDIT SPREADS",
      title: "Credit Spreads (G-Spread, T-Spread, Z-Spread, Spread-to-Worst & 1Y Z-Score)",
      summary: "Isolates pure issuer credit risk from risk-free Treasury/Bund rate moves using 100% free official U.S. Treasury CMT (1M–30Y) and ECB AAA (3M–30Y) curves.",
      formula: "G-Sprd = YTM_St − GovPar(WAL)   |   P_dirty = Σ CF_i·DF_gov(t_i)·(1 + z/f)^(−f·t_i)   |   Z-Scr = (S − μ)/σ",
      bullets: [
        "<strong>G-Spread (WAL):</strong> Street YTM minus linearly interpolated sovereign par yield at the bond's Weighted Average Life. Fast apples-to-apples benchmark comparison.",
        "<strong>T-Spread (OTR):</strong> Street YTM minus the single nearest On-the-Run benchmark (2Y/3Y/5Y/7Y/10Y/20Y/30Y) — the headline spread quoted on dealer runs.",
        "<strong>Z-Spread (Zero-Volatility Spread):</strong> Constant parallel spread over the entire bootstrapped sovereign zero curve pricing every coupon and amortization. Essential for amortizing and step-up EM bonds where G-Spread ignores curve shape.",
        "<strong>Spread-to-Worst &amp; Historical 1Y Z-Score:</strong> Callables trading above par compute G/Z-Spread to the binding Call date. Historical spread series join cached EOD bars against daily sovereign curves with <strong>0 extra IBKR requests</strong>; Z-Score &ge; +1.5σ flags historically wide/cheap credit.",
      ],
    },
    {
      id: "key-rate-durations",
      badge: "CURVE RISK (KRD)",
      title: "Key-Rate Durations (KRD 0.5Y–30Y & Curve Steepening Risk)",
      summary: "Decomposes total interest-rate sensitivity across 9 key sovereign tenors (0.5Y, 1Y, 2Y, 3Y, 5Y, 7Y, 10Y, 20Y, 30Y) using Ho (1992) triangular tent bumps.",
      formula: "KRD_k = [P(z − h·w_k) − P(z + h·w_k)] / (2·h·P_0)   |   Σ KRD_k = EffDur_zero",
      bullets: [
        "<strong>Beyond Parallel Duration:</strong> Modified Duration assumes the entire yield curve shifts in parallel. KRDs show exactly how a bond reacts to curve steepening (2s10s) or flattening.",
        "<strong>Amortizers vs. Bullets:</strong> A 10Y bullet concentrates most of its KRD in the 7Y–10Y buckets, whereas an amortizing bond spreads risk evenly across 2Y, 3Y, 5Y, 7Y, and 10Y.",
        "<strong>Exact Additivity:</strong> Because triangular tent weights sum to 1.0 at every maturity, summing all 9 KRDs equals the bond's parallel zero-curve Effective Duration (shown directly in the YAS Inspector).",
      ],
    },
    {
      id: "rv-pair-switch",
      badge: "RV SWITCH (FIHG)",
      title: "Relative-Value Pair / Switch Analyzer (DV01-Neutral, Cash-Neutral & ±2σ Bands)",
      summary: "Evaluates rotating out of Bond A (Sell) into Bond B (Buy) using exact Original-Face DV01/CS01 hedge ratios, executable Bid/Ask cash flows, and aligned 1Y historical spread bands.",
      formula: "DV01_orig = DV01_curr × Factor   |   Face_B = Face_A × (DV01_orig,A / DV01_orig,B)   |   D_t = M_B(t) − M_A(t)",
      bullets: [
        "<strong>Amortizer-Safe Original-Face Sizing:</strong> Always scales current-face DV01 by Principal Factor before computing hedge ratios so switches between amortizing bonds (<code>Factor &lt; 1</code>) and bullets (<code>Factor = 1</code>) keep true portfolio <code>$DV01</code> flat.",
        "<strong>Executable vs. Indicative Quotes:</strong> In <code>EXECUTABLE</code> mode, Sell Leg A hits the live <code>Bid</code> and Buy Leg B lifts the live <code>Ask</code> so net cash outlay and pickup reflect real bid-ask crossing costs.",
        "<strong>Four Sizing Modes:</strong> Compare <code>DV01-Neutral</code> (rate-hedged), <code>CS01-Neutral</code> (credit-hedged for FRNs), <code>Cash-Neutral</code> (zero net cash outlay), and <code>Equal Face</code> side by side.",
        "<strong>Historical Pair Spread &amp; ±1σ / ±2σ Bands:</strong> Aligns cached daily bars for both legs (up to 2-day holiday tolerance) and computes sample Mean, StdDev, Percentile, and Pair Z-Score across <code>YTM ICMA</code>, <code>G-Spread</code>, <code>Z-Spread</code>, or <code>Clean Price</code>.",
      ],
    },
    {
      id: "horizon-tra",
      badge: "HORIZON (TRA)",
      title: "Horizon & Scenario Total-Return Analysis (4-Way Attribution & Breakeven)",
      summary: "Decomposes finite holding-period total return (3M / 6M / 12M / 24M) across −100 to +100 bps yield/spread shocks into 4 exact Original-Face components plus Brent-solved Breakeven Widening.",
      formula: "ΔV_total = ΔV_carry + ΔV_reinv + ΔV_roll + ΔV_shock   |   R_H = ΔV_total / Dirty_orig(t_0)",
      bullets: [
        "<strong>Amortizer-Safe Original-Face Accounting:</strong> Evaluates initial outlay, interim coupons + scheduled principal amortizations, and horizon exit price in Original-Face units so returned principal is never double-counted or dropped.",
        "<strong>1. Carry + Pull-to-Par:</strong> Coupons received plus deterministic price accretion/amortization toward par at unchanged yield.",
        "<strong>2. Reinvestment Income:</strong> Interest earned compounding all interim coupons &amp; principal repayments to the horizon date at live <code>USD-SOFR</code> / <code>EUR-€STR</code> (overrideable).",
        "<strong>3. Curve Roll-Down:</strong> Price gain from the bond aging into a shorter, lower-yielding tenor on an unchanged sovereign par curve (<code>WAL(t_0) → WAL(t_H)</code>).",
        "<strong>4. Yield/Spread Shock &amp; Breakeven Widening:</strong> Shows total return from −100 to +100 bps and solves the exact <strong>Breakeven Widening (+X bps)</strong> where total return hits 0%.",
      ],
    },
    {
      id: "portfolio-port",
      badge: "PORTFOLIO (PORT)",
      title: "Local Tab Portfolio Risk & Cashflow Ladder (Client-Side Holdings Only)",
      summary: "Turns any watchlist tab into a live institutional bond portfolio monitor ($DV01, $CS01, Clean P&L, DV01-weighted YTM/Spreads, Portfolio KRDs & Cashflow Ladder) with 100% local browser storage.",
      formula: "MV_i = Face_i × (Dirty_orig,i / 100) × FX   |   $DV01_i = MV_i × RateDur_i × 10⁻⁴   |   YTM_port = Σ w_DV01,i · YTM_i",
      bullets: [
        "<strong>Strict Read-Only IBKR Isolation:</strong> Face amounts, average costs, and uploaded trade files live <strong>exclusively in browser localStorage</strong> (with JSON/CSV export) and never touch your IBKR TWS account, balances, or positions.",
        "<strong>Exact $DV01 &amp; MV-Weighted Duration:</strong> Portfolio Modified Duration, WAL, and Key-Rate Durations are Market-Value weighted, satisfying <code>Total MV × ModDur × 10⁻⁴ = Total $DV01</code> exactly — including amortizing bonds.",
        "<strong>Why Portfolio YTM &amp; Spread Are DV01-Weighted:</strong> Market-value weighting understates the rate impact of long-duration bonds. Weighting YTM, G-Spread, and Z-Spread by each bond's share of total <code>$DV01</code> captures true portfolio yield sensitivity (MV-weighted is also shown for comparison).",
        "<strong>Aggregated Cashflow &amp; Maturity Ladder:</strong> Sums every future coupon and scheduled principal amortization across all positions (FX-converted to USD or EUR) by <strong>Month (next 24M)</strong> and by <strong>Year</strong>.",
      ],
    },
    {
      id: "trade-ledger-fifo",
      badge: "TRADE LEDGER (FIFO)",
      title: "Fixed-Income Trade Ledger & FIFO Economic P&L (Accrued + Coupons + Maturities)",
      summary: "Decomposes Bond and T-Bill trade P&L from IBKR Flex Query XML/CSV exports using strict FIFO lot matching, lossless TradeCancel consolidation, and terminal-inferred coupons, amortizations, and par-100 maturities.",
      formula: "Total P&L = (SellProc + BuyProc + AmortPnL) + (BuyAccr + Coupons + Sell/CurAccr) + (BuyFees + SellFees)",
      bullets: [
        "<strong>Clean Price vs. Net Carry Separation:</strong> In IBKR Flex exports, <code>NetCash</code> excludes <code>AccruedInterest</code> (which is signed negative on buys and positive on sells). Combining <code>Buy Accrued (&lt;0) + Inferred Coupons While Held + Sell/Current Accrued (&gt;0)</code> yields exact interest earned over the exact holding period.",
        "<strong>Settlement-Date Coupon Entitlement:</strong> A FIFO lot receives a contractual coupon or amortization on date <code>d</code> if and only if <code>open_settle &lt; d ≤ close_settle</code> (strictly before payment date on entry; on/after on exit), eliminating ex-coupon double-counting.",
        "<strong>IBKR TradeCancel Rebook Consolidation:</strong> When IBKR emits a 3-row sub-cent correction triplet (<code>ExchTrade + TradeCancel(Ca) + ExchTrade</code>) at the same timestamp, summing the group preserves exact quantity, corrected proceeds, and the commission attached to the first fill.",
        "<strong>Additive Annualized Return (RoAIC / Dollar-Years):</strong> Each lot's effective capital-time is <code>Y = C·(d/365) − Σ CF_m·((t_end−t_m)/365)</code>. Portfolio <code>Ann % = Σ P&amp;L / Σ Y</code> is 100% additive via security contributions <code>Contrib_k = P&amp;L_k / Σ Y</code> (correctly annualizing sequential T-Bill rolls without exploding on short trades), paired with exact dated-cashflow <code>XIRR %</code>.",
        "<strong>Currency-Matched Risk-Free Excess Return (Kaplan-Schoar / Direct Alpha PME):</strong> Mirrors each lot's exact cashflows in its native currency against official historical risk-free rates (<code>USD-CMT-3M</code> / <code>EUR-AAA-SPOT-3M</code> / <code>1M–1Y Matched T-Bill</code> / <code>SOFR</code> / <code>€STR</code>): <code>RF_PnL = C·(G(t_0,t_end)−1) − Σ CF_m·(G(t_m,t_end)−1)</code>, yielding additive <code>Excess $ = Total P&amp;L − RF_PnL</code> and <code>Excess Ann % = Ann % − RF Ann %</code>.",
        "<strong>Corporate Actions (<code>&lt;CorporateActions&gt;</code>) &amp; Cash Transactions (<code>&lt;CashTransactions&gt;</code>):</strong> Accepts all combinations — Trades only, Trades + CorporateActions, Trades + CashTransactions, or all three. Collapses 2-step <code>TO → contra ISIN → BM</code> cash tenders onto the original bond ISIN (capturing tender premiums like <code>101.00</code>/<code>101.75</code>), settles early calls (<code>BM</code>) &amp; T-Bill maturities (<code>TM</code>) on <code>reportDate</code>, suppresses auto-maturity on unpaid bonds inside a CA window (<code>PAST_MATURITY</code> default guard), and overrides inferred schedules with actual <code>IBKR CASH</code> coupons, <code>Partial Principal Payment</code> amortizations, and bond withholding taxes (skipping trade-linked <code>PURCHASE ACCRUED INT</code> rows for zero double-counting).",
        "<strong>Inferred Fallback &amp; Unmatched Sells:</strong> Outside uploaded broker CA/Cash windows, open lots whose maturity date is on or before the as-of date automatically redeem at par <code>100.00</code> (plus final coupon for coupon bonds). Sells or Corporate Actions with no prior buy in the uploaded files are isolated as <strong>Unmatched</strong> — drop prior-year Flex files together to complete the FIFO history.",
      ],
    },
    {
      id: "signals-and-alerts",
      badge: "SIGNALS & ALERTS",
      title: "Quantitative Screener Signals & Local Watchlist Alerts",
      summary: "Rank the entire bond universe by 1Y YTM/Spread Z-Scores, Spread per Unit of Duration (bps/yr), and 12M Carry + Roll-Down (%), and set live browser-local threshold alerts.",
      formula: "Sprd/Dur = Z-Spread / ModDur   |   Z-Score = (X − μ_1Y) / σ_1Y   |   Alerts: 100% localStorage",
      bullets: [
        "<strong>Spread per Duration (<code>Sprd/Dur</code>):</strong> Divides Z-Spread (falling back to G-Spread) by Modified Duration (<code>bps/yr</code>) to highlight high-carry, low-duration credit sweet spots.",
        "<strong>12M Carry + Roll-Down (<code>12M C+R%</code>):</strong> Precomputed across the cached EOD universe using exact Phase 6.3 Original-Face horizon pricing for sub-millisecond Screener sorting.",
        "<strong>1Y YTM &amp; Spread Z-Scores:</strong> Flags bonds trading &ge; +1.5σ cheap (wide) or &le; &minus;1.5σ rich (tight) vs. their own trailing 1-year distribution.",
        "<strong>Local Watchlist Alerts (<code>A</code> or Right-Click → Set Alert):</strong> Triggers on live WebSocket ticks (<code>Bid</code>, <code>Ask</code>, <code>Bid YTM</code>, <code>G-Spread</code>, <code>Z-Spread</code>) with configurable cooldown / One-Shot mode, row highlight, toast, and optional Desktop Notification.",
      ],
    },
    {
      id: "xml-service-and-eod",
      badge: "XML SVC & CSV EOD",
      title: "Remote Bond XML Service (RAM-Only) & External CSV EOD Importer",
      summary: "Extend the local starter ORE XML catalog with an optional remote Bond XML Service, and import external dealer-run EOD price CSVs into local SQLite.",
      formula: "Local bond-data/bonds/ → Optional HTTPS XML Service (RAM-Only) → QuantLib Analytics",
      bullets: [
        "<strong>Ephemeral Remote XML Service (<code>X</code> / <code>XML SVC</code>):</strong> Connect any compatible Bond XML Service URL (<code>https://</code> required remotely; <code>http://</code> allowed strictly on loopback). Remote catalog search merges live into the top search bar with a <code>CLOUD</code> badge, and selecting a bond loads its ORE XML strictly into process RAM.",
        "<strong>Request Missing ISINs (<code>REQ XML</code>):</strong> Typing any unlisted 12-character ISIN into the search bar (or clicking <code>REQ XML</code> inside <code>PORT → Trade Ledger</code>) submits an ISIN coverage request to your configured XML Service.",
        "<strong>Local XML Hot-Reload (<code>R</code>):</strong> You can also drop your own validated ORE XML files into <code>bond-data/bonds/</code> and press <code>R</code> to hot-reload without restarting the server.",
        "<strong>External Dealer CSV EOD Importer (<code>⋮ → Import EOD Prices (CSV)</code>):</strong> Paste or upload dealer runs (<code>isin, date, close[, open, high, low, source]</code>) for illiquid bonds not quoted on your broker feed — QuantLib solves YTM, ModDur, and Credit Spreads per bar and updates SQLite &amp; 52W/Z-Score charts immediately.",
      ],
    },
    {
      id: "settlement-daycount",
      badge: "CONVENTIONS",
      title: "Settlement Cycles (T+N) & Day-Count Rules",
      summary: "All accruals, yields, and durations are computed strictly as of the Settlement Date using ORE holiday calendars.",
      formula: "US / NY-law DTC: T+1 (US)   |   XS Eurobonds: T+2 (US,TARGET)   |   AR BYMA: T+1 (AR)",
      bullets: [
        "<strong>US &amp; NY-Law Global / Reg S Notes (<code>US*</code>, <code>USP*</code>, <code>USL*</code>, <code>USG*</code>):</strong> Default <code>T+1</code> on <code>US</code> / <code>US-GOV</code> calendar (SEC Rule 15c6-1). Standard day count: <code>30/360 (Bond Basis)</code>.",
        "<strong>Euroclear / Clearstream Eurobonds (<code>XS*</code>):</strong> Default <code>T+2</code> on joint <code>US,TARGET</code> calendar (scheduled to migrate to <code>T+1</code> on Oct 11, 2027).",
        "<strong>FRNs &amp; EUR Fixed Bonds:</strong> USD SOFR, EUR EURIBOR, and US Treasury FRNs use <code>ACT/360</code>; EUR fixed Eurobonds typically use <code>ACT/ACT (ICMA)</code>.",
        "<strong>Custom Dates:</strong> Override any settlement date on the fly in the right-hand <strong>YAS Calculator</strong> tab.",
      ],
    },
  ];

  // ── Troubleshooting & IBKR Market Data Quirks ─────────────────────────────
  const TROUBLESHOOTING = [
    {
      id: "ibkr-last-missing",
      severity: "info",
      question: "Why is 'Last' showing '—' while Bid and Ask are live?",
      answer: [
        "<strong>Fixed income is an OTC market, not a lit stock exchange.</strong> Whether IBKR populates <code>Last</code> depends on <strong>FINRA TRACE</strong> eligibility and daily print liquidity:",
        "1. <strong>Non-TRACE bonds (Sovereigns &amp; Eurobonds):</strong> Foreign sovereigns (Argentina, Colombia, Chile, Peru, Ecuador, Uruguay) and Reg S / <code>XS*</code> Eurobonds trade bilaterally OTC outside TRACE. IBKR receives live dealer <strong>Bid / Ask</strong> and composite <strong>Prev Close</strong>, but rarely an executed <code>Last</code> print.",
        "2. <strong>No print today:</strong> Even TRACE-eligible US corporate bonds often go hours or full sessions without a trade print — <code>Last</code> stays <code>—</code> until a trade actually executes.",
        "<strong>What to use instead:</strong> Rely on <code>Bid YTM</code>, <code>Ask YTM</code>, and <code>Prev Close</code> — Risk metrics (<code>Mod Dur</code>, <code>DV01</code>) automatically fall back <code>Last → Bid → Ask → Prev Close</code>.",
      ],
    },
    {
      id: "ibkr-delayed-eod",
      severity: "info",
      question: "Why does Feed say 'DELAYED', 'DELAYED-FROZEN', or 'EOD'?",
      answer: [
        "<strong>DELAYED / DELAYED-FROZEN:</strong> By default <code>IBKR_MKT_DATA_TYPE=4</code> requests delayed-frozen data so the terminal works cleanly on Paper accounts or without paid TRACE/bond subscriptions. Outside active dealer hours, IBKR serves the last frozen quote.",
        "<strong>EOD:</strong> The row is displaying the prior-day closing price cached in SQLite (<code>data/market_cache.db</code>). Either TWS hasn't pushed a tick yet, the bond has no active quote right now, or you're viewing cached data in the Screener.",
        "<strong>Tip:</strong> Click <code>EOD SWEEP</code> in the Screener modal to refresh prior-day closes across your entire 580+ bond catalog without consuming live streaming lines.",
      ],
    },
    {
      id: "ibkr-error-162",
      severity: "warn",
      question: "Why do historical 'TRADES' bars fail with IBKR Error 162?",
      answer: [
        "IBKR's historical <code>TRADES</code> feed for <code>SMART BOND</code> requires paid bond/TRACE data entitlements and fails with <code>Error 162: No market data permissions for SMART BOND</code> on Paper/unsubscribed accounts (and on OTC Eurobonds with no exchange prints).",
        "<strong>Automatic Fix Built In:</strong> Both 1Y chart history and <code>POST /v1/analytics/historical</code> default to <code>AUTO</code> order: <strong><code>MIDPOINT → BID → ASK → TRADES</code></strong>, so daily charts and 52W High/Low work reliably with zero paid bond subscriptions.",
      ],
    },
    {
      id: "ibkr-52w-backfill",
      severity: "info",
      question: "Why are 52W High/Low, 52W Range, or YTM charts empty at first?",
      answer: [
        "Interactive Brokers strictly enforces a <strong>60 historical requests per 10 minutes</strong> pacing rule. Fetching 1Y daily bars for 500 bonds on startup would trigger pacing violations.",
        "Instead, daily bars are fetched on demand and <strong>cached permanently in SQLite</strong> (<code>data/market_cache.db</code>):",
        "• Click any bond row → open the <strong>CHART</strong> tab → click <strong>LOAD 1Y TWS</strong> (instant single bond).",
        "• Click <strong>1Y HISTORY</strong> in the toolbar to pace-backfill all bonds in the current tab (skips bonds with &ge;20 cached bars).",
        "• Open <strong>SCREENER (S)</strong> → <strong>1Y BACKFILL</strong> to populate the broader universe safely at ~1 req / 10.5s.",
      ],
    },
    {
      id: "ibkr-lines-cap",
      severity: "warn",
      question: "Why is live streaming limited to 80 TWS lines per tab?",
      answer: [
        "Standard IBKR accounts include <strong>100 concurrent market-data lines</strong> across TWS + API clients. Exceeding 100 causes IBKR <code>Error 101</code> and silent dropped quotes.",
        "To keep you safely below 100, the server enforces <code>IBKR_MAX_LIVE_LINES=80</code> and strictly <strong>ref-counts</strong> subscriptions to your active tab — switching tabs or closing the browser immediately calls <code>cancelMktData</code> to free lines.",
        "<strong>Pro tip:</strong> Keep watchlists focused (&le;80 bonds per tab) and use the <strong>Screener (S)</strong> to filter all 580+ bonds in &lt;2 ms using cached EOD data (0 TWS lines).",
      ],
    },
    {
      id: "ibkr-raw-stream",
      severity: "info",
      question: "What does 'RAW STREAM — No XML' mean, and how do I add a bond?",
      answer: [
        "IBKR's API strips bond coupon schedules, maturity dates, and amortization tables due to vendor licensing restrictions. You can still paste any valid 12-char ISIN into the search bar to stream raw IBKR Bid/Ask/Last quotes — but QuantLib YTM, Accrued, and Duration require a validated ORE XML file in <code>bond-data/bonds/</code>.",
        "<strong>How to get analytics for an unlisted ISIN:</strong> Connect a Remote Bond XML Service via <strong><code>XML SVC (X)</code></strong> to fetch bonds on demand into RAM (or submit a <strong><code>REQ XML</code></strong> request), or place a validated ORE XML file in <code>bond-data/bonds/</code> and press <strong><code>R</code></strong> to hot-reload.",
      ],
    },
    {
      id: "tws-readonly",
      severity: "ok",
      question: "Security: Can this terminal place orders or read my IBKR positions?",
      answer: [
        "<strong>No.</strong> The server connects to TWS strictly on loopback (<code>127.0.0.1</code> / <code>localhost</code>) with <code>readonly=True</code> and <code>StartupFetchNONE</code> — it never requests account numbers, balances, positions, or orders, and cannot submit trades.",
        "SQLite caches (<code>data/*.db</code>) and <code>.env</code> are gitignored so no local data or configuration ever leaks into Git.",
      ],
    },
  ];

  // ── Keyboard & Mouse Shortcuts ────────────────────────────────────────────
  const SHORTCUTS = [
    { keys: ["/"], desc: "Focus search & autocomplete bar (add bonds by ISIN, ticker, coupon, maturity)" },
    { keys: ["S"], desc: "Open Bond Universe Screener (SQLite EOD cache, < 2 ms)" },
    { keys: ["C"], desc: "Open Column & Field Manager (toggle, reorder, apply presets)" },
    { keys: ["G"], desc: "Open / close expanded GP historical YTM & Price Chart" },
    { keys: ["V"], desc: "Open / close CRVF Relative-Value Curve Scatter (YTM, G-Spread, Z-Spread + compare)" },
    { keys: ["K"], desc: "Open / close Sovereign Yield Curve Monitor (USD CMT & EUR ECB AAA Par/Zero)" },
    { keys: ["P"], desc: "Open / close Relative-Value Pair / Switch Analyzer (FIHG — DV01/Cash hedge & ±2σ chart)" },
    { keys: ["O"], desc: "Open / close Local Tab Portfolio Risk & Cashflow Ladder (PORT — client-side only)" },
    { keys: ["A"], desc: "Open / close Local Watchlist Alerts manager (live Bid/Ask/YTM/Spread triggers)" },
    { keys: ["X"], desc: "Open / close Remote Bond XML Service modal (ephemeral RAM session & ISIN requests)" },
    { keys: ["T"], desc: "Create a new workspace watchlist tab" },
    { keys: ["R"], desc: "Incremental hot-reload of ORE XML files from bond-data/bonds/" },
    { keys: ["?"], desc: "Open / close this Help Center & Field Reference" },
    { keys: ["Esc"], desc: "Close active modal, dropdown, context menu, or Bond Inspector" },
    { keys: ["Click Header"], desc: "Sort column ascending / descending / unsorted" },
    { keys: ["Drag Header"], desc: "Drag and drop column headers to reorder columns directly" },
    { keys: ["Right-Click Row"], desc: "Quick row actions (Inspect, Chart, Move/Copy to Tab, Remove)" },
    { keys: ["Dbl-Click Tab"], desc: "Rename any workspace watchlist tab inline" },
  ];

  return { FIELDS, getCellHint, BOND_GUIDES, TOOL_GUIDES, getRowGuides, CONCEPTS, TROUBLESHOOTING, SHORTCUTS };
})();

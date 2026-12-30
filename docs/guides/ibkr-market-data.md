# IBKR Bond Market Data Notes: Why `Last`, `Bid`/`Ask`, and `Prev Close` Behave Differently

Practical reference on fixed-income market microstructure and how Interactive Brokers (TWS API) delivers bond quotes across US corporate bonds, sovereign Globals, and Reg S / Eurobonds.

---

## 1. Why Some Bonds Show `Last` While Others Show `—`

Unlike equities—which trade continuously on centralized lit exchanges with consolidated tape prints—fixed income is predominantly an **over-the-counter (OTC)** market. Whether IBKR populates `last` (`t.last`) depends on three factors:

1. **FINRA TRACE Eligibility vs. Non-TRACE Sovereign & Eurobonds (Primary Factor)**
   - **US-registered corporate bonds** (`US*` CUSIPs, plus many Rule 144A US corporate tranches) are subject to **FINRA TRACE** mandatory trade reporting. When a broker-dealer executes a trade, the print is reported to TRACE and IBKR surfaces it as `Last` (real-time with a TRACE subscription, or delayed under `MarketDataType=4`).
   - **Foreign sovereign bonds** (e.g., Argentina `US040114*`, Colombia, Chile, Peru, Uruguay, Ecuador) and **Reg S / Euroclear Eurobonds** (`XS*`, `USP*`, `USL*`, `USG*`) generally trade bilaterally OTC outside TRACE. IBKR receives **indicative/firm dealer quotes (`Bid` / `Ask`)** and composite **`Prev Close`**, but rarely receives an executed `Last` trade print.

2. **Session Liquidity (Whether Any Trade Executed Today)**
   - Even for TRACE-eligible corporate bonds, many issues go hours or entire trading days without a single executed print.
   - Until a trade prints on a reporting venue during the current session, `t.last` remains empty (`NaN` / `—`), even while dealers actively stream updated `Bid` and `Ask` quotes.

3. **Venue Aggregation Under `SMART` Routing**
   - IBKR's `SMART` bond router aggregates liquidity from multiple venues (IBKR Bond Desk, Tradeweb, MarketAxess, BondDesk, ATSs, and select European exchanges like Frankfurt/Stuttgart).
   - Bonds cross-listed on retail/lit venues where IBKR receives print feeds will show `Last` when a trade prints there; bonds quoted strictly through institutional dealer runs only populate `Bid`, `Ask`, and `Close`.

---

## 2. Historical Data Behavior (`TRADES` vs. `MIDPOINT`)

Because OTC/Eurobonds lack exchange trade prints—and because IBKR's `TRADES` historical feed requires paid bond/TRACE permissions—calling `reqHistoricalData` with `whatToShow="TRADES"` frequently fails with:

> `Error 162: Historical Market Data Service error message: No market data permissions for SMART BOND`

In contrast, **`MIDPOINT`** (and `BID` / `ASK`) daily historical bars are widely available without paid TRACE permissions and provide reliable daily EOD closes for `52W High/Low` and historical YTM charts.

---

## 3. How This Service Handles Bond Quote Availability

| Field | Source | Behavior in This Service |
|---|---|---|
| **`Bid` / `Ask`** | Live TWS streaming (`snapshot=False`) | Primary live intraday quotes for active watchlist bonds (`<= 80` ref-counted lines). Solved individually via warm-started single-solver QuantLib (`Bid YTM`, `Ask YTM`). |
| **`Last`** | Live TWS streaming (`snapshot=False`) | Solved and displayed automatically whenever IBKR delivers a print (`Last YTM`); stays `—` when unavailable. |
| **`Prev Close`** | TWS `close` tick & paced `EOD SWEEP` (`snapshot=True`) | Solved **once per day** and persisted to SQLite (`data/market_cache.db`). Powers instant `< 2 ms` universe screening (`YTM` & `ModDur`) across hundreds/thousands of bonds without consuming live TWS lines. |
| **Risk Metrics (`ModDur`, `DV01`, `Convexity`)** | Computed once per tick | Uses priority fallback: `Last` → `Bid` → `Ask` → cached `Prev Close`. |
| **1Y History & `52W High/Low`** | `reqHistoricalData` (`1 Y`, `1 day`, `MIDPOINT`) | Fetched lazily per bond (or via paced `1Y BACKFILL` at 1 req / 10.5s under IBKR's 60 req / 10 min limit) and cached permanently in SQLite for YTM charts. |

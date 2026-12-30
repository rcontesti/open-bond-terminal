# Complex Bonds User Guide (What They Are & How to Work With Them)

This plain-English desk handbook explains every complex bond type supported by **Open Bond Terminal**, what to look at first, and how to test scenarios in the right-hand **YAS Calculator** (the exact same playbooks are built interactively into the terminal's **`?` → `BOND GUIDES`** tab — with one-click **Try Example** buttons and clickable structure badges).

---

## Quick-Reference Cheat Sheet

| Badge | Bond Type | Best Column Preset | Primary Metric | Key YAS Override / Tool | Try Example ISIN |
|---|---|---|---|---|---|
| `FRN` | Floating-Rate Note (SOFR / EURIBOR / T-Bill) | `FRN` | `Bid DM` (bps), `Sprd Dur` vs `Rate Dur` | `Discount Margin (bps)` / `Use Forward Curve` | `US459058KX08` |
| `CALL` / `PUT` | Callable / Puttable Bond | `CALL / YTW` | `Bid YTW`, `Workout`, `Dur (W)` | Option & Maturity Breakdown Table | `USU8531HAC44` |
| `PERP` | Perpetual / `PerpNC` AT1 | `PERP / AT1` | `Curr Yld`, `Bid YTC`, `Bid YTW` | Exact closed-form perpetuity vs. call | `US404280DT33` |
| `RST` | CMT / CMS Fixed-to-Fixed Reset | `PERP / AT1` | `Reset Cpn%`, `Ext Yld%`, Call Economics | `CMT Override %` | `USP1027DHQ71` |
| `ZERO` | Zero-Coupon, U.S. T-Bills & STRIPS | `T-BILL / ZERO` | `Bid Disc%` (ACT/360), `Bid BEY%` | `SYNC US-T` button + `Discount Rate` / `BEY` quote mode | `US912797UD79` |
| `F2F` | Fixed-to-Floating Multi-Leg TLAC | `CALL / YTW` | `Flip Date`, `Bid YTC`, `QM (bps)` | Cashflows tab (Fixed → Floating transition) | `US46647PBE51` |
| `PIK` / `PIK-T` | Payment-in-Kind / PIK-Toggle | `ACCRUAL` | `PIK Cpn%`, `Final Fac` (> 1.0) | `PIK Election` (`Contractual` / `Cash` / `PIK`) | `XS3049411971` |
| `ILB` | Inflation-Linked (`TIPS` & `Bund€i`) | `ILB / TIPS` | `Real Yield`, `BEI%`, `Idx Ratio`, `Adj Dirty` | `Index Ratio` & `Nominal Ref %` overrides | `US91282CRE39` |
| `CV:<SYM>` | Convertible Senior Note | `CONV` | `Parity`, `Conv Prem%`, `Bond Flr`, `CB Delta`, `Impl Vol%` | `Stock Spot`, `Vol %`, `Credit Sprd (bps)` | `US01609WBF86` |
| `FX→USD` | Dual-Currency / FX-Linked Eurobond | `ALL` | Local YTM, `FX Spot`, `FX BE%/y`, `FX BE Rt` | `FX Spot` & `Annual FX Depr %` | `XS2285181074` |
| `MBS` / `ABS` | Pass-Through MBS & Future-Flow ABS | `YIELD & RISK` | `CBE Yield`, `WAL`, `PSA`/`CPR%`, `I-Sprd` | `PSA Speed`, `CPR %`, `Pool Factor` (`POST /v1/pools/factor`) | `US31418EV807` |

---

## 1. Inflation-Linked Bonds (`ILB`: U.S. TIPS & Eurozone Bund€i)
- **What it is:** Sovereign bonds whose principal and coupons grow with consumer price inflation (`USCPI` from BLS for TIPS; `EUHICPXT` from Eurostat `2025=100` for Bund€i), with a statutory `100` par floor at maturity if deflation occurs.
- **How to work with it:**
  1. Switch to **`ILB / TIPS`** to see Real Yield, matched-maturity Nominal Yield, **`BEI%`** (Breakeven Inflation), **`Idx Ratio`**, and **`Adj Dirty`** settlement cash.
  2. Enter **Real Clean Price** in YAS (e.g., `98.50` — never pre-multiplied by Index Ratio).
  3. Override `Index Ratio` or `Nominal Ref %` in YAS to test inflation scenarios or match a specific nominal Treasury.
- **Watch-out:** The Yield column shows **Real Yield** (yield *above* inflation). Compare `Real Yield + BEI%` against nominal Treasuries.

## 2. Convertible Bonds (`CV`)
- **What it is:** Corporate notes combining a straight credit bond with an American right to convert principal into shares at a fixed Conversion Price, often with a 130% issuer soft-call.
- **How to work with it:**
  1. Switch to **`CONV`**. When connected to IBKR TWS, the underlying stock streams live automatically (ref-counted).
  2. Read **`CB Delta`** (`0.00–1.00`): `< 0.40` behaves like a credit bond (busted), `0.40–0.80` is balanced convexity, `≥ 0.80` trades like equity.
  3. Override `Stock Spot`, `Vol %`, or `Credit Spread (bps)` in YAS to see Tsiveriotis-Fernandes Fair Value, Hedge Shares per \$1k, and Soft-Call status.
- **Watch-out:** In-the-money convertibles above 100 show a negative straight-bond YTM — focus on `Conv Prem%`, `CB Delta`, and `Impl Vol%`.

## 3. CMT / CMS Fixed-to-Fixed Reset Bonds (`RST`)
- **What it is:** Bank AT1 CoCos and corporate hybrids whose fixed coupon resets every 5 or 10 years to a live Treasury (`CMT`) or Swap (`CMS`) benchmark + contractual spread if not called.
- **How to work with it:**
  1. Switch to **`PERP / AT1`** to compare today's coupon against **`Reset Cpn%`**, **`Bid YTC`**, and **`Ext Yld%`**.
  2. Read **Call vs. Extension** in YAS (`High Call Incentive` vs. `Extension Risk`) and stress-test `CMT Override %`.
- **Watch-out:** Always compare `YTC` against `Ext Yld%` — a high YTC can mask a steep coupon drop if the issuer skips the call.

## 4. Dual-Currency / FX-Linked Eurobonds (`FX→USD`)
- **What it is:** Supranational Eurobonds (`IBRD`, `CAF`, `EBRD`) denominated in `BRL`, `IDR`, or `INR` whose coupons and principal settle in `USD` at official central bank fixings (`BCB PTAX` / `ECB FX`).
- **How to work with it:**
  1. Quotes are `%` of local-currency par and YTM is local-currency yield.
  2. Open YAS to view live **FX Spot**, **USD Dirty / 1k local face**, and **FX Breakeven** (`%/yr` and maturity breakeven FX rate vs. matched U.S. Treasury).
  3. Enter an `Annual FX Depr %` (e.g., `5.0`) in YAS to compute your stressed **USD-Equivalent Yield**.

## 5. Pass-Through ABS & Dynamic-Prepayment MBS (`MBS` / `ABS`)
- **What it is:** Agency mortgage pools (`FNMA UMBS`) and future-flow ABS (`Chile Electricity PEC`, `Rio Oil`) that return principal continuously via live trustee **Pool Factors** and borrower prepayments (`PSA` / `CPR`).
- **How to work with it:**
  1. Open YAS to inspect prepayment-adjusted **CBE Yield**, **WAL**, **ModDur**, **Pool Factor**, and matched-WAL **I-Spread**.
  2. Stress-test `PSA` (e.g., `0` → `150` → `400`) or flat `CPR %` in YAS to see WAL contract.
  3. Push monthly trustee remittance factor updates anytime via `POST /v1/pools/factor`.
- **Watch-out:** **Negative convexity** — faster prepayments *raise* yield on Discount MBS (`< 100`) but *lower* yield on Premium MBS (`> 100`).

## 6. FRNs, Fixed-to-Floating TLAC, PIK-Toggle, Callable, Perpetual & T-Bills
- **`FRN`:** Use **`FRN`** preset; compare **Spread Duration** (credit) vs. tiny **Rate Duration** (next reset); refresh official fixings via `POST /v1/rates/fixings/refresh`.
- **`F2F`:** Use **`CALL / YTW`** preset; check Cashflows tab to view the Fixed → Floating flip; after `Flip Date` the bond auto-switches into FRN Discount Margin pricing.
- **`PIK` / `PIK-T`:** Use YAS **PIK Election** dropdown (`Contractual` / `Cash` / `PIK Capitalize`) to see `Final Accreted Factor` and duration changes live.
- **`CALL` / `PUT`:** Use **`CALL / YTW`** preset and always hedge premium callables with **`Dur (W)`** (Workout Duration), not maturity duration.
- **`PERP`:** Undated bonds use an exact closed-form perpetuity solver; watch `Curr Yld` and `YTW` (worst of Call vs. Perpetuity).
- **`ZERO`:** Click **`SYNC US-T`** on the `US TREASURIES` tab to pull fresh official Bills, Notes, Bonds, FRNs, and OTR TIPS; use **`T-BILL / ZERO`** preset for `ACT/360` Discount Rate & `31 CFR § 356` BEY.

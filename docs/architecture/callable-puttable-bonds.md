# Callable & Puttable Bonds — Yield-to-Worst (YTW) Architecture

Deterministic **Yield-to-Call (`YTC`)**, **Yield-to-Put (`YTP`)**, **Yield-to-Worst (`YTW`)**, and **Workout Duration (`ModDur Worst`, `DV01 Worst`)** are built natively on standard ORE `<CallableBondReferenceData>` XML (`<CallData>` / `<PutData>`) and QuantLib's `ORE.CashFlows` engine—requiring **zero external data sources** beyond bond prices.

---

## 1. Standard ORE XML Representation

Callable and puttable bonds use ORE's official `callableBondReferenceDatum` schema in [`bond-data/schema/ore/referencedata.xsd`](../../bond-data/schema/ore/referencedata.xsd) (`<Type>CallableBond</Type>` + `<CallableBondReferenceData>`):

- `<BondData>` holds the exact same fields as `<BondReferenceData>` (`Fixed`, step-up, amortizing, or `Floating`).
- `<CallData>` and/or `<PutData>` specify:
  - `<ScheduleData>` (`<Dates>` or `<Rules>`) — exercise / step-down dates.
  - `<Styles>` — `Bermudan` (discrete dates) or `American` (continuously exercisable from each step date).
  - `<Prices>` — ORE **fraction of par** (e.g., `1.03938` = `103.938%` of remaining principal; `1.00000` = par). Layer 2 validation rejects values `<= 0` or `> 2.5` to prevent 100× scale errors.
  - `<PriceTypes>` — `Clean` (standard) or `Dirty`.
  - `<IncludeAccruals>` — `true` (standard corporate convention: buyer receives accrued interest on exercise).

Seven representative corporate bonds in `bond-data/bonds/` already ship with full `<CallData>` schedules: `USP7464EAT30` & `US697660AF56` (Pampa 7.875% 2034 10NC5), `USP989MJBY67` (YPF 8.25% 2034 amortizing 9NC4), `USP9028NCA74` & `US879273AV26` (Telecom 9.25% 2033 amortizing 8NC3), and `USP9659RAB44` & `US92841RAB69` (Vista 8.50% 2033 amortizing 8NC3).

---

## 2. Deterministic YTW, YTC, and YTP Conventions

Follows **Bloomberg `YAS` / FINRA Rule 2232** institutional standards:

1. **Issuer Call Options (`CallData`):**
   - Because the issuer controls the call, an economically rational issuer calls whenever doing so lowers funding cost (hurting the bondholder).
   - $\text{YTC} = \min_{d \in \text{Calls}} \text{Yield}(d)$, scanning **every** future call step-down date (not only the first call—on multi-step amortizers like `USP989MJBY67` at `108.00`, the second call step at `102.063` can yield lower than the first call at `104.125`).
   - $\text{YTW} = \min(\text{YTM},\ \text{all future YTCs})$.
2. **Holder Put Options (`PutData`):**
   - Because the investor controls the put, $\text{YTP} = \max_{d \in \text{Puts}} \text{Yield}(d)$ reports the investor's strongest downside protection floor (`best_put_date`, `best_put_price`).
   - Puts do **not** artificially inflate conservative `YTW`.
3. **American Continuous Exercise Windows:**
   - On any constant-price call plateau $[d_k, d_{k+1})$, yield-to-call is monotonic in exercise date, so the global extremum always occurs at an endpoint (`d_k`, `d_{k+1}`, or maturity).
   - If `settle_date` is already inside an active `American` exercise window (`d_active <= settle_date < next_step`), the engine automatically evaluates the earliest notice-period exercise date (`settle_date + 30 calendar days`) at the active step price.
4. **Non-Callable / Non-Puttable Bonds:**
   - `YTW == YTM`, `workout_type == "Maturity"`, `mod_dur_worst == mod_dur`, with **zero** extra QuantLib calls on the live hot path (`solve_price_fast`).

---

## 3. Exact Truncated Cashflow & Risk Calculation

For each candidate exercise date $d_{\text{ex}} > d_{\text{settle}}$, `_build_truncated_leg` in [`src/bond_parser.py`](../../src/bond_parser.py) constructs an exact QuantLib `ORE.Leg`:

- Keeps all contractual coupons with `accrualEnd <= d_ex` (and `payDate > d_settle`).
- Keeps all scheduled amortizations strictly between `d_settle` and `d_ex`.
- For off-coupon exercise dates (`accrualStart < d_ex < accrualEnd`) with `Clean` + `IncludeAccrual=true`, adds exact stub accrued interest on `d_ex`.
- Redeems all remaining principal (`sum(redemptions >= d_ex)`) at `price_pct / 100.0` on `d_ex`.
- Solves yield via `ORE.CashFlows.yieldRate` (with a `_brentq` fallback for deep-premium negative yields) and converts to ICMA Effective Annual via `InterestRate.equivalentRate`.
- Computes **Workout Risk Metrics** (`mod_dur_worst`, `mac_dur_worst`, `convexity_worst`, `dv01_worst` normalized per 100 Current Face) directly on the winning workout leg.

---

## 4. Automated Verification

Run the dedicated callable/puttable test suite anytime:
```bash
.venv/bin/python tests/test_callable_puttable_bonds.py
```
Covers ORE XSD + Layer 2 validation across all 7 callable XMLs, discount-vs-premium YTW switching with exact truncated-leg NPV verification, multi-step amortizing YTW & American 30-day notice windows, combined callable + puttable bonds, Layer 2 `<Price>` scale guards, and end-to-end FastAPI REST + WebSocket streaming.

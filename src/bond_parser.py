"""Curve-free ORE XML -> QuantLib Bond parser and core fixed income analytics.

Validates standard ORE <ReferenceData><ReferenceDatum><BondReferenceData> XML
files against ORE's official XSD schema, runs Layer 2 financial checks, and
constructs QuantLib Bond & Leg objects directly via ORE's Python bindings
(which bundle QuantLib natively) without requiring any yield curve or Market.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
import math
from pathlib import Path
import math
import re
import threading
from typing import Any, Literal

import ORE
from lxml import etree

try:
    from fixing_store import FixingStore, get_default_fixing_store
except ImportError:
    from src.fixing_store import FixingStore, get_default_fixing_store

DEFAULT_SCHEMA_PATH = (
    Path(__file__).resolve().parent.parent / "bond-data" / "schema" / "ore" / "input.xsd"
)

DAY_COUNTER_ALIASES: dict[str, str] = {
    "ISMA-30/360": "30/360 (Bond Basis)",
    "ACT/365.FIXED": "ACT/365",
}

TENOR_TO_FREQUENCY: dict[str, int] = {
    "1Y": ORE.Annual,
    "6M": ORE.Semiannual,
    "3M": ORE.Quarterly,
    "1M": ORE.Monthly,
    "12M": ORE.Annual,
}


@dataclass
class ValidationReport:
    status: Literal["VALID", "WARNING", "ERROR"]
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class OptionEvent:
    exercise_date: date
    price_pct: float  # Redemption price per 100 remaining face (e.g. 103.938, 100.0)
    price_type: Literal["Clean", "Dirty"] = "Clean"
    style: Literal["Bermudan", "American"] = "Bermudan"
    include_accrual: bool = True
    option_type: Literal["Call", "Put"] = "Call"


@dataclass
class FloatingLegSpec:
    index_name: str
    is_in_arrears: bool
    is_overnight: bool
    fixing_days: int
    lookback_days: int
    rate_cutoff: int
    observation_shift: bool
    is_averaged: bool
    include_spread: bool
    spread_steps: list[tuple[date, float]]
    gearing_steps: list[tuple[date, float]]
    floor_steps: list[tuple[date, float]]
    cap_steps: list[tuple[date, float]]
    schedule_dates: list[date]
    notional_steps: list[tuple[date, float]]


@dataclass
class CmtResetSpec:
    """Contractual CMT/CMS Fixed-to-Fixed reset terms (for PerpNC AT1s & dated hybrids)."""

    index_name: str  # e.g. 'USD-CMT-5Y', 'USD-CMT-10Y', 'EUR-CMS-5Y'
    first_reset_date: date
    spread_bps: float
    reset_tenor: str = "5Y"
    step_up_bps: float = 0.0
    step_up_date: date | None = None
    sched_dates: list[date] = field(default_factory=list)
    notional_steps: list[tuple[date, float]] = field(default_factory=list)
    rate_steps: list[tuple[date, float]] = field(default_factory=list)


@dataclass
class CpiLegSpec:
    """Contractual inflation-linked bond terms (native ORE <LegType>CPI</LegType> + <CPILegData>)."""

    index_name: str  # e.g. 'USCPI', 'EUHICPXT'
    base_cpi: float  # contractual Reference CPI on dated date
    real_coupon_rate: float  # decimal real annual coupon rate (e.g. 0.02375)
    lag_months: int = 3
    interpolation: str = "Linear"  # 'Linear' (Canadian model / TIPS / Bund€i) or 'Flat'
    deflation_floor_pct: float | None = 100.0  # redemption principal floor (100 = par floor)
    subtract_inflation_notional: bool = False


@dataclass
class ConvertibleSpec:
    """Contractual convertible bond terms (native ORE <ConvertibleBondReferenceData>)."""

    underlying_symbol: str  # e.g. 'BABA', 'COIN', 'MSTR', 'UBER', 'RIVN'
    underlying_currency: str = "USD"
    underlying_exchange: str = "SMART"
    conversion_ratio_per_100: float = 1.0  # shares per 100 face notional (e.g. 0.95202 = 9.5202 per 1,000)
    conversion_price: float = 100.0  # 100 / conversion_ratio_per_100
    conversion_style: str = "American"
    soft_call_date: date | None = None
    soft_call_price_pct: float = 100.0
    soft_call_trigger_ratio: float | None = None  # e.g. 1.30 (130% of conversion price)
    soft_call_n_of_m: str | None = None  # e.g. '20/30'


@dataclass
class FxLinkedSpec:
    """Contractual Dual-Currency / FX-Linked settlement terms (native ORE <LegData><Indexings><Indexing>)."""

    fx_index: str  # e.g. 'FX-BCB-USD-BRL', 'FX-ECB-USD-IDR', 'FX-ECB-USD-INR'
    fx_pair: str  # e.g. 'USD-BRL', 'USD-IDR', 'USD-INR' (local units per 1 settle_ccy)
    settlement_currency: str = "USD"
    denomination_currency: str = "BRL"
    fixing_days: int = 5
    fixing_calendar: str = "US"


@dataclass
class PassThroughSpec:
    """Dynamic-Prepayment MBS & Pass-Through ABS terms (XSD-compliant PASS-THROUGH comment)."""

    kind: Literal["MBS", "ABS"] = "MBS"
    wac: float = 0.0600  # decimal weighted average coupon (MBS collateral rate)
    default_pool_factor: float = 1.0  # latest known trustee pool factor in (0, 1]
    default_psa: float | None = 150.0  # PSA speed (e.g. 150 = 150% PSA) for MBS
    default_cpr_pct: float | None = None  # flat annual CPR (%) for ABS or CPR-mode MBS
    delay_days: int = 24  # payment delay days (24d UMBS, 19d GNMA II, 0d ABS)
    coupon_rate: float = 0.055  # pass-through investor coupon rate (decimal)


@dataclass
class ParsedBond:
    isin: str
    issuer_id: str
    sub_type: str | None
    currency: str
    issue_date: date
    maturity_date: date | None
    settlement_days: int
    price_type: Literal["Clean", "Dirty"]
    initial_notional: float
    day_counter: ORE.DayCounter
    day_counter_name: str
    calendar: ORE.Calendar
    payment_convention: int
    frequency: int
    compounding: int
    bond: ORE.Bond
    validation: ValidationReport
    source_path: Path | None = None
    leg_type: Literal["Fixed", "Floating", "ZeroCouponFixed", "FixedToFloating", "CPI"] = "Fixed"
    floating: FloatingLegSpec | None = None
    index_quote: ORE.SimpleQuote | None = None
    forward_handle: ORE.RelinkableYieldTermStructureHandle | None = None
    ibor_index: ORE.IborIndex | None = None
    quoted_margin_bps: float | None = None
    call_schedule: list[OptionEvent] = field(default_factory=list)
    put_schedule: list[OptionEvent] = field(default_factory=list)
    is_perpetual: bool = False
    is_zero_coupon: bool = False
    is_fixed_to_floating: bool = False
    flip_date: date | None = None
    is_pik: bool = False
    is_pik_toggle: bool = False
    pik_cash_rate: float | None = None
    pik_rate: float | None = None
    pik_stepup_bps: float | None = None
    pik_spec: dict[str, Any] | None = None
    cmt_reset: CmtResetSpec | None = None
    cpi: CpiLegSpec | None = None
    convertible: ConvertibleSpec | None = None
    fx_linked: FxLinkedSpec | None = None
    pass_through: PassThroughSpec | None = None
    coupon_rate_initial: float | None = None

    @property
    def is_callable(self) -> bool:
        return bool(self.call_schedule)

    @property
    def is_puttable(self) -> bool:
        return bool(self.put_schedule)

    @property
    def is_cmt_reset(self) -> bool:
        return self.cmt_reset is not None

    @property
    def is_inflation_linked(self) -> bool:
        return self.cpi is not None

    @property
    def is_convertible(self) -> bool:
        return self.convertible is not None

    @property
    def is_fx_linked(self) -> bool:
        return self.fx_linked is not None

    @property
    def is_pass_through(self) -> bool:
        return self.pass_through is not None


def verify_isin_checksum(isin: str) -> bool:
    """Validate a 12-character ISIN using the ISO 6166 Luhn algorithm."""
    if len(isin) != 12 or not isin[:2].isalpha() or not isin[2:11].isalnum() or not isin[11].isdigit():
        return False
    digits = "".join(str(ord(ch) - 55) if ch.isalpha() else ch for ch in isin)
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        val = int(ch)
        if idx % 2 == 1:
            val *= 2
            if val > 9:
                val -= 9
        total += val
    return total % 10 == 0


@lru_cache(maxsize=4)
def _load_xml_schema(schema_path: Path) -> etree.XMLSchema:
    return etree.XMLSchema(etree.parse(str(schema_path)))


def to_ql_date(d: date | str) -> ORE.Date:
    if isinstance(d, str):
        y, m, day = map(int, d.strip().split("-"))
        return ORE.Date(day, m, y)
    return ORE.Date(d.day, d.month, d.year)


def parse_iso_date(iso: str) -> date:
    y, m, day = map(int, iso.strip().split("-"))
    return date(y, m, day)


def parse_day_counter(name: str) -> ORE.DayCounter:
    canonical = DAY_COUNTER_ALIASES.get(name.strip(), name.strip())
    return ORE.parseDayCounter(canonical)


def parse_calendar(name: str | None) -> ORE.Calendar:
    if not name or not name.strip():
        return ORE.NullCalendar()
    return ORE.parseCalendar(name.strip())


def parse_bdc(name: str | None) -> int:
    if not name or not name.strip():
        return ORE.Unadjusted
    return ORE.parseBusinessDayConvention(name.strip())


def parse_frequency(tenor: str | None) -> int:
    if not tenor or not tenor.strip():
        return ORE.Semiannual
    cleaned = tenor.strip().upper()
    if cleaned in TENOR_TO_FREQUENCY:
        return TENOR_TO_FREQUENCY[cleaned]
    return ORE.parseFrequency(cleaned)


def _extract_schedule_dates(
    leg_el: etree._Element,
    allow_perpetual: bool = False,
) -> tuple[list[date], str | None, bool]:
    """Extract boundary dates [d0, d1, ..., dN] from ORE <ScheduleData>.

    Returns (dates, tenor, is_perpetual). When <Rules> omits <EndDate> (valid in
    standard ORE ore_types.xsd since EndDate has minOccurs="0"), marks the leg as
    perpetual and generates a 100-year rolling schedule for accrual & YTC evaluation.
    """
    dates_block = leg_el.find("ScheduleData/Dates")
    if dates_block is not None:
        tenor = dates_block.findtext("Tenor")
        raw_dates = [parse_iso_date(el.text) for el in dates_block.findall("Dates/Date") if el.text]
        return raw_dates, tenor, False

    rules_block = leg_el.find("ScheduleData/Rules")
    if rules_block is not None:
        start_raw = (rules_block.findtext("StartDate") or "").strip()
        end_raw = (rules_block.findtext("EndDate") or "").strip()
        first_raw = (rules_block.findtext("FirstDate") or "").strip()
        tenor = rules_block.findtext("Tenor") or "6M"
        period = ORE.parsePeriod(tenor)
        cal = parse_calendar(rules_block.findtext("Calendar"))
        conv = parse_bdc(rules_block.findtext("Convention"))
        term_conv = parse_bdc(rules_block.findtext("TermConvention") or rules_block.findtext("Convention"))
        eom = (rules_block.findtext("EndOfMonth") or "false").strip().lower() == "true"

        start_py = parse_iso_date(start_raw)
        start = to_ql_date(start_py)
        is_perpetual = not end_raw
        if is_perpetual:
            if not allow_perpetual:
                raise ValueError("Missing <EndDate> in <ScheduleData><Rules> where perpetual schedule is not allowed.")
            horizon_yr = max(date.today().year + 100, start_py.year + 100)
            anchor = parse_iso_date(first_raw) if first_raw else start_py
            end_py = date(horizon_yr, anchor.month, min(anchor.day, 28))
            end = to_ql_date(end_py)
            rule = ORE.parseDateGenerationRule(rules_block.findtext("Rule") or "Forward")
        else:
            end = to_ql_date(end_raw)
            rule = ORE.parseDateGenerationRule(rules_block.findtext("Rule") or "Backward")

        if first_raw:
            first_ql = to_ql_date(first_raw)
            sched = ORE.Schedule(start, end, period, cal, conv, term_conv, rule, eom, first_ql)
        else:
            sched = ORE.Schedule(start, end, period, cal, conv, term_conv, rule, eom)
        py_dates = [parse_iso_date(d.ISO()) for d in sched]
        return py_dates, tenor, is_perpetual

    raise ValueError("Unsupported or missing <ScheduleData> (expected <Dates> or <Rules>).")


def _lookup_step(steps: list[tuple[date, float]], target: date) -> float:
    val = steps[0][1]
    for step_date, step_val in steps:
        if step_date <= target:
            val = step_val
        else:
            break
    return val


def _parse_bool(raw: str | None, default: bool = False) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().upper() in {"Y", "YES", "TRUE", "1"}


def _parse_lookback_days(raw: str | None) -> int:
    if not raw or not raw.strip():
        return 0
    s = raw.strip().upper()
    if s.endswith("D"):
        s = s[:-1]
    return int(s)


def _parse_stepped_strings(
    parent: etree._Element,
    container_tag: str,
    item_tag: str,
    default_start: date,
    default_val: str,
) -> list[tuple[date, str]]:
    steps: list[tuple[date, str]] = []
    for el in parent.findall(f"{container_tag}/{item_tag}"):
        if el.text is None or not el.text.strip():
            continue
        sd_raw = el.get("startDate")
        sd = parse_iso_date(sd_raw) if sd_raw else default_start
        steps.append((sd, el.text.strip()))
    if not steps:
        return [(default_start, default_val)]
    steps.sort(key=lambda x: x[0])
    return steps


def _lookup_step_str(steps: list[tuple[date, str]], target: date) -> str:
    val = steps[0][1]
    for step_date, step_val in steps:
        if step_date <= target:
            val = step_val
        else:
            break
    return val


def _parse_option_schedule(
    opt_el: etree._Element | None,
    option_type: Literal["Call", "Put"],
    issue_date: date,
    maturity_date: date | None,
    errors: list[str],
    warnings: list[str],
) -> list[OptionEvent]:
    """Parse ORE <CallData> or <PutData> (callableBondCallData) into sorted OptionEvents."""
    if opt_el is None:
        return []

    raw_dates, _, _ = _extract_schedule_dates(opt_el, allow_perpetual=False)
    if not raw_dates:
        errors.append(f"{option_type}Data <ScheduleData> contains no exercise dates.")
        return []

    for i in range(1, len(raw_dates)):
        if raw_dates[i] <= raw_dates[i - 1]:
            errors.append(
                f"{option_type}Data dates are not strictly ascending at index {i}: "
                f"{raw_dates[i - 1]} -> {raw_dates[i]}."
            )

    first_date = raw_dates[0]
    price_steps = _parse_stepped_floats(opt_el, "Prices/Price", first_date, default_val=1.0)
    style_steps = _parse_stepped_strings(opt_el, "Styles", "Style", first_date, default_val="Bermudan")
    ptype_steps = _parse_stepped_strings(opt_el, "PriceTypes", "PriceType", first_date, default_val="Clean")
    inc_steps = _parse_stepped_strings(opt_el, "IncludeAccruals", "IncludeAccrual", first_date, default_val="true")

    events: list[OptionEvent] = []
    for d in raw_dates:
        if d <= issue_date:
            errors.append(f"{option_type}Data date {d} must be strictly after IssueDate {issue_date}.")
            continue
        if maturity_date is not None and d > maturity_date:
            errors.append(f"{option_type}Data date {d} exceeds MaturityDate {maturity_date}.")
            continue
        if maturity_date is not None and d == maturity_date:
            warnings.append(f"{option_type}Data date {d} equals MaturityDate (redundant with maturity redemption).")

        raw_px = _lookup_step(price_steps, d)
        if raw_px <= 0.0 or raw_px > 2.5:
            errors.append(
                f"{option_type}Data <Price> {raw_px} on {d} is out of ORE fraction-of-par range (0, 2.5] "
                f"(use e.g. 1.03938 for 103.938% of par)."
            )
            continue

        style_raw = _lookup_step_str(style_steps, d).strip().lower()
        style: Literal["Bermudan", "American"] = "American" if style_raw == "american" else "Bermudan"
        if style_raw not in {"bermudan", "american", "european"}:
            warnings.append(f"{option_type}Data unknown Style '{style_raw}' on {d}; treating as Bermudan.")

        pt_raw = _lookup_step_str(ptype_steps, d).strip().lower()
        pt: Literal["Clean", "Dirty"] = "Dirty" if pt_raw == "dirty" else "Clean"
        inc_accr = _parse_bool(_lookup_step_str(inc_steps, d), default=True)

        events.append(
            OptionEvent(
                exercise_date=d,
                price_pct=round(raw_px * 100.0, 6),
                price_type=pt,
                style=style,
                include_accrual=inc_accr,
                option_type=option_type,
            )
        )
    return events


def _parse_stepped_floats(
    parent: etree._Element,
    xpath: str,
    default_start: date,
    default_val: float | None = None,
) -> list[tuple[date, float]]:
    steps: list[tuple[date, float]] = []
    for el in parent.findall(xpath):
        if el.text is None or not el.text.strip():
            continue
        sd_raw = el.get("startDate")
        sd = parse_iso_date(sd_raw) if sd_raw else default_start
        steps.append((sd, float(Decimal(el.text.strip()))))
    if not steps and default_val is not None:
        steps.append((default_start, default_val))
    steps.sort(key=lambda x: x[0])
    return steps


def _build_floating_index(
    index_name: str,
    forward_handle: ORE.RelinkableYieldTermStructureHandle,
) -> tuple[ORE.IborIndex, bool]:
    """Instantiate an ORE IborIndex/OvernightIndex backed by forward_handle.

    Returns (index_obj, is_overnight).
    """
    idx = index_name.strip().upper()
    if idx == "USD-SOFR":
        return ORE.Sofr(forward_handle), True
    if idx == "EUR-ESTR":
        return ORE.Estr(forward_handle), True
    if idx == "GBP-SONIA":
        return ORE.Sonia(forward_handle), True
    if idx == "EUR-EURIBOR-3M":
        return ORE.Euribor3M(forward_handle), False
    if idx == "EUR-EURIBOR-6M":
        return ORE.Euribor6M(forward_handle), False
    if idx == "USD-TBILL-13W":
        return (
            ORE.OvernightIndex(
                "USD-TBILL-13W",
                0,
                ORE.USDCurrency(),
                ORE.UnitedStates(ORE.UnitedStates.GovernmentBond),
                ORE.Actual360(),
                forward_handle,
            ),
            True,
        )
    # Generic fallback to ORE.parseIborIndex for any other standard IBOR name
    try:
        parsed_idx = ORE.parseIborIndex(idx, forward_handle)
    except Exception:
        parsed_idx = ORE.parseIborIndex(idx)
    is_on = isinstance(parsed_idx, ORE.OvernightIndex)
    return parsed_idx, is_on


# Per-thread cache of (min_date, max_date, store_count, fallback_rate) synced into
# QuantLib's IndexManager (ORE 1.8.18 is compiled with QL_ENABLE_SESSIONS -> thread-local IndexManager!)
_SYNCED_FIXINGS_STATE: dict[tuple[int, str], tuple[date, date, int, float]] = {}


def _sync_index_fixings(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    store: FixingStore,
    fallback_rate: float,
    fixing_overrides: dict[str | date, float] | None = None,
) -> dict[date, float]:
    """Ensure QuantLib's thread-local IndexManager has all fixings needed through ql_settle.

    Returns a dict of original values overwritten by fixing_overrides so caller can restore them.
    """
    assert parsed.floating is not None and parsed.ibor_index is not None
    spec = parsed.floating
    index = parsed.ibor_index
    idx_name = spec.index_name
    thread_key = (threading.get_ident(), idx_name)

    end_d = parse_iso_date(ql_settle.ISO())
    # Look back slightly before issue_date so earliest coupon fixing/lookback is covered
    start_d = parsed.issue_date - timedelta(days=max(14, spec.lookback_days * 2 + spec.fixing_days * 2 + 7))

    store_fixings = store.get_fixings(idx_name)
    prev_state = _SYNCED_FIXINGS_STATE.get(thread_key)

    if prev_state is None or prev_state[0] > start_d or prev_state[1] < end_d or prev_state[2] != len(store_fixings) or prev_state[3] != round(fallback_rate, 8):
        loop_start = min(start_d, prev_state[0]) if prev_state else start_d
        loop_end = max(end_d, prev_state[1]) if prev_state else end_d
        cal = index.fixingCalendar()
        sorted_known = sorted(store_fixings.items())
        known_idx = 0
        # Seed rate before earliest known fixing with earliest known (or fallback_rate)
        cur_rate = sorted_known[0][1] if sorted_known else fallback_rate
        d = loop_start
        while d <= loop_end:
            ql_d = to_ql_date(d)
            while known_idx < len(sorted_known) and sorted_known[known_idx][0] <= d:
                cur_rate = sorted_known[known_idx][1]
                known_idx += 1
            if cal.isBusinessDay(ql_d):
                index.addFixing(ql_d, cur_rate, True)
            d += timedelta(days=1)
        _SYNCED_FIXINGS_STATE[thread_key] = (
            loop_start,
            loop_end,
            len(store_fixings),
            round(fallback_rate, 8),
        )

    restored: dict[date, float] = {}
    if fixing_overrides:
        cal = index.fixingCalendar()
        for raw_d, val in fixing_overrides.items():
            py_d = raw_d if isinstance(raw_d, date) else parse_iso_date(str(raw_d)[:10])
            ql_d = to_ql_date(py_d)
            if cal.isBusinessDay(ql_d):
                try:
                    restored[py_d] = float(index.fixing(ql_d))
                except Exception:
                    restored[py_d] = fallback_rate
                index.addFixing(ql_d, float(val), True)
    return restored


def _prepare_floating_bond(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    index_rate: float | None = None,
    store: FixingStore | None = None,
    fixing_overrides: dict[str | date, float] | None = None,
    use_forward_curve: bool = False,
) -> dict[str, Any]:
    """Configure evaluationDate, forward curve handle, and fixings for a Floating bond."""
    assert parsed.floating is not None and parsed.forward_handle is not None and parsed.index_quote is not None
    spec = parsed.floating
    fix_store = store or get_default_fixing_store()

    ORE.Settings.instance().evaluationDate = ql_settle
    latest = fix_store.get_latest(spec.index_name, as_of=ql_settle.ISO())

    if index_rate is not None:
        eff_idx_rate = float(index_rate)
        idx_source = "caller_override"
        idx_date = ql_settle.ISO()
    else:
        eff_idx_rate = float(latest["rate"])
        idx_source = str(latest["source"])
        idx_date = str(latest["fixing_date"])

    # If OvernightIndexedCoupon has a floor that binds on flat projection, clamp projection cleanly
    proj_rate = eff_idx_rate
    if spec.is_overnight and spec.floor_steps:
        cur_spread = _lookup_step(spec.spread_steps, parse_iso_date(ql_settle.ISO()))
        cur_floor = _lookup_step(spec.floor_steps, parse_iso_date(ql_settle.ISO()))
        if proj_rate + cur_spread < cur_floor:
            proj_rate = cur_floor - cur_spread

    parsed.index_quote.setValue(proj_rate)

    curve_mode = "flat_index"
    fwd_curve_obj = None
    if use_forward_curve:
        fwd_pts = fix_store.get_forward_curve(spec.index_name)
        settle_iso = ql_settle.ISO()
        future_pts = [(p["pillar_date"], float(p["rate"])) for p in fwd_pts if p["pillar_date"] > settle_iso]
        if future_pts:
            ql_dates = [ql_settle] + [to_ql_date(d) for d, _ in future_pts]
            ql_rates = [proj_rate] + [r for _, r in future_pts]
            fwd_curve_obj = ORE.ForwardCurve(ql_dates, ql_rates, parsed.day_counter)
            fwd_curve_obj.enableExtrapolation()
            parsed.forward_handle.linkTo(fwd_curve_obj)
            curve_mode = "forward_curve"

    if fwd_curve_obj is None:
        flat_fwd = ORE.FlatForward(ql_settle, ORE.QuoteHandle(parsed.index_quote), parsed.day_counter)
        parsed.forward_handle.linkTo(flat_fwd)
        fwd_curve_obj = flat_fwd

    restored = _sync_index_fixings(
        parsed,
        ql_settle,
        fix_store,
        fallback_rate=eff_idx_rate,
        fixing_overrides=fixing_overrides,
    )

    return {
        "index_rate": eff_idx_rate,
        "index_rate_pct": round(eff_idx_rate * 100.0, 5),
        "index_rate_date": idx_date,
        "fixing_source": idx_source,
        "curve_mode": curve_mode,
        "forward_curve": fwd_curve_obj,
        "restored_fixings": restored,
    }


def _restore_fixing_overrides(parsed: ParsedBond, restored: dict[date, float]) -> None:
    if not restored or parsed.ibor_index is None:
        return
    for py_d, val in restored.items():
        parsed.ibor_index.addFixing(to_ql_date(py_d), val, True)


def _brentq(fn, a: float, b: float, tol: float = 1e-11, max_iter: int = 100) -> float:
    """Fast pure-Python Brent's root-finding method (zero external dependencies)."""
    fa = fn(a)
    fb = fn(b)
    if abs(fa) <= tol:
        return a
    if abs(fb) <= tol:
        return b
    if fa * fb > 0:
        raise ValueError(f"Root not bracketed on [{a}, {b}]: f(a)={fa:.6g}, f(b)={fb:.6g}")
    c, fc = a, fa
    d = e = b - a
    for _ in range(max_iter):
        if fb * fc > 0:
            c, fc = a, fa
            d = e = b - a
        if abs(fc) < abs(fb):
            a, b, c = b, c, b
            fa, fb, fc = fb, fc, fb
        tol1 = 2.0 * 2.220446049250313e-16 * abs(b) + 0.5 * tol
        xm = 0.5 * (c - b)
        if abs(xm) <= tol1 or abs(fb) <= tol:
            return b
        if abs(e) >= tol1 and abs(fa) > abs(fb):
            s = fb / fa
            if a == c:
                p = 2.0 * xm * s
                q = 1.0 - s
            else:
                q = fa / fc
                r = fb / fc
                p = s * (2.0 * xm * q * (q - r) - (b - a) * (r - 1.0))
                q = (q - 1.0) * (r - 1.0) * (s - 1.0)
            if p > 0:
                q = -q
            p = abs(p)
            if 2.0 * p < min(3.0 * xm * q - abs(tol1 * q), abs(e * q)):
                e = d
                d = p / q
            else:
                d = xm
                e = d
        else:
            d = xm
            e = d
        a, fa = b, fb
        if abs(d) > tol1:
            b += d
        else:
            b += tol1 if xm > 0 else -tol1
        fb = fn(b)
    return b


_PIK_TOGGLE_RE = re.compile(r"PIK-TOGGLE\s*:\s*([^\n]+)", re.IGNORECASE)
_CMT_RESET_RE = re.compile(r"RESET-CMT\s*:\s*([^\n]+)", re.IGNORECASE)
_PASS_THROUGH_RE = re.compile(r"PASS-THROUGH\s*:\s*([^\n]+)", re.IGNORECASE)


def _parse_pass_through_comment(bd: etree._Element) -> dict[str, str] | None:
    """Parse optional `<!-- PASS-THROUGH: kind=MBS wac=0.0635 delay_days=24 default_psa=150.0 pool_factor=0.892 -->`."""
    for child in bd:
        if isinstance(child, etree._Comment):
            text = str(child.text or "")
            m = _PASS_THROUGH_RE.search(text)
            if not m:
                continue
            kv: dict[str, str] = {}
            for k, v in re.findall(r"([a-zA-Z_]+)\s*=\s*([^\s,;]+)", m.group(1)):
                kv[k.lower()] = v.strip()
            if kv:
                return kv
    return None


def _compute_pass_through_analytics(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    clean_curr: float,
    accrued_curr: float,
    fixing_store: FixingStore | None = None,
    psa_speed_override: float | None = None,
    cpr_pct_override: float | None = None,
    pool_factor_override: float | None = None,
) -> dict[str, Any]:
    """Dynamic-prepayment cashflow projection, CBE/ICMA yield, WAL, ModDur, Convexity, DV01 & I-Spread for MBS/ABS."""
    spec = parsed.pass_through
    if spec is None or parsed.maturity_date is None:
        return {"is_pass_through": False}

    fix_store = fixing_store or get_default_fixing_store()
    settle_py = parse_iso_date(ql_settle.ISO())
    pf_row = fix_store.get_latest_pool_factor(parsed.isin, as_of=settle_py)

    # Resolve live/overridden pool factor, WAC, and prepayment speed
    if pool_factor_override is not None and 0.0 < pool_factor_override <= 1.0:
        pool_factor = float(pool_factor_override)
        pf_source = "manual_override"
    elif pf_row is not None:
        pool_factor = float(pf_row["factor"])
        pf_source = str(pf_row["source"])
    else:
        pool_factor = float(spec.default_pool_factor)
        pf_source = "xml_default"

    wac = float(pf_row["wac_pct"]) / 100.0 if (pf_row and pf_row.get("wac_pct") is not None) else spec.wac

    # Determine prepayment mode: explicit CPR override -> explicit PSA override -> stored -> XML default
    use_psa = False
    psa_val: float | None = None
    cpr_flat: float | None = None
    if cpr_pct_override is not None:
        cpr_flat = max(0.0, min(99.9, float(cpr_pct_override)))
    elif psa_speed_override is not None:
        use_psa = True
        psa_val = max(0.0, float(psa_speed_override))
    elif pf_row and pf_row.get("cpr_pct") is not None:
        cpr_flat = max(0.0, min(99.9, float(pf_row["cpr_pct"])))
    elif pf_row and pf_row.get("psa_speed") is not None:
        use_psa = True
        psa_val = max(0.0, float(pf_row["psa_speed"]))
    elif spec.default_psa is not None and spec.kind == "MBS":
        use_psa = True
        psa_val = max(0.0, float(spec.default_psa))
    else:
        cpr_flat = max(0.0, float(spec.default_cpr_pct or 0.0))

    # Loan age (WALA) and remaining months (WAM)
    wala = max(0, (settle_py.year - parsed.issue_date.year) * 12 + (settle_py.month - parsed.issue_date.month))
    wam = max(1, (parsed.maturity_date.year - settle_py.year) * 12 + (parsed.maturity_date.month - settle_py.month))
    if pf_row and pf_row.get("wam_months") is not None:
        wam = max(1, int(pf_row["wam_months"]))

    # Project cashflows per 100 CURRENT remaining balance (matching standard MBS/ABS CurrentFace clean quote!)
    bal = 100.0
    delay_yrs = max(0, int(spec.delay_days)) / 365.0
    cfs: list[tuple[float, float, float]] = []  # (t_years, total_cf, principal_cf)
    first_cpr_pct: float = 0.0
    first_smm_pct: float = 0.0

    if spec.kind == "MBS":
        r_wac_m = wac / 12.0
        r_cpn_m = spec.coupon_rate / 12.0
        # Fraction of current month remaining until month-end
        days_in_m = 30.0
        rem_frac = max(0.0, (days_in_m - min(settle_py.day, 30)) / days_in_m)
        for m in range(1, wam + 1):
            if bal <= 1e-8:
                break
            n_rem = wam - m + 1
            age = wala + m
            if use_psa and psa_val is not None:
                cpr_dec = (psa_val / 100.0) * min(0.06, 0.06 * (age / 30.0))
            else:
                cpr_dec = (cpr_flat or 0.0) / 100.0
            cpr_dec = min(max(cpr_dec, 0.0), 0.9999)
            smm = 1.0 - ((1.0 - cpr_dec) ** (1.0 / 12.0))
            if m == 1:
                first_cpr_pct = round(cpr_dec * 100.0, 3)
                first_smm_pct = round(smm * 100.0, 4)

            if r_wac_m > 1e-10:
                pmt = bal * r_wac_m / (1.0 - ((1.0 + r_wac_m) ** (-n_rem)))
                sched_prin = max(0.0, pmt - bal * r_wac_m)
            else:
                sched_prin = bal / n_rem
            sched_prin = min(sched_prin, bal)
            prepay = max(0.0, (bal - sched_prin) * smm)
            tot_prin = min(bal, sched_prin + prepay)
            if m == wam:
                tot_prin = bal
            interest = bal * r_cpn_m
            t_yrs = (rem_frac + (m - 1)) / 12.0 + delay_yrs
            cfs.append((max(1e-4, t_yrs), interest + tot_prin, tot_prin))
            bal -= tot_prin
    else:
        # Pass-Through ABS: periodic schedule (quarterly/semi-annual) with equal scheduled amort + optional CPR paydown
        freq_n = max(1, _freq_per_year(parsed.frequency))
        step_yrs = 1.0 / freq_n
        cpr_dec = min(max((cpr_flat or 0.0) / 100.0, 0.0), 0.9999)
        smm_p = 1.0 - ((1.0 - cpr_dec) ** step_yrs)
        first_cpr_pct = round(cpr_dec * 100.0, 3)
        first_smm_pct = round((1.0 - ((1.0 - cpr_dec) ** (1.0 / 12.0))) * 100.0, 4)
        dc = parsed.day_counter
        future_dates = sorted({cf.date() for cf in parsed.bond.cashflows() if cf.date() > ql_settle})
        n_periods = max(1, len(future_dates))
        for idx_p, ql_d in enumerate(future_dates):
            if bal <= 1e-8:
                break
            rem_p = n_periods - idx_p
            sched_prin = bal / rem_p
            prepay = max(0.0, (bal - sched_prin) * smm_p)
            tot_prin = bal if idx_p == n_periods - 1 else min(bal, sched_prin + prepay)
            interest = bal * (spec.coupon_rate / freq_n)
            t_yrs = max(1e-4, float(dc.yearFraction(ql_settle, ql_d)) + delay_yrs)
            cfs.append((t_yrs, interest + tot_prin, tot_prin))
            bal -= tot_prin

    dirty_curr = clean_curr + accrued_curr

    # Solve exact Bond-Equivalent Yield (semi-annual compounding) matching dirty_curr
    def _pv_semi(y_sa: float) -> float:
        base = 1.0 + y_sa / 2.0
        if base <= 1e-6:
            return 1e12
        return sum(cf_tot / (base ** (2.0 * t)) for t, cf_tot, _ in cfs)

    y_sa = _brentq(lambda y: _pv_semi(y) - dirty_curr, -0.50, 2.00, tol=1e-10, max_iter=120)
    y_icma = (1.0 + y_sa / 2.0) ** 2 - 1.0

    # Prepayment-adjusted WAL, Macaulay/Modified Duration, Convexity, and DV01
    wal_num = sum(t * prin for t, _, prin in cfs)
    wal_den = sum(prin for _, _, prin in cfs)
    wal_yrs = wal_num / wal_den if wal_den > 0 else 0.0

    dy = 1e-4
    pv_up = _pv_semi(y_sa + dy)
    pv_dn = _pv_semi(y_sa - dy)
    mod_dur = (pv_dn - pv_up) / (2.0 * dy * dirty_curr) if dirty_curr > 0 else 0.0
    mac_dur = mod_dur * (1.0 + y_sa / 2.0)
    convexity = (pv_up + pv_dn - 2.0 * dirty_curr) / (dy * dy * dirty_curr) if dirty_curr > 0 else 0.0
    dv01 = (pv_dn - pv_up) / 2.0

    # I-Spread vs. live matched-WAL U.S. Treasury CMT yield
    rf_info = fix_store.interpolate_nominal_yield(parsed.currency, wal_yrs, as_of=ql_settle.ISO())
    rf_pct = float(rf_info["rate_pct"]) if rf_info.get("rate_pct") is not None else None
    i_spread_bps = round((y_sa * 100.0 - rf_pct) * 100.0, 1) if rf_pct is not None else None

    return {
        "is_pass_through": True,
        "pass_through_kind": spec.kind,
        "prepay_model": f"{psa_val:.0f}% PSA" if (use_psa and psa_val is not None) else f"{first_cpr_pct:.1f}% CPR",
        "pool_factor": round(pool_factor, 6),
        "pool_factor_source": pf_source,
        "principal_factor": round(pool_factor, 6),
        "psa_speed": round(psa_val, 1) if psa_val is not None else None,
        "cpr_pct": first_cpr_pct,
        "smm_pct": first_smm_pct,
        "wac_pct": round(wac * 100.0, 3),
        "wam_months": wam,
        "wala_months": wala,
        "delay_days": spec.delay_days,
        "ytm_street_bond_functions_pct": round(y_sa * 100.0, 6),
        "ytm_street_cashflows_pct": round(y_sa * 100.0, 6),
        "ytm_annual_icma_pct": round(y_icma * 100.0, 6),
        "ytw_street_pct": round(y_sa * 100.0, 6),
        "ytw_icma_pct": round(y_icma * 100.0, 6),
        "wal_years": round(wal_yrs, 4),
        "macaulay_duration": round(mac_dur, 4),
        "modified_duration": round(mod_dur, 4),
        "spread_duration": round(mod_dur, 4),
        "rate_duration": round(mod_dur, 4),
        "mod_dur_worst": round(mod_dur, 4),
        "convexity": round(convexity, 4),
        "dv01_per_100_curr": round(dv01, 6),
        "cs01_per_100_curr": round(dv01, 6),
        "dv01_worst": round(dv01, 6),
        "i_spread_bps": i_spread_bps,
        "ust_wal_ref_pct": round(rf_pct, 4) if rf_pct is not None else None,
        "clean_price_orig": round(clean_curr * pool_factor, 6),
        "dirty_price_orig": round(dirty_curr * pool_factor, 6),
        "accrued_orig": round(accrued_curr * pool_factor, 6),
    }


def _parse_fx_indexing(leg_el: etree._Element, denom_ccy: str) -> FxLinkedSpec | None:
    """Parse native ORE <LegData><Indexings><Indexing> block for Dual-Currency / FX-Linked bonds.

    Expected Index syntax: 'FX-<SRC>-<SETTLE>-<DENOM>' (e.g. 'FX-BCB-USD-BRL', 'FX-ECB-USD-IDR').
    """
    idx_el = leg_el.find("Indexings/Indexing")
    if idx_el is None:
        return None
    fx_idx = (idx_el.findtext("Index") or "").strip().upper()
    if not fx_idx.startswith("FX-"):
        return None
    parts = fx_idx.split("-")
    settle_ccy = parts[2] if len(parts) >= 4 else "USD"
    den_ccy = parts[3] if len(parts) >= 4 else denom_ccy.upper()
    pair = f"{settle_ccy}-{den_ccy}"
    fd_raw = (idx_el.findtext("FixingDays") or idx_el.findtext("IndexFixingDays") or "5").strip()
    fixing_days = int(fd_raw) if fd_raw.isdigit() else 5
    fixing_cal = (idx_el.findtext("FixingCalendar") or idx_el.findtext("IndexFixingCalendar") or "US").strip()
    return FxLinkedSpec(
        fx_index=fx_idx,
        fx_pair=pair,
        settlement_currency=settle_ccy,
        denomination_currency=den_ccy,
        fixing_days=fixing_days,
        fixing_calendar=fixing_cal,
    )


def _compute_fx_linked_analytics(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    dirty_local: float,
    clean_local: float,
    local_ytm_icma_pct: float,
    fixing_store: FixingStore | None = None,
    fx_spot_override: float | None = None,
    fx_depreciation_pct_override: float | None = None,
) -> dict[str, Any]:
    """Compute live FX settlement proceeds, USD-equivalent yield, and FX Breakeven Depreciation."""
    spec = parsed.fx_linked
    if spec is None:
        return {"is_fx_linked": False}

    fix_store = fixing_store or get_default_fixing_store()
    if fx_spot_override is not None and fx_spot_override > 0:
        fx_spot = float(fx_spot_override)
        fx_date = ql_settle.ISO()
        fx_src = "manual_override"
    else:
        fx_info = fix_store.get_latest_fx(spec.fx_pair, as_of=ql_settle.ISO())
        fx_spot = float(fx_info["rate"])
        fx_date = str(fx_info["fixing_date"])
        fx_src = str(fx_info["source"])

    dep_pct = float(fx_depreciation_pct_override) if fx_depreciation_pct_override is not None else 0.0
    dep_dec = dep_pct / 100.0
    local_dec = local_ytm_icma_pct / 100.0

    # USD-equivalent annual return under assumed annual FX depreciation dep_dec
    usd_yield_dec = ((1.0 + local_dec) / max(1e-6, 1.0 + dep_dec)) - 1.0
    usd_yield_pct = round(usd_yield_dec * 100.0, 4)

    # Matched-maturity settlement-currency (USD) sovereign risk-free benchmark for FX Breakeven
    t_mat = (
        max(0.05, float(parsed.day_counter.yearFraction(ql_settle, to_ql_date(parsed.maturity_date))))
        if parsed.maturity_date is not None
        else 3.0
    )
    rf_info = fix_store.interpolate_nominal_yield(spec.settlement_currency, t_mat, as_of=ql_settle.ISO())
    rf_settle_dec = float(rf_info["rate"]) if rf_info.get("rate") is not None else 0.0450
    # Convert semi-annual CMT benchmark to annual ICMA for apples-to-apples breakeven comparison
    rf_annual_dec = (1.0 + rf_settle_dec / 2.0) ** 2 - 1.0 if spec.settlement_currency == "USD" else rf_settle_dec

    be_dep_dec = ((1.0 + local_dec) / (1.0 + rf_annual_dec)) - 1.0
    be_dep_pct = round(be_dep_dec * 100.0, 4)
    be_fx_rate = round(fx_spot * ((1.0 + be_dep_dec) ** t_mat), 4) if (1.0 + be_dep_dec) > 0 else None

    # Exact settlement currency cash per 1,000 local face
    settle_dirty_per_1k_local = round((dirty_local * 10.0) / fx_spot, 4) if fx_spot > 0 else None
    settle_clean_per_1k_local = round((clean_local * 10.0) / fx_spot, 4) if fx_spot > 0 else None

    return {
        "is_fx_linked": True,
        "fx_index": spec.fx_index,
        "fx_pair": spec.fx_pair,
        "denomination_currency": spec.denomination_currency,
        "settlement_currency": spec.settlement_currency,
        "fx_fixing_days": spec.fixing_days,
        "fx_spot": round(fx_spot, 5),
        "fx_spot_date": fx_date,
        "fx_source": fx_src,
        "fx_depreciation_pct": round(dep_pct, 3),
        "usd_yield_pct": usd_yield_pct,
        "usd_ref_yield_pct": round(rf_annual_dec * 100.0, 4),
        "fx_breakeven_dep_pct": be_dep_pct,
        "fx_breakeven_rate": be_fx_rate,
        "settle_clean_per_1k_local": settle_clean_per_1k_local,
        "settle_dirty_per_1k_local": settle_dirty_per_1k_local,
    }


def _parse_convertible_spec(
    conv_node: etree._Element,
    initial_notional: float,
    errors: list[str],
) -> ConvertibleSpec:
    """Extract ORE <ConvertibleBondReferenceData> conversion ratio, equity underlying & soft-call trigger."""
    cd = conv_node.find("ConversionData")
    if cd is None:
        raise ValueError("Missing <ConversionData> inside <ConvertibleBondReferenceData>.")

    und = cd.find("Underlying")
    if und is None:
        raise ValueError("Missing <ConversionData><Underlying> inside <ConvertibleBondReferenceData>.")
    sym = (und.findtext("Name") or "").strip().upper()
    if not sym:
        errors.append("Missing <ConversionData><Underlying><Name> equity ticker.")
    und_ccy = (und.findtext("Currency") or "USD").strip().upper()
    und_exch = (und.findtext("Exchange") or "SMART").strip().upper()

    ratios = [
        float(Decimal(el.text.strip()))
        for el in cd.findall("ConversionRatios/ConversionRatio")
        if el.text and el.text.strip()
    ]
    if not ratios or ratios[0] <= 0.0:
        errors.append("Missing or non-positive <ConversionData><ConversionRatios><ConversionRatio>.")
        cr_100 = 1.0
    else:
        cr_100 = ratios[0] * (100.0 / initial_notional) if initial_notional > 0 else ratios[0]
    conv_px = 100.0 / cr_100 if cr_100 > 0 else 0.0
    style = (cd.findtext("Styles/Style") or "American").strip()

    # Optional soft-call details inside <CallData>
    soft_call_date: date | None = None
    soft_call_price_pct: float = 100.0
    soft_call_trigger_ratio: float | None = None
    soft_call_n_of_m: str | None = None
    call_el = conv_node.find("CallData")
    if call_el is not None:
        soft_flags = [
            (el.text or "").strip().lower() == "true"
            for el in call_el.findall("Soft/Soft")
            if el.text
        ]
        trig_vals = [
            float(Decimal(el.text.strip()))
            for el in call_el.findall("TriggerRatios/TriggerRatio")
            if el.text and el.text.strip()
        ]
        nom_vals = [
            el.text.strip()
            for el in call_el.findall("NOfMTriggers/NOfMTrigger")
            if el.text and el.text.strip()
        ]
        px_vals = [
            float(Decimal(el.text.strip()))
            for el in call_el.findall("Prices/Price")
            if el.text and el.text.strip()
        ]
        c_dates, _, _ = _extract_schedule_dates(call_el, allow_perpetual=False)
        if c_dates:
            soft_call_date = c_dates[0]
        if px_vals:
            soft_call_price_pct = px_vals[0] * 100.0 if px_vals[0] <= 2.5 else px_vals[0]
        if (soft_flags and any(soft_flags)) or trig_vals:
            soft_call_trigger_ratio = trig_vals[0] if trig_vals else 1.30
        if nom_vals:
            soft_call_n_of_m = nom_vals[0]

    return ConvertibleSpec(
        underlying_symbol=sym,
        underlying_currency=und_ccy,
        underlying_exchange=und_exch,
        conversion_ratio_per_100=cr_100,
        conversion_price=conv_px,
        conversion_style=style,
        soft_call_date=soft_call_date,
        soft_call_price_pct=soft_call_price_pct,
        soft_call_trigger_ratio=soft_call_trigger_ratio,
        soft_call_n_of_m=soft_call_n_of_m,
    )


def _price_convertible_tf(
    stock_price: float,
    cr_100: float,
    maturity_years: float,
    rf_rate: float,
    credit_spread: float,
    vol: float,
    div_yield: float,
    coupon_times_amounts: list[tuple[float, float]],
    accrued_now: float,
    soft_call_time: float | None = None,
    soft_call_price_pct: float = 100.0,
    soft_call_trigger_px: float | None = None,
    n_steps: int = 60,
) -> float:
    """Tsiveriotis-Fernandes (1998) CRR binomial lattice for Convertible Bond clean price (per 100 face).

    Splits node value into Equity (discounted at rf) and Debt (discounted at rf + credit_spread),
    enforcing American conversion and optional issuer soft-call (e.g. 130% trigger) at every node.
    """
    T = max(1e-4, float(maturity_years))
    S0 = max(1e-6, float(stock_price))
    sigma = max(1e-4, float(vol))
    N = max(10, int(n_steps))
    dt = T / N

    u = math.exp(sigma * math.sqrt(dt))
    d = 1.0 / u
    drift = math.exp((rf_rate - div_yield) * dt)
    p = (drift - d) / (u - d)
    p = min(max(p, 0.0), 1.0)
    q = 1.0 - p

    df_rf = math.exp(-rf_rate * dt)
    df_risky = math.exp(-(rf_rate + max(0.0, credit_spread)) * dt)

    # Map future coupon cashflows to nearest lattice step (1..N)
    step_coupons = [0.0] * (N + 1)
    for t_cf, amt in coupon_times_amounts:
        if 0.0 < t_cf <= T + 1e-6:
            idx = min(N, max(1, int(round(t_cf / dt))))
            step_coupons[idx] += amt

    # Terminal payoff at maturity step N: max(conversion parity, 100 par redemption) + final coupon
    fin_cpn = step_coupons[N]
    E = [0.0] * (N + 1)
    D = [0.0] * (N + 1)
    s_j = S0 * (d ** N)
    u_over_d = u / d
    for j in range(N + 1):
        conv_val = cr_100 * s_j
        if conv_val > 100.0:
            E[j] = conv_val
            D[j] = fin_cpn
        else:
            E[j] = 0.0
            D[j] = 100.0 + fin_cpn
        s_j *= u_over_d

    # Backward induction (capturing exact in-tree Pelsser-Vorst Delta & Gamma at steps 1 & 2 -> zero grid-shift noise)
    v1_0 = v1_1 = 0.0
    v2_0 = v2_1 = v2_2 = 0.0
    for i in range(N - 1, -1, -1):
        t_i = i * dt
        cpn_i = step_coupons[i]
        callable_now = (soft_call_time is not None) and (t_i >= soft_call_time - 1e-9)
        s_j = S0 * (d ** i)
        new_E = [0.0] * (i + 1)
        new_D = [0.0] * (i + 1)
        for j in range(i + 1):
            e_cont = df_rf * (p * E[j + 1] + q * E[j])
            d_cont = df_risky * (p * D[j + 1] + q * D[j]) + cpn_i
            v_cont = e_cont + d_cont
            conv_val = cr_100 * s_j

            # Issuer soft-call check (if stock >= trigger price)
            if callable_now and (soft_call_trigger_px is None or s_j >= soft_call_trigger_px):
                call_dirty = soft_call_price_pct
                if v_cont > max(call_dirty, conv_val):
                    if conv_val >= call_dirty:
                        e_cont, d_cont = conv_val, 0.0
                    else:
                        e_cont, d_cont = 0.0, call_dirty
                    v_cont = e_cont + d_cont

            # Holder American conversion check
            if conv_val > v_cont:
                new_E[j] = conv_val
                new_D[j] = 0.0
            else:
                new_E[j] = e_cont
                new_D[j] = d_cont
            s_j *= u_over_d
        E, D = new_E, new_D
        if i == 2:
            v2_0 = E[0] + D[0]
            v2_1 = E[1] + D[1]
            v2_2 = E[2] + D[2]
        elif i == 1:
            v1_0 = E[0] + D[0]
            v1_1 = E[1] + D[1]

    dirty_fv = E[0] + D[0]
    s1_0, s1_1 = S0 * d, S0 * u
    s2_0, s2_1, s2_2 = S0 * d * d, S0, S0 * u * u
    dp_ds = (v1_1 - v1_0) / (s1_1 - s1_0) if s1_1 > s1_0 else 0.0
    d_up = (v2_2 - v2_1) / (s2_2 - s2_1) if s2_2 > s2_1 else 0.0
    d_dn = (v2_1 - v2_0) / (s2_1 - s2_0) if s2_1 > s2_0 else 0.0
    h2 = 0.5 * (s2_2 - s2_0)
    d2p_ds2 = (d_up - d_dn) / h2 if h2 > 0 else 0.0
    return dirty_fv - accrued_now, dp_ds, d2p_ds2


def _compute_convertible_analytics(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    clean_mkt: float,
    accrued_curr: float,
    fixing_store: FixingStore | None = None,
    stock_price_override: float | None = None,
    equity_vol_override: float | None = None,
    credit_spread_bps_override: float | None = None,
    div_yield_override: float | None = None,
    solve_implied_vol: bool = True,
) -> dict[str, Any]:
    """Compute Parity, Conversion Premium, Straight Bond Floor, TF Fair Value, Delta, Gamma, Vega & Implied Vol."""
    spec = parsed.convertible
    if spec is None:
        return {"is_convertible": False}

    fix_store = fixing_store or get_default_fixing_store()
    settle_py = parse_iso_date(ql_settle.ISO())
    eq = fix_store.get_equity_quote(spec.underlying_symbol)

    spot = float(stock_price_override) if stock_price_override is not None else float(eq["price"])
    spot_src = "manual_override" if stock_price_override is not None else str(eq["source"])
    vol = float(equity_vol_override) if equity_vol_override is not None else float(eq["hist_vol"])
    cs_bps = float(credit_spread_bps_override) if credit_spread_bps_override is not None else float(eq["credit_spread_bps"])
    div_y = float(div_yield_override) if div_yield_override is not None else float(eq["div_yield"])

    cr_100 = spec.conversion_ratio_per_100
    conv_px = spec.conversion_price
    parity = cr_100 * spot
    conv_prem_pct = ((clean_mkt / parity) - 1.0) * 100.0 if parity > 1e-9 else None

    dc = parsed.day_counter
    mat_ql = to_ql_date(parsed.maturity_date) if parsed.maturity_date else ql_settle
    t_mat = max(1e-4, float(dc.yearFraction(ql_settle, mat_ql)))

    # Risk-free yield interpolated from live UST CMT curve (or EUR CMS)
    rf_info = fix_store.interpolate_nominal_yield(parsed.currency, t_mat, as_of=ql_settle.ISO())
    rf_rate = float(rf_info["rate"]) if rf_info.get("rate") is not None else 0.0425
    cs_dec = max(0.0, cs_bps / 10000.0)

    # Exact straight credit Bond Floor via QuantLib BondFunctions::cleanPrice at rf + credit_spread
    ir_floor = ORE.InterestRate(rf_rate + cs_dec, dc, parsed.compounding, parsed.frequency)
    bond_floor = float(ORE.BondFunctions.cleanPrice(parsed.bond, ir_floor, ql_settle))
    inv_prem_pct = ((clean_mkt / bond_floor) - 1.0) * 100.0 if bond_floor > 1e-9 else None

    # Extract future coupon cashflow schedule relative to ql_settle
    cpn_cfs: list[tuple[float, float]] = []
    for cf in parsed.bond.cashflows():
        c = ORE.as_coupon(cf)
        if c is not None and c.date() > ql_settle:
            cpn_cfs.append((float(dc.yearFraction(ql_settle, c.date())), float(c.amount())))

    soft_call_time: float | None = None
    soft_call_trigger_px: float | None = None
    soft_call_active = False
    if spec.soft_call_date is not None:
        if spec.soft_call_trigger_ratio is not None:
            soft_call_trigger_px = round(conv_px * spec.soft_call_trigger_ratio, 4)
        if spec.soft_call_date <= settle_py:
            soft_call_time = 0.0
            soft_call_active = soft_call_trigger_px is None or spot >= soft_call_trigger_px
        else:
            soft_call_time = max(0.0, float(dc.yearFraction(ql_settle, to_ql_date(spec.soft_call_date))))

    # TF Binomial Fair Value + exact in-tree Pelsser-Vorst Greeks (Delta, Gamma) + Vega
    def _tf(s_val: float, v_val: float, n_st: int = 64) -> tuple[float, float, float]:
        return _price_convertible_tf(
            stock_price=s_val,
            cr_100=cr_100,
            maturity_years=t_mat,
            rf_rate=rf_rate,
            credit_spread=cs_dec,
            vol=v_val,
            div_yield=div_y,
            coupon_times_amounts=cpn_cfs,
            accrued_now=accrued_curr,
            soft_call_time=soft_call_time,
            soft_call_price_pct=spec.soft_call_price_pct,
            soft_call_trigger_px=soft_call_trigger_px,
            n_steps=n_st,
        )

    fv, dp_ds, d2p_ds2 = _tf(spot, vol, n_st=64)
    # Parity-normalized equity delta: dP / dParity = (dP / dS) / cr_100 in [0, 1]
    cb_delta = min(max(dp_ds / cr_100 if cr_100 > 0 else 0.0, 0.0), 1.0)
    shares_delta_1000 = dp_ds * 10.0  # shares per $1,000 face to hedge
    cb_gamma = (d2p_ds2 / cr_100) * (spot * 0.01) if cr_100 > 0 else 0.0

    # Vega: price change per +1% volatility (+0.01)
    fv_vol_up, _, _ = _tf(spot, vol + 0.01, n_st=64)
    cb_vega = fv_vol_up - fv

    # Implied Volatility inversion against market clean price (when market price > intrinsic floor & finite vol exists)
    implied_vol_pct: float | None = None
    if solve_implied_vol and clean_mkt > max(bond_floor, parity) + 0.05:
        try:
            f_lo = _tf(spot, 0.02, n_st=64)[0] - clean_mkt
            f_hi = _tf(spot, 2.50, n_st=64)[0] - clean_mkt
            if f_lo * f_hi <= 0.0:
                iv = _brentq(lambda v: _tf(spot, v, n_st=64)[0] - clean_mkt, 0.02, 2.50, tol=1e-4, max_iter=35)
                implied_vol_pct = round(iv * 100.0, 2)
        except Exception:
            implied_vol_pct = None

    if cb_delta >= 0.80:
        profile = "Equity-Like"
    elif cb_delta >= 0.40:
        profile = "Balanced"
    else:
        profile = "Bond-Like / Busted"

    return {
        "is_convertible": True,
        "underlying_symbol": spec.underlying_symbol,
        "underlying_exchange": spec.underlying_exchange,
        "underlying_currency": spec.underlying_currency,
        "stock_price": round(spot, 4),
        "stock_source": spot_src,
        "conversion_ratio_per_100": round(cr_100, 6),
        "conversion_ratio_per_1000": round(cr_100 * 10.0, 4),
        "conversion_price": round(conv_px, 4),
        "parity": round(parity, 4),
        "conv_premium_pct": round(conv_prem_pct, 2) if conv_prem_pct is not None else None,
        "bond_floor": round(bond_floor, 4),
        "inv_premium_pct": round(inv_prem_pct, 2) if inv_prem_pct is not None else None,
        "cb_fair_value": round(fv, 4),
        "cb_rich_cheap_pts": round(clean_mkt - fv, 4),
        "cb_delta": round(cb_delta, 4),
        "shares_delta_per_1000": round(shares_delta_1000, 4),
        "cb_gamma": round(cb_gamma, 4),
        "cb_vega": round(cb_vega, 4),
        "cb_vol_used_pct": round(vol * 100.0, 2),
        "cb_implied_vol_pct": implied_vol_pct,
        "cb_credit_spread_bps": round(cs_bps, 1),
        "cb_rf_rate_pct": round(rf_rate * 100.0, 3),
        "cb_div_yield_pct": round(div_y * 100.0, 2),
        "cb_profile": profile,
        "soft_call_date": spec.soft_call_date.isoformat() if spec.soft_call_date else None,
        "soft_call_trigger_ratio": spec.soft_call_trigger_ratio,
        "soft_call_trigger_px": soft_call_trigger_px,
        "soft_call_n_of_m": spec.soft_call_n_of_m,
        "soft_call_active": soft_call_active,
    }


def _parse_lag_months(raw: str | None, default: int = 3) -> int:
    if not raw or not raw.strip():
        return default
    m = re.match(r"^\s*(\d+)\s*M\s*$", raw.strip(), re.IGNORECASE)
    if m:
        return int(m.group(1))
    m_y = re.match(r"^\s*(\d+)\s*Y\s*$", raw.strip(), re.IGNORECASE)
    if m_y:
        return int(m_y.group(1)) * 12
    return default


def _compute_cpi_analytics(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    clean_real: float,
    accrued_real: float,
    real_yield_street_pct: float,
    real_yield_icma_pct: float,
    real_dv01_curr: float | None = None,
    fixing_store: FixingStore | None = None,
    index_ratio_override: float | None = None,
    nominal_yield_override: float | None = None,
) -> dict[str, Any]:
    """Compute Canadian-model Daily Ref CPI, Index Ratio, Inflation-Adjusted settlement cash,
    and matched-maturity Breakeven Inflation (BEI) for TIPS / Bund€i / OAT€i."""
    spec = parsed.cpi
    if spec is None:
        return {"is_inflation_linked": False}

    settle_py = parse_iso_date(ql_settle.ISO())
    fix_store = fixing_store or get_default_fixing_store()

    if index_ratio_override is not None:
        idx_ratio = round(float(index_ratio_override), 5)
        ref_cpi = round(idx_ratio * spec.base_cpi, 5)
        cpi_source = "manual_override"
        cpi_meta: dict[str, Any] = {}
    else:
        cpi_meta = fix_store.compute_ref_cpi(
            spec.index_name,
            settle_py,
            lag_months=spec.lag_months,
            interpolation=spec.interpolation,
        )
        ref_cpi = float(cpi_meta["ref_cpi"])
        idx_ratio = round(ref_cpi / spec.base_cpi, 5)
        cpi_source = str(cpi_meta["source"])

    infl_adj_clean = round(clean_real * idx_ratio, 6)
    infl_adj_accrued = round(accrued_real * idx_ratio, 6)
    infl_adj_dirty = round((clean_real + accrued_real) * idx_ratio, 6)
    deflation_floor_active = bool(
        spec.deflation_floor_pct is not None and idx_ratio < (spec.deflation_floor_pct / 100.0)
    )

    # Matched-maturity nominal sovereign benchmark yield & Breakeven Inflation (BEI)
    yrs_to_mat = (
        float(parsed.day_counter.yearFraction(ql_settle, to_ql_date(parsed.maturity_date)))
        if parsed.maturity_date is not None
        else 5.0
    )
    if nominal_yield_override is not None:
        nom_pct: float | None = round(float(nominal_yield_override) * 100.0, 4)
        nom_source = "manual_override"
        nom_pillars = ["manual"]
    else:
        nom_info = fix_store.interpolate_nominal_yield(parsed.currency, yrs_to_mat, as_of=ql_settle.ISO())
        nom_pct = round(float(nom_info["rate_pct"]), 4) if nom_info.get("rate_pct") is not None else None
        nom_source = str(nom_info.get("source") or "unavailable")
        nom_pillars = list(nom_info.get("pillars_used") or [])

    # Market convention: USD TIPS BEI compares semi-annual CMT nominal vs semi-annual real yield;
    # EUR Bund€i/OAT€i compares annual nominal yield vs annual ICMA real yield.
    ref_real_pct = real_yield_street_pct if parsed.currency.upper() == "USD" else real_yield_icma_pct
    bei_pct: float | None = None
    fisher_bei_pct: float | None = None
    if nom_pct is not None:
        bei_pct = round(nom_pct - ref_real_pct, 4)
        denom = 1.0 + ref_real_pct / 100.0
        if denom > 0:
            fisher_bei_pct = round((((1.0 + nom_pct / 100.0) / denom) - 1.0) * 100.0, 4)

    out_cpi: dict[str, Any] = {
        "is_inflation_linked": True,
        "cpi_index_name": spec.index_name,
        "base_cpi": round(spec.base_cpi, 5),
        "ref_cpi": round(ref_cpi, 5),
        "index_ratio": idx_ratio,
        "cpi_lag_months": spec.lag_months,
        "cpi_interpolation": spec.interpolation,
        "cpi_source": cpi_source,
        "cpi_month_lag3": cpi_meta.get("month_lag3"),
        "cpi_month_lag2": cpi_meta.get("month_lag2"),
        "deflation_floor_pct": spec.deflation_floor_pct,
        "deflation_floor_active": deflation_floor_active,
        "real_coupon_pct": round(spec.real_coupon_rate * 100.0, 4),
        "accrued_real": round(accrued_real, 6),
        "infl_adj_clean": infl_adj_clean,
        "infl_adj_accrued": infl_adj_accrued,
        "infl_adj_dirty": infl_adj_dirty,
        "real_yield_street_pct": round(real_yield_street_pct, 6),
        "real_yield_icma_pct": round(real_yield_icma_pct, 6),
        "nominal_ref_yield_pct": nom_pct,
        "nominal_ref_source": nom_source,
        "nominal_ref_pillars": nom_pillars,
        "breakeven_infl_pct": bei_pct,
        "fisher_breakeven_pct": fisher_bei_pct,
    }
    if real_dv01_curr is not None:
        out_cpi["real_dv01_per_100"] = round(real_dv01_curr, 6)
        out_cpi["infl_adj_dv01_per_100"] = round(real_dv01_curr * idx_ratio, 6)
    return out_cpi


def _parse_cmt_reset_comment(bd: etree._Element) -> dict[str, str] | None:
    """Parse optional `<!-- RESET-CMT: index=USD-CMT-5Y first_reset=2029-05-02 spread_bps=322.0 tenor=5Y -->`."""
    for child in bd:
        if isinstance(child, etree._Comment):
            text = str(child.text or "")
            m = _CMT_RESET_RE.search(text)
            if not m:
                continue
            kv: dict[str, str] = {}
            for k, v in re.findall(r"([a-zA-Z_]+)\s*=\s*([^\s,;]+)", m.group(1)):
                kv[k.lower()] = v.strip()
            if "index" in kv and "first_reset" in kv and "spread_bps" in kv:
                return kv
    return None


def _compute_cmt_reset_analytics(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    dirty_curr: float,
    clean_curr: float,
    current_coupon_pct: float | None,
    ytc_icma_pct: float | None,
    cmt_rate_override: float | None = None,
    fixing_store: FixingStore | None = None,
) -> dict[str, Any]:
    """Compute post-reset projected coupon, exact Extension Yield (Reset), and Call vs Extension economics.

    - Perpetual AT1s: exact two-phase perpetuity (pre-reset fixed NPV + discounted infinite post-reset tail).
    - Dated Hybrids (e.g. 60NC5 / 10NC5): exact QuantLib Bond yield on post-reset projected coupons.
    """
    spec = parsed.cmt_reset
    if spec is None:
        return {}

    settle_py = parse_iso_date(ql_settle.ISO())
    fix_store = fixing_store or get_default_fixing_store()
    if cmt_rate_override is not None:
        cmt_rate = float(cmt_rate_override)
        cmt_date = ql_settle.ISO()
        cmt_source = "manual_override"
    else:
        latest = fix_store.get_latest(spec.index_name, as_of=ql_settle.ISO())
        cmt_rate = float(latest["rate"])
        cmt_date = str(latest["fixing_date"])
        cmt_source = str(latest["source"])

    reset_cpn_dec = max(0.0, cmt_rate + spec.spread_bps / 10000.0)
    step_up_cpn_dec = max(0.0, reset_cpn_dec + spec.step_up_bps / 10000.0)
    reset_cpn_pct = round(reset_cpn_dec * 100.0, 4)

    dc = parsed.day_counter
    freq_n = _freq_per_year(parsed.frequency)
    ql_reset = to_ql_date(spec.first_reset_date)

    if parsed.is_perpetual:
        if settle_py >= spec.first_reset_date:
            # Already past first reset: single-phase perpetuity at reset_cpn_dec
            _, alpha, _ = _perpetual_coupon_and_alpha(parsed, ql_settle)
            y_ext_st = _solve_perpetual_yield(reset_cpn_dec, dirty_curr, alpha, freq_n)
            _, mod_dur_ext, _, _ = _perpetual_risk(reset_cpn_dec, y_ext_st, dirty_curr, alpha, freq_n)
        else:
            # Exact two-phase perpetuity: pre-reset coupons + infinite post-reset stream discounted from ql_reset
            pre_coupons: list[ORE.CashFlow] = []
            for cf in parsed.bond.cashflows():
                c = ORE.as_coupon(cf)
                if c is None:
                    continue
                if c.date() > ql_settle and c.accrualEndDate() <= ql_reset:
                    pre_coupons.append(ORE.SimpleCashFlow(float(c.amount()), c.date()))
                elif c.accrualStartDate() < ql_reset < c.accrualEndDate():
                    # Split stub coupon if reset falls mid-period (rare, e.g., Nutresa)
                    stub_amt = float(c.nominal()) * float(c.rate()) * float(dc.yearFraction(c.accrualStartDate(), ql_reset))
                    pre_coupons.append(ORE.SimpleCashFlow(stub_amt, ql_reset))

            def _two_phase_price(y_st: float) -> float:
                ir_try = ORE.InterestRate(y_st, dc, parsed.compounding, parsed.frequency)
                pre_npv = float(ORE.CashFlows.npv(pre_coupons, ir_try, False, ql_settle, ql_settle)) if pre_coupons else 0.0
                df_reset = float(ir_try.discountFactor(ql_settle, ql_reset))
                # Infinite post-reset tail worth 100 * c_reset / y_st on ql_reset (alpha=0)
                tail_val = (100.0 * reset_cpn_dec / y_st) * df_reset
                return pre_npv + tail_val

            y_ext_st = _brentq(lambda y: _two_phase_price(y) - dirty_curr, 1e-5, 5.0, tol=1e-11, max_iter=120)
            dy = 1e-4
            p_up = _two_phase_price(y_ext_st + dy)
            p_dn = _two_phase_price(max(y_ext_st - dy, 1e-5))
            h = (y_ext_st + dy) - max(y_ext_st - dy, 1e-5)
            mod_dur_ext = (p_dn - p_up) / (h * dirty_curr) if dirty_curr > 0 else 0.0

        y_ext_icma = (1.0 + y_ext_st / freq_n) ** freq_n - 1.0
    else:
        # Dated hybrid (e.g., 60NC5 Braskem/Vodafone/DNO, 10NC5 Bank Tier 2): exact QuantLib Bond with post-reset rates
        cal = parsed.calendar
        pconv = parsed.payment_convention
        coupons = []
        for i in range(len(spec.sched_dates) - 1):
            a_start = spec.sched_dates[i]
            a_end = spec.sched_dates[i + 1]
            ql_s = to_ql_date(a_start)
            ql_e = to_ql_date(a_end)
            pay_d = cal.adjust(ql_e, pconv)
            nom = _lookup_step(spec.notional_steps, a_start)
            if a_start < spec.first_reset_date:
                r = _lookup_step(spec.rate_steps, a_start)
            elif spec.step_up_date is not None and a_start >= spec.step_up_date:
                r = step_up_cpn_dec
            else:
                r = reset_cpn_dec
            coupons.append(ORE.FixedRateCoupon(pay_d, nom, r, dc, ql_s, ql_e))

        reset_bond = ORE.Bond(parsed.settlement_days, cal, to_ql_date(parsed.issue_date), coupons)
        ORE.Settings.instance().evaluationDate = ql_settle
        y_ext_st = float(
            ORE.BondFunctions.bondYield(
                reset_bond,
                ORE.BondPrice(clean_curr, ORE.BondPrice.Clean),
                dc,
                parsed.compounding,
                parsed.frequency,
                ql_settle,
                1e-10,
                100,
                max(reset_cpn_dec, 0.05),
            )
        )
        ir_ext = ORE.InterestRate(y_ext_st, dc, parsed.compounding, parsed.frequency)
        y_ext_icma = float(ir_ext.equivalentRate(ORE.Compounded, ORE.Annual, 1.0).rate())
        mod_dur_ext = float(ORE.BondFunctions.duration(reset_bond, ir_ext, ORE.Duration.Modified, ql_settle))

    ext_st_pct = round(y_ext_st * 100.0, 6)
    ext_icma_pct = round(y_ext_icma * 100.0, 6)
    cpn_delta_bps = (
        round((reset_cpn_pct - current_coupon_pct) * 100.0, 1)
        if current_coupon_pct is not None
        else None
    )
    ext_pickup_bps = (
        round((ext_icma_pct - ytc_icma_pct) * 100.0, 1)
        if ytc_icma_pct is not None
        else None
    )
    if cpn_delta_bps is None:
        call_econ = None
    elif cpn_delta_bps > 25.0:
        call_econ = "High Call Incentive"
    elif cpn_delta_bps < -25.0:
        call_econ = "Extension Risk"
    else:
        call_econ = "Neutral / Borderline"

    return {
        "is_cmt_reset": True,
        "cmt_index_name": spec.index_name,
        "cmt_rate_pct": round(cmt_rate * 100.0, 4),
        "cmt_rate_date": cmt_date,
        "cmt_source": cmt_source,
        "first_reset_date": spec.first_reset_date.isoformat(),
        "reset_tenor": spec.reset_tenor,
        "reset_spread_bps": round(spec.spread_bps, 2),
        "reset_coupon_pct": reset_cpn_pct,
        "reset_coupon_delta_bps": cpn_delta_bps,
        "extension_yield_street_pct": ext_st_pct,
        "extension_yield_icma_pct": ext_icma_pct,
        "extension_pickup_bps": ext_pickup_bps,
        "mod_dur_extension": round(mod_dur_ext, 4),
        "call_economics": call_econ,
    }


def _parse_pik_toggle_comment(bd: etree._Element) -> dict[str, float] | None:
    """Parse optional `<!-- PIK-TOGGLE: cash_rate=0.08625 pik_rate=0.09375 -->` metadata."""
    for child in bd:
        if isinstance(child, etree._Comment):
            text = str(child.text or "")
            m = _PIK_TOGGLE_RE.search(text)
            if not m:
                continue
            kv: dict[str, float] = {}
            for pair in re.findall(r"([a-zA-Z_]+)\s*=\s*([0-9.]+)", m.group(1)):
                kv[pair[0].lower()] = float(pair[1])
            if kv:
                return kv
    return None


def _final_accreted_factor(parsed: ParsedBond) -> float:
    """Return final positive maturity redemption / initial_notional (>= 1.0 for PIK bonds)."""
    if parsed.is_perpetual or parsed.initial_notional <= 0:
        return 1.0
    pos_reds = [float(cf.amount()) for cf in parsed.bond.redemptions() if float(cf.amount()) > 0.0]
    if not pos_reds:
        return 1.0
    return round(pos_reds[-1] / parsed.initial_notional, 6)


def _build_pik_election_bond(
    parsed: ParsedBond,
    settle_py: date,
    pik_election: Literal["contractual", "cash", "pik"] = "contractual",
) -> ParsedBond:
    """Construct an on-the-fly ParsedBond with dynamic Cash or PIK capitalization from settle_py forward."""
    if pik_election == "contractual" or parsed.pik_spec is None:
        return parsed

    spec = parsed.pik_spec
    sched_dates: list[date] = spec["sched_dates"]
    notional_steps: list[tuple[date, float]] = spec["notional_steps"]
    rate_steps: list[tuple[date, float]] = spec["rate_steps"]
    dc = parsed.day_counter
    cal = parsed.calendar
    pconv = parsed.payment_convention

    cash_r = parsed.pik_cash_rate
    pik_r = parsed.pik_rate
    if pik_r is None and cash_r is not None and parsed.pik_stepup_bps is not None:
        pik_r = cash_r + parsed.pik_stepup_bps / 10000.0
    if cash_r is None and pik_r is not None and parsed.pik_stepup_bps is not None:
        cash_r = pik_r - parsed.pik_stepup_bps / 10000.0

    coupons = []
    running_nom: float | None = None
    for i in range(len(sched_dates) - 1):
        a_start = sched_dates[i]
        a_end = sched_dates[i + 1]
        ql_start = to_ql_date(a_start)
        ql_end = to_ql_date(a_end)
        pay_date = cal.adjust(ql_end, pconv)
        contract_nom = _lookup_step(notional_steps, a_start)
        contract_rate = _lookup_step(rate_steps, a_start)

        if a_end <= settle_py:
            nom = contract_nom
            rate = contract_rate
            running_nom = _lookup_step(notional_steps, a_end)
        else:
            if running_nom is None:
                running_nom = contract_nom
            nom = running_nom
            if pik_election == "cash":
                rate = cash_r if cash_r is not None else contract_rate
            else:  # pik_election == "pik"
                rate = pik_r if pik_r is not None else contract_rate
                if i < len(sched_dates) - 2:
                    running_nom = nom * (1.0 + rate * float(dc.yearFraction(ql_start, ql_end)))

        coupons.append(ORE.FixedRateCoupon(pay_date, nom, rate, dc, ql_start, ql_end))

    elected_bond = ORE.Bond(parsed.settlement_days, cal, to_ql_date(parsed.issue_date), coupons)
    return replace(parsed, bond=elected_bond)


def _parse_floating_leg_components(
    flt_leg_el: etree._Element,
    sched_dates: list[date],
    notional_steps: list[tuple[date, float]],
    calendar: ORE.Calendar,
    day_counter: ORE.DayCounter,
    payment_conv: int,
    errors: list[str],
    warnings: list[str],
) -> tuple[
    FloatingLegSpec,
    list[ORE.CashFlow],
    ORE.SimpleQuote,
    ORE.RelinkableYieldTermStructureHandle,
    ORE.IborIndex,
    bool,
    float,
]:
    """Parse <FloatingLegData> and build QuantLib floating coupons + relinkable forward handle."""
    flt_el = flt_leg_el.find("FloatingLegData")
    if flt_el is None:
        raise ValueError("Missing <FloatingLegData> inside Floating leg.")

    index_name = (flt_el.findtext("Index") or "").strip().upper()
    if not index_name:
        raise ValueError("Missing <FloatingLegData><Index> element.")

    is_in_arrears = _parse_bool(flt_el.findtext("IsInArrears"), default=False)
    fixing_days_raw = flt_el.findtext("FixingDays")
    fixing_days = int(fixing_days_raw.strip()) if (fixing_days_raw and fixing_days_raw.strip()) else 2
    lookback_days = _parse_lookback_days(flt_el.findtext("Lookback"))
    rate_cutoff_raw = flt_el.findtext("RateCutoff")
    rate_cutoff = int(rate_cutoff_raw.strip()) if (rate_cutoff_raw and rate_cutoff_raw.strip()) else 0
    observation_shift = _parse_bool(flt_el.findtext("ObservationShift"), default=False)
    is_averaged = _parse_bool(flt_el.findtext("IsAveraged"), default=False)
    include_spread = _parse_bool(flt_el.findtext("IncludeSpread"), default=False)

    spread_steps = _parse_stepped_floats(flt_el, "Spreads/Spread", sched_dates[0], default_val=0.0)
    gearing_steps = _parse_stepped_floats(flt_el, "Gearings/Gearing", sched_dates[0], default_val=1.0)
    floor_steps = _parse_stepped_floats(flt_el, "Floors/Floor", sched_dates[0], default_val=None)
    cap_steps = _parse_stepped_floats(flt_el, "Caps/Cap", sched_dates[0], default_val=None)

    if lookback_days < 0:
        errors.append(f"Negative Lookback ({lookback_days}) not allowed.")
    if rate_cutoff < 0:
        errors.append(f"Negative RateCutoff ({rate_cutoff}) not allowed.")
    for sd, g in gearing_steps:
        if g <= 0:
            errors.append(f"Non-positive Gearing ({g}) on {sd}.")
    if floor_steps and cap_steps:
        if floor_steps[0][1] > cap_steps[0][1]:
            errors.append(f"Floor ({floor_steps[0][1]}) > Cap ({cap_steps[0][1]}).")

    seed_store = get_default_fixing_store()
    seed_rate = float(seed_store.get_latest(index_name)["rate"])
    index_quote = ORE.SimpleQuote(seed_rate)
    eval_ref = to_ql_date(date.today())
    ORE.Settings.instance().evaluationDate = eval_ref
    forward_handle = ORE.RelinkableYieldTermStructureHandle(
        ORE.FlatForward(eval_ref, ORE.QuoteHandle(index_quote), day_counter)
    )
    ibor_index, is_overnight = _build_floating_index(index_name, forward_handle)

    if is_overnight and not is_in_arrears:
        warnings.append(f"Overnight index '{index_name}' usually sets IsInArrears=true.")

    flt_spec = FloatingLegSpec(
        index_name=index_name,
        is_in_arrears=is_in_arrears,
        is_overnight=is_overnight,
        fixing_days=fixing_days,
        lookback_days=lookback_days,
        rate_cutoff=rate_cutoff,
        observation_shift=observation_shift,
        is_averaged=is_averaged,
        include_spread=include_spread,
        spread_steps=spread_steps,
        gearing_steps=gearing_steps,
        floor_steps=floor_steps,
        cap_steps=cap_steps,
        schedule_dates=sched_dates,
        notional_steps=notional_steps,
    )

    coupons: list[ORE.CashFlow] = []
    avg_method = ORE.RateAveraging.Simple if is_averaged else ORE.RateAveraging.Compound
    has_cap_or_floor = bool(floor_steps or cap_steps)

    for i in range(len(sched_dates) - 1):
        accrual_start = sched_dates[i]
        accrual_end = sched_dates[i + 1]
        ql_start = to_ql_date(accrual_start)
        ql_end = to_ql_date(accrual_end)
        pay_date = calendar.adjust(ql_end, payment_conv)
        nom = _lookup_step(notional_steps, accrual_start)
        sprd = _lookup_step(spread_steps, accrual_start)
        gear = _lookup_step(gearing_steps, accrual_start)

        if is_overnight:
            eff_lb = 0 if is_averaged else lookback_days
            eff_rc = 0 if is_averaged else rate_cutoff
            eff_sh = False if is_averaged else observation_shift
            coupons.append(
                ORE.OvernightIndexedCoupon(
                    pay_date,
                    nom,
                    ql_start,
                    ql_end,
                    ibor_index,
                    gear,
                    sprd,
                    ORE.Date(),
                    ORE.Date(),
                    day_counter,
                    False,
                    avg_method,
                    eff_lb,
                    eff_rc,
                    eff_sh,
                )
            )
        else:
            if has_cap_or_floor:
                c_val = _lookup_step(cap_steps, accrual_start) if cap_steps else 1e10
                f_val = _lookup_step(floor_steps, accrual_start) if floor_steps else -1e10
                coupons.append(
                    ORE.CappedFlooredIborCoupon(
                        pay_date,
                        nom,
                        ql_start,
                        ql_end,
                        fixing_days,
                        ibor_index,
                        gear,
                        sprd,
                        c_val,
                        f_val,
                        ORE.Date(),
                        ORE.Date(),
                        day_counter,
                        is_in_arrears,
                    )
                )
            else:
                coupons.append(
                    ORE.IborCoupon(
                        pay_date,
                        nom,
                        ql_start,
                        ql_end,
                        fixing_days,
                        ibor_index,
                        gear,
                        sprd,
                        ORE.Date(),
                        ORE.Date(),
                        day_counter,
                        is_in_arrears,
                    )
                )

    cur_spread_dec = _lookup_step(spread_steps, max(date.today(), sched_dates[0]))
    return flt_spec, coupons, index_quote, forward_handle, ibor_index, is_overnight, cur_spread_dec


def parse_ore_bond_file(
    xml_path: str | Path,
    schema_path: str | Path = DEFAULT_SCHEMA_PATH,
) -> ParsedBond:
    """Validate and parse an ORE <ReferenceData><BondReferenceData> XML file into QuantLib."""
    xml_path = Path(xml_path)
    schema_path = Path(schema_path)
    doc = etree.parse(str(xml_path))
    return _parse_ore_bond_doc(
        doc,
        source_name=xml_path.name,
        source_path=xml_path,
        schema_path=schema_path,
        check_filename=True,
    )


def parse_ore_bond_xml(
    xml_content: str | bytes,
    *,
    filename: str | None = None,
    schema_path: str | Path = DEFAULT_SCHEMA_PATH,
) -> ParsedBond:
    """Validate and parse raw ORE XML bytes/string strictly in memory (zero disk writes, XXE-safe)."""
    raw = xml_content.encode("utf-8") if isinstance(xml_content, str) else bytes(xml_content)
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    try:
        root = etree.fromstring(raw, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"XML syntax error: {exc}") from exc
    doc = etree.ElementTree(root)
    return _parse_ore_bond_doc(
        doc,
        source_name=filename or "<memory>",
        source_path=None,
        schema_path=Path(schema_path),
        check_filename=bool(filename),
    )


def _parse_ore_bond_doc(
    doc: etree._ElementTree,
    *,
    source_name: str,
    source_path: Path | None,
    schema_path: Path,
    check_filename: bool,
) -> ParsedBond:
    """Shared Layer-1 XSD + Layer-2 QuantLib parser for file-backed and in-memory ORE XML."""
    errors: list[str] = []
    warnings: list[str] = []

    root = doc.getroot()

    # Layer 1: Structural validation against standard ORE XSD
    schema = _load_xml_schema(schema_path)
    if not schema.validate(doc):
        for entry in schema.error_log:
            errors.append(f"XSD line {entry.line}: {entry.message}")
        raise ValueError(f"XSD validation failed for {source_name}:\n" + "\n".join(errors))

    # Locate ConvertibleBondReferenceData, CallableBondReferenceData, or plain BondReferenceData / BondData
    ref_datum = root.find("ReferenceDatum")
    convertible_node = root.find(".//ConvertibleBondReferenceData")
    if convertible_node is None:
        convertible_node = root.find(".//ConvertibleBondData")
    callable_node = root.find(".//CallableBondReferenceData")
    if callable_node is None:
        callable_node = root.find(".//CallableBondData")

    if convertible_node is not None:
        bd = convertible_node.find("BondData")
        if bd is None:
            raise ValueError("Missing <BondData> inside <ConvertibleBondReferenceData>.")
    elif callable_node is not None:
        bd = callable_node.find("BondData")
        if bd is None:
            raise ValueError("Missing <BondData> inside <CallableBondReferenceData>.")
    else:
        bd = root.find(".//BondReferenceData")
        if bd is None:
            bd = root.find(".//BondData")
    if bd is None:
        raise ValueError("No <BondReferenceData>, <CallableBondReferenceData>, <ConvertibleBondReferenceData>, or <BondData> node found in XML.")

    isin = (ref_datum.get("id") if ref_datum is not None else bd.findtext("SecurityId") or "").strip()
    issuer_id = (bd.findtext("IssuerId") or "").strip()
    sub_type = (bd.findtext("SubType") or "").strip() or None
    settlement_days = int((bd.findtext("SettlementDays") or "0").strip())
    calendar = parse_calendar(bd.findtext("Calendar"))
    issue_date = parse_iso_date(bd.findtext("IssueDate"))
    price_type_raw = (bd.findtext("PriceType") or "Clean").strip()
    price_type: Literal["Clean", "Dirty"] = "Dirty" if price_type_raw.lower() == "dirty" else "Clean"

    leg_els = bd.findall("LegData")
    if not leg_els:
        raise ValueError("Missing <LegData> inside bond XML.")

    # Layer 2 common metadata checks
    if not verify_isin_checksum(isin):
        warnings.append(f"ISIN '{isin}' failed ISO 6166 checksum validation.")

    expected_suffix = f"-{isin}.xml"
    if check_filename and not source_name.endswith(expected_suffix):
        warnings.append(f"Filename '{source_name}' does not end with expected '{expected_suffix}'.")

    # ------------------------------------------------------------------
    # Multi-Leg Fixed-to-Floating Bond (2 <LegData>: Fixed -> Floating)
    # ------------------------------------------------------------------
    if len(leg_els) == 2:
        t0 = (leg_els[0].findtext("LegType") or "").strip()
        t1 = (leg_els[1].findtext("LegType") or "").strip()
        if t0 != "Fixed" or t1 != "Floating":
            raise NotImplementedError(
                f"Multi-leg bond supports Fixed -> Floating only (found '{t0}' -> '{t1}')."
            )
        fix_el, flt_el_node = leg_els[0], leg_els[1]
        ccy0 = (fix_el.findtext("Currency") or "").strip()
        ccy1 = (flt_el_node.findtext("Currency") or "").strip()
        if ccy0 != ccy1:
            errors.append(f"Multi-leg currency mismatch: '{ccy0}' vs '{ccy1}'.")
        currency = ccy0

        dc0_name = (fix_el.findtext("DayCounter") or "").strip()
        dc0 = parse_day_counter(dc0_name)
        pconv0 = parse_bdc(fix_el.findtext("PaymentConvention"))
        fix_dates, fix_tenor, fix_perp = _extract_schedule_dates(fix_el, allow_perpetual=False)
        if fix_perp or len(fix_dates) < 2:
            errors.append("Fixed-to-Floating fixed leg must have finite start and flip dates.")
        fix_freq = parse_frequency(fix_tenor)

        dc1_name = (flt_el_node.findtext("DayCounter") or "").strip()
        dc1 = parse_day_counter(dc1_name)
        pconv1 = parse_bdc(flt_el_node.findtext("PaymentConvention"))
        flt_dates, flt_tenor, flt_perp = _extract_schedule_dates(flt_el_node, allow_perpetual=False)
        if flt_perp or len(flt_dates) < 2:
            errors.append("Fixed-to-Floating floating leg must have finite flip and maturity dates.")

        flip_date = fix_dates[-1]
        if flt_dates[0] != flip_date:
            errors.append(
                f"Fixed-to-Floating leg boundary mismatch: fixed leg ends {flip_date}, floating leg starts {flt_dates[0]}."
            )
        maturity_date = flt_dates[-1]

        for lbl, ds in (("Fixed leg", fix_dates), ("Floating leg", flt_dates)):
            for i in range(1, len(ds)):
                if ds[i] <= ds[i - 1]:
                    errors.append(f"{lbl} schedule dates not strictly ascending at index {i}: {ds[i - 1]} -> {ds[i]}.")

        fix_notional_steps = _parse_stepped_floats(fix_el, "Notionals/Notional", fix_dates[0])
        flt_notional_steps = _parse_stepped_floats(flt_el_node, "Notionals/Notional", flt_dates[0])
        if not fix_notional_steps or not flt_notional_steps:
            raise ValueError("Missing <Notionals><Notional> elements in Fixed-to-Floating bond.")
        initial_notional = fix_notional_steps[0][1]

        fix_rate_steps = _parse_stepped_floats(fix_el, "FixedLegData/Rates/Rate", fix_dates[0])
        if not fix_rate_steps:
            raise ValueError("Missing <FixedLegData><Rates><Rate> elements in Fixed-to-Floating bond.")

        call_schedule = []
        put_schedule = []
        if callable_node is not None:
            call_schedule = _parse_option_schedule(
                callable_node.find("CallData"), "Call", issue_date, maturity_date, errors, warnings
            )
            put_schedule = _parse_option_schedule(
                callable_node.find("PutData"), "Put", issue_date, maturity_date, errors, warnings
            )

        (
            flt_spec,
            flt_coupons,
            index_quote,
            forward_handle,
            ibor_index,
            is_overnight,
            cur_spread_dec,
        ) = _parse_floating_leg_components(
            flt_el_node, flt_dates, flt_notional_steps, calendar, dc1, pconv1, errors, warnings
        )

        if errors:
            raise ValueError(f"Financial validation failed for {isin}:\n" + "\n".join(errors))

        fix_coupons = []
        for i in range(len(fix_dates) - 1):
            a_start = fix_dates[i]
            a_end = fix_dates[i + 1]
            pay_date = calendar.adjust(to_ql_date(a_end), pconv0)
            nom = _lookup_step(fix_notional_steps, a_start)
            rate = _lookup_step(fix_rate_steps, a_start)
            fix_coupons.append(
                ORE.FixedRateCoupon(pay_date, nom, rate, dc0, to_ql_date(a_start), to_ql_date(a_end))
            )

        bond = ORE.Bond(settlement_days, calendar, to_ql_date(issue_date), fix_coupons + flt_coupons)
        if not is_overnight:
            vol = ORE.OptionletVolatilityStructureHandle(
                ORE.ConstantOptionletVolatility(0, calendar, ORE.Following, 0.0, dc1, ORE.Normal)
            )
            ORE.setCouponPricer(bond.cashflows(), ORE.BlackIborCouponPricer(vol))

        redemption_total = sum(cf.amount() for cf in bond.redemptions())
        if abs(redemption_total - initial_notional) > 1e-6:
            warnings.append(
                f"Total principal redemptions ({redemption_total:.6f}) != initial notional ({initial_notional:.6f})."
            )

        status_f2f: Literal["VALID", "WARNING", "ERROR"] = "WARNING" if warnings else "VALID"
        return ParsedBond(
            isin=isin,
            issuer_id=issuer_id,
            sub_type=sub_type,
            currency=currency,
            issue_date=issue_date,
            maturity_date=maturity_date,
            settlement_days=settlement_days,
            price_type=price_type,
            initial_notional=initial_notional,
            day_counter=dc0,
            day_counter_name=dc0.name(),
            calendar=calendar,
            payment_convention=pconv0,
            frequency=fix_freq,
            compounding=ORE.Compounded,
            bond=bond,
            validation=ValidationReport(status=status_f2f, errors=errors, warnings=warnings),
            source_path=source_path,
            leg_type="FixedToFloating",
            floating=flt_spec,
            index_quote=index_quote,
            forward_handle=forward_handle,
            ibor_index=ibor_index,
            quoted_margin_bps=round(cur_spread_dec * 10000.0, 4),
            call_schedule=call_schedule,
            put_schedule=put_schedule,
            is_fixed_to_floating=True,
            flip_date=flip_date,
            coupon_rate_initial=fix_rate_steps[0][1],
        )

    if len(leg_els) > 2:
        raise NotImplementedError(f"Unsupported leg count ({len(leg_els)}); expected 1 or 2 <LegData> blocks.")

    leg_el = leg_els[0]
    leg_type = (leg_el.findtext("LegType") or "").strip()
    if leg_type not in {"Fixed", "Floating", "ZeroCouponFixed", "CPI"}:
        raise NotImplementedError(
            f"LegType '{leg_type}' is not implemented yet (supports 'Fixed', 'Floating', 'ZeroCouponFixed', and 'CPI')."
        )

    currency = (leg_el.findtext("Currency") or "").strip()
    dc_name = (leg_el.findtext("DayCounter") or "").strip()
    day_counter = parse_day_counter(dc_name)
    payment_conv = parse_bdc(leg_el.findtext("PaymentConvention"))

    sched_dates, tenor, is_perpetual = _extract_schedule_dates(
        leg_el, allow_perpetual=(leg_type == "Fixed")
    )
    if len(sched_dates) < 2:
        raise ValueError("ScheduleData must contain at least 2 dates (start and maturity).")
    frequency = parse_frequency(tenor)
    maturity_date: date | None = None if is_perpetual else sched_dates[-1]

    # Parse stepped Notionals
    notional_steps: list[tuple[date, float]] = []
    for n_el in leg_el.findall("Notionals/Notional"):
        sd_raw = n_el.get("startDate")
        sd = parse_iso_date(sd_raw) if sd_raw else sched_dates[0]
        notional_steps.append((sd, float(Decimal(n_el.text.strip()))))
    if not notional_steps:
        raise ValueError("Missing <Notionals><Notional> elements.")
    notional_steps.sort(key=lambda x: x[0])
    initial_notional = notional_steps[0][1]

    for i in range(1, len(sched_dates)):
        if sched_dates[i] <= sched_dates[i - 1]:
            errors.append(f"Schedule dates are not strictly ascending at index {i}: {sched_dates[i - 1]} -> {sched_dates[i]}.")

    has_increasing_notional = False
    for i in range(1, len(notional_steps)):
        if notional_steps[i][1] > notional_steps[i - 1][1] + 1e-12:
            has_increasing_notional = True
        if notional_steps[i][1] <= 0:
            errors.append(f"Non-positive notional {notional_steps[i][1]} on {notional_steps[i][0]}.")

    # Parse optional PIK-Toggle, CMT/CMS Reset, and Pass-Through ABS/MBS metadata from XML comments (100% ORE XSD compliant)
    pik_comment = _parse_pik_toggle_comment(bd)
    cmt_comment = _parse_cmt_reset_comment(bd)
    pt_comment = _parse_pass_through_comment(bd)
    is_pik_toggle = pik_comment is not None
    is_pik = (leg_type == "Fixed") and (has_increasing_notional or is_pik_toggle)
    pik_cash_rate: float | None = None
    pik_rate: float | None = None
    pik_stepup_bps: float | None = None
    if pik_comment is not None:
        pik_cash_rate = pik_comment.get("cash_rate")
        pik_rate = pik_comment.get("pik_rate")
        pik_stepup_bps = pik_comment.get("pik_stepup_bps")
        if pik_stepup_bps is None and pik_cash_rate is not None and pik_rate is not None:
            pik_stepup_bps = round((pik_rate - pik_cash_rate) * 10000.0, 2)
        elif pik_rate is None and pik_cash_rate is not None and pik_stepup_bps is not None:
            pik_rate = pik_cash_rate + pik_stepup_bps / 10000.0

    # Parse optional CallData / PutData schedules (standard ORE CallableBondReferenceData)
    call_schedule: list[OptionEvent] = []
    put_schedule: list[OptionEvent] = []
    if callable_node is not None:
        call_schedule = _parse_option_schedule(
            callable_node.find("CallData"), "Call", issue_date, maturity_date, errors, warnings
        )
        put_schedule = _parse_option_schedule(
            callable_node.find("PutData"), "Put", issue_date, maturity_date, errors, warnings
        )

    convertible_spec: ConvertibleSpec | None = None
    if convertible_node is not None:
        convertible_spec = _parse_convertible_spec(convertible_node, initial_notional, errors)

    fx_linked_spec: FxLinkedSpec | None = _parse_fx_indexing(leg_el, currency)

    # ------------------------------------------------------------------
    # LegType == "ZeroCouponFixed" (US T-Bills, Bund 0%, Treasury STRIPS)
    # ------------------------------------------------------------------
    if leg_type == "ZeroCouponFixed":
        if is_perpetual or maturity_date is None:
            errors.append("ZeroCouponFixed bond must specify a finite maturity date.")
        if len(notional_steps) > 1:
            warnings.append("ZeroCouponFixed bond has multiple Notionals; using initial notional for redemption.")
        zcf_rates = [
            float(Decimal(r_el.text.strip()))
            for r_el in leg_el.findall("ZeroCouponFixedLegData/Rates/Rate")
            if r_el.text and r_el.text.strip()
        ]
        if zcf_rates and any(abs(r) > 1e-12 for r in zcf_rates):
            warnings.append(f"ZeroCouponFixed bond specifies non-zero rate(s) {zcf_rates}; modeling redemption at par 100.")
        if errors:
            raise ValueError(f"Financial validation failed for {isin}:\n" + "\n".join(errors))

        assert maturity_date is not None
        bond = ORE.ZeroCouponBond(
            settlement_days,
            calendar,
            initial_notional,
            to_ql_date(maturity_date),
            payment_conv,
            initial_notional,
            to_ql_date(issue_date),
        )
        redemption_total = sum(cf.amount() for cf in bond.redemptions())
        if abs(redemption_total - initial_notional) > 1e-6:
            warnings.append(
                f"Total principal redemptions ({redemption_total:.6f}) != initial notional ({initial_notional:.6f})."
            )
        status_z: Literal["VALID", "WARNING", "ERROR"] = "WARNING" if warnings else "VALID"
        return ParsedBond(
            isin=isin,
            issuer_id=issuer_id,
            sub_type=sub_type,
            currency=currency,
            issue_date=issue_date,
            maturity_date=maturity_date,
            settlement_days=settlement_days,
            price_type=price_type,
            initial_notional=initial_notional,
            day_counter=day_counter,
            day_counter_name=day_counter.name(),
            calendar=calendar,
            payment_convention=payment_conv,
            frequency=frequency,
            compounding=ORE.Compounded,
            bond=bond,
            validation=ValidationReport(status=status_z, errors=errors, warnings=warnings),
            source_path=source_path,
            leg_type="ZeroCouponFixed",
            call_schedule=call_schedule,
            put_schedule=put_schedule,
            is_perpetual=False,
            is_zero_coupon=True,
            coupon_rate_initial=0.0,
        )

    # ------------------------------------------------------------------
    # LegType == "CPI" (Inflation-Linked: U.S. TIPS, German Bund€i, French OAT€i)
    # ------------------------------------------------------------------
    if leg_type == "CPI":
        cpi_el = leg_el.find("CPILegData")
        if cpi_el is None:
            raise ValueError("Missing <CPILegData> inside CPI inflation-linked bond XML.")
        cpi_index = (cpi_el.findtext("Index") or "").strip().upper()
        if not cpi_index:
            errors.append("Missing <CPILegData><Index> element.")
        base_cpi_raw = (cpi_el.findtext("BaseCPI") or "").strip()
        base_cpi_val = float(Decimal(base_cpi_raw)) if base_cpi_raw else 0.0
        if base_cpi_val <= 0.0:
            errors.append(f"Invalid or missing <CPILegData><BaseCPI> ({base_cpi_raw!r}); must be > 0.")

        cpi_rate_steps: list[tuple[date, float]] = []
        for r_el in cpi_el.findall("Rates/Rate"):
            sd_raw = r_el.get("startDate")
            sd = parse_iso_date(sd_raw) if sd_raw else sched_dates[0]
            cpi_rate_steps.append((sd, float(Decimal(r_el.text.strip()))))
        if not cpi_rate_steps:
            errors.append("Missing <CPILegData><Rates><Rate> real coupon element.")
        cpi_rate_steps.sort(key=lambda x: x[0])

        lag_months = _parse_lag_months(cpi_el.findtext("ObservationLag"), default=3)
        interp_txt = (cpi_el.findtext("Interpolation") or "").strip()
        if not interp_txt:
            interp_bool = _parse_bool(cpi_el.findtext("Interpolated"), default=True)
            interp_txt = "Linear" if interp_bool else "Flat"
        sub_infl_notional = _parse_bool(cpi_el.findtext("SubtractInflationNotional"), default=False)
        floor_raw = (cpi_el.findtext("FinalFlowFloor") or "").strip()
        deflation_floor_pct = float(Decimal(floor_raw)) if floor_raw else 100.0

        if is_perpetual or maturity_date is None:
            errors.append("CPI inflation-linked bond must specify a finite maturity date.")
        if errors:
            raise ValueError(f"Financial validation failed for {isin}:\n" + "\n".join(errors))

        # Build unadjusted real ORE.Bond (real coupon & real 100 par redemption) for exact Real Yield & Real Duration
        cpi_coupons = []
        for i in range(len(sched_dates) - 1):
            a_start = sched_dates[i]
            a_end = sched_dates[i + 1]
            pay_d = calendar.adjust(to_ql_date(a_end), payment_conv)
            nom = _lookup_step(notional_steps, a_start)
            rate = _lookup_step(cpi_rate_steps, a_start)
            cpi_coupons.append(
                ORE.FixedRateCoupon(pay_d, nom, rate, day_counter, to_ql_date(a_start), to_ql_date(a_end))
            )
        bond = ORE.Bond(settlement_days, calendar, to_ql_date(issue_date), cpi_coupons)
        redemption_total = sum(cf.amount() for cf in bond.redemptions())
        if abs(redemption_total - initial_notional) > 1e-6:
            warnings.append(
                f"Total real principal redemptions ({redemption_total:.6f}) != initial notional ({initial_notional:.6f})."
            )

        cpi_spec = CpiLegSpec(
            index_name=cpi_index,
            base_cpi=base_cpi_val,
            real_coupon_rate=cpi_rate_steps[0][1],
            lag_months=lag_months,
            interpolation=interp_txt,
            deflation_floor_pct=deflation_floor_pct,
            subtract_inflation_notional=sub_infl_notional,
        )
        status_cpi: Literal["VALID", "WARNING", "ERROR"] = "WARNING" if warnings else "VALID"
        return ParsedBond(
            isin=isin,
            issuer_id=issuer_id,
            sub_type=sub_type,
            currency=currency,
            issue_date=issue_date,
            maturity_date=maturity_date,
            settlement_days=settlement_days,
            price_type=price_type,
            initial_notional=initial_notional,
            day_counter=day_counter,
            day_counter_name=day_counter.name(),
            calendar=calendar,
            payment_convention=payment_conv,
            frequency=frequency,
            compounding=ORE.Compounded,
            bond=bond,
            validation=ValidationReport(status=status_cpi, errors=errors, warnings=warnings),
            source_path=source_path,
            leg_type="CPI",
            call_schedule=call_schedule,
            put_schedule=put_schedule,
            is_perpetual=False,
            is_zero_coupon=False,
            cpi=cpi_spec,
            coupon_rate_initial=cpi_rate_steps[0][1],
        )

    if leg_type == "Fixed":
        # Parse stepped Fixed Rates
        rate_steps: list[tuple[date, float]] = []
        for r_el in leg_el.findall("FixedLegData/Rates/Rate"):
            sd_raw = r_el.get("startDate")
            sd = parse_iso_date(sd_raw) if sd_raw else sched_dates[0]
            rate_steps.append((sd, float(Decimal(r_el.text.strip()))))
        if not rate_steps:
            raise ValueError("Missing <FixedLegData><Rates><Rate> elements.")
        rate_steps.sort(key=lambda x: x[0])

        is_zero_coupon = (
            not is_perpetual
            and convertible_spec is None
            and len(notional_steps) == 1
            and all(abs(r) <= 1e-12 for _, r in rate_steps)
        )
        if is_perpetual and all(abs(r) <= 1e-12 for _, r in rate_steps):
            errors.append("Perpetual bond must have a strictly positive coupon rate.")

        if errors:
            raise ValueError(f"Financial validation failed for {isin}:\n" + "\n".join(errors))

        # Build QuantLib FixedRateCoupon leg (pass ONLY coupons to ORE.Bond so QuantLib
        # auto-generates AmortizingPayment & Redemption without doubling principal!)
        coupons = []
        for i in range(len(sched_dates) - 1):
            accrual_start = sched_dates[i]
            accrual_end = sched_dates[i + 1]
            pay_date = calendar.adjust(to_ql_date(accrual_end), payment_conv)
            nom = _lookup_step(notional_steps, accrual_start)
            rate = _lookup_step(rate_steps, accrual_start)
            coupons.append(
                ORE.FixedRateCoupon(
                    pay_date,
                    nom,
                    rate,
                    day_counter,
                    to_ql_date(accrual_start),
                    to_ql_date(accrual_end),
                )
            )

        bond = ORE.Bond(settlement_days, calendar, to_ql_date(issue_date), coupons)

        redemption_total = sum(cf.amount() for cf in bond.redemptions())
        if abs(redemption_total - initial_notional) > 1e-6:
            warnings.append(
                f"Total principal redemptions ({redemption_total:.6f}) != initial notional ({initial_notional:.6f})."
            )

        if is_pik and pik_cash_rate is None and pik_rate is None:
            pik_rate = rate_steps[0][1]
        elif is_pik_toggle and pik_cash_rate is None:
            pik_cash_rate = rate_steps[0][1]
            if pik_rate is None and pik_stepup_bps is not None:
                pik_rate = pik_cash_rate + pik_stepup_bps / 10000.0

        cmt_reset_obj: CmtResetSpec | None = None
        if cmt_comment is not None:
            cmt_reset_obj = CmtResetSpec(
                index_name=cmt_comment["index"].upper(),
                first_reset_date=parse_iso_date(cmt_comment["first_reset"]),
                spread_bps=float(cmt_comment["spread_bps"]),
                reset_tenor=cmt_comment.get("tenor", "5Y").upper(),
                step_up_bps=float(cmt_comment.get("step_up_bps", "0.0")),
                step_up_date=parse_iso_date(cmt_comment["step_up_date"]) if "step_up_date" in cmt_comment else None,
                sched_dates=sched_dates,
                notional_steps=notional_steps,
                rate_steps=rate_steps,
            )

        pt_spec_obj: PassThroughSpec | None = None
        if pt_comment is not None:
            pt_kind_raw = pt_comment.get("kind", "MBS").upper()
            pt_kind: Literal["MBS", "ABS"] = "ABS" if pt_kind_raw == "ABS" else "MBS"
            pt_spec_obj = PassThroughSpec(
                kind=pt_kind,
                wac=float(pt_comment.get("wac", str(rate_steps[0][1] + (0.0075 if pt_kind == "MBS" else 0.0)))),
                default_pool_factor=float(pt_comment.get("pool_factor", "1.0")),
                default_psa=float(pt_comment["default_psa"]) if "default_psa" in pt_comment else (150.0 if pt_kind == "MBS" else None),
                default_cpr_pct=float(pt_comment["default_cpr"]) if "default_cpr" in pt_comment else (0.0 if pt_kind == "ABS" else None),
                delay_days=int(pt_comment.get("delay_days", "24" if pt_kind == "MBS" else "0")),
                coupon_rate=rate_steps[0][1],
            )

        status: Literal["VALID", "WARNING", "ERROR"] = "WARNING" if warnings else "VALID"
        return ParsedBond(
            isin=isin,
            issuer_id=issuer_id,
            sub_type=sub_type,
            currency=currency,
            issue_date=issue_date,
            maturity_date=maturity_date,
            settlement_days=settlement_days,
            price_type=price_type,
            initial_notional=initial_notional,
            day_counter=day_counter,
            day_counter_name=day_counter.name(),
            calendar=calendar,
            payment_convention=payment_conv,
            frequency=frequency,
            compounding=ORE.Compounded,
            bond=bond,
            validation=ValidationReport(status=status, errors=errors, warnings=warnings),
            source_path=source_path,
            leg_type="Fixed",
            call_schedule=call_schedule,
            put_schedule=put_schedule,
            is_perpetual=is_perpetual,
            is_zero_coupon=is_zero_coupon,
            is_pik=is_pik,
            is_pik_toggle=is_pik_toggle,
            pik_cash_rate=pik_cash_rate,
            pik_rate=pik_rate,
            pik_stepup_bps=pik_stepup_bps,
            pik_spec={
                "sched_dates": sched_dates,
                "notional_steps": notional_steps,
                "rate_steps": rate_steps,
            }
            if is_pik
            else None,
            cmt_reset=cmt_reset_obj,
            convertible=convertible_spec,
            fx_linked=fx_linked_spec,
            pass_through=pt_spec_obj,
            coupon_rate_initial=rate_steps[0][1],
        )

    # ------------------------------------------------------------------
    # LegType == "Floating"
    # ------------------------------------------------------------------
    flt_el = leg_el.find("FloatingLegData")
    if flt_el is None:
        raise ValueError("Missing <FloatingLegData> inside Floating bond XML.")

    index_name = (flt_el.findtext("Index") or "").strip().upper()
    if not index_name:
        raise ValueError("Missing <FloatingLegData><Index> element.")

    is_in_arrears = _parse_bool(flt_el.findtext("IsInArrears"), default=False)
    fixing_days_raw = flt_el.findtext("FixingDays")
    fixing_days = int(fixing_days_raw.strip()) if (fixing_days_raw and fixing_days_raw.strip()) else 2
    lookback_days = _parse_lookback_days(flt_el.findtext("Lookback"))
    rate_cutoff_raw = flt_el.findtext("RateCutoff")
    rate_cutoff = int(rate_cutoff_raw.strip()) if (rate_cutoff_raw and rate_cutoff_raw.strip()) else 0
    observation_shift = _parse_bool(flt_el.findtext("ObservationShift"), default=False)
    is_averaged = _parse_bool(flt_el.findtext("IsAveraged"), default=False)
    include_spread = _parse_bool(flt_el.findtext("IncludeSpread"), default=False)

    spread_steps = _parse_stepped_floats(flt_el, "Spreads/Spread", sched_dates[0], default_val=0.0)
    gearing_steps = _parse_stepped_floats(flt_el, "Gearings/Gearing", sched_dates[0], default_val=1.0)
    floor_steps = _parse_stepped_floats(flt_el, "Floors/Floor", sched_dates[0], default_val=None)
    cap_steps = _parse_stepped_floats(flt_el, "Caps/Cap", sched_dates[0], default_val=None)

    if lookback_days < 0:
        errors.append(f"Negative Lookback ({lookback_days}) not allowed.")
    if rate_cutoff < 0:
        errors.append(f"Negative RateCutoff ({rate_cutoff}) not allowed.")
    for sd, g in gearing_steps:
        if g <= 0:
            errors.append(f"Non-positive Gearing ({g}) on {sd}.")
    if floor_steps and cap_steps:
        if floor_steps[0][1] > cap_steps[0][1]:
            errors.append(f"Floor ({floor_steps[0][1]}) > Cap ({cap_steps[0][1]}).")

    if errors:
        raise ValueError(f"Financial validation failed for {isin}:\n" + "\n".join(errors))

    # Build relinkable flat forward handle & ORE index
    seed_store = get_default_fixing_store()
    seed_rate = float(seed_store.get_latest(index_name)["rate"])
    index_quote = ORE.SimpleQuote(seed_rate)
    eval_ref = to_ql_date(date.today())
    ORE.Settings.instance().evaluationDate = eval_ref
    forward_handle = ORE.RelinkableYieldTermStructureHandle(
        ORE.FlatForward(eval_ref, ORE.QuoteHandle(index_quote), day_counter)
    )
    ibor_index, is_overnight = _build_floating_index(index_name, forward_handle)

    if is_overnight and not is_in_arrears:
        warnings.append(f"Overnight index '{index_name}' usually sets IsInArrears=true.")

    flt_spec = FloatingLegSpec(
        index_name=index_name,
        is_in_arrears=is_in_arrears,
        is_overnight=is_overnight,
        fixing_days=fixing_days,
        lookback_days=lookback_days,
        rate_cutoff=rate_cutoff,
        observation_shift=observation_shift,
        is_averaged=is_averaged,
        include_spread=include_spread,
        spread_steps=spread_steps,
        gearing_steps=gearing_steps,
        floor_steps=floor_steps,
        cap_steps=cap_steps,
        schedule_dates=sched_dates,
        notional_steps=notional_steps,
    )

    coupons = []
    avg_method = ORE.RateAveraging.Simple if is_averaged else ORE.RateAveraging.Compound
    has_cap_or_floor = bool(floor_steps or cap_steps)

    for i in range(len(sched_dates) - 1):
        accrual_start = sched_dates[i]
        accrual_end = sched_dates[i + 1]
        ql_start = to_ql_date(accrual_start)
        ql_end = to_ql_date(accrual_end)
        pay_date = calendar.adjust(ql_end, payment_conv)
        nom = _lookup_step(notional_steps, accrual_start)
        sprd = _lookup_step(spread_steps, accrual_start)
        gear = _lookup_step(gearing_steps, accrual_start)

        if is_overnight:
            # QuantLib's Simple-averaging analytic pricer requires lookback=0, lockout=0, shift=False
            eff_lb = 0 if is_averaged else lookback_days
            eff_rc = 0 if is_averaged else rate_cutoff
            eff_sh = False if is_averaged else observation_shift
            coupons.append(
                ORE.OvernightIndexedCoupon(
                    pay_date,
                    nom,
                    ql_start,
                    ql_end,
                    ibor_index,
                    gear,
                    sprd,
                    ORE.Date(),
                    ORE.Date(),
                    day_counter,
                    False,
                    avg_method,
                    eff_lb,
                    eff_rc,
                    eff_sh,
                )
            )
        else:
            if has_cap_or_floor:
                c_val = _lookup_step(cap_steps, accrual_start) if cap_steps else 1e10
                f_val = _lookup_step(floor_steps, accrual_start) if floor_steps else -1e10
                coupons.append(
                    ORE.CappedFlooredIborCoupon(
                        pay_date,
                        nom,
                        ql_start,
                        ql_end,
                        fixing_days,
                        ibor_index,
                        gear,
                        sprd,
                        c_val,
                        f_val,
                        ORE.Date(),
                        ORE.Date(),
                        day_counter,
                        is_in_arrears,
                    )
                )
            else:
                coupons.append(
                    ORE.IborCoupon(
                        pay_date,
                        nom,
                        ql_start,
                        ql_end,
                        fixing_days,
                        ibor_index,
                        gear,
                        sprd,
                        ORE.Date(),
                        ORE.Date(),
                        day_counter,
                        is_in_arrears,
                    )
                )

    bond = ORE.Bond(settlement_days, calendar, to_ql_date(issue_date), coupons)

    if not is_overnight:
        # Normal (Bachelier) zero-vol pricer evaluates deterministic floors/caps cleanly even at negative strikes
        vol = ORE.OptionletVolatilityStructureHandle(
            ORE.ConstantOptionletVolatility(0, calendar, ORE.Following, 0.0, day_counter, ORE.Normal)
        )
        ORE.setCouponPricer(bond.cashflows(), ORE.BlackIborCouponPricer(vol))

    redemption_total = sum(cf.amount() for cf in bond.redemptions())
    if abs(redemption_total - initial_notional) > 1e-6:
        warnings.append(
            f"Total principal redemptions ({redemption_total:.6f}) != initial notional ({initial_notional:.6f})."
        )

    cur_spread_dec = _lookup_step(spread_steps, date.today())
    status = "WARNING" if warnings else "VALID"
    return ParsedBond(
        isin=isin,
        issuer_id=issuer_id,
        sub_type=sub_type,
        currency=currency,
        issue_date=issue_date,
        maturity_date=maturity_date,
        settlement_days=settlement_days,
        price_type=price_type,
        initial_notional=initial_notional,
        day_counter=day_counter,
        day_counter_name=day_counter.name(),
        calendar=calendar,
        payment_convention=payment_conv,
        frequency=frequency,
        compounding=ORE.Compounded,
        bond=bond,
        validation=ValidationReport(status=status, errors=errors, warnings=warnings),
        source_path=source_path,
        leg_type="Floating",
        floating=flt_spec,
        index_quote=index_quote,
        forward_handle=forward_handle,
        ibor_index=ibor_index,
        quoted_margin_bps=round(cur_spread_dec * 10000.0, 4),
        call_schedule=call_schedule,
        put_schedule=put_schedule,
    )


def _build_truncated_leg(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    ex_date: date,
    event: OptionEvent,
) -> list[ORE.CashFlow]:
    """Construct the exact truncated cashflow leg (per initial_notional face) if exercised on ex_date.

    Handles both bullet and amortizing schedules, and both on-coupon and off-coupon exercise dates:
      - Keeps coupons with accrualEnd <= ex_date (and payDate > settle).
      - Keeps scheduled amortizations strictly between settle and ex_date.
      - Adds stub accrued interest on ex_date if ex_date falls mid-period and Clean+IncludeAccrual.
      - Redeems all remaining principal (sum of redemptions >= ex_date) at event.price_pct / 100.
    """
    bond = parsed.bond
    dc = parsed.day_counter
    ql_ex = to_ql_date(ex_date)
    flows: dict[ORE.Date, float] = {}

    def _add(d: ORE.Date, amt: float) -> None:
        if amt != 0.0 and d > ql_settle:
            flows[d] = flows.get(d, 0.0) + amt

    # 1. Coupons (full up to ex_date, plus optional stub accrued if ex_date is mid-period)
    for cf in bond.cashflows():
        c = ORE.as_coupon(cf)
        if c is None:
            continue
        c_pay = c.date()
        if c_pay <= ql_settle:
            continue
        acc_start = c.accrualStartDate()
        acc_end = c.accrualEndDate()
        if acc_end <= ql_ex:
            _add(c_pay, float(c.amount()))
        elif acc_start < ql_ex < acc_end:
            if event.price_type == "Clean" and event.include_accrual:
                c_dc = c.dayCounter() if hasattr(c, "dayCounter") else dc
                stub_accr = float(c.nominal()) * float(c.rate()) * c_dc.yearFraction(acc_start, ql_ex)
                _add(ql_ex, stub_accr)

    # 2. Scheduled amortizations strictly prior to ex_date + redemption of remaining principal at ex_date
    notional_at_ex = 0.0
    for r in bond.redemptions():
        r_date = r.date()
        amt = float(r.amount())
        if r_date <= ql_settle:
            continue
        if r_date < ql_ex:
            _add(r_date, amt)
        else:
            notional_at_ex += amt

    if notional_at_ex > 0.0:
        _add(ql_ex, notional_at_ex * (event.price_pct / 100.0))

    return [ORE.SimpleCashFlow(flows[d], d) for d in sorted(flows.keys()) if abs(flows[d]) > 1e-12]


def _solve_leg_yield_safe(
    leg: list[ORE.CashFlow],
    dirty_npv_leg_scale: float,
    dc: ORE.DayCounter,
    compounding: int,
    frequency: int,
    ql_settle: ORE.Date,
    accuracy: float,
    max_iterations: int,
    guess: float,
) -> float:
    """Solve yield-to-exercise on a truncated leg with fallback for deep-premium negative yields."""
    for g in (guess, 0.05, 0.0, -0.05, 0.20):
        try:
            return float(
                ORE.CashFlows.yieldRate(
                    leg,
                    dirty_npv_leg_scale,
                    dc,
                    compounding,
                    frequency,
                    False,
                    ql_settle,
                    ql_settle,
                    accuracy,
                    max_iterations,
                    g,
                )
            )
        except Exception:
            continue

    # Pure-Python Brent fallback for extreme yields (e.g. deep negative YTC near call)
    def _residual(r: float) -> float:
        ir_try = ORE.InterestRate(r, dc, compounding, frequency)
        return float(ORE.CashFlows.npv(leg, ir_try, False, ql_settle, ql_settle)) - dirty_npv_leg_scale

    return _brentq(_residual, -0.85, 5.0, tol=max(accuracy, 1e-10), max_iter=max_iterations)


def _candidate_option_events(
    schedule: list[OptionEvent],
    settle_py: date,
    maturity_date: date | None,
    american_notice_days: int = 30,
) -> list[tuple[date, OptionEvent, str]]:
    """Expand scheduled Call/Put events into mathematically sufficient candidate exercise dates.

    For Bermudan options: every future scheduled exercise_date > settle_date (and < maturity_date if finite).
    For American options: every future scheduled step date PLUS, if settle_date is already inside
    an active continuous exercise window, the earliest immediate/notice exercise date
    (settle_date + american_notice_days) at the active step price.
    """
    if not schedule:
        return []

    candidates: list[tuple[date, OptionEvent, str]] = []
    seen_dates: set[date] = set()

    active_past: OptionEvent | None = None
    next_future_date: date | None = None
    for ev in schedule:
        if ev.exercise_date <= settle_py:
            active_past = ev
        elif next_future_date is None:
            next_future_date = ev.exercise_date

    if active_past is not None and active_past.style == "American":
        earliest = settle_py + timedelta(days=american_notice_days)
        below_next = next_future_date is None or earliest < next_future_date
        below_mat = maturity_date is None or earliest < maturity_date
        if below_next and below_mat:
            candidates.append((earliest, active_past, f"American ({american_notice_days}d notice)"))
            seen_dates.add(earliest)

    for ev in schedule:
        below_mat = maturity_date is None or ev.exercise_date < maturity_date
        if ev.exercise_date > settle_py and below_mat and ev.exercise_date not in seen_dates:
            candidates.append((ev.exercise_date, ev, ev.style))
            seen_dates.add(ev.exercise_date)

    return candidates


def compute_option_analytics(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    dirty_orig: float,
    factor: float,
    ytm_street_dec: float,
    ytm_icma_dec: float,
    mod_dur_mat: float | None = None,
    mac_dur_mat: float | None = None,
    convexity_mat: float | None = None,
    dv01_mat: float | None = None,
    compute_risk: bool = True,
    accuracy: float = 1e-9,
    max_iterations: int = 100,
    guess: float = 0.10,
    include_table: bool = True,
) -> dict[str, Any]:
    """Compute deterministic YTC, YTP, YTW, workout date/type, and workout duration/DV01.

    Conventions (Bloomberg YAS / FINRA Rule 2232):
      - Calls (issuer-owned): YTC = min yield across future call dates;
        YTW = min(YTM or Y_perp, all future YTCs).
      - Puts (holder-owned): YTP = max yield across future put dates (holder's best put floor);
        puts do NOT inflate conservative YTW.
      - Non-callable bonds: YTW == YTM, workout_type == 'Maturity' (or 'Perpetuity'), zero extra calls.
    """
    settle_py = parse_iso_date(ql_settle.ISO())
    base_type: Literal["Maturity", "Perpetuity"] = "Perpetuity" if parsed.is_perpetual else "Maturity"
    mat_iso: str | None = None if parsed.is_perpetual or parsed.maturity_date is None else parsed.maturity_date.isoformat()
    base_price: float | None = None if parsed.is_perpetual else 100.0

    if not parsed.call_schedule and not parsed.put_schedule:
        out_plain: dict[str, Any] = {
            "is_callable": False,
            "is_puttable": False,
            "ytw_street_pct": round(ytm_street_dec * 100.0, 6),
            "ytw_icma_pct": round(ytm_icma_dec * 100.0, 6),
            "workout_type": base_type,
            "workout_date": mat_iso,
            "workout_price": base_price,
            "ytc_street_pct": None,
            "ytc_icma_pct": None,
            "worst_call_date": None,
            "worst_call_price": None,
            "ytp_street_pct": None,
            "ytp_icma_pct": None,
            "best_put_date": None,
            "best_put_price": None,
        }
        if compute_risk and mod_dur_mat is not None:
            out_plain["mod_dur_worst"] = round(mod_dur_mat, 4)
            out_plain["mac_dur_worst"] = round(mac_dur_mat, 4) if mac_dur_mat is not None else None
            out_plain["convexity_worst"] = round(convexity_mat, 4) if convexity_mat is not None else None
            out_plain["dv01_worst"] = round(dv01_mat, 6) if dv01_mat is not None else None
        if include_table:
            out_plain["option_yields"] = []
        return out_plain

    dc = parsed.day_counter
    npv_leg_scale = dirty_orig * (parsed.initial_notional / 100.0)
    scale_to_curr = (parsed.initial_notional / 100.0) * factor if factor > 0 else 1.0

    # Baseline: Maturity (or Perpetuity)
    ytw_st = ytm_street_dec
    ytw_icma = ytm_icma_dec
    workout_type: Literal["Maturity", "Perpetuity", "Call"] = base_type
    workout_date: str | None = mat_iso
    workout_price: float | None = base_price
    worst_leg: list[ORE.CashFlow] | None = None

    ytc_st: float | None = None
    ytc_icma: float | None = None
    worst_call_date: str | None = None
    worst_call_price: float | None = None

    ytp_st: float | None = None
    ytp_icma: float | None = None
    best_put_date: str | None = None
    best_put_price: float | None = None

    rows: list[dict[str, Any]] = []
    if include_table:
        rows.append(
            {
                "option_type": base_type,
                "date": mat_iso or "PERP",
                "price_pct": base_price,
                "price_type": "Clean",
                "style": base_type,
                "yield_street_pct": round(ytm_street_dec * 100.0, 6),
                "yield_icma_pct": round(ytm_icma_dec * 100.0, 6),
                "is_worst": False,
                "is_best_put": False,
            }
        )

    # Evaluate future Call candidates (issuer minimizes investor yield)
    for ex_date, ev, style_lbl in _candidate_option_events(parsed.call_schedule, settle_py, parsed.maturity_date):
        trunc_leg = _build_truncated_leg(parsed, ql_settle, ex_date, ev)
        if not trunc_leg:
            continue
        y_st = _solve_leg_yield_safe(
            trunc_leg, npv_leg_scale, dc, parsed.compounding, parsed.frequency,
            ql_settle, accuracy, max_iterations, guess,
        )
        ir_ex = ORE.InterestRate(y_st, dc, parsed.compounding, parsed.frequency)
        y_icma = float(ir_ex.equivalentRate(ORE.Compounded, ORE.Annual, 1.0).rate())
        d_iso = ex_date.isoformat()

        if ytc_st is None or y_st < ytc_st - 1e-12:
            ytc_st = y_st
            ytc_icma = y_icma
            worst_call_date = d_iso
            worst_call_price = ev.price_pct

        if y_st < ytw_st - 1e-12:
            ytw_st = y_st
            ytw_icma = y_icma
            workout_type = "Call"
            workout_date = d_iso
            workout_price = ev.price_pct
            worst_leg = trunc_leg

        if include_table:
            rows.append(
                {
                    "option_type": "Call",
                    "date": d_iso,
                    "price_pct": round(ev.price_pct, 4),
                    "price_type": ev.price_type,
                    "style": style_lbl,
                    "yield_street_pct": round(y_st * 100.0, 6),
                    "yield_icma_pct": round(y_icma * 100.0, 6),
                    "is_worst": False,
                    "is_best_put": False,
                }
            )

    # Evaluate future Put candidates (investor maximizes put yield)
    for ex_date, ev, style_lbl in _candidate_option_events(parsed.put_schedule, settle_py, parsed.maturity_date):
        trunc_leg = _build_truncated_leg(parsed, ql_settle, ex_date, ev)
        if not trunc_leg:
            continue
        y_st = _solve_leg_yield_safe(
            trunc_leg, npv_leg_scale, dc, parsed.compounding, parsed.frequency,
            ql_settle, accuracy, max_iterations, guess,
        )
        ir_ex = ORE.InterestRate(y_st, dc, parsed.compounding, parsed.frequency)
        y_icma = float(ir_ex.equivalentRate(ORE.Compounded, ORE.Annual, 1.0).rate())
        d_iso = ex_date.isoformat()

        if ytp_st is None or y_st > ytp_st + 1e-12:
            ytp_st = y_st
            ytp_icma = y_icma
            best_put_date = d_iso
            best_put_price = ev.price_pct

        if include_table:
            rows.append(
                {
                    "option_type": "Put",
                    "date": d_iso,
                    "price_pct": round(ev.price_pct, 4),
                    "price_type": ev.price_type,
                    "style": style_lbl,
                    "yield_street_pct": round(y_st * 100.0, 6),
                    "yield_icma_pct": round(y_icma * 100.0, 6),
                    "is_worst": False,
                    "is_best_put": False,
                }
            )

    if include_table:
        w_date_match = workout_date or "PERP"
        for r in rows:
            if r["option_type"] == workout_type and r["date"] == w_date_match:
                r["is_worst"] = True
            if best_put_date is not None and r["option_type"] == "Put" and r["date"] == best_put_date:
                r["is_best_put"] = True
        rows.sort(key=lambda r: ("9999-12-31" if r["date"] == "PERP" else r["date"], r["option_type"]))

    out: dict[str, Any] = {
        "is_callable": parsed.is_callable,
        "is_puttable": parsed.is_puttable,
        "ytw_street_pct": round(ytw_st * 100.0, 6),
        "ytw_icma_pct": round(ytw_icma * 100.0, 6),
        "workout_type": workout_type,
        "workout_date": workout_date,
        "workout_price": round(workout_price, 4) if workout_price is not None else None,
        "ytc_street_pct": round(ytc_st * 100.0, 6) if ytc_st is not None else None,
        "ytc_icma_pct": round(ytc_icma * 100.0, 6) if ytc_icma is not None else None,
        "worst_call_date": worst_call_date,
        "worst_call_price": round(worst_call_price, 4) if worst_call_price is not None else None,
        "ytp_street_pct": round(ytp_st * 100.0, 6) if ytp_st is not None else None,
        "ytp_icma_pct": round(ytp_icma * 100.0, 6) if ytp_icma is not None else None,
        "best_put_date": best_put_date,
        "best_put_price": round(best_put_price, 4) if best_put_price is not None else None,
    }

    if compute_risk:
        if worst_leg is not None:
            ir_w = ORE.InterestRate(ytw_st, dc, parsed.compounding, parsed.frequency)
            out["mod_dur_worst"] = round(float(ORE.CashFlows.duration(worst_leg, ir_w, ORE.Duration.Modified, False, ql_settle)), 4)
            out["mac_dur_worst"] = round(float(ORE.CashFlows.duration(worst_leg, ir_w, ORE.Duration.Macaulay, False, ql_settle)), 4)
            out["convexity_worst"] = round(float(ORE.CashFlows.convexity(worst_leg, ir_w, False, ql_settle)), 4)
            bpv_orig = -float(ORE.CashFlows.basisPointValue(worst_leg, ir_w, False, ql_settle))
            out["dv01_worst"] = round(bpv_orig / scale_to_curr, 6) if scale_to_curr > 0 else 0.0
        elif mod_dur_mat is not None:
            out["mod_dur_worst"] = round(mod_dur_mat, 4)
            out["mac_dur_worst"] = round(mac_dur_mat, 4) if mac_dur_mat is not None else None
            out["convexity_worst"] = round(convexity_mat, 4) if convexity_mat is not None else None
            out["dv01_worst"] = round(dv01_mat, 6) if dv01_mat is not None else None

    if include_table:
        out["option_yields"] = rows

    return out


def _frn_dirty_curr(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    idx_rate: float,
    dm: float,
    factor: float,
    fwd_curve_obj: Any = None,
    use_forward_curve: bool = False,
) -> float:
    """Compute dirty price per 100 CurrentFace for an FRN at (idx_rate, dm)."""
    dc = parsed.day_counter
    if use_forward_curve and fwd_curve_obj is not None:
        dm_q = ORE.SimpleQuote(dm)
        disc_ts = ORE.ZeroSpreadedTermStructure(
            ORE.YieldTermStructureHandle(fwd_curve_obj),
            ORE.QuoteHandle(dm_q),
            parsed.compounding,
            parsed.frequency,
            dc,
        )
        disc_ts.enableExtrapolation()
        disc_handle = ORE.YieldTermStructureHandle(disc_ts)
    else:
        disc_handle = ORE.YieldTermStructureHandle(
            ORE.FlatForward(ql_settle, idx_rate + dm, dc, parsed.compounding, parsed.frequency)
        )
    npv_raw = float(ORE.CashFlows.npv(parsed.bond.cashflows(), disc_handle, False, ql_settle, ql_settle))
    dirty_orig = npv_raw * (100.0 / parsed.initial_notional)
    return dirty_orig / factor if factor > 0 else 0.0


def _frn_next_reset_date(parsed: ParsedBond, ql_settle: ORE.Date) -> str | None:
    if parsed.floating is None:
        return None
    for cf in parsed.bond.cashflows():
        c = ORE.as_coupon(cf)
        if c is not None and c.date() > ql_settle:
            return c.date().ISO()
    return None


def price_from_discount_margin(
    parsed: ParsedBond,
    settle_date: date | str,
    dm_decimal: float,
    index_rate: float | None = None,
    fixing_overrides: dict[str | date, float] | None = None,
    use_forward_curve: bool = False,
    fixing_store: FixingStore | None = None,
) -> dict[str, Any]:
    """Forward pricing for an FRN given Discount Margin (decimal, e.g. 0.0046 = 46 bps)."""
    if parsed.leg_type not in {"Floating", "FixedToFloating"} or parsed.floating is None:
        raise ValueError(f"Bond {parsed.isin} is not a Floating or FixedToFloating bond.")

    ql_settle = to_ql_date(settle_date)
    ctx = _prepare_floating_bond(
        parsed,
        ql_settle,
        index_rate=index_rate,
        store=fixing_store,
        fixing_overrides=fixing_overrides,
        use_forward_curve=use_forward_curve,
    )
    try:
        bond = parsed.bond
        notional = float(bond.notional(ql_settle))
        factor = notional / parsed.initial_notional if parsed.initial_notional > 0 else 0.0
        accrued_curr = float(bond.accruedAmount(ql_settle)) if factor > 0 else 0.0
        accrued_orig = float(ORE.CashFlows.accruedAmount(bond.cashflows(), False, ql_settle)) if factor > 0 else 0.0
        accrued_days = int(ORE.BondFunctions.accruedDays(bond, ql_settle)) if factor > 0 else 0

        dirty_curr = _frn_dirty_curr(
            parsed,
            ql_settle,
            ctx["index_rate"],
            dm_decimal,
            factor,
            fwd_curve_obj=ctx["forward_curve"],
            use_forward_curve=ctx["curve_mode"] == "forward_curve",
        )
        clean_curr = dirty_curr - accrued_curr
        all_in_ytm = ctx["index_rate"] + dm_decimal
        return {
            "settle_date": ql_settle.ISO(),
            "leg_type": "Floating",
            "index_name": parsed.floating.index_name,
            "index_rate_pct": ctx["index_rate_pct"],
            "index_rate_date": ctx["index_rate_date"],
            "fixing_source": ctx["fixing_source"],
            "curve_mode": ctx["curve_mode"],
            "input_dm_bps": round(dm_decimal * 10000.0, 4),
            "input_ytm_pct": round(all_in_ytm * 100.0, 6),
            "principal_factor": round(factor, 6),
            "clean_price_curr": round(clean_curr, 6),
            "dirty_price_curr": round(dirty_curr, 6),
            "accrued_curr": round(accrued_curr, 6),
            "clean_price_orig": round(clean_curr * factor, 6),
            "dirty_price_orig": round(dirty_curr * factor, 6),
            "accrued_orig": round(accrued_orig, 6),
            "accrued_days": accrued_days,
        }
    finally:
        _restore_fixing_overrides(parsed, ctx["restored_fixings"])


def _freq_per_year(freq: int) -> int:
    if freq == ORE.Annual:
        return 1
    if freq == ORE.Semiannual:
        return 2
    if freq == ORE.Quarterly:
        return 4
    if freq == ORE.Monthly:
        return 12
    return 2


def _perpetual_coupon_and_alpha(parsed: ParsedBond, ql_settle: ORE.Date) -> tuple[float, float, int]:
    """Return (active_coupon_dec, alpha_periods_to_next_cpn, freq_per_year) for a perpetual bond."""
    freq_n = _freq_per_year(parsed.frequency)
    dc = parsed.day_counter
    for cf in parsed.bond.cashflows():
        c = ORE.as_coupon(cf)
        if c is not None and c.date() > ql_settle:
            cpn_rate = float(c.rate())
            t_next = float(dc.yearFraction(ql_settle, c.accrualEndDate()))
            alpha = max(t_next * freq_n, 1e-6)
            return cpn_rate, alpha, freq_n
    cpn_rate = float(parsed.coupon_rate_initial or 0.0)
    return cpn_rate, 1.0, freq_n


def _perpetual_dirty_price(coupon_dec: float, y_st: float, alpha: float, freq_n: int) -> float:
    """Exact dirty price per 100 of an infinite coupon stream at Street yield y_st."""
    return (100.0 * coupon_dec / y_st) * ((1.0 + y_st / freq_n) ** (1.0 - alpha))


def _solve_perpetual_yield(coupon_dec: float, dirty_curr: float, alpha: float, freq_n: int) -> float:
    """Exact Street Yield to Perpetuity solving P_dirty(y) = dirty_curr."""
    if dirty_curr <= 0.0 or coupon_dec <= 0.0:
        raise ValueError("Perpetual yield requires positive dirty price and positive coupon rate.")
    if abs(alpha - 1.0) <= 1e-10:
        return (100.0 * coupon_dec) / dirty_curr
    return _brentq(
        lambda y: _perpetual_dirty_price(coupon_dec, y, alpha, freq_n) - dirty_curr,
        1e-6,
        5.0,
        tol=1e-12,
        max_iter=120,
    )


def _perpetual_risk(
    coupon_dec: float, y_st: float, dirty_curr: float, alpha: float, freq_n: int
) -> tuple[float, float, float, float]:
    """Exact (mac_dur, mod_dur, convexity, dv01_curr) for a perpetual bond at Street yield y_st."""
    mod_dur = (1.0 / y_st) - (1.0 - alpha) / (freq_n + y_st)
    mac_dur = mod_dur * (1.0 + y_st / freq_n)
    dy = 1e-4
    y_dn = max(y_st - dy, 1e-5)
    h = y_st - y_dn
    p_up = _perpetual_dirty_price(coupon_dec, y_st + h, alpha, freq_n)
    p_dn = _perpetual_dirty_price(coupon_dec, y_dn, alpha, freq_n)
    convexity = (p_up + p_dn - 2.0 * dirty_curr) / (dirty_curr * h * h)
    dv01_curr = dirty_curr * mod_dur * 1e-4
    return mac_dur, mod_dur, convexity, dv01_curr


def _compute_discount_metrics(
    clean_curr: float,
    settle_py: date,
    maturity_date: date,
) -> dict[str, Any]:
    """Compute Bank Discount Rate (ACT/360), Money-Market Yield (ACT/360), and 31 CFR § 356 BEY."""
    days = (maturity_date - settle_py).days
    if days <= 0:
        raise ValueError(f"Zero-coupon bond has matured on or before {settle_py.isoformat()}.")
    if clean_curr <= 0.0:
        raise ValueError("Zero-coupon price must be strictly positive.")

    disc_rate_pct = ((100.0 - clean_curr) / 100.0) * (360.0 / days) * 100.0
    mm_yield_pct = ((100.0 - clean_curr) / clean_curr) * (360.0 / days) * 100.0

    # U.S. Treasury 31 CFR § 356 Appendix B Bond-Equivalent Yield
    if days <= 182:
        bey_pct = ((100.0 - clean_curr) / clean_curr) * (365.0 / days) * 100.0
    elif days <= 365:
        t = days / 365.0
        disc = t * t - (2.0 * t - 1.0) * (1.0 - 100.0 / clean_curr)
        bey_pct = ((-2.0 * t + 2.0 * math.sqrt(max(disc, 0.0))) / (2.0 * t - 1.0)) * 100.0
    else:
        t_act = float(
            ORE.ActualActual(ORE.ActualActual.ISMA).yearFraction(
                to_ql_date(settle_py), to_ql_date(maturity_date)
            )
        )
        bey_pct = 2.0 * ((100.0 / clean_curr) ** (1.0 / (2.0 * t_act)) - 1.0) * 100.0

    return {
        "days_to_maturity": days,
        "discount_rate_pct": round(disc_rate_pct, 6),
        "money_market_yield_pct": round(mm_yield_pct, 6),
        "bey_pct": round(bey_pct, 6),
    }


def price_from_discount_rate(
    parsed: ParsedBond,
    settle_date: date | str,
    discount_rate_dec: float,
) -> dict[str, Any]:
    """Forward pricing for a zero-coupon / T-Bill from Bank Discount Rate (ACT/360, decimal)."""
    if not parsed.is_zero_coupon or parsed.maturity_date is None:
        raise ValueError("price_from_discount_rate applies only to zero-coupon / discount bonds.")
    ql_settle = to_ql_date(settle_date)
    settle_py = parse_iso_date(ql_settle.ISO())
    days = (parsed.maturity_date - settle_py).days
    if days <= 0:
        raise ValueError(f"Zero-coupon bond {parsed.isin} matured on or before {settle_py.isoformat()}.")
    clean_curr = 100.0 * (1.0 - discount_rate_dec * (days / 360.0))
    if clean_curr <= 0.0:
        raise ValueError("Implied price from discount rate is non-positive.")
    res = analyze_from_price(parsed, settle_py, clean_curr, price_type="Clean", face_basis="CurrentFace")
    res["input_discount_rate_pct"] = round(discount_rate_dec * 100.0, 6)
    return res


def price_from_bey(
    parsed: ParsedBond,
    settle_date: date | str,
    bey_dec: float,
) -> dict[str, Any]:
    """Forward pricing for a zero-coupon / T-Bill from Bond-Equivalent Yield (decimal)."""
    if not parsed.is_zero_coupon or parsed.maturity_date is None:
        raise ValueError("price_from_bey applies only to zero-coupon / discount bonds.")
    ql_settle = to_ql_date(settle_date)
    settle_py = parse_iso_date(ql_settle.ISO())
    days = (parsed.maturity_date - settle_py).days
    if days <= 0:
        raise ValueError(f"Zero-coupon bond {parsed.isin} matured on or before {settle_py.isoformat()}.")
    if days <= 182:
        clean_curr = 100.0 / (1.0 + bey_dec * (days / 365.0))
    elif days <= 365:
        clean_curr = 100.0 / ((1.0 + bey_dec / 2.0) * (1.0 + bey_dec * ((days - 182.5) / 365.0)))
    else:
        t_act = float(
            ORE.ActualActual(ORE.ActualActual.ISMA).yearFraction(
                to_ql_date(settle_py), to_ql_date(parsed.maturity_date)
            )
        )
        clean_curr = 100.0 / ((1.0 + bey_dec / 2.0) ** (2.0 * t_act))
    res = analyze_from_price(parsed, settle_py, clean_curr, price_type="Clean", face_basis="CurrentFace")
    res["input_bey_pct"] = round(bey_dec * 100.0, 6)
    return res


def price_from_yield(
    parsed: ParsedBond,
    settle_date: date | str,
    ytm: float,
    index_rate: float | None = None,
    fixing_overrides: dict[str | date, float] | None = None,
    use_forward_curve: bool = False,
    fixing_store: FixingStore | None = None,
    pik_election: Literal["contractual", "cash", "pik"] = "contractual",
    cmt_rate: float | None = None,
    yield_convention: Literal["street", "icma"] = "street",
) -> dict[str, Any]:
    """Forward pricing: given a YTM (decimal, e.g. 0.10) in Street or ICMA Annual convention, compute clean/dirty price and accrued."""
    if yield_convention == "icma" and ytm <= -1.0:
        raise ValueError("ICMA annual yield must be greater than -100%.")
    ql_settle = to_ql_date(settle_date)
    settle_py = parse_iso_date(ql_settle.ISO())
    if parsed.leg_type == "Floating" or (
        parsed.is_fixed_to_floating and parsed.flip_date is not None and settle_py >= parsed.flip_date
    ):
        fix_store = fixing_store or get_default_fixing_store()
        assert parsed.floating is not None
        idx_r = float(index_rate) if index_rate is not None else float(fix_store.get_latest(parsed.floating.index_name, as_of=ql_settle.ISO())["rate"])
        freq_n = int(parsed.frequency) if int(parsed.frequency) > 0 else 4
        if yield_convention == "icma":
            ytm_st = freq_n * ((1.0 + ytm) ** (1.0 / freq_n) - 1.0)
            ytm_icma = ytm
        else:
            ytm_st = ytm
            ytm_icma = (1.0 + ytm / freq_n) ** freq_n - 1.0
        out_frn = price_from_discount_margin(
            parsed,
            settle_date,
            dm_decimal=ytm_st - idx_r,
            index_rate=index_rate,
            fixing_overrides=fixing_overrides,
            use_forward_curve=use_forward_curve,
            fixing_store=fix_store,
        )
        out_frn["yield_convention"] = yield_convention
        out_frn["input_ytm_pct"] = round(ytm * 100.0, 6)
        out_frn["input_ytm_street_pct"] = round(ytm_st * 100.0, 6)
        out_frn["input_ytm_icma_pct"] = round(ytm_icma * 100.0, 6)
        return out_frn

    if parsed.is_fixed_to_floating and parsed.floating is not None:
        _prepare_floating_bond(
            parsed,
            ql_settle,
            index_rate=index_rate,
            fixing_overrides=fixing_overrides,
            use_forward_curve=use_forward_curve,
            store=fixing_store,
        )
    else:
        ORE.Settings.instance().evaluationDate = ql_settle

    eff_parsed = _build_pik_election_bond(parsed, settle_py, pik_election)
    bond = eff_parsed.bond
    dc = eff_parsed.day_counter

    if parsed.is_perpetual:
        cpn_dec, alpha, freq_n = _perpetual_coupon_and_alpha(parsed, ql_settle)
        if yield_convention == "icma":
            y_st = freq_n * ((1.0 + ytm) ** (1.0 / freq_n) - 1.0)
            y_icma = ytm
        else:
            y_st = ytm
            y_icma = (1.0 + ytm / freq_n) ** freq_n - 1.0
        accrued_curr = float(bond.accruedAmount(ql_settle))
        accrued_orig = float(ORE.CashFlows.accruedAmount(bond.cashflows(), False, ql_settle))
        accrued_days = int(ORE.BondFunctions.accruedDays(bond, ql_settle))
        dirty_curr = _perpetual_dirty_price(cpn_dec, y_st, alpha, freq_n)
        clean_curr = dirty_curr - accrued_curr
        return {
            "settle_date": ql_settle.ISO(),
            "leg_type": parsed.leg_type,
            "is_perpetual": True,
            "yield_convention": yield_convention,
            "input_ytm_pct": round(ytm * 100.0, 6),
            "input_ytm_street_pct": round(y_st * 100.0, 6),
            "input_ytm_icma_pct": round(y_icma * 100.0, 6),
            "principal_factor": 1.0,
            "clean_price_curr": round(clean_curr, 6),
            "dirty_price_curr": round(dirty_curr, 6),
            "accrued_curr": round(accrued_curr, 6),
            "clean_price_orig": round(clean_curr, 6),
            "dirty_price_orig": round(dirty_curr, 6),
            "accrued_orig": round(accrued_orig, 6),
            "accrued_days": accrued_days,
            "current_yield_pct": round((cpn_dec * 100.0 / clean_curr) * 100.0, 6) if clean_curr > 0 else None,
        }

    if yield_convention == "icma":
        ir = ORE.InterestRate(ytm, dc, ORE.Compounded, ORE.Annual)
        y_icma = ytm
        y_st = float(ir.equivalentRate(parsed.compounding, parsed.frequency, 1.0).rate())
    else:
        ir = ORE.InterestRate(ytm, dc, parsed.compounding, parsed.frequency)
        y_st = ytm
        y_icma = float(ir.equivalentRate(ORE.Compounded, ORE.Annual, 1.0).rate())

    notional = bond.notional(ql_settle)
    factor = notional / parsed.initial_notional
    clean_curr = ORE.BondFunctions.cleanPrice(bond, ir, ql_settle)
    accrued_curr = bond.accruedAmount(ql_settle)
    accrued_orig = ORE.CashFlows.accruedAmount(bond.cashflows(), False, ql_settle)
    dirty_curr = clean_curr + accrued_curr
    accrued_days = ORE.BondFunctions.accruedDays(bond, ql_settle)

    out_fwd: dict[str, Any] = {
        "settle_date": ql_settle.ISO(),
        "leg_type": parsed.leg_type,
        "is_zero_coupon": parsed.is_zero_coupon,
        "is_fixed_to_floating": parsed.is_fixed_to_floating,
        "flip_date": parsed.flip_date.isoformat() if parsed.flip_date else None,
        "is_pik": parsed.is_pik,
        "is_pik_toggle": parsed.is_pik_toggle,
        "pik_election": pik_election if parsed.is_pik else None,
        "final_accreted_factor": _final_accreted_factor(eff_parsed) if parsed.is_pik else None,
        "yield_convention": yield_convention,
        "input_ytm_pct": round(ytm * 100.0, 6),
        "input_ytm_street_pct": round(y_st * 100.0, 6),
        "input_ytm_icma_pct": round(y_icma * 100.0, 6),
        "principal_factor": round(factor, 6),
        "clean_price_curr": round(clean_curr, 6),
        "dirty_price_curr": round(dirty_curr, 6),
        "accrued_curr": round(accrued_curr, 6),
        "clean_price_orig": round(clean_curr * factor, 6),
        "dirty_price_orig": round(dirty_curr * factor, 6),
        "accrued_orig": round(accrued_orig, 6),
        "accrued_days": accrued_days,
    }
    if parsed.is_zero_coupon and parsed.maturity_date is not None:
        out_fwd.update(_compute_discount_metrics(clean_curr, parse_iso_date(ql_settle.ISO()), parsed.maturity_date))
    return out_fwd


def _analyze_floating_from_price(
    parsed: ParsedBond,
    settle_date: date | str,
    quote_price: float,
    price_type: Literal["Clean", "Dirty"] | None = None,
    face_basis: Literal["CurrentFace", "OriginalFace"] = "CurrentFace",
    guess: float = 0.01,
    accuracy: float = 1e-10,
    max_iterations: int = 100,
    index_rate: float | None = None,
    fixing_overrides: dict[str | date, float] | None = None,
    use_forward_curve: bool = False,
    fixing_store: FixingStore | None = None,
) -> dict[str, Any]:
    """Solve Discount Margin (DM / Z-DM), all-in yield, and dual durations for an FRN."""
    assert parsed.floating is not None and parsed.index_quote is not None
    ql_settle = to_ql_date(settle_date)
    ctx = _prepare_floating_bond(
        parsed,
        ql_settle,
        index_rate=index_rate,
        store=fixing_store,
        fixing_overrides=fixing_overrides,
        use_forward_curve=use_forward_curve,
    )
    try:
        bond = parsed.bond
        dc = parsed.day_counter
        p_type = price_type or parsed.price_type
        idx_rate = ctx["index_rate"]
        use_fwd = ctx["curve_mode"] == "forward_curve"
        fwd_obj = ctx["forward_curve"]

        notional = float(bond.notional(ql_settle))
        factor = notional / parsed.initial_notional if parsed.initial_notional > 0 else 0.0
        if factor <= 0.0:
            raise ValueError(f"Bond {parsed.isin} has matured on or before {ql_settle.ISO()}.")

        accrued_curr = float(bond.accruedAmount(ql_settle))
        accrued_orig = float(ORE.CashFlows.accruedAmount(bond.cashflows(), False, ql_settle))
        accrued_days = int(ORE.BondFunctions.accruedDays(bond, ql_settle))

        price_curr = quote_price if face_basis == "CurrentFace" else quote_price / factor
        if p_type == "Clean":
            clean_curr = price_curr
            dirty_curr = clean_curr + accrued_curr
        else:
            dirty_curr = price_curr
            clean_curr = dirty_curr - accrued_curr

        clean_orig = clean_curr * factor
        dirty_orig = dirty_curr * factor

        def _obj(dm_val: float) -> float:
            return _frn_dirty_curr(parsed, ql_settle, idx_rate, dm_val, factor, fwd_obj, use_fwd) - dirty_curr

        # Bracket DM safely in [-0.25, +2.00] (FlatForward handles negative rates natively)
        lo = -0.25
        hi = 2.00
        dm_solved = _brentq(_obj, lo, hi, tol=accuracy, max_iter=max_iterations)

        all_in_st = idx_rate + dm_solved
        ir_all_in = ORE.InterestRate(all_in_st, dc, parsed.compounding, parsed.frequency)
        all_in_icma = float(ir_all_in.equivalentRate(ORE.Compounded, ORE.Annual, 1.0).rate())

        # Reprice check
        repriced_dirty = _frn_dirty_curr(parsed, ql_settle, idx_rate, dm_solved, factor, fwd_obj, use_fwd)
        repriced_clean = repriced_dirty - accrued_curr

        # Dual Risk via central finite differences (±1 bp = 0.0001)
        bump = 1e-4
        # 1. Spread Duration & CS01: bump DM only, holding index rate & projected coupons constant
        p_dm_up = _frn_dirty_curr(parsed, ql_settle, idx_rate, dm_solved + bump, factor, fwd_obj, use_fwd)
        p_dm_dn = _frn_dirty_curr(parsed, ql_settle, idx_rate, dm_solved - bump, factor, fwd_obj, use_fwd)
        cs01_curr = (p_dm_dn - p_dm_up) / 2.0
        spread_dur = (p_dm_dn - p_dm_up) / (2.0 * bump * dirty_curr) if dirty_curr > 0 else 0.0
        convexity = (p_dm_up + p_dm_dn - 2.0 * repriced_dirty) / (bump * bump * dirty_curr) if dirty_curr > 0 else 0.0

        # 2. Interest Rate Duration & DV01: bump benchmark index rate on both forward & discount curves
        orig_q = parsed.index_quote.value()
        if not use_fwd:
            parsed.index_quote.setValue(orig_q + bump)
            p_r_up = _frn_dirty_curr(parsed, ql_settle, idx_rate + bump, dm_solved, factor, None, False)
            parsed.index_quote.setValue(orig_q - bump)
            p_r_dn = _frn_dirty_curr(parsed, ql_settle, idx_rate - bump, dm_solved, factor, None, False)
            parsed.index_quote.setValue(orig_q)
        else:
            bump_q = ORE.SimpleQuote(bump)
            fwd_up = ORE.ZeroSpreadedTermStructure(ORE.YieldTermStructureHandle(fwd_obj), ORE.QuoteHandle(bump_q))
            fwd_up.enableExtrapolation()
            parsed.forward_handle.linkTo(fwd_up)
            p_r_up = _frn_dirty_curr(parsed, ql_settle, idx_rate + bump, dm_solved, factor, fwd_up, True)
            bump_q.setValue(-bump)
            p_r_dn = _frn_dirty_curr(parsed, ql_settle, idx_rate - bump, dm_solved, factor, fwd_up, True)
            parsed.forward_handle.linkTo(fwd_obj)

        dv01_curr = (p_r_dn - p_r_up) / 2.0
        rate_dur = (p_r_dn - p_r_up) / (2.0 * bump * dirty_curr) if dirty_curr > 0 else 0.0

        # WAL across remaining redemptions
        wal_num = 0.0
        wal_den = 0.0
        for cf in bond.redemptions():
            if cf.date() > ql_settle:
                t_yrs = dc.yearFraction(ql_settle, cf.date())
                amt = float(cf.amount())
                wal_num += t_yrs * amt
                wal_den += amt
        wal = wal_num / wal_den if wal_den > 0 else 0.0

        # Current coupon rate & quoted margin
        cur_cpn_pct: float | None = None
        for cf in bond.cashflows():
            c = ORE.as_coupon(cf)
            if c is not None and c.date() >= ql_settle:
                cur_cpn_pct = round(float(c.rate()) * 100.0, 4)
                break
        qm_bps = round(_lookup_step(parsed.floating.spread_steps, parse_iso_date(ql_settle.ISO())) * 10000.0, 4)
        simple_margin_bps = qm_bps + ((100.0 - clean_curr) / wal * 100.0 if wal > 0 else 0.0)

        # Macaulay approx via spread_dur * (1 + all_in / freq)
        freq_n = max(1, int(parsed.frequency))
        mac_dur = spread_dur * (1.0 + all_in_st / freq_n)

        opt_info = compute_option_analytics(
            parsed,
            ql_settle=ql_settle,
            dirty_orig=dirty_orig,
            factor=factor,
            ytm_street_dec=all_in_st,
            ytm_icma_dec=all_in_icma,
            mod_dur_mat=spread_dur,
            mac_dur_mat=mac_dur,
            convexity_mat=convexity,
            dv01_mat=cs01_curr,
            compute_risk=True,
            accuracy=accuracy,
            max_iterations=max_iterations,
            guess=all_in_st,
            include_table=True,
        )

        return {
            "isin": parsed.isin,
            "issuer_id": parsed.issuer_id,
            "leg_type": "Floating",
            "index_name": parsed.floating.index_name,
            "index_rate_pct": ctx["index_rate_pct"],
            "index_rate_date": ctx["index_rate_date"],
            "fixing_source": ctx["fixing_source"],
            "curve_mode": ctx["curve_mode"],
            "quoted_margin_bps": qm_bps,
            "current_coupon_pct": cur_cpn_pct,
            "next_reset_date": _frn_next_reset_date(parsed, ql_settle),
            "validation_status": parsed.validation.status,
            "validation_warnings": parsed.validation.warnings,
            "day_counter": parsed.day_counter_name,
            "settle_date": ql_settle.ISO(),
            "quote_price": quote_price,
            "price_type": p_type,
            "face_basis": face_basis,
            "initial_guess_pct": round(guess * 100.0, 4),
            "principal_factor": round(factor, 6),
            "clean_price_curr": round(clean_curr, 6),
            "dirty_price_curr": round(dirty_curr, 6),
            "accrued_curr": round(accrued_curr, 6),
            "clean_price_orig": round(clean_orig, 6),
            "dirty_price_orig": round(dirty_orig, 6),
            "accrued_orig": round(accrued_orig, 6),
            "accrued_days": accrued_days,
            "discount_margin_bps": round(dm_solved * 10000.0, 4),
            "simple_margin_bps": round(simple_margin_bps, 4),
            "ytm_street_bond_functions_pct": round(all_in_st * 100.0, 6),
            "ytm_street_cashflows_pct": round(all_in_st * 100.0, 6),
            "ytm_annual_icma_pct": round(all_in_icma * 100.0, 6),
            "solver_diff": 0.0,
            "repriced_clean_check": round(repriced_clean, 6),
            "macaulay_duration": round(mac_dur, 4),
            "modified_duration": round(spread_dur, 4),
            "spread_duration": round(spread_dur, 4),
            "rate_duration": round(rate_dur, 4),
            "convexity": round(convexity, 4),
            "cs01_per_100_curr": round(cs01_curr, 6),
            "dv01_per_100_curr": round(dv01_curr, 6),
            "wal_years": round(wal, 4),
            **opt_info,
        }
    finally:
        _restore_fixing_overrides(parsed, ctx["restored_fixings"])


def _analyze_perpetual_from_price(
    parsed: ParsedBond,
    settle_date: date | str,
    quote_price: float,
    price_type: Literal["Clean", "Dirty"] | None = None,
    face_basis: Literal["CurrentFace", "OriginalFace"] = "CurrentFace",
    guess: float = 0.08,
    accuracy: float = 1e-10,
    max_iterations: int = 100,
    cmt_rate: float | None = None,
    fixing_store: FixingStore | None = None,
) -> dict[str, Any]:
    """Static / Yield-to-First-Call / Yield-to-Perpetuity analytics for Perpetual & PerpNC AT1 bonds."""
    ql_settle = to_ql_date(settle_date)
    ORE.Settings.instance().evaluationDate = ql_settle

    bond = parsed.bond
    p_type = price_type or parsed.price_type
    factor = 1.0
    accrued_curr = float(bond.accruedAmount(ql_settle))
    accrued_orig = float(ORE.CashFlows.accruedAmount(bond.cashflows(), False, ql_settle))
    accrued_days = int(ORE.BondFunctions.accruedDays(bond, ql_settle))

    if p_type == "Clean":
        clean_curr = float(quote_price)
        dirty_curr = clean_curr + accrued_curr
    else:
        dirty_curr = float(quote_price)
        clean_curr = dirty_curr - accrued_curr

    cpn_dec, alpha, freq_n = _perpetual_coupon_and_alpha(parsed, ql_settle)
    y_perp_st = _solve_perpetual_yield(cpn_dec, dirty_curr, alpha, freq_n)
    y_perp_icma = (1.0 + y_perp_st / freq_n) ** freq_n - 1.0
    current_yield_pct = (cpn_dec * 100.0 / clean_curr) * 100.0 if clean_curr > 0 else None

    mac_dur, mod_dur, convexity, dv01_curr = _perpetual_risk(
        cpn_dec, y_perp_st, dirty_curr, alpha, freq_n
    )
    repriced_clean = _perpetual_dirty_price(cpn_dec, y_perp_st, alpha, freq_n) - accrued_curr

    opt_info = compute_option_analytics(
        parsed,
        ql_settle=ql_settle,
        dirty_orig=dirty_curr,
        factor=factor,
        ytm_street_dec=y_perp_st,
        ytm_icma_dec=y_perp_icma,
        mod_dur_mat=mod_dur,
        mac_dur_mat=mac_dur,
        convexity_mat=convexity,
        dv01_mat=dv01_curr,
        compute_risk=True,
        accuracy=accuracy,
        max_iterations=max_iterations,
        guess=y_perp_st,
        include_table=True,
    )

    out_perp: dict[str, Any] = {
        "isin": parsed.isin,
        "issuer_id": parsed.issuer_id,
        "leg_type": parsed.leg_type,
        "is_perpetual": True,
        "is_zero_coupon": False,
        "is_cmt_reset": parsed.is_cmt_reset,
        "validation_status": parsed.validation.status,
        "validation_warnings": parsed.validation.warnings,
        "day_counter": parsed.day_counter_name,
        "settle_date": ql_settle.ISO(),
        "quote_price": quote_price,
        "price_type": p_type,
        "face_basis": face_basis,
        "initial_guess_pct": round(guess * 100.0, 4),
        "principal_factor": 1.0,
        "clean_price_curr": round(clean_curr, 6),
        "dirty_price_curr": round(dirty_curr, 6),
        "accrued_curr": round(accrued_curr, 6),
        "clean_price_orig": round(clean_curr, 6),
        "dirty_price_orig": round(dirty_curr, 6),
        "accrued_orig": round(accrued_orig, 6),
        "accrued_days": accrued_days,
        "current_yield_pct": round(current_yield_pct, 6) if current_yield_pct is not None else None,
        "yield_to_perpetuity_street_pct": round(y_perp_st * 100.0, 6),
        "yield_to_perpetuity_icma_pct": round(y_perp_icma * 100.0, 6),
        "ytm_street_bond_functions_pct": round(y_perp_st * 100.0, 6),
        "ytm_street_cashflows_pct": round(y_perp_st * 100.0, 6),
        "ytm_annual_icma_pct": round(y_perp_icma * 100.0, 6),
        "solver_diff": 0.0,
        "repriced_clean_check": round(repriced_clean, 6),
        "macaulay_duration": round(mac_dur, 4),
        "modified_duration": round(mod_dur, 4),
        "spread_duration": round(mod_dur, 4),
        "rate_duration": round(mod_dur, 4),
        "convexity": round(convexity, 4),
        "cs01_per_100_curr": round(dv01_curr, 6),
        "dv01_per_100_curr": round(dv01_curr, 6),
        "wal_years": None,
        **opt_info,
    }
    if parsed.is_cmt_reset:
        out_perp.update(
            _compute_cmt_reset_analytics(
                parsed,
                ql_settle=ql_settle,
                dirty_curr=dirty_curr,
                clean_curr=clean_curr,
                current_coupon_pct=round(cpn_dec * 100.0, 4),
                ytc_icma_pct=opt_info.get("ytc_icma_pct"),
                cmt_rate_override=cmt_rate,
                fixing_store=fixing_store,
            )
        )
    return out_perp


# ===========================================================================
# Phase 6.1 — Sovereign Zero-Curve Bootstrap, Credit Spreads (G / T / Z) & KRD
# ===========================================================================

KRD_TENOR_SPEC: tuple[tuple[str, float], ...] = (
    ("0.5Y", 0.5),
    ("1Y", 1.0),
    ("2Y", 2.0),
    ("3Y", 3.0),
    ("5Y", 5.0),
    ("7Y", 7.0),
    ("10Y", 10.0),
    ("20Y", 20.0),
    ("30Y", 30.0),
)

# Thread-local cache of bootstrapped ORE.ZeroCurve keyed by (tid, ccy, ql_ref_iso, as_of_iso, curve_sig)
_SOV_ZERO_CURVE_CACHE: dict[tuple[int, str, str, str, str], tuple[ORE.ZeroCurve, dict[str, Any]]] = {}


def clear_sovereign_curve_cache() -> None:
    """Flush cached thread-local ORE.ZeroCurve instances (call after curve refresh)."""
    _SOV_ZERO_CURVE_CACHE.clear()


def _interp_linear_pillars(t: float, pillars: list[tuple[float, float]]) -> float:
    if t <= pillars[0][0]:
        return pillars[0][1]
    if t >= pillars[-1][0]:
        return pillars[-1][1]
    for i in range(len(pillars) - 1):
        t0, r0 = pillars[i]
        t1, r1 = pillars[i + 1]
        if t0 <= t <= t1:
            if t1 <= t0:
                return r0
            return r0 + (r1 - r0) * (t - t0) / (t1 - t0)
    return pillars[-1][1]


def bootstrap_par_to_zero_points(
    par_pillars: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Bootstrap exact continuously compounded zero-coupon spot rates from semi-annual par yields.

    Uses exact recursive semi-annual par-to-DF stripping on a 0.5Y grid (0.5Y–30Y) plus
    short-end money-market pillars (1M, 3M, 6M). Reprices par bonds at 2Y/5Y/10Y/30Y to 1.0000000000.
    """
    ordered = sorted(par_pillars, key=lambda x: x[0])
    if not ordered:
        return []

    dfs: dict[float, float] = {}
    for t in (1.0 / 12.0, 3.0 / 12.0, 0.5):
        y = _interp_linear_pillars(t, ordered)
        dfs[t] = 1.0 / max(1e-9, 1.0 + y * t)

    cum_df = dfs[0.5]
    max_half_years = max(2, int(round(max(30.0, ordered[-1][0]) * 2.0)))
    for n in range(2, max_half_years + 1):
        T = 0.5 * n
        c = _interp_linear_pillars(T, ordered)
        denom = 1.0 + c / 2.0
        numer = 1.0 - (c / 2.0) * cum_df
        df_T = max(1e-12, numer / denom) if denom > 1e-9 else 1e-12
        dfs[T] = df_T
        cum_df += df_T

    return [(t, -math.log(dfs[t]) / t) for t in sorted(dfs.keys())]


def build_sovereign_zero_curve(
    currency: str,
    ql_ref_date: ORE.Date,
    fixing_store: FixingStore | None = None,
    as_of: date | str | None = None,
    par_pillars_override: list[tuple[float, float]] | None = None,
    bumps: dict[float, float] | None = None,
) -> tuple[ORE.ZeroCurve | None, dict[str, Any]]:
    """Build (or fetch cached) continuously compounded ORE.ZeroCurve for USD or EUR."""
    ccy = (currency or "USD").strip().upper()
    if ccy not in ("USD", "EUR") and par_pillars_override is None:
        return None, {"currency": ccy, "source": "unsupported_ccy", "curve_date": None}

    store = fixing_store or get_default_fixing_store()
    as_of_iso = str(as_of)[:10] if as_of is not None else ""
    ref_iso = ql_ref_date.ISO()

    par_curve_info = store.get_sovereign_par_curve(ccy, as_of=as_of) if par_pillars_override is None else None
    spot_curve_info = store.get_sovereign_spot_curve(ccy, as_of=as_of) if (par_pillars_override is None and ccy == "EUR") else None

    if par_pillars_override is not None:
        par_pairs = sorted(par_pillars_override, key=lambda x: x[0])
        zero_pts = bootstrap_par_to_zero_points(par_pairs)
        curve_date = ref_iso
        source = "override"
        sig = f"ov:{hash(tuple(par_pairs))}"
    elif ccy == "EUR" and spot_curve_info and spot_curve_info.get("pillars"):
        # ECB YC SV_C_YM SR_* are already published as continuously compounded zero-coupon spot rates
        zero_pts = [(float(p["years"]), float(p["rate"])) for p in spot_curve_info["pillars"]]
        curve_date = spot_curve_info.get("curve_date") or (par_curve_info or {}).get("curve_date")
        source = spot_curve_info.get("source") or "ecb_yc_api"
        sig = f"eur:{curve_date}:{round(zero_pts[-1][1], 7)}:{round(zero_pts[0][1], 7)}"
    elif par_curve_info and par_curve_info.get("pillars"):
        par_pairs = [(float(p["years"]), float(p["rate"])) for p in par_curve_info["pillars"]]
        zero_pts = bootstrap_par_to_zero_points(par_pairs)
        curve_date = par_curve_info.get("curve_date")
        source = par_curve_info.get("source") or "ust_par_yield_csv"
        sig = f"usd:{curve_date}:{round(par_pairs[3][1], 7)}:{round(par_pairs[-1][1], 7)}"
    else:
        return None, {"currency": ccy, "source": "unavailable", "curve_date": None}

    tid = threading.get_ident()
    cache_key = (tid, ccy, ref_iso, as_of_iso, sig)
    if bumps is None and par_pillars_override is None and cache_key in _SOV_ZERO_CURVE_CACHE:
        return _SOV_ZERO_CURVE_CACHE[cache_key]

    dc = ORE.Actual365Fixed()
    dates: list[ORE.Date] = [ql_ref_date]
    zeros: list[float] = [zero_pts[0][1]]
    for t_yr, z_val in zero_pts:
        d_days = max(1, int(round(t_yr * 365.0)))
        d_ql = ql_ref_date + ORE.Period(d_days, ORE.Days)
        if d_ql > dates[-1]:
            dates.append(d_ql)
            zeros.append(z_val)

    if bumps:
        k_tenors = sorted(bumps.keys())
        bumped_zeros: list[float] = []
        for d_ql, z_val in zip(dates, zeros):
            t_yr = float(dc.yearFraction(ql_ref_date, d_ql))
            if t_yr <= k_tenors[0]:
                dz = bumps[k_tenors[0]]
            elif t_yr >= k_tenors[-1]:
                dz = bumps[k_tenors[-1]]
            else:
                dz = 0.0
                for i in range(len(k_tenors) - 1):
                    t0, t1 = k_tenors[i], k_tenors[i + 1]
                    if t0 <= t_yr <= t1:
                        w = (t_yr - t0) / (t1 - t0) if t1 > t0 else 0.0
                        dz = (1.0 - w) * bumps[t0] + w * bumps[t1]
                        break
            bumped_zeros.append(z_val + dz)
        zeros = bumped_zeros

    zc = ORE.ZeroCurve(dates, zeros, dc)
    zc.enableExtrapolation()

    # Build clean sampled zero curve display points at standard tenors
    display_tenors = [("1M", 1.0 / 12.0), ("3M", 3.0 / 12.0), ("6M", 0.5), ("1Y", 1.0), ("2Y", 2.0), ("3Y", 3.0), ("5Y", 5.0), ("7Y", 7.0), ("10Y", 10.0), ("20Y", 20.0), ("30Y", 30.0)]
    if ccy == "EUR":
        display_tenors = display_tenors[1:]
    zero_display = []
    for t_lbl, t_yr in display_tenors:
        zr_cont = float(zc.zeroRate(t_yr, ORE.Continuous).rate())
        zr_semi = float(zc.zeroRate(t_yr, ORE.Compounded, ORE.Semiannual).rate())
        zero_display.append(
            {
                "tenor": t_lbl,
                "years": round(t_yr, 6),
                "zero_cont_pct": round(zr_cont * 100.0, 4),
                "zero_semi_pct": round(zr_semi * 100.0, 4),
            }
        )

    meta = {
        "currency": ccy,
        "curve_date": curve_date,
        "source": source,
        "zero_pillars": zero_display,
    }
    if bumps is None and par_pillars_override is None:
        if len(_SOV_ZERO_CURVE_CACHE) > 2048:
            _SOV_ZERO_CURVE_CACHE.clear()
        _SOV_ZERO_CURVE_CACHE[cache_key] = (zc, meta)
    return zc, meta


def compute_credit_spreads(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    clean_curr: float,
    dirty_orig: float,
    ytm_street_dec: float,
    wal_years: float | None,
    fixing_store: FixingStore | None = None,
    as_of: date | str | None = None,
    workout_type: str = "Maturity",
    workout_date_iso: str | None = None,
    workout_price: float = 100.0,
    ytw_street_dec: float | None = None,
    compute_z_spread: bool = True,
    bond_override: ORE.Bond | None = None,
    par_pillars_override: list[tuple[float, float]] | None = None,
) -> dict[str, Any]:
    """Compute G-Spread (WAL), T-Spread (nearest OTR), Z-Spread (Bloomberg freq & cont), and Spread-to-Worst."""
    empty: dict[str, Any] = {
        "gov_bench_ytm_pct": None,
        "g_spread_bps": None,
        "t_spread_bps": None,
        "t_benchmark": None,
        "z_spread_bps": None,
        "z_spread_cont_dec": None,
        "g_spread_worst_bps": None,
        "z_spread_worst_bps": None,
        "spread_curve_date": None,
    }
    if parsed.leg_type == "Floating" or parsed.is_fx_linked or parsed.is_inflation_linked:
        return empty
    ccy = (parsed.currency or "USD").strip().upper()
    if ccy not in ("USD", "EUR") and par_pillars_override is None:
        return empty

    store = fixing_store or get_default_fixing_store()
    settle_py = parse_iso_date(ql_settle.ISO())

    # Perpetuals: compute G-Spread to first call when callable
    if parsed.is_perpetual:
        if workout_type == "Call" and workout_date_iso and ytw_street_dec is not None:
            yrs_call = max(1.0 / 365.0, (parse_iso_date(workout_date_iso) - settle_py).days / 365.0)
            gov = store.interpolate_nominal_yield(ccy, yrs_call, as_of=as_of)
            otr = store.get_nearest_otr_benchmark(ccy, yrs_call, as_of=as_of)
            if gov.get("rate") is not None:
                gs_call = round((ytw_street_dec - float(gov["rate"])) * 10000.0, 2)
                empty["gov_bench_ytm_pct"] = round(float(gov["rate"]) * 100.0, 4)
                empty["g_spread_bps"] = gs_call
                empty["g_spread_worst_bps"] = gs_call
                empty["spread_curve_date"] = gov.get("curve_date")
            if otr.get("rate") is not None:
                empty["t_spread_bps"] = round((ytw_street_dec - float(otr["rate"])) * 10000.0, 2)
                empty["t_benchmark"] = otr.get("label")
        return empty

    eff_wal = wal_years
    if eff_wal is None:
        bond_w = bond_override if bond_override is not None else parsed.bond
        w_num, w_den = 0.0, 0.0
        for cf in bond_w.redemptions():
            if cf.date() > ql_settle:
                amt = float(cf.amount())
                if amt > 0.0:
                    w_num += parsed.day_counter.yearFraction(ql_settle, cf.date()) * amt
                    w_den += amt
        if w_den > 0.0:
            eff_wal = w_num / w_den
        elif parsed.maturity_date is not None:
            eff_wal = max(1.0 / 365.0, (parsed.maturity_date - settle_py).days / 365.0)
    if eff_wal is None or eff_wal <= 0.0:
        return empty

    # 1. G-Spread (vs interpolated sovereign par curve at WAL) & T-Spread (nearest OTR)
    if par_pillars_override is not None:
        gov_rate = _interp_linear_pillars(eff_wal, sorted(par_pillars_override, key=lambda x: x[0]))
        curve_date = ql_settle.ISO()
        otr_rate = gov_rate
        otr_label = f"{ccy} PAR"
    else:
        gov_info = store.interpolate_nominal_yield(ccy, eff_wal, as_of=as_of)
        gov_rate = gov_info.get("rate")
        curve_date = gov_info.get("curve_date")
        otr_info = store.get_nearest_otr_benchmark(ccy, eff_wal, as_of=as_of)
        otr_rate = otr_info.get("rate")
        otr_label = otr_info.get("label")

    if gov_rate is None:
        return empty

    g_sprd = round((ytm_street_dec - float(gov_rate)) * 10000.0, 2)
    t_sprd = round((ytm_street_dec - float(otr_rate)) * 10000.0, 2) if otr_rate is not None else None

    out = dict(empty)
    out["gov_bench_ytm_pct"] = round(float(gov_rate) * 100.0, 4)
    out["g_spread_bps"] = g_sprd
    out["g_spread_worst_bps"] = g_sprd
    out["t_spread_bps"] = t_sprd
    out["t_benchmark"] = otr_label
    out["spread_curve_date"] = curve_date

    # 2. Z-Spread (vs bootstrapped sovereign zero curve)
    z_sprd_bps: float | None = None
    z_cont_dec: float | None = None
    zc: ORE.ZeroCurve | None = None
    if compute_z_spread:
        zc, zc_meta = build_sovereign_zero_curve(
            ccy,
            ql_settle,
            fixing_store=store,
            as_of=as_of,
            par_pillars_override=par_pillars_override,
        )
        if zc is not None:
            out["spread_curve_date"] = zc_meta.get("curve_date") or curve_date
            bond = bond_override if bond_override is not None else parsed.bond
            freq = parsed.frequency if parsed.frequency in (ORE.Annual, ORE.Semiannual, ORE.Quarterly, ORE.Monthly) else ORE.Semiannual
            try:
                if parsed.is_zero_coupon or parsed.is_pass_through:
                    z_freq = float(
                        ORE.CashFlows.zSpread(
                            bond.cashflows(),
                            dirty_orig,
                            zc,
                            parsed.day_counter,
                            ORE.Compounded,
                            freq,
                            False,
                            ql_settle,
                            ql_settle,
                        )
                    )
                    z_cont_dec = float(
                        ORE.CashFlows.zSpread(
                            bond.cashflows(),
                            dirty_orig,
                            zc,
                            parsed.day_counter,
                            ORE.Continuous,
                            ORE.NoFrequency,
                            False,
                            ql_settle,
                            ql_settle,
                        )
                    )
                else:
                    bp = ORE.BondPrice(clean_curr, ORE.BondPrice.Clean)
                    z_freq = float(
                        ORE.BondFunctions.zSpread(
                            bond,
                            bp,
                            zc,
                            parsed.day_counter,
                            ORE.Compounded,
                            freq,
                            ql_settle,
                        )
                    )
                    z_cont_dec = float(
                        ORE.BondFunctions.zSpread(
                            bond,
                            bp,
                            zc,
                            parsed.day_counter,
                            ORE.Continuous,
                            ORE.NoFrequency,
                            ql_settle,
                        )
                    )
                if math.isfinite(z_freq):
                    z_sprd_bps = round(z_freq * 10000.0, 2)
                if z_cont_dec is not None and not math.isfinite(z_cont_dec):
                    z_cont_dec = None
            except Exception:
                z_sprd_bps = None
                z_cont_dec = None

    out["z_spread_bps"] = z_sprd_bps
    out["z_spread_cont_dec"] = round(z_cont_dec, 8) if z_cont_dec is not None else None
    out["z_spread_worst_bps"] = z_sprd_bps

    # 3. Spread-to-Worst for callable/puttable bonds whose binding workout is Call or Put
    if workout_type in ("Call", "Put") and workout_date_iso and ytw_street_dec is not None:
        wo_py = parse_iso_date(workout_date_iso)
        yrs_wo = max(1.0 / 365.0, (wo_py - settle_py).days / 365.0)
        if par_pillars_override is not None:
            gov_wo = _interp_linear_pillars(yrs_wo, sorted(par_pillars_override, key=lambda x: x[0]))
        else:
            gov_wo = store.interpolate_nominal_yield(ccy, yrs_wo, as_of=as_of).get("rate")
        if gov_wo is not None:
            out["g_spread_worst_bps"] = round((ytw_street_dec - float(gov_wo)) * 10000.0, 2)
        if zc is not None:
            try:
                sched_src = parsed.put_schedule if workout_type == "Put" else parsed.call_schedule
                matched_ev = next((ev for ev in sched_src if ev.exercise_date == wo_py), None)
                if matched_ev is None:
                    matched_ev = OptionEvent(
                        exercise_date=wo_py,
                        price_pct=float(workout_price),
                        price_type="Clean",
                        style="Bermudan",
                        include_accrual=True,
                        option_type="Put" if workout_type == "Put" else "Call",
                    )
                trunc_leg = _build_truncated_leg(parsed, ql_settle, wo_py, matched_ev)
                if trunc_leg:
                    freq = parsed.frequency if parsed.frequency in (ORE.Annual, ORE.Semiannual, ORE.Quarterly, ORE.Monthly) else ORE.Semiannual
                    z_wo = float(
                        ORE.CashFlows.zSpread(
                            trunc_leg,
                            dirty_orig,
                            zc,
                            parsed.day_counter,
                            ORE.Compounded,
                            freq,
                            False,
                            ql_settle,
                            ql_settle,
                        )
                    )
                    if math.isfinite(z_wo):
                        out["z_spread_worst_bps"] = round(z_wo * 10000.0, 2)
            except Exception:
                pass

    return out


def compute_key_rate_durations(
    parsed: ParsedBond,
    ql_settle: ORE.Date,
    dirty_orig: float,
    z_spread_cont_dec: float | None = None,
    fixing_store: FixingStore | None = None,
    as_of: date | str | None = None,
    par_pillars_override: list[tuple[float, float]] | None = None,
    bond_override: ORE.Bond | None = None,
) -> dict[str, Any]:
    """Compute Ho (1992) Key-Rate Durations (0.5Y–30Y) via piecewise-linear triangular zero-curve tent bumps.

    Holds continuously compounded Z-Spread constant so sum(KRD_k) == parallel zero-curve Effective Duration.
    """
    ccy = (parsed.currency or "USD").strip().upper()
    if parsed.is_perpetual or parsed.leg_type == "Floating" or parsed.is_fx_linked or parsed.is_inflation_linked:
        return {"krds": {}, "krd_sum": None, "eff_dur_zero": None, "curve_date": None}
    if ccy not in ("USD", "EUR") and par_pillars_override is None:
        return {"krds": {}, "krd_sum": None, "eff_dur_zero": None, "curve_date": None}

    store = fixing_store or get_default_fixing_store()
    zc, zc_meta = build_sovereign_zero_curve(
        ccy,
        ql_settle,
        fixing_store=store,
        as_of=as_of,
        par_pillars_override=par_pillars_override,
    )
    if zc is None:
        return {"krds": {}, "krd_sum": None, "eff_dur_zero": None, "curve_date": None}

    bond = bond_override if bond_override is not None else parsed.bond
    cfs = bond.cashflows()

    z_cont = z_spread_cont_dec
    if z_cont is None:
        try:
            z_cont = float(
                ORE.CashFlows.zSpread(
                    cfs,
                    dirty_orig,
                    zc,
                    parsed.day_counter,
                    ORE.Continuous,
                    ORE.NoFrequency,
                    False,
                    ql_settle,
                    ql_settle,
                )
            )
        except Exception:
            return {"krds": {}, "krd_sum": None, "eff_dur_zero": None, "curve_date": zc_meta.get("curve_date")}

    def _pv(curve: ORE.ZeroCurve) -> float:
        spreaded = ORE.ZeroSpreadedTermStructure(
            ORE.YieldTermStructureHandle(curve),
            ORE.QuoteHandle(ORE.SimpleQuote(float(z_cont))),
        )
        spreaded.enableExtrapolation()
        return float(ORE.CashFlows.npv(cfs, spreaded, False, ql_settle, ql_settle))

    p0 = _pv(zc)
    if p0 <= 1e-9:
        return {"krds": {}, "krd_sum": None, "eff_dur_zero": None, "curve_date": zc_meta.get("curve_date")}

    h = 0.0001  # 1 bp bump
    k_tenors = [t for _, t in KRD_TENOR_SPEC]

    zc_up_all, _ = build_sovereign_zero_curve(
        ccy, ql_settle, fixing_store=store, as_of=as_of,
        par_pillars_override=par_pillars_override, bumps={t: +h for t in k_tenors},
    )
    zc_dn_all, _ = build_sovereign_zero_curve(
        ccy, ql_settle, fixing_store=store, as_of=as_of,
        par_pillars_override=par_pillars_override, bumps={t: -h for t in k_tenors},
    )
    eff_dur_zero = (_pv(zc_dn_all) - _pv(zc_up_all)) / (2.0 * h * p0)

    krds: dict[str, float] = {}
    raw_krd_sum = 0.0
    for label, kt in KRD_TENOR_SPEC:
        zc_up, _ = build_sovereign_zero_curve(
            ccy, ql_settle, fixing_store=store, as_of=as_of,
            par_pillars_override=par_pillars_override,
            bumps={t: (+h if t == kt else 0.0) for t in k_tenors},
        )
        zc_dn, _ = build_sovereign_zero_curve(
            ccy, ql_settle, fixing_store=store, as_of=as_of,
            par_pillars_override=par_pillars_override,
            bumps={t: (-h if t == kt else 0.0) for t in k_tenors},
        )
        k_val = (_pv(zc_dn) - _pv(zc_up)) / (2.0 * h * p0)
        raw_krd_sum += k_val
        krds[label] = round(k_val, 4)

    return {
        "krds": krds,
        "krd_sum": round(raw_krd_sum, 6),
        "eff_dur_zero": round(eff_dur_zero, 6),
        "curve_date": zc_meta.get("curve_date"),
    }


def analyze_from_price(
    parsed: ParsedBond,
    settle_date: date | str,
    quote_price: float,
    price_type: Literal["Clean", "Dirty"] | None = None,
    face_basis: Literal["CurrentFace", "OriginalFace"] = "CurrentFace",
    guess: float = 0.10,
    accuracy: float = 1e-10,
    max_iterations: int = 100,
    index_rate: float | None = None,
    fixing_overrides: dict[str | date, float] | None = None,
    use_forward_curve: bool = False,
    fixing_store: FixingStore | None = None,
    pik_election: Literal["contractual", "cash", "pik"] = "contractual",
    cmt_rate: float | None = None,
    index_ratio_override: float | None = None,
    nominal_yield_override: float | None = None,
    stock_price: float | None = None,
    equity_vol: float | None = None,
    credit_spread_bps: float | None = None,
    div_yield: float | None = None,
    fx_spot: float | None = None,
    fx_depreciation_pct: float | None = None,
    psa_speed: float | None = None,
    cpr_pct: float | None = None,
    pool_factor: float | None = None,
    include_krd: bool = False,
) -> dict[str, Any]:
    """Solve YTM (Fixed/ZeroCoupon/F2F/PIK), Yield-to-Perp/Call (Perpetual), or DM (Floating) from a market quote."""
    ql_settle = to_ql_date(settle_date)
    settle_py = parse_iso_date(ql_settle.ISO())

    in_floating_period = (
        parsed.is_fixed_to_floating and parsed.flip_date is not None and settle_py >= parsed.flip_date
    )
    if parsed.leg_type == "Floating" or in_floating_period:
        res_fl = _analyze_floating_from_price(
            parsed,
            settle_date=settle_date,
            quote_price=quote_price,
            price_type=price_type,
            face_basis=face_basis,
            guess=guess,
            accuracy=accuracy,
            max_iterations=max_iterations,
            index_rate=index_rate,
            fixing_overrides=fixing_overrides,
            use_forward_curve=use_forward_curve,
            fixing_store=fixing_store,
        )
        if parsed.is_fixed_to_floating:
            res_fl["leg_type"] = "FixedToFloating"
            res_fl["is_fixed_to_floating"] = True
            res_fl["flip_date"] = parsed.flip_date.isoformat() if parsed.flip_date else None
            res_fl["in_floating_period"] = True
        return res_fl

    if parsed.is_perpetual:
        return _analyze_perpetual_from_price(
            parsed,
            settle_date=settle_date,
            quote_price=quote_price,
            price_type=price_type,
            face_basis=face_basis,
            guess=guess,
            accuracy=accuracy,
            max_iterations=max_iterations,
            cmt_rate=cmt_rate,
            fixing_store=fixing_store,
        )

    f2f_ctx: dict[str, Any] | None = None
    if parsed.is_fixed_to_floating and parsed.floating is not None:
        f2f_ctx = _prepare_floating_bond(
            parsed,
            ql_settle,
            index_rate=index_rate,
            fixing_overrides=fixing_overrides,
            use_forward_curve=use_forward_curve,
            store=fixing_store,
        )
    else:
        ORE.Settings.instance().evaluationDate = ql_settle

    eff_parsed = _build_pik_election_bond(parsed, settle_py, pik_election)
    bond = eff_parsed.bond
    dc = eff_parsed.day_counter
    p_type = price_type or eff_parsed.price_type

    notional = bond.notional(ql_settle)
    factor = notional / parsed.initial_notional
    accrued_curr = bond.accruedAmount(ql_settle)
    accrued_orig = ORE.CashFlows.accruedAmount(bond.cashflows(), False, ql_settle)
    accrued_days = ORE.BondFunctions.accruedDays(bond, ql_settle)

    # Normalize quote into both current-face and original-face Clean/Dirty prices
    price_curr = quote_price if face_basis == "CurrentFace" else quote_price / factor
    if p_type == "Clean":
        clean_curr = price_curr
        dirty_curr = clean_curr + accrued_curr
        ql_price_enum = ORE.BondPrice.Clean
    else:
        dirty_curr = price_curr
        clean_curr = dirty_curr - accrued_curr
        ql_price_enum = ORE.BondPrice.Dirty

    clean_orig = clean_curr * factor
    dirty_orig = dirty_curr * factor

    # 1. QuantLib BondFunctions::yield (native Brent/NewtonSafe 1D solver with initial guess)
    ytm_bf = ORE.BondFunctions.bondYield(
        bond,
        ORE.BondPrice(price_curr, ql_price_enum),
        dc,
        parsed.compounding,
        parsed.frequency,
        ql_settle,
        accuracy,
        max_iterations,
        guess,
    )

    # 2. QuantLib CashFlows::yield (raw leg solver with dirty NPV matching leg notional scale)
    ytm_cf = ORE.CashFlows.yieldRate(
        bond.cashflows(),
        dirty_orig * (parsed.initial_notional / 100.0),
        dc,
        parsed.compounding,
        parsed.frequency,
        False,
        ql_settle,
        ql_settle,
        accuracy,
        max_iterations,
        guess,
    )

    # 3. Effective Annual / ICMA Yield (annual compounding, closer to XIRR / TIR)
    ytm_annual = ORE.BondFunctions.bondYield(
        bond,
        ORE.BondPrice(price_curr, ql_price_enum),
        dc,
        ORE.Compounded,
        ORE.Annual,
        ql_settle,
        accuracy,
        max_iterations,
        guess,
    )

    ir = ORE.InterestRate(ytm_bf, dc, parsed.compounding, parsed.frequency)
    mac_dur = ORE.BondFunctions.duration(bond, ir, ORE.Duration.Macaulay, ql_settle)
    mod_dur = ORE.BondFunctions.duration(bond, ir, ORE.Duration.Modified, ql_settle)
    convexity = ORE.BondFunctions.convexity(bond, ir, ql_settle)
    dv01_curr = -ORE.BondFunctions.basisPointValue(bond, ir, ql_settle)

    # Weighted Average Life (WAL) in years across positive principal redemptions (excludes negative PIK capitalizations)
    wal_num = 0.0
    wal_den = 0.0
    for cf in bond.redemptions():
        amt = float(cf.amount())
        if cf.date() > ql_settle and amt > 0.0:
            t_yrs = dc.yearFraction(ql_settle, cf.date())
            wal_num += t_yrs * amt
            wal_den += amt
    wal = wal_num / wal_den if wal_den > 0 else 0.0

    # Round-trip check: re-price bond at solved YTM
    repriced_clean = ORE.BondFunctions.cleanPrice(bond, ir, ql_settle)

    # Deterministic YTC / YTP / YTW + workout duration
    opt_info = compute_option_analytics(
        eff_parsed,
        ql_settle=ql_settle,
        dirty_orig=dirty_orig,
        factor=factor,
        ytm_street_dec=float(ytm_bf),
        ytm_icma_dec=float(ytm_annual),
        mod_dur_mat=float(mod_dur),
        mac_dur_mat=float(mac_dur),
        convexity_mat=float(convexity),
        dv01_mat=float(dv01_curr),
        compute_risk=True,
        accuracy=accuracy,
        max_iterations=max_iterations,
        guess=float(ytm_bf),
        include_table=True,
    )

    out_fixed: dict[str, Any] = {
        "isin": parsed.isin,
        "issuer_id": parsed.issuer_id,
        "leg_type": parsed.leg_type,
        "is_perpetual": False,
        "is_zero_coupon": parsed.is_zero_coupon,
        "is_fixed_to_floating": parsed.is_fixed_to_floating,
        "flip_date": parsed.flip_date.isoformat() if parsed.flip_date else None,
        "in_floating_period": False if parsed.is_fixed_to_floating else None,
        "is_pik": parsed.is_pik,
        "is_pik_toggle": parsed.is_pik_toggle,
        "pik_election": pik_election if parsed.is_pik else None,
        "pik_cash_rate_pct": round(parsed.pik_cash_rate * 100.0, 4) if parsed.pik_cash_rate is not None else None,
        "pik_rate_pct": round(parsed.pik_rate * 100.0, 4) if parsed.pik_rate is not None else None,
        "pik_stepup_bps": parsed.pik_stepup_bps,
        "final_accreted_factor": _final_accreted_factor(eff_parsed) if parsed.is_pik else None,
        "validation_status": parsed.validation.status,
        "validation_warnings": parsed.validation.warnings,
        "day_counter": parsed.day_counter_name,
        "settle_date": ql_settle.ISO(),
        "quote_price": quote_price,
        "price_type": p_type,
        "face_basis": face_basis,
        "initial_guess_pct": round(guess * 100.0, 4),
        "principal_factor": round(factor, 6),
        "clean_price_curr": round(clean_curr, 6),
        "dirty_price_curr": round(dirty_curr, 6),
        "accrued_curr": round(accrued_curr, 6),
        "clean_price_orig": round(clean_orig, 6),
        "dirty_price_orig": round(dirty_orig, 6),
        "accrued_orig": round(accrued_orig, 6),
        "accrued_days": accrued_days,
        "ytm_street_bond_functions_pct": round(ytm_bf * 100.0, 6),
        "ytm_street_cashflows_pct": round(ytm_cf * 100.0, 6),
        "ytm_annual_icma_pct": round(ytm_annual * 100.0, 6),
        "solver_diff": abs(ytm_bf - ytm_cf),
        "repriced_clean_check": round(repriced_clean, 6),
        "macaulay_duration": round(mac_dur, 4),
        "modified_duration": round(mod_dur, 4),
        "spread_duration": round(mod_dur, 4),
        "rate_duration": round(mod_dur, 4),
        "convexity": round(convexity, 4),
        "cs01_per_100_curr": round(dv01_curr, 6),
        "dv01_per_100_curr": round(dv01_curr, 6),
        "wal_years": round(wal, 4),
        **opt_info,
    }
    if parsed.is_zero_coupon and parsed.maturity_date is not None:
        out_fixed.update(_compute_discount_metrics(clean_curr, settle_py, parsed.maturity_date))
    if parsed.is_fixed_to_floating and parsed.floating is not None and f2f_ctx is not None:
        out_fixed.update(
            {
                "index_name": parsed.floating.index_name,
                "index_rate_pct": f2f_ctx["index_rate_pct"],
                "index_rate_date": f2f_ctx["index_rate_date"],
                "fixing_source": f2f_ctx["fixing_source"],
                "quoted_margin_bps": parsed.quoted_margin_bps,
            }
        )
    if parsed.is_cmt_reset:
        cur_cpn_val: float | None = None
        for cf in bond.cashflows():
            c = ORE.as_coupon(cf)
            if c is not None and c.date() >= ql_settle:
                cur_cpn_val = round(float(c.rate()) * 100.0, 4)
                break
        out_fixed.update(
            _compute_cmt_reset_analytics(
                parsed,
                ql_settle=ql_settle,
                dirty_curr=dirty_curr,
                clean_curr=clean_curr,
                current_coupon_pct=cur_cpn_val,
                ytc_icma_pct=opt_info.get("ytc_icma_pct"),
                cmt_rate_override=cmt_rate,
                fixing_store=fixing_store,
            )
        )
    else:
        out_fixed["is_cmt_reset"] = False

    if parsed.is_inflation_linked:
        cpi_res = _compute_cpi_analytics(
            parsed,
            ql_settle=ql_settle,
            clean_real=clean_curr,
            accrued_real=accrued_curr,
            real_yield_street_pct=ytm_bf * 100.0,
            real_yield_icma_pct=ytm_annual * 100.0,
            real_dv01_curr=float(dv01_curr),
            fixing_store=fixing_store,
            index_ratio_override=index_ratio_override,
            nominal_yield_override=nominal_yield_override,
        )
        out_fixed.update(cpi_res)
        # Expose inflation-adjusted settlement cash in accrued/dirty fields while keeping clean_price_curr in real quote terms
        out_fixed["accrued_curr"] = cpi_res["infl_adj_accrued"]
        out_fixed["accrued_orig"] = cpi_res["infl_adj_accrued"]
        out_fixed["dirty_price_curr"] = cpi_res["infl_adj_dirty"]
        out_fixed["dirty_price_orig"] = cpi_res["infl_adj_dirty"]
    else:
        out_fixed["is_inflation_linked"] = False

    if parsed.is_convertible:
        out_fixed.update(
            _compute_convertible_analytics(
                parsed,
                ql_settle=ql_settle,
                clean_mkt=clean_curr,
                accrued_curr=accrued_curr,
                fixing_store=fixing_store,
                stock_price_override=stock_price,
                equity_vol_override=equity_vol,
                credit_spread_bps_override=credit_spread_bps,
                div_yield_override=div_yield,
                solve_implied_vol=True,
            )
        )
    else:
        out_fixed["is_convertible"] = False

    if parsed.is_fx_linked:
        out_fixed.update(
            _compute_fx_linked_analytics(
                parsed,
                ql_settle=ql_settle,
                dirty_local=dirty_curr,
                clean_local=clean_curr,
                local_ytm_icma_pct=ytm_annual * 100.0,
                fixing_store=fixing_store,
                fx_spot_override=fx_spot,
                fx_depreciation_pct_override=fx_depreciation_pct,
            )
        )
    else:
        out_fixed["is_fx_linked"] = False

    if parsed.is_pass_through:
        out_fixed.update(
            _compute_pass_through_analytics(
                parsed,
                ql_settle=ql_settle,
                clean_curr=clean_curr,
                accrued_curr=accrued_curr,
                fixing_store=fixing_store,
                psa_speed_override=psa_speed,
                cpr_pct_override=cpr_pct,
                pool_factor_override=pool_factor,
            )
        )
    else:
        out_fixed["is_pass_through"] = False

    # Phase 6.1: Credit Spreads (G-Spread, T-Spread, Z-Spread, Spread-to-Worst) & optional KRD
    wo_type = str(out_fixed.get("workout_type") or "Maturity")
    wo_date = out_fixed.get("workout_date")
    wo_px = float(out_fixed.get("workout_price") or 100.0)
    ytw_st_dec = (
        float(out_fixed["ytw_street_pct"]) / 100.0
        if out_fixed.get("ytw_street_pct") is not None
        else ytm_bf
    )
    spreads = compute_credit_spreads(
        parsed,
        ql_settle=ql_settle,
        clean_curr=clean_curr,
        dirty_orig=dirty_curr * factor,
        ytm_street_dec=ytm_bf,
        wal_years=out_fixed.get("wal_years"),
        fixing_store=fixing_store,
        as_of=settle_py if settle_py < date.today() else None,
        workout_type=wo_type,
        workout_date_iso=wo_date,
        workout_price=wo_px,
        ytw_street_dec=ytw_st_dec,
        compute_z_spread=True,
        bond_override=bond,
    )
    out_fixed.update(spreads)
    if include_krd:
        krd_info = compute_key_rate_durations(
            parsed,
            ql_settle=ql_settle,
            dirty_orig=dirty_curr * factor,
            z_spread_cont_dec=spreads.get("z_spread_cont_dec"),
            fixing_store=fixing_store,
            as_of=settle_py if settle_py < date.today() else None,
            bond_override=bond,
        )
        out_fixed["krds"] = krd_info["krds"]
        out_fixed["krd_sum"] = krd_info["krd_sum"]
        out_fixed["eff_dur_zero"] = krd_info["eff_dur_zero"]

    return out_fixed


def compute_daily_static(
    parsed: ParsedBond,
    settle_date: date | str,
    fixing_store: FixingStore | None = None,
) -> dict[str, Any]:
    """Compute price-independent bond metrics ONCE per (isin, settle_date).

    Returns principal_factor, accrued_curr, accrued_orig, accrued_days,
    wal_years, current_coupon_pct, and (for FRNs) index metadata.
    """
    ql_settle = to_ql_date(settle_date)
    flt_meta: dict[str, Any] = {
        "leg_type": parsed.leg_type,
        "index_name": None,
        "index_rate_pct": None,
        "index_rate_date": None,
        "fixing_source": None,
        "quoted_margin_bps": None,
        "next_reset_date": None,
    }
    if (parsed.leg_type in {"Floating", "FixedToFloating"}) and parsed.floating is not None:
        ctx = _prepare_floating_bond(parsed, ql_settle, store=fixing_store)
        flt_meta.update(
            {
                "index_name": parsed.floating.index_name,
                "index_rate_pct": ctx["index_rate_pct"],
                "index_rate_date": ctx["index_rate_date"],
                "fixing_source": ctx["fixing_source"],
                "quoted_margin_bps": round(
                    _lookup_step(
                        parsed.floating.spread_steps,
                        max(parse_iso_date(ql_settle.ISO()), parsed.floating.schedule_dates[0]),
                    )
                    * 10000.0,
                    4,
                ),
                "next_reset_date": _frn_next_reset_date(parsed, ql_settle),
            }
        )
    else:
        ORE.Settings.instance().evaluationDate = ql_settle

    bond = parsed.bond
    dc = parsed.day_counter

    notional = float(bond.notional(ql_settle))
    factor = notional / parsed.initial_notional if parsed.initial_notional > 0 else 0.0
    if factor > 0.0:
        accrued_curr = float(bond.accruedAmount(ql_settle))
        accrued_orig = float(ORE.CashFlows.accruedAmount(bond.cashflows(), False, ql_settle))
        accrued_days = int(ORE.BondFunctions.accruedDays(bond, ql_settle))
    else:
        accrued_curr = 0.0
        accrued_orig = 0.0
        accrued_days = 0

    wal: float | None = None
    if not parsed.is_perpetual:
        wal_num = 0.0
        wal_den = 0.0
        for cf in bond.redemptions():
            amt = float(cf.amount())
            if cf.date() > ql_settle and amt > 0.0:
                t_yrs = dc.yearFraction(ql_settle, cf.date())
                wal_num += t_yrs * amt
                wal_den += amt
        wal = round(wal_num / wal_den if wal_den > 0 else 0.0, 4)

    current_coupon_pct: float | None = 0.0 if parsed.is_zero_coupon else None
    if not parsed.is_zero_coupon:
        last_coupon = None
        for cf in bond.cashflows():
            c = ORE.as_coupon(cf)
            if c is not None:
                last_coupon = c
                if c.date() >= ql_settle:
                    current_coupon_pct = round(float(c.rate()) * 100.0, 4)
                    break
        if current_coupon_pct is None and last_coupon is not None:
            current_coupon_pct = round(float(last_coupon.rate()) * 100.0, 4)

    settle_py = parse_iso_date(ql_settle.ISO())
    days_to_mat = (
        (parsed.maturity_date - settle_py).days
        if (parsed.maturity_date is not None and not parsed.is_perpetual)
        else None
    )
    next_call = next((ev for ev in parsed.call_schedule if ev.exercise_date > settle_py), None)
    if next_call is None and parsed.call_schedule:
        active_call = [ev for ev in parsed.call_schedule if ev.exercise_date <= settle_py]
        if active_call and active_call[-1].style == "American":
            next_call = active_call[-1]
    next_put = next((ev for ev in parsed.put_schedule if ev.exercise_date > settle_py), None)

    cmt_static: dict[str, Any] = {
        "is_cmt_reset": False,
        "cmt_index_name": None,
        "cmt_rate_pct": None,
        "first_reset_date": None,
        "reset_spread_bps": None,
        "reset_coupon_pct": None,
        "reset_coupon_delta_bps": None,
    }
    if parsed.is_cmt_reset and parsed.cmt_reset is not None:
        spec_r = parsed.cmt_reset
        fix_s = fixing_store or get_default_fixing_store()
        latest_cmt = fix_s.get_latest(spec_r.index_name, as_of=ql_settle.ISO())
        cmt_r = float(latest_cmt["rate"])
        r_cpn = round(max(0.0, cmt_r + spec_r.spread_bps / 10000.0) * 100.0, 4)
        cmt_static.update(
            {
                "is_cmt_reset": True,
                "cmt_index_name": spec_r.index_name,
                "cmt_rate_pct": round(cmt_r * 100.0, 4),
                "first_reset_date": spec_r.first_reset_date.isoformat(),
                "reset_spread_bps": round(spec_r.spread_bps, 2),
                "reset_coupon_pct": r_cpn,
                "reset_coupon_delta_bps": round((r_cpn - current_coupon_pct) * 100.0, 1)
                if current_coupon_pct is not None
                else None,
            }
        )

    cpi_static: dict[str, Any] = {
        "is_inflation_linked": False,
        "cpi_index_name": None,
        "base_cpi": None,
        "ref_cpi": None,
        "index_ratio": None,
        "cpi_source": None,
        "accrued_real": None,
        "nominal_ref_yield_pct": None,
    }
    if parsed.is_inflation_linked and parsed.cpi is not None:
        spec_c = parsed.cpi
        fix_s = fixing_store or get_default_fixing_store()
        cpi_meta = fix_s.compute_ref_cpi(
            spec_c.index_name,
            settle_py,
            lag_months=spec_c.lag_months,
            interpolation=spec_c.interpolation,
        )
        ref_cpi_s = float(cpi_meta["ref_cpi"])
        idx_ratio_s = round(ref_cpi_s / spec_c.base_cpi, 5)
        accrued_real_s = accrued_curr
        accrued_curr = accrued_real_s * idx_ratio_s
        accrued_orig = accrued_real_s * idx_ratio_s
        yrs_m = (
            float(dc.yearFraction(ql_settle, to_ql_date(parsed.maturity_date)))
            if parsed.maturity_date is not None
            else 5.0
        )
        nom_s = fix_s.interpolate_nominal_yield(parsed.currency, yrs_m, as_of=ql_settle.ISO())
        cpi_static.update(
            {
                "is_inflation_linked": True,
                "cpi_index_name": spec_c.index_name,
                "base_cpi": round(spec_c.base_cpi, 5),
                "ref_cpi": round(ref_cpi_s, 5),
                "index_ratio": idx_ratio_s,
                "cpi_source": str(cpi_meta["source"]),
                "accrued_real": round(accrued_real_s, 6),
                "nominal_ref_yield_pct": round(float(nom_s["rate_pct"]), 4)
                if nom_s.get("rate_pct") is not None
                else None,
            }
        )

    cb_static: dict[str, Any] = {
        "is_convertible": False,
        "underlying_symbol": None,
        "underlying_exchange": None,
        "underlying_currency": None,
        "stock_price": None,
        "conversion_ratio_per_100": None,
        "conversion_ratio_per_1000": None,
        "conversion_price": None,
        "parity": None,
        "bond_floor": None,
        "soft_call_date": None,
        "soft_call_trigger_px": None,
    }
    if parsed.is_convertible and parsed.convertible is not None:
        spec_cb = parsed.convertible
        fix_s = fixing_store or get_default_fixing_store()
        eq_s = fix_s.get_equity_quote(spec_cb.underlying_symbol)
        spot_s = float(eq_s["price"])
        cs_dec_s = max(0.0, float(eq_s["credit_spread_bps"]) / 10000.0)
        t_mat_s = (
            max(1e-4, float(dc.yearFraction(ql_settle, to_ql_date(parsed.maturity_date))))
            if parsed.maturity_date is not None
            else 5.0
        )
        rf_s_info = fix_s.interpolate_nominal_yield(parsed.currency, t_mat_s, as_of=ql_settle.ISO())
        rf_s = float(rf_s_info["rate"]) if rf_s_info.get("rate") is not None else 0.0425
        ir_fl_s = ORE.InterestRate(rf_s + cs_dec_s, dc, parsed.compounding, parsed.frequency)
        bf_s = float(ORE.BondFunctions.cleanPrice(bond, ir_fl_s, ql_settle))
        sc_px = (
            round(spec_cb.conversion_price * spec_cb.soft_call_trigger_ratio, 4)
            if spec_cb.soft_call_trigger_ratio is not None
            else None
        )
        cb_static.update(
            {
                "is_convertible": True,
                "underlying_symbol": spec_cb.underlying_symbol,
                "underlying_exchange": spec_cb.underlying_exchange,
                "underlying_currency": spec_cb.underlying_currency,
                "stock_price": round(spot_s, 4),
                "conversion_ratio_per_100": round(spec_cb.conversion_ratio_per_100, 6),
                "conversion_ratio_per_1000": round(spec_cb.conversion_ratio_per_100 * 10.0, 4),
                "conversion_price": round(spec_cb.conversion_price, 4),
                "parity": round(spec_cb.conversion_ratio_per_100 * spot_s, 4),
                "bond_floor": round(bf_s, 4),
                "soft_call_date": spec_cb.soft_call_date.isoformat() if spec_cb.soft_call_date else None,
                "soft_call_trigger_px": sc_px,
            }
        )

    fx_static: dict[str, Any] = {
        "is_fx_linked": False,
        "fx_index": None,
        "fx_pair": None,
        "settlement_currency": None,
        "fx_spot": None,
        "fx_source": None,
    }
    if parsed.is_fx_linked and parsed.fx_linked is not None:
        spec_fx = parsed.fx_linked
        fix_s = fixing_store or get_default_fixing_store()
        fx_i = fix_s.get_latest_fx(spec_fx.fx_pair, as_of=ql_settle.ISO())
        fx_static.update(
            {
                "is_fx_linked": True,
                "fx_index": spec_fx.fx_index,
                "fx_pair": spec_fx.fx_pair,
                "settlement_currency": spec_fx.settlement_currency,
                "fx_spot": round(float(fx_i["rate"]), 5),
                "fx_source": str(fx_i["source"]),
            }
        )

    pt_static: dict[str, Any] = {
        "is_pass_through": False,
        "pass_through_kind": None,
        "pool_factor": None,
        "psa_speed": None,
        "cpr_pct": None,
        "wac_pct": None,
        "wam_months": None,
        "delay_days": None,
    }
    if parsed.is_pass_through and parsed.pass_through is not None:
        spec_pt = parsed.pass_through
        fix_s = fixing_store or get_default_fixing_store()
        pf_s = fix_s.get_latest_pool_factor(parsed.isin, as_of=settle_py)
        eff_pf = float(pf_s["factor"]) if pf_s is not None else spec_pt.default_pool_factor
        factor = eff_pf
        accrued_orig = accrued_curr * eff_pf
        wam_s = max(1, (parsed.maturity_date.year - settle_py.year) * 12 + (parsed.maturity_date.month - settle_py.month)) if parsed.maturity_date else 0
        pt_static.update(
            {
                "is_pass_through": True,
                "pass_through_kind": spec_pt.kind,
                "pool_factor": round(eff_pf, 6),
                "psa_speed": pf_s.get("psa_speed") if (pf_s and pf_s.get("psa_speed") is not None) else spec_pt.default_psa,
                "cpr_pct": pf_s.get("cpr_pct") if (pf_s and pf_s.get("cpr_pct") is not None) else spec_pt.default_cpr_pct,
                "wac_pct": round((pf_s["wac_pct"] if (pf_s and pf_s.get("wac_pct") is not None) else spec_pt.wac * 100.0), 3),
                "wam_months": int(pf_s["wam_months"]) if (pf_s and pf_s.get("wam_months") is not None) else wam_s,
                "delay_days": spec_pt.delay_days,
            }
        )

    return {
        "settle_date": ql_settle.ISO(),
        "principal_factor": round(factor, 6),
        "accrued_curr": round(accrued_curr, 6),
        "accrued_orig": round(accrued_orig, 6),
        "accrued_days": accrued_days,
        "wal_years": wal,
        "days_to_maturity": days_to_mat,
        "current_coupon_pct": current_coupon_pct,
        "is_perpetual": parsed.is_perpetual,
        "is_zero_coupon": parsed.is_zero_coupon,
        "is_fixed_to_floating": parsed.is_fixed_to_floating,
        "flip_date": parsed.flip_date.isoformat() if parsed.flip_date else None,
        "is_pik": parsed.is_pik,
        "is_pik_toggle": parsed.is_pik_toggle,
        "pik_cash_rate_pct": round(parsed.pik_cash_rate * 100.0, 4) if parsed.pik_cash_rate is not None else None,
        "pik_rate_pct": round(parsed.pik_rate * 100.0, 4) if parsed.pik_rate is not None else None,
        "pik_stepup_bps": parsed.pik_stepup_bps,
        "final_accreted_factor": _final_accreted_factor(parsed) if parsed.is_pik else None,
        "is_callable": parsed.is_callable,
        "is_puttable": parsed.is_puttable,
        "next_call_date": next_call.exercise_date.isoformat() if next_call else None,
        "next_call_price": round(next_call.price_pct, 4) if next_call else None,
        "next_put_date": next_put.exercise_date.isoformat() if next_put else None,
        "next_put_price": round(next_put.price_pct, 4) if next_put else None,
        **flt_meta,
        **cmt_static,
        **cpi_static,
        **cb_static,
        **fx_static,
        **pt_static,
    }


def solve_price_fast(
    parsed: ParsedBond,
    settle_date: date | str,
    quote_price: float,
    static: dict[str, Any] | None = None,
    compute_risk: bool = False,
    price_type: Literal["Clean", "Dirty"] | None = None,
    face_basis: Literal["CurrentFace", "OriginalFace"] = "CurrentFace",
    guess: float = 0.10,
    accuracy: float = 1e-8,
    max_iterations: int = 100,
    index_rate: float | None = None,
    use_forward_curve: bool = False,
    fixing_store: FixingStore | None = None,
) -> dict[str, float]:
    """Lean single-solver production hot path (zero duplicate root-finders).

    - Fixed bonds: ONE warm-started ORE.BondFunctions.bondYield() call + algebraic ICMA conversion.
    - Floating bonds: ONE Brent Discount Margin (DM) solve + optional dual-duration risk.
    """
    ql_settle = to_ql_date(settle_date)
    settle_py_fast = parse_iso_date(ql_settle.ISO())

    if parsed.leg_type == "Floating" or (
        parsed.is_fixed_to_floating and parsed.flip_date is not None and settle_py_fast >= parsed.flip_date
    ):
        res = _analyze_floating_from_price(
            parsed,
            settle_date=ql_settle.ISO(),
            quote_price=quote_price,
            price_type=price_type,
            face_basis=face_basis,
            guess=guess,
            accuracy=accuracy,
            max_iterations=max_iterations,
            index_rate=index_rate,
            use_forward_curve=use_forward_curve,
            fixing_store=fixing_store,
        )
        out_f: dict[str, Any] = {
            "ytm_street_dec": res["ytm_street_bond_functions_pct"] / 100.0,
            "ytm_street_pct": round(float(res["ytm_street_bond_functions_pct"]), 4),
            "ytm_icma_pct": round(float(res["ytm_annual_icma_pct"]), 4),
            "ytw_street_pct": round(float(res["ytw_street_pct"]), 4),
            "ytw_icma_pct": round(float(res["ytw_icma_pct"]), 4),
            "workout_type": res["workout_type"],
            "workout_date": res["workout_date"],
            "workout_price": res["workout_price"],
            "dm_bps": round(float(res["discount_margin_bps"]), 2),
            "simple_margin_bps": round(float(res["simple_margin_bps"]), 2),
            "clean_curr": float(res["clean_price_curr"]),
            "dirty_curr": float(res["dirty_price_curr"]),
            "clean_orig": float(res["clean_price_orig"]),
            "dirty_orig": float(res["dirty_price_orig"]),
        }
        if res.get("ytc_icma_pct") is not None:
            out_f["ytc_street_pct"] = round(float(res["ytc_street_pct"]), 4)
            out_f["ytc_icma_pct"] = round(float(res["ytc_icma_pct"]), 4)
        if res.get("ytp_icma_pct") is not None:
            out_f["ytp_street_pct"] = round(float(res["ytp_street_pct"]), 4)
            out_f["ytp_icma_pct"] = round(float(res["ytp_icma_pct"]), 4)
        if compute_risk:
            out_f["mac_dur"] = float(res["macaulay_duration"])
            out_f["mod_dur"] = float(res["modified_duration"])
            out_f["mod_dur_worst"] = float(res.get("mod_dur_worst", res["modified_duration"]))
            out_f["spread_dur"] = float(res["spread_duration"])
            out_f["rate_dur"] = float(res["rate_duration"])
            out_f["convexity"] = float(res["convexity"])
            out_f["cs01"] = float(res["cs01_per_100_curr"])
            out_f["dv01"] = float(res["dv01_per_100_curr"])
            out_f["dv01_worst"] = float(res.get("dv01_worst", res["cs01_per_100_curr"]))
        return out_f

    if parsed.is_perpetual:
        res_p = _analyze_perpetual_from_price(
            parsed,
            settle_date=ql_settle.ISO(),
            quote_price=quote_price,
            price_type=price_type,
            face_basis=face_basis,
            guess=guess,
            accuracy=accuracy,
            max_iterations=max_iterations,
        )
        out_p: dict[str, Any] = {
            "ytm_street_dec": res_p["ytm_street_bond_functions_pct"] / 100.0,
            "ytm_street_pct": round(float(res_p["ytm_street_bond_functions_pct"]), 4),
            "ytm_icma_pct": round(float(res_p["ytm_annual_icma_pct"]), 4),
            "ytw_street_pct": round(float(res_p["ytw_street_pct"]), 4),
            "ytw_icma_pct": round(float(res_p["ytw_icma_pct"]), 4),
            "workout_type": res_p["workout_type"],
            "workout_date": res_p["workout_date"],
            "workout_price": res_p["workout_price"],
            "current_yield_pct": round(float(res_p["current_yield_pct"]), 4) if res_p.get("current_yield_pct") is not None else None,
            "clean_curr": float(res_p["clean_price_curr"]),
            "dirty_curr": float(res_p["dirty_price_curr"]),
            "clean_orig": float(res_p["clean_price_orig"]),
            "dirty_orig": float(res_p["dirty_price_orig"]),
        }
        if res_p.get("ytc_icma_pct") is not None:
            out_p["ytc_street_pct"] = round(float(res_p["ytc_street_pct"]), 4)
            out_p["ytc_icma_pct"] = round(float(res_p["ytc_icma_pct"]), 4)
        if res_p.get("ytp_icma_pct") is not None:
            out_p["ytp_street_pct"] = round(float(res_p["ytp_street_pct"]), 4)
            out_p["ytp_icma_pct"] = round(float(res_p["ytp_icma_pct"]), 4)
        if res_p.get("extension_yield_icma_pct") is not None:
            out_p["extension_yield_street_pct"] = round(float(res_p["extension_yield_street_pct"]), 4)
            out_p["extension_yield_icma_pct"] = round(float(res_p["extension_yield_icma_pct"]), 4)
            out_p["extension_pickup_bps"] = res_p.get("extension_pickup_bps")
            out_p["reset_coupon_pct"] = res_p.get("reset_coupon_pct")
            out_p["call_economics"] = res_p.get("call_economics")
        if compute_risk:
            out_p["mac_dur"] = float(res_p["macaulay_duration"])
            out_p["mod_dur"] = float(res_p["modified_duration"])
            out_p["mod_dur_worst"] = float(res_p.get("mod_dur_worst", res_p["modified_duration"]))
            if res_p.get("mod_dur_extension") is not None:
                out_p["mod_dur_extension"] = float(res_p["mod_dur_extension"])
            out_p["spread_dur"] = float(res_p["spread_duration"])
            out_p["rate_dur"] = float(res_p["rate_duration"])
            out_p["convexity"] = float(res_p["convexity"])
            out_p["cs01"] = float(res_p["cs01_per_100_curr"])
            out_p["dv01"] = float(res_p["dv01_per_100_curr"])
            out_p["dv01_worst"] = float(res_p.get("dv01_worst", res_p["dv01_per_100_curr"]))
        return out_p

    if parsed.is_fixed_to_floating and parsed.floating is not None:
        _prepare_floating_bond(
            parsed,
            ql_settle,
            index_rate=index_rate,
            use_forward_curve=use_forward_curve,
            store=fixing_store,
        )
    else:
        ORE.Settings.instance().evaluationDate = ql_settle

    bond = parsed.bond
    dc = parsed.day_counter
    p_type = price_type or parsed.price_type

    if static is not None and static.get("settle_date") == ql_settle.ISO():
        factor = float(static["principal_factor"])
        accrued_curr = (
            float(static["accrued_real"])
            if (parsed.is_inflation_linked and static.get("accrued_real") is not None)
            else float(static["accrued_curr"])
        )
    else:
        notional = float(bond.notional(ql_settle))
        factor = notional / parsed.initial_notional if parsed.initial_notional > 0 else 0.0
        accrued_curr = float(bond.accruedAmount(ql_settle)) if factor > 0 else 0.0

    if factor <= 0.0:
        raise ValueError(f"Bond {parsed.isin} has matured on or before {ql_settle.ISO()}.")

    price_curr = quote_price if face_basis == "CurrentFace" else quote_price / factor
    if p_type == "Clean":
        clean_curr = price_curr
        dirty_curr = clean_curr + accrued_curr
        ql_price_enum = ORE.BondPrice.Clean
    else:
        dirty_curr = price_curr
        clean_curr = dirty_curr - accrued_curr
        ql_price_enum = ORE.BondPrice.Dirty

    ytm_st = float(
        ORE.BondFunctions.bondYield(
            bond,
            ORE.BondPrice(price_curr, ql_price_enum),
            dc,
            parsed.compounding,
            parsed.frequency,
            ql_settle,
            accuracy,
            max_iterations,
            guess,
        )
    )
    ir = ORE.InterestRate(ytm_st, dc, parsed.compounding, parsed.frequency)
    ytm_icma = float(ir.equivalentRate(ORE.Compounded, ORE.Annual, 1.0).rate())

    out: dict[str, Any] = {
        "ytm_street_dec": ytm_st,
        "ytm_street_pct": round(ytm_st * 100.0, 4),
        "ytm_icma_pct": round(ytm_icma * 100.0, 4),
        "ytw_street_pct": round(ytm_st * 100.0, 4),
        "ytw_icma_pct": round(ytm_icma * 100.0, 4),
        "workout_type": "Maturity",
        "workout_date": parsed.maturity_date.isoformat() if parsed.maturity_date else None,
        "workout_price": 100.0,
        "clean_curr": round(clean_curr, 6),
        "dirty_curr": round(dirty_curr, 6),
        "clean_orig": round(clean_curr * factor, 6),
        "dirty_orig": round(dirty_curr * factor, 6),
    }
    if parsed.is_zero_coupon and parsed.maturity_date is not None:
        dm_z = _compute_discount_metrics(clean_curr, parse_iso_date(ql_settle.ISO()), parsed.maturity_date)
        out["days_to_maturity"] = dm_z["days_to_maturity"]
        out["discount_rate_pct"] = round(float(dm_z["discount_rate_pct"]), 4)
        out["money_market_yield_pct"] = round(float(dm_z["money_market_yield_pct"]), 4)
        out["bey_pct"] = round(float(dm_z["bey_pct"]), 4)
    if parsed.is_cmt_reset:
        cur_cpn_s = static.get("current_coupon_pct") if static else None
        cmt_fast = _compute_cmt_reset_analytics(
            parsed,
            ql_settle=ql_settle,
            dirty_curr=dirty_curr,
            clean_curr=clean_curr,
            current_coupon_pct=cur_cpn_s,
            ytc_icma_pct=None,
            fixing_store=fixing_store,
        )
        out["extension_yield_street_pct"] = round(float(cmt_fast["extension_yield_street_pct"]), 4)
        out["extension_yield_icma_pct"] = round(float(cmt_fast["extension_yield_icma_pct"]), 4)
        out["reset_coupon_pct"] = cmt_fast.get("reset_coupon_pct")
        out["call_economics"] = cmt_fast.get("call_economics")
        if compute_risk:
            out["mod_dur_extension"] = float(cmt_fast["mod_dur_extension"])

    if parsed.is_inflation_linked:
        cpi_fast = _compute_cpi_analytics(
            parsed,
            ql_settle=ql_settle,
            clean_real=clean_curr,
            accrued_real=accrued_curr,
            real_yield_street_pct=ytm_st * 100.0,
            real_yield_icma_pct=ytm_icma * 100.0,
            fixing_store=fixing_store,
        )
        out["index_ratio"] = cpi_fast["index_ratio"]
        out["ref_cpi"] = cpi_fast["ref_cpi"]
        out["base_cpi"] = cpi_fast["base_cpi"]
        out["infl_adj_clean"] = cpi_fast["infl_adj_clean"]
        out["infl_adj_accrued"] = cpi_fast["infl_adj_accrued"]
        out["infl_adj_dirty"] = cpi_fast["infl_adj_dirty"]
        out["dirty_curr"] = cpi_fast["infl_adj_dirty"]
        out["dirty_orig"] = cpi_fast["infl_adj_dirty"]
        out["real_yield_street_pct"] = round(ytm_st * 100.0, 4)
        out["real_yield_icma_pct"] = round(ytm_icma * 100.0, 4)
        out["nominal_ref_yield_pct"] = cpi_fast["nominal_ref_yield_pct"]
        out["breakeven_infl_pct"] = cpi_fast["breakeven_infl_pct"]

    if parsed.is_convertible:
        cb_fast = _compute_convertible_analytics(
            parsed,
            ql_settle=ql_settle,
            clean_mkt=clean_curr,
            accrued_curr=accrued_curr,
            fixing_store=fixing_store,
            solve_implied_vol=compute_risk,
        )
        out["stock_price"] = cb_fast["stock_price"]
        out["parity"] = cb_fast["parity"]
        out["conv_premium_pct"] = cb_fast["conv_premium_pct"]
        out["bond_floor"] = cb_fast["bond_floor"]
        out["inv_premium_pct"] = cb_fast["inv_premium_pct"]
        out["cb_fair_value"] = cb_fast["cb_fair_value"]
        out["cb_delta"] = cb_fast["cb_delta"]
        out["cb_gamma"] = cb_fast["cb_gamma"]
        out["cb_vega"] = cb_fast["cb_vega"]
        out["cb_implied_vol_pct"] = cb_fast["cb_implied_vol_pct"]
        out["cb_profile"] = cb_fast["cb_profile"]
        out["soft_call_active"] = cb_fast["soft_call_active"]

    if parsed.is_fx_linked:
        fx_fast = _compute_fx_linked_analytics(
            parsed,
            ql_settle=ql_settle,
            dirty_local=dirty_curr,
            clean_local=clean_curr,
            local_ytm_icma_pct=ytm_icma * 100.0,
            fixing_store=fixing_store,
        )
        out["fx_pair"] = fx_fast["fx_pair"]
        out["fx_spot"] = fx_fast["fx_spot"]
        out["usd_yield_pct"] = fx_fast["usd_yield_pct"]
        out["fx_breakeven_dep_pct"] = fx_fast["fx_breakeven_dep_pct"]
        out["fx_breakeven_rate"] = fx_fast["fx_breakeven_rate"]
        out["settle_dirty_per_1k_local"] = fx_fast["settle_dirty_per_1k_local"]

    if parsed.is_pass_through:
        pt_fast = _compute_pass_through_analytics(
            parsed,
            ql_settle=ql_settle,
            clean_curr=clean_curr,
            accrued_curr=accrued_curr,
            fixing_store=fixing_store,
        )
        out["ytm_street_dec"] = pt_fast["ytm_street_bond_functions_pct"] / 100.0
        out["ytm_street_pct"] = round(float(pt_fast["ytm_street_bond_functions_pct"]), 4)
        out["ytm_icma_pct"] = round(float(pt_fast["ytm_annual_icma_pct"]), 4)
        out["ytw_street_pct"] = round(float(pt_fast["ytm_street_bond_functions_pct"]), 4)
        out["ytw_icma_pct"] = round(float(pt_fast["ytm_annual_icma_pct"]), 4)
        out["wal_years"] = pt_fast["wal_years"]
        out["pool_factor"] = pt_fast["pool_factor"]
        out["psa_speed"] = pt_fast["psa_speed"]
        out["cpr_pct"] = pt_fast["cpr_pct"]
        out["i_spread_bps"] = pt_fast["i_spread_bps"]
        out["prepay_model"] = pt_fast["prepay_model"]
        out["clean_orig"] = pt_fast["clean_price_orig"]
        out["dirty_orig"] = pt_fast["dirty_price_orig"]
        if compute_risk:
            out["mac_dur"] = pt_fast["macaulay_duration"]
            out["mod_dur"] = pt_fast["modified_duration"]
            out["mod_dur_worst"] = pt_fast["modified_duration"]
            out["spread_dur"] = pt_fast["modified_duration"]
            out["rate_dur"] = pt_fast["modified_duration"]
            out["convexity"] = pt_fast["convexity"]
            out["dv01"] = pt_fast["dv01_per_100_curr"]
            out["cs01"] = pt_fast["dv01_per_100_curr"]
            out["dv01_worst"] = pt_fast["dv01_per_100_curr"]
            return out

    mod_d: float | None = None
    mac_d: float | None = None
    cvx_v: float | None = None
    dv01_v: float | None = None
    if compute_risk:
        mod_d = float(ORE.BondFunctions.duration(bond, ir, ORE.Duration.Modified, ql_settle))
        mac_d = float(ORE.BondFunctions.duration(bond, ir, ORE.Duration.Macaulay, ql_settle))
        cvx_v = float(ORE.BondFunctions.convexity(bond, ir, ql_settle))
        dv01_v = float(-ORE.BondFunctions.basisPointValue(bond, ir, ql_settle))
        out["mac_dur"] = round(mac_d, 4)
        out["mod_dur"] = round(mod_d, 4)
        out["mod_dur_worst"] = round(mod_d, 4)
        out["spread_dur"] = round(mod_d, 4)
        out["rate_dur"] = round(mod_d, 4)
        out["convexity"] = round(cvx_v, 4)
        out["cs01"] = round(dv01_v, 6)
        out["dv01"] = round(dv01_v, 6)
        out["dv01_worst"] = round(dv01_v, 6)

    if parsed.call_schedule or parsed.put_schedule:
        opt = compute_option_analytics(
            parsed,
            ql_settle=ql_settle,
            dirty_orig=dirty_curr * factor,
            factor=factor,
            ytm_street_dec=ytm_st,
            ytm_icma_dec=ytm_icma,
            mod_dur_mat=mod_d,
            mac_dur_mat=mac_d,
            convexity_mat=cvx_v,
            dv01_mat=dv01_v,
            compute_risk=compute_risk,
            accuracy=accuracy,
            max_iterations=max_iterations,
            guess=ytm_st,
            include_table=False,
        )
        out["ytw_street_pct"] = round(float(opt["ytw_street_pct"]), 4)
        out["ytw_icma_pct"] = round(float(opt["ytw_icma_pct"]), 4)
        out["workout_type"] = opt["workout_type"]
        out["workout_date"] = opt["workout_date"]
        out["workout_price"] = opt["workout_price"]
        if opt.get("ytc_icma_pct") is not None:
            out["ytc_street_pct"] = round(float(opt["ytc_street_pct"]), 4)
            out["ytc_icma_pct"] = round(float(opt["ytc_icma_pct"]), 4)
        if opt.get("ytp_icma_pct") is not None:
            out["ytp_street_pct"] = round(float(opt["ytp_street_pct"]), 4)
            out["ytp_icma_pct"] = round(float(opt["ytp_icma_pct"]), 4)
        if compute_risk and opt.get("mod_dur_worst") is not None:
            out["mod_dur_worst"] = float(opt["mod_dur_worst"])
            out["dv01_worst"] = float(opt["dv01_worst"])

    # Phase 6.1: Fast G-Spread, T-Spread & Z-Spread on live/EOD hot path
    wal_fast = out.get("wal_years") if out.get("wal_years") is not None else (static.get("wal_years") if static else None)
    ytw_st_fast = (float(out["ytw_street_pct"]) / 100.0) if out.get("ytw_street_pct") is not None else ytm_st
    sprd_fast = compute_credit_spreads(
        parsed,
        ql_settle=ql_settle,
        clean_curr=clean_curr,
        dirty_orig=dirty_curr * factor,
        ytm_street_dec=ytm_st,
        wal_years=wal_fast,
        fixing_store=fixing_store,
        as_of=settle_py_fast if settle_py_fast < date.today() else None,
        workout_type=str(out.get("workout_type") or "Maturity"),
        workout_date_iso=out.get("workout_date"),
        workout_price=float(out.get("workout_price") or 100.0),
        ytw_street_dec=ytw_st_fast,
        compute_z_spread=True,
        bond_override=bond,
    )
    out["gov_bench_ytm_pct"] = sprd_fast["gov_bench_ytm_pct"]
    out["g_spread_bps"] = sprd_fast["g_spread_bps"]
    out["t_spread_bps"] = sprd_fast["t_spread_bps"]
    out["t_benchmark"] = sprd_fast["t_benchmark"]
    out["z_spread_bps"] = sprd_fast["z_spread_bps"]
    out["g_spread_worst_bps"] = sprd_fast["g_spread_worst_bps"]
    out["z_spread_worst_bps"] = sprd_fast["z_spread_worst_bps"]

    return out


# ---------------------------------------------------------------------------
# Phase 6.2 — Relative-Value Pair / Switch Analyzer (FIHG)
# ---------------------------------------------------------------------------
def compute_pair_switch(
    parsed_sell: ParsedBond,
    parsed_buy: ParsedBond,
    sell_price: float,
    buy_price: float,
    settle_sell: date | str,
    settle_buy: date | str,
    face_a: float = 100_000.0,
    sizing_mode: Literal["dv01_neutral", "cs01_neutral", "cash_neutral", "equal_face"] = "dv01_neutral",
    fixing_store: FixingStore | None = None,
) -> dict[str, Any]:
    """Compute exact switch economics (Sell Bond A -> Buy Bond B) with Original-Face amortizer-safe DV01/CS01 sizing."""
    if face_a <= 0:
        raise ValueError("face_a must be strictly positive.")

    res_a = analyze_from_price(
        parsed_sell,
        settle_date=settle_sell,
        quote_price=float(sell_price),
        price_type="Clean",
        face_basis="CurrentFace",
        fixing_store=fixing_store,
        include_krd=False,
    )
    res_b = analyze_from_price(
        parsed_buy,
        settle_date=settle_buy,
        quote_price=float(buy_price),
        price_type="Clean",
        face_basis="CurrentFace",
        fixing_store=fixing_store,
        include_krd=False,
    )

    def _leg_metrics(parsed: ParsedBond, res: dict[str, Any], settle_iso: str) -> dict[str, Any]:
        factor = float(res.get("principal_factor") or 1.0)
        clean_curr = float(res["clean_price_curr"])
        dirty_curr = float(res["dirty_price_curr"])
        accrued_curr = float(res["accrued_curr"])
        dirty_orig = float(res.get("dirty_price_orig") if res.get("dirty_price_orig") is not None else dirty_curr * factor)
        accrued_orig = float(res.get("accrued_orig") if res.get("accrued_orig") is not None else accrued_curr * factor)
        mod_dur_v = float(res.get("modified_duration") or 0.0)
        rate_dur_v = float(res.get("rate_duration") if res.get("rate_duration") is not None else mod_dur_v)
        spread_dur_v = float(res.get("spread_duration") if res.get("spread_duration") is not None else mod_dur_v)
        # Exact face-consistent DV01/CS01 (avoids QuantLib basisPointValue returning OriginalFace on amortizers)
        dv01_curr = dirty_curr * rate_dur_v * 1e-4
        cs01_curr = dirty_curr * spread_dur_v * 1e-4
        dv01_orig = dirty_orig * rate_dur_v * 1e-4
        cs01_orig = dirty_orig * spread_dur_v * 1e-4
        cpn_pct = res.get("current_coupon_pct")
        if cpn_pct is None:
            ql_s = to_ql_date(settle_iso)
            for cf in parsed.bond.cashflows():
                c = ORE.as_coupon(cf)
                if c is not None and c.date() > ql_s:
                    cpn_pct = float(c.rate()) * 100.0
                    break
            if cpn_pct is None and parsed.coupon_rate_initial is not None:
                cpn_pct = float(parsed.coupon_rate_initial) * 100.0
        return {
            "isin": parsed.isin,
            "issuer": parsed.issuer_id,
            "currency": parsed.currency,
            "sub_type": parsed.sub_type,
            "maturity_date": parsed.maturity_date.isoformat() if parsed.maturity_date else "PERP",
            "settle_date": settle_iso,
            "leg_type": parsed.leg_type,
            "current_coupon_pct": round(float(cpn_pct), 4) if cpn_pct is not None else None,
            "clean_price_curr": round(clean_curr, 4),
            "accrued_curr": round(accrued_curr, 4),
            "accrued_orig": round(accrued_orig, 4),
            "dirty_price_curr": round(dirty_curr, 4),
            "dirty_price_orig": round(dirty_orig, 4),
            "principal_factor": round(factor, 6),
            "ytm_street_pct": round(float(res["ytm_street_bond_functions_pct"]), 4),
            "ytm_icma_pct": round(float(res["ytm_annual_icma_pct"]), 4),
            "ytw_street_pct": round(float(res.get("ytw_street_pct") or res["ytm_street_bond_functions_pct"]), 4),
            "ytw_icma_pct": round(float(res.get("ytw_icma_pct") or res["ytm_annual_icma_pct"]), 4),
            "workout_type": res.get("workout_type") or ("Perpetuity" if parsed.is_perpetual else "Maturity"),
            "g_spread_bps": res.get("g_spread_bps"),
            "z_spread_bps": res.get("z_spread_bps"),
            "t_spread_bps": res.get("t_spread_bps"),
            "t_benchmark": res.get("t_benchmark"),
            "mod_dur": round(float(res.get("modified_duration") or 0.0), 4),
            "mac_dur": round(float(res.get("macaulay_duration") or 0.0), 4),
            "convexity": round(float(res.get("convexity") or 0.0), 4),
            "wal_years": round(float(res["wal_years"]), 4) if res.get("wal_years") is not None else None,
            "dv01_curr": round(dv01_curr, 6),
            "dv01_orig": round(dv01_orig, 6),
            "cs01_curr": round(cs01_curr, 6),
            "cs01_orig": round(cs01_orig, 6),
        }

    leg_a = _leg_metrics(parsed_sell, res_a, str(res_a.get("settle_date") or settle_sell))
    leg_b = _leg_metrics(parsed_buy, res_b, str(res_b.get("settle_date") or settle_buy))

    # Exact Original-Face hedge ratios (amortizing-safe!)
    dv01_orig_a = leg_a["dv01_orig"]
    dv01_orig_b = leg_b["dv01_orig"]
    cs01_orig_a = leg_a["cs01_orig"]
    cs01_orig_b = leg_b["cs01_orig"]
    dirty_orig_a = leg_a["dirty_price_orig"]
    dirty_orig_b = leg_b["dirty_price_orig"]

    face_b_dv01 = (face_a * (dv01_orig_a / dv01_orig_b)) if abs(dv01_orig_b) > 1e-9 else None
    face_b_cs01 = (face_a * (cs01_orig_a / cs01_orig_b)) if abs(cs01_orig_b) > 1e-9 else None
    face_b_cash = (face_a * (dirty_orig_a / dirty_orig_b)) if dirty_orig_b > 1e-9 else None
    face_b_equal = float(face_a)

    if sizing_mode == "dv01_neutral" and face_b_dv01 is not None:
        active_face_b = face_b_dv01
    elif sizing_mode == "cs01_neutral" and face_b_cs01 is not None:
        active_face_b = face_b_cs01
    elif sizing_mode == "cash_neutral" and face_b_cash is not None:
        active_face_b = face_b_cash
    else:
        active_face_b = face_b_equal

    sell_proceeds = face_a * (dirty_orig_a / 100.0)
    buy_cost = active_face_b * (dirty_orig_b / 100.0)
    net_cash = sell_proceeds - buy_cost  # >0 = cash freed; <0 = additional cash required

    sell_dv01_usd = face_a * (dv01_orig_a / 100.0)
    buy_dv01_usd = active_face_b * (dv01_orig_b / 100.0)
    net_dv01_usd = buy_dv01_usd - sell_dv01_usd

    sell_cs01_usd = face_a * (cs01_orig_a / 100.0)
    buy_cs01_usd = active_face_b * (cs01_orig_b / 100.0)
    net_cs01_usd = buy_cs01_usd - sell_cs01_usd

    sell_ann_cpn = (
        face_a * leg_a["principal_factor"] * (leg_a["current_coupon_pct"] / 100.0)
        if leg_a["current_coupon_pct"] is not None
        else None
    )
    buy_ann_cpn = (
        active_face_b * leg_b["principal_factor"] * (leg_b["current_coupon_pct"] / 100.0)
        if leg_b["current_coupon_pct"] is not None
        else None
    )
    net_ann_cpn = (buy_ann_cpn - sell_ann_cpn) if (sell_ann_cpn is not None and buy_ann_cpn is not None) else None

    g_pickup = (
        round(float(leg_b["g_spread_bps"]) - float(leg_a["g_spread_bps"]), 2)
        if (leg_a["g_spread_bps"] is not None and leg_b["g_spread_bps"] is not None)
        else None
    )
    z_pickup = (
        round(float(leg_b["z_spread_bps"]) - float(leg_a["z_spread_bps"]), 2)
        if (leg_a["z_spread_bps"] is not None and leg_b["z_spread_bps"] is not None)
        else None
    )
    wal_diff = (
        round(float(leg_b["wal_years"]) - float(leg_a["wal_years"]), 4)
        if (leg_a["wal_years"] is not None and leg_b["wal_years"] is not None)
        else None
    )

    warnings: list[str] = []
    if leg_a["currency"] != leg_b["currency"]:
        warnings.append(
            f"Cross-currency switch ({leg_a['currency']} vs {leg_b['currency']}): cash & DV01 figures are shown in native leg currencies without FX conversion."
        )
    if leg_a["principal_factor"] < 0.9999 or leg_b["principal_factor"] < 0.9999:
        warnings.append(
            f"Amortizing factor applied (Sell {leg_a['principal_factor']:.4f}, Buy {leg_b['principal_factor']:.4f}): hedge ratios use exact Original-Face DV01 = DV01_curr × Factor."
        )

    return {
        "sell": leg_a,
        "buy": leg_b,
        "sizing": {
            "mode": sizing_mode,
            "face_a": round(float(face_a), 2),
            "face_b": round(float(active_face_b), 2),
            "hedge_ratio": round(float(active_face_b / face_a), 6),
            "face_b_dv01_neutral": round(float(face_b_dv01), 2) if face_b_dv01 is not None else None,
            "hedge_ratio_dv01": round(float(face_b_dv01 / face_a), 6) if face_b_dv01 is not None else None,
            "face_b_cs01_neutral": round(float(face_b_cs01), 2) if face_b_cs01 is not None else None,
            "hedge_ratio_cs01": round(float(face_b_cs01 / face_a), 6) if face_b_cs01 is not None else None,
            "face_b_cash_neutral": round(float(face_b_cash), 2) if face_b_cash is not None else None,
            "hedge_ratio_cash": round(float(face_b_cash / face_a), 6) if face_b_cash is not None else None,
            "face_b_equal_face": round(float(face_b_equal), 2),
        },
        "cash_and_risk": {
            "sell_proceeds": round(sell_proceeds, 2),
            "buy_cost": round(buy_cost, 2),
            "net_cash": round(net_cash, 2),
            "sell_dv01_dollar": round(sell_dv01_usd, 2),
            "buy_dv01_dollar": round(buy_dv01_usd, 2),
            "net_dv01_dollar": round(net_dv01_usd, 2),
            "sell_cs01_dollar": round(sell_cs01_usd, 2),
            "buy_cs01_dollar": round(buy_cs01_usd, 2),
            "net_cs01_dollar": round(net_cs01_usd, 2),
            "sell_annual_coupon": round(sell_ann_cpn, 2) if sell_ann_cpn is not None else None,
            "buy_annual_coupon": round(buy_ann_cpn, 2) if buy_ann_cpn is not None else None,
            "net_annual_coupon": round(net_ann_cpn, 2) if net_ann_cpn is not None else None,
        },
        "pickup": {
            "ytm_icma_bps": round((leg_b["ytm_icma_pct"] - leg_a["ytm_icma_pct"]) * 100.0, 2),
            "ytm_street_bps": round((leg_b["ytm_street_pct"] - leg_a["ytm_street_pct"]) * 100.0, 2),
            "ytw_icma_bps": round((leg_b["ytw_icma_pct"] - leg_a["ytw_icma_pct"]) * 100.0, 2),
            "g_spread_bps": g_pickup,
            "z_spread_bps": z_pickup,
            "mod_dur_diff": round(leg_b["mod_dur"] - leg_a["mod_dur"], 4),
            "wal_diff": wal_diff,
            "clean_price_diff": round(leg_b["clean_price_curr"] - leg_a["clean_price_curr"], 4),
        },
        "warnings": warnings,
    }


def compute_pair_history(
    bars_a: list[dict[str, Any]],
    bars_b: list[dict[str, Any]],
    metric: Literal["ytm_icma", "ytm_street", "g_spread", "z_spread", "price"] = "ytm_icma",
    current_diff: float | None = None,
    max_align_gap_days: int = 2,
) -> dict[str, Any]:
    """Align historical EOD bars for Sell A & Buy B, compute D_t = M_B(t) - M_A(t), and ±1σ / ±2σ bands."""
    metric_spec = {
        "ytm_icma": ("close_ytm_icma", 100.0, "bps"),
        "ytm_street": ("close_ytm_street", 100.0, "bps"),
        "g_spread": ("g_spread_bps", 1.0, "bps"),
        "z_spread": ("z_spread_bps", 1.0, "bps"),
        "price": ("close", 1.0, "pts"),
    }
    col, mult, unit = metric_spec[metric]

    map_a = {str(b["bar_date"])[:10]: b for b in bars_a if b.get(col) is not None}
    map_b = {str(b["bar_date"])[:10]: b for b in bars_b if b.get(col) is not None}
    all_dates = sorted(set(map_a.keys()) | set(map_b.keys()))

    series: list[dict[str, Any]] = []
    last_a_d: date | None = None
    last_a_bar: dict[str, Any] | None = None
    last_b_d: date | None = None
    last_b_bar: dict[str, Any] | None = None

    for d_iso in all_dates:
        cur_d = parse_iso_date(d_iso)
        if d_iso in map_a:
            last_a_d = cur_d
            last_a_bar = map_a[d_iso]
        if d_iso in map_b:
            last_b_d = cur_d
            last_b_bar = map_b[d_iso]

        if last_a_bar is None or last_b_bar is None or last_a_d is None or last_b_d is None:
            continue
        gap_a = (cur_d - last_a_d).days
        gap_b = (cur_d - last_b_d).days
        if gap_a > max_align_gap_days or gap_b > max_align_gap_days:
            continue

        va = float(last_a_bar[col])
        vb = float(last_b_bar[col])
        diff_val = (vb - va) * mult
        series.append(
            {
                "date": d_iso,
                "val_a": round(va, 4),
                "val_b": round(vb, 4),
                "diff": round(diff_val, 3),
                "exact_match": (gap_a == 0 and gap_b == 0),
            }
        )

    diffs = [p["diff"] for p in series]
    n = len(diffs)
    if n == 0:
        return {
            "metric": metric,
            "unit": unit,
            "count": 0,
            "bars_a_count": len(map_a),
            "bars_b_count": len(map_b),
            "stats": None,
            "series": [],
        }

    mean_v = sum(diffs) / n
    std_v = math.sqrt(sum((x - mean_v) ** 2 for x in diffs) / (n - 1)) if n >= 2 else 0.0
    min_pt = min(series, key=lambda p: p["diff"])
    max_pt = max(series, key=lambda p: p["diff"])
    ref_now = float(current_diff) if current_diff is not None else diffs[-1]
    z_score = ((ref_now - mean_v) / std_v) if (n >= 5 and std_v > 1e-6) else None
    pctile = round((sum(1 for x in diffs if x <= ref_now) / n) * 100.0, 1)

    if z_score is None:
        signal = "INSUFFICIENT HISTORY"
    elif z_score >= 1.5:
        signal = "WIDE / ATTRACTIVE BUY B"
    elif z_score <= -1.5:
        signal = "TIGHT / RICH BUY B"
    else:
        signal = "NEUTRAL"

    return {
        "metric": metric,
        "unit": unit,
        "count": n,
        "bars_a_count": len(map_a),
        "bars_b_count": len(map_b),
        "stats": {
            "mean": round(mean_v, 2),
            "std": round(std_v, 2),
            "plus_1s": round(mean_v + std_v, 2),
            "minus_1s": round(mean_v - std_v, 2),
            "plus_2s": round(mean_v + 2.0 * std_v, 2),
            "minus_2s": round(mean_v - 2.0 * std_v, 2),
            "min": round(min_pt["diff"], 2),
            "min_date": min_pt["date"],
            "max": round(max_pt["diff"], 2),
            "max_date": max_pt["date"],
            "latest_eod": round(diffs[-1], 2),
            "latest_eod_date": series[-1]["date"],
            "current": round(ref_now, 2),
            "percentile": pctile,
            "z_score": round(z_score, 2) if z_score is not None else None,
            "signal": signal,
        },
        "series": series,
    }


# ---------------------------------------------------------------------------
# Phase 6.3 — Horizon & Scenario Total-Return Analysis (TRA)
# ---------------------------------------------------------------------------
def _add_calendar_months(d: date, months: int) -> date:
    """Shift a date forward by exact calendar months (clamping end-of-month cleanly)."""
    import calendar as _pycal

    total_m = (d.year * 12 + (d.month - 1)) + int(months)
    ny = total_m // 12
    nm = (total_m % 12) + 1
    last_day = _pycal.monthrange(ny, nm)[1]
    return date(ny, nm, min(d.day, last_day))


def _wal_at_ql_date(parsed: ParsedBond, bond: ORE.Bond, ql_ref: ORE.Date) -> float | None:
    """Compute positive-redemption Weighted Average Life (years) as of ql_ref."""
    if parsed.is_perpetual:
        return None
    w_num, w_den = 0.0, 0.0
    for cf in bond.redemptions():
        if cf.date() > ql_ref:
            amt = float(cf.amount())
            if amt > 0.0:
                w_num += float(parsed.day_counter.yearFraction(ql_ref, cf.date())) * amt
                w_den += amt
    if w_den > 0.0:
        return w_num / w_den
    if parsed.maturity_date is not None:
        ref_py = parse_iso_date(ql_ref.ISO())
        if parsed.maturity_date > ref_py:
            return (parsed.maturity_date - ref_py).days / 365.0
    return 0.0


def compute_horizon_total_return(
    parsed: ParsedBond,
    settle_date: date | str,
    quote_price: float,
    horizon_months: int = 12,
    horizon_date: date | str | None = None,
    reinv_rate_dec: float | None = None,
    include_rolldown: bool = True,
    shocks_bps: list[float] | None = None,
    fixing_store: FixingStore | None = None,
    pik_election: Literal["contractual", "cash", "pik"] = "contractual",
) -> dict[str, Any]:
    """Exact Original-Face 4-way Horizon Total-Return decomposition (Carry+Pull-to-Par, Reinvestment, Roll-Down, Shock)
    plus Brent-solved Breakeven Yield/Spread Widening (bps).
    """
    ql_t0 = to_ql_date(settle_date)
    t0_py = parse_iso_date(ql_t0.ISO())
    if horizon_date is not None:
        t_h_py = parse_iso_date(horizon_date) if isinstance(horizon_date, str) else horizon_date
    else:
        if horizon_months <= 0:
            raise ValueError("horizon_months must be positive.")
        t_h_py = _add_calendar_months(t0_py, int(horizon_months))
    if t_h_py <= t0_py:
        raise ValueError(f"Horizon date ({t_h_py.isoformat()}) must be after settlement date ({t0_py.isoformat()}).")

    ql_th = to_ql_date(t_h_py)
    horizon_days = (t_h_py - t0_py).days
    store = fixing_store or get_default_fixing_store()

    # Default reinvestment rate from FixingStore (USD-SOFR / EUR-ESTR / GBP-SONIA)
    ccy = (parsed.currency or "USD").strip().upper()
    if reinv_rate_dec is not None:
        r_reinv = float(reinv_rate_dec)
        reinv_src = "manual_override"
    else:
        idx_map = {"USD": "USD-SOFR", "EUR": "EUR-ESTR", "GBP": "GBP-SONIA"}
        r_idx = idx_map.get(ccy)
        if r_idx:
            r_info = store.get_latest(r_idx)
            r_reinv = float(r_info["rate"])
            reinv_src = f"{r_idx} ({r_info['source']})"
        else:
            r_reinv = 0.04
            reinv_src = "default_4pct"

    # Initial valuation at t0
    init_res = analyze_from_price(
        parsed,
        settle_date=t0_py,
        quote_price=float(quote_price),
        price_type="Clean",
        face_basis="CurrentFace",
        fixing_store=store,
        pik_election=pik_election,
        include_krd=False,
    )
    eff_parsed = _build_pik_election_bond(parsed, t0_py, pik_election)
    bond = eff_parsed.bond
    dc = eff_parsed.day_counter

    # Exact unrounded initial dirty price in Original Face units
    ORE.Settings.instance().evaluationDate = ql_t0
    factor_0 = float(bond.notional(ql_t0)) / parsed.initial_notional
    accr_curr_0 = float(bond.accruedAmount(ql_t0))
    v0 = (float(quote_price) + accr_curr_0) * factor_0
    if v0 <= 1e-9:
        raise ValueError("Initial dirty price (Original Face) must be positive.")

    y0 = float(init_res["ytm_street_bond_functions_pct"]) / 100.0
    wal_0 = _wal_at_ql_date(eff_parsed, bond, ql_t0)

    # Check if bond matures on or before horizon date
    matured_before_horizon = (
        not parsed.is_perpetual
        and parsed.maturity_date is not None
        and t_h_py >= parsed.maturity_date
    )

    # Collect ALL interim cashflows strictly after t0 and on/before t_H (in Original Face units per 100)
    by_date: dict[date, dict[str, float]] = {}
    for cf in bond.cashflows():
        cf_d_ql = cf.date()
        if cf_d_ql <= ql_t0 or cf_d_ql > ql_th:
            continue
        cf_d_py = parse_iso_date(cf_d_ql.ISO())
        bucket = by_date.setdefault(cf_d_py, {"cpn": 0.0, "prin": 0.0})
        if ORE.as_coupon(cf) is not None:
            bucket["cpn"] += float(cf.amount())
        else:
            bucket["prin"] += float(cf.amount())

    c_cash = 0.0
    c_coupons = 0.0
    c_principal = 0.0
    c_reinv = 0.0
    interim_flows: list[dict[str, Any]] = []
    for cf_d_py in sorted(by_date.keys()):
        b = by_date[cf_d_py]
        raw_prin = 0.0 if parsed.is_perpetual else b["prin"]
        pik_cap = max(0.0, -raw_prin)
        cash_cpn = max(0.0, b["cpn"] - pik_cap)
        cash_prin = max(0.0, raw_prin)
        net_amt = cash_cpn + cash_prin
        if net_amt <= 1e-12:
            continue
        dt_yrs = max(0.0, (t_h_py - cf_d_py).days / 365.0)
        reinv_amt = net_amt * (((1.0 + r_reinv / 2.0) ** (2.0 * dt_yrs)) - 1.0)
        c_coupons += cash_cpn
        c_principal += cash_prin
        c_cash += net_amt
        c_reinv += reinv_amt
        interim_flows.append(
            {
                "date": cf_d_py.isoformat(),
                "coupon": round(cash_cpn, 6),
                "principal": round(cash_prin, 6),
                "total_cash": round(net_amt, 6),
                "reinv_income": round(reinv_amt, 6),
            }
        )

    # Horizon pricing helper (exact unrounded Original-Face dirty price + clean curr price)
    ORE.Settings.instance().evaluationDate = ql_th
    if matured_before_horizon:
        factor_h = 0.0
        accr_curr_h = 0.0
        wal_h = 0.0
    else:
        factor_h = 1.0 if parsed.is_perpetual else (float(bond.notional(ql_th)) / parsed.initial_notional)
        accr_curr_h = float(bond.accruedAmount(ql_th))
        wal_h = _wal_at_ql_date(eff_parsed, bond, ql_th)

    perp_params = _perpetual_coupon_and_alpha(parsed, ql_th) if parsed.is_perpetual else None

    def _price_at_horizon(y_dec: float) -> tuple[float, float]:
        """Return (dirty_orig, clean_curr) at horizon date t_H for Street yield y_dec."""
        if matured_before_horizon or factor_h <= 1e-12:
            return 0.0, 0.0
        if parsed.is_perpetual and perp_params is not None:
            cpn_dec_h, alpha_h, freq_n_h = perp_params
            y_safe = max(1e-5, y_dec)
            d_curr = _perpetual_dirty_price(cpn_dec_h, y_safe, alpha_h, freq_n_h)
            return d_curr, d_curr - accr_curr_h
        if parsed.leg_type == "Floating":
            fwd = price_from_yield(parsed, t_h_py, y_dec, fixing_store=store, pik_election=pik_election)
            return float(fwd["dirty_price_orig"]), float(fwd["clean_price_curr"])
        ir = ORE.InterestRate(y_dec, dc, eff_parsed.compounding, eff_parsed.frequency)
        c_curr = float(ORE.BondFunctions.cleanPrice(bond, ir, ql_th))
        return (c_curr + accr_curr_h) * factor_h, c_curr

    # Curve Roll-Down delta (unchanged sovereign par curve from WAL(t0) -> WAL(t_H))
    dy_roll = 0.0
    gov_wal_0_pct: float | None = None
    gov_wal_h_pct: float | None = None
    if include_rolldown and not matured_before_horizon and wal_0 and wal_h and ccy in ("USD", "EUR"):
        g0 = store.interpolate_nominal_yield(ccy, wal_0).get("rate")
        gh = store.interpolate_nominal_yield(ccy, wal_h).get("rate")
        if g0 is not None and gh is not None:
            gov_wal_0_pct = round(float(g0) * 100.0, 4)
            gov_wal_h_pct = round(float(gh) * 100.0, 4)
            dy_roll = float(gh) - float(g0)

    # Three exact anchor prices at t_H
    p_const_orig, _ = _price_at_horizon(y0)
    p_roll_orig, _ = _price_at_horizon(y0 + dy_roll)

    dv_carry = (p_const_orig + c_cash) - v0
    dv_reinv = c_reinv
    dv_roll = p_roll_orig - p_const_orig

    shock_list = list(shocks_bps) if shocks_bps else [-100.0, -50.0, -25.0, 0.0, 25.0, 50.0, 100.0]
    scenarios: list[dict[str, Any]] = []
    max_identity_err = 0.0

    for sh_bps in shock_list:
        dy_sh = float(sh_bps) / 10000.0
        y_final = y0 + dy_roll + dy_sh
        p_final_orig, clean_final_curr = _price_at_horizon(y_final)
        dv_shock = p_final_orig - p_roll_orig

        dv_sum = dv_carry + dv_reinv + dv_roll + dv_shock
        dv_direct = (p_final_orig + c_cash + c_reinv) - v0
        max_identity_err = max(max_identity_err, abs(dv_sum - dv_direct))

        tot_ret = dv_direct / v0
        ann_ret = (((1.0 + tot_ret) ** (365.0 / horizon_days)) - 1.0) if (1.0 + tot_ret) > 0.0 else None

        scenarios.append(
            {
                "shock_bps": round(float(sh_bps), 2),
                "exit_yield_street_pct": round(y_final * 100.0, 4) if not matured_before_horizon else None,
                "exit_clean_curr": round(clean_final_curr, 4),
                "exit_dirty_orig": round(p_final_orig, 6),
                "carry_pts": round(dv_carry, 6),
                "reinv_pts": round(dv_reinv, 6),
                "rolldown_pts": round(dv_roll, 6),
                "shock_pts": round(dv_shock, 6),
                "total_pnl_pts": round(dv_direct, 6),
                "carry_pct": round((dv_carry / v0) * 100.0, 4),
                "reinv_pct": round((dv_reinv / v0) * 100.0, 4),
                "rolldown_pct": round((dv_roll / v0) * 100.0, 4),
                "shock_pct": round((dv_shock / v0) * 100.0, 4),
                "total_return_pct": round(tot_ret * 100.0, 4),
                "annualized_return_pct": round(ann_ret * 100.0, 4) if ann_ret is not None else None,
            }
        )

    # Brent-solved Breakeven Yield/Spread Widening (bps) where total P&L = 0
    breakeven_bps: float | None = None
    if not matured_before_horizon and factor_h > 1e-12:
        def _total_pnl_at_shock(dy_sh: float) -> float:
            p_end, _ = _price_at_horizon(y0 + dy_roll + dy_sh)
            return (p_end + c_cash + c_reinv) - v0

        f_zero = _total_pnl_at_shock(0.0)
        # Bracket root over [-0.95*y0 or -0.50, +3.00]
        lo_s = -max(0.50, y0 * 0.90) if not parsed.is_perpetual else max(-y0 - dy_roll + 1e-4, -0.50)
        hi_s = 3.00
        try:
            if f_zero > 0.0 and _total_pnl_at_shock(hi_s) < 0.0:
                be_dec = _brentq(_total_pnl_at_shock, 0.0, hi_s, tol=1e-10, max_iter=120)
                breakeven_bps = round(be_dec * 10000.0, 2)
            elif f_zero < 0.0 and _total_pnl_at_shock(lo_s) > 0.0:
                be_dec = _brentq(_total_pnl_at_shock, lo_s, 0.0, tol=1e-10, max_iter=120)
                breakeven_bps = round(be_dec * 10000.0, 2)
            elif abs(f_zero) <= 1e-10:
                breakeven_bps = 0.0
        except Exception:
            breakeven_bps = None

    base_sc = next((s for s in scenarios if abs(s["shock_bps"]) < 1e-9), scenarios[0] if scenarios else None)

    return {
        "isin": parsed.isin,
        "currency": ccy,
        "settle_date": t0_py.isoformat(),
        "horizon_date": t_h_py.isoformat(),
        "horizon_days": horizon_days,
        "horizon_months": horizon_months,
        "matured_before_horizon": matured_before_horizon,
        "initial": {
            "clean_price_curr": round(float(quote_price), 4),
            "accrued_curr": round(accr_curr_0, 4),
            "principal_factor": round(factor_0, 6),
            "dirty_price_orig": round(v0, 6),
            "ytm_street_pct": round(y0 * 100.0, 4),
            "ytm_icma_pct": round(float(init_res["ytm_annual_icma_pct"]), 4),
            "wal_years": round(wal_0, 4) if wal_0 is not None else None,
            "g_spread_bps": init_res.get("g_spread_bps"),
            "z_spread_bps": init_res.get("z_spread_bps"),
        },
        "horizon_state": {
            "principal_factor": round(factor_h, 6),
            "accrued_curr": round(accr_curr_h, 4),
            "wal_years": round(wal_h, 4) if wal_h is not None else None,
            "reinv_rate_pct": round(r_reinv * 100.0, 4),
            "reinv_source": reinv_src,
            "include_rolldown": include_rolldown,
            "rolldown_bps": round(dy_roll * 10000.0, 2),
            "gov_wal_start_pct": gov_wal_0_pct,
            "gov_wal_end_pct": gov_wal_h_pct,
            "interim_coupons": round(c_coupons, 6),
            "interim_principal": round(c_principal, 6),
            "interim_cash_total": round(c_cash, 6),
            "reinv_income": round(c_reinv, 6),
            "interim_flow_count": len(interim_flows),
        },
        "breakeven_widening_bps": breakeven_bps,
        "base_scenario": base_sc,
        "identity_max_residual": float(max_identity_err),
        "scenarios": scenarios,
        "interim_flows": interim_flows,
    }


# ---------------------------------------------------------------------------
# Phase 6.4 — Local Tab Portfolio Risk & Cashflow Ladder (PORT)
# ---------------------------------------------------------------------------
def _fx_rate_to_base(ccy: str, base_ccy: str, store: FixingStore) -> tuple[float, str]:
    """Convert 1 unit of ccy into base_ccy using FixingStore USD-<CCY> pairs."""
    c = (ccy or "USD").strip().upper()
    b = (base_ccy or "USD").strip().upper()
    if c == b:
        return 1.0, "native"

    src_parts: list[str] = []
    if c == "USD":
        c_to_usd = 1.0
    else:
        fx_c = store.get_latest_fx(f"USD-{c}")
        r_c = float(fx_c.get("rate") or 1.0)
        c_to_usd = (1.0 / r_c) if r_c > 1e-9 else 1.0
        src_parts.append(f"USD-{c}={r_c:.4f}")

    if b == "USD":
        usd_to_b = 1.0
    else:
        fx_b = store.get_latest_fx(f"USD-{b}")
        r_b = float(fx_b.get("rate") or 1.0)
        usd_to_b = r_b if r_b > 1e-9 else 1.0
        src_parts.append(f"USD-{b}={r_b:.4f}")

    return c_to_usd * usd_to_b, ", ".join(src_parts) or "fx"


def compute_portfolio_analytics(
    holdings: list[dict[str, Any]],
    base_currency: str = "USD",
    include_krd: bool = True,
    fixing_store: FixingStore | None = None,
) -> dict[str, Any]:
    """Aggregate local portfolio holdings into MV, Clean P&L, $DV01/$CS01, MV-weighted Duration/WAL/KRDs,
    DV01-weighted institutional YTM & Spreads, issuer/currency allocations, and monthly/annual cashflow ladders.

    Each item in `holdings` must supply:
      - parsed: ParsedBond
      - face_amount: float (> 0, Original Face in bond native currency)
      - quote_price: float (Clean price per 100 Current Face)
      - settle_date: date | str
      - description: optional str
      - avg_cost: optional float (Clean Current Face cost basis)
      - price_source: optional str
    """
    store = fixing_store or get_default_fixing_store()
    base_ccy = (base_currency or "USD").strip().upper()
    today_py = date.today()

    positions: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []

    monthly_buckets: dict[str, dict[str, float]] = {}
    annual_buckets: dict[str, dict[str, float]] = {}

    next_24m_cutoff = _add_calendar_months(date(today_py.year, today_py.month, 1), 24)
    next_12m_cutoff = _add_calendar_months(today_py, 12)
    next_12m_cpn = 0.0
    next_12m_prin = 0.0

    for item in holdings:
        parsed: ParsedBond = item["parsed"]
        face = float(item["face_amount"])
        px = item.get("quote_price")
        if face <= 0 or px is None or float(px) <= 0:
            skipped.append({"isin": parsed.isin, "reason": "Missing positive face amount or price"})
            continue

        settle = item["settle_date"]
        avg_cost = item.get("avg_cost")
        try:
            res = analyze_from_price(
                parsed,
                settle_date=settle,
                quote_price=float(px),
                price_type="Clean",
                face_basis="CurrentFace",
                fixing_store=store,
                include_krd=include_krd,
            )
        except Exception as exc:
            skipped.append({"isin": parsed.isin, "reason": str(exc)})
            continue

        ccy = (parsed.currency or "USD").strip().upper()
        fx_to_base, fx_note = _fx_rate_to_base(ccy, base_ccy, store)

        factor = float(res.get("principal_factor") or 1.0)
        clean_curr = float(res["clean_price_curr"])
        dirty_curr = float(res["dirty_price_curr"])
        dirty_orig = float(res.get("dirty_price_orig") if res.get("dirty_price_orig") is not None else dirty_curr * factor)
        mod_dur_pos = float(res.get("modified_duration") or 0.0)
        rate_dur_pos = float(res.get("rate_duration") if res.get("rate_duration") is not None else mod_dur_pos)
        spread_dur_pos = float(res.get("spread_duration") if res.get("spread_duration") is not None else mod_dur_pos)
        dv01_orig = dirty_orig * rate_dur_pos * 1e-4
        cs01_orig = dirty_orig * spread_dur_pos * 1e-4

        mv_native = face * (dirty_orig / 100.0)
        mv_base = mv_native * fx_to_base
        clean_mv_base = face * factor * (clean_curr / 100.0) * fx_to_base
        accrued_base = mv_base - clean_mv_base
        face_base = face * fx_to_base

        dollar_dv01_base = face * (dv01_orig / 100.0) * fx_to_base
        dollar_cs01_base = face * (cs01_orig / 100.0) * fx_to_base

        clean_pnl_base: float | None = None
        clean_pnl_pct: float | None = None
        cost_basis_base: float | None = None
        if avg_cost is not None and float(avg_cost) > 0:
            ac = float(avg_cost)
            cost_basis_base = face * factor * (ac / 100.0) * fx_to_base
            clean_pnl_base = face * factor * ((clean_curr - ac) / 100.0) * fx_to_base
            clean_pnl_pct = ((clean_curr - ac) / ac) * 100.0

        mod_dur = float(res.get("modified_duration") or 0.0)
        convexity = float(res.get("convexity") or 0.0)
        wal = float(res["wal_years"]) if res.get("wal_years") is not None else None
        ytm_icma = float(res["ytm_annual_icma_pct"])
        ytm_street = float(res["ytm_street_bond_functions_pct"])
        g_sprd = float(res["g_spread_bps"]) if res.get("g_spread_bps") is not None else None
        z_sprd = float(res["z_spread_bps"]) if res.get("z_spread_bps") is not None else None
        krds = res.get("krds") or {}

        # Aggregate future cashflows into monthly (24M) and annual ladders (in base_ccy)
        ql_settle = to_ql_date(res.get("settle_date") or settle)
        settle_py = parse_iso_date(ql_settle.ISO())
        scale = (face / parsed.initial_notional) * fx_to_base
        by_date: dict[date, dict[str, float]] = {}
        for cf in parsed.bond.cashflows():
            if cf.date() <= ql_settle:
                continue
            d_py = parse_iso_date(cf.date().ISO())
            if parsed.is_perpetual and d_py > date(settle_py.year + 20, settle_py.month, min(settle_py.day, 28)):
                continue
            b = by_date.setdefault(d_py, {"cpn": 0.0, "prin": 0.0})
            if ORE.as_coupon(cf) is not None:
                b["cpn"] += float(cf.amount())
            else:
                b["prin"] += float(cf.amount())

        for d_py, b in by_date.items():
            raw_prin = 0.0 if parsed.is_perpetual else b["prin"]
            pik_cap = max(0.0, -raw_prin)
            cash_cpn = max(0.0, b["cpn"] - pik_cap) * scale
            cash_prin = max(0.0, raw_prin) * scale
            if (cash_cpn + cash_prin) <= 1e-9:
                continue
            if d_py <= next_12m_cutoff:
                next_12m_cpn += cash_cpn
                next_12m_prin += cash_prin
            if d_py < next_24m_cutoff:
                ym = d_py.strftime("%Y-%m")
                mb = monthly_buckets.setdefault(ym, {"coupon": 0.0, "principal": 0.0})
                mb["coupon"] += cash_cpn
                mb["principal"] += cash_prin
            yr = str(d_py.year)
            ab = annual_buckets.setdefault(yr, {"coupon": 0.0, "principal": 0.0})
            ab["coupon"] += cash_cpn
            ab["principal"] += cash_prin

        positions.append(
            {
                "isin": parsed.isin,
                "description": item.get("description") or parsed.isin,
                "issuer": parsed.issuer_id,
                "currency": ccy,
                "sub_type": parsed.sub_type,
                "maturity_date": parsed.maturity_date.isoformat() if parsed.maturity_date else "PERP",
                "settle_date": str(res.get("settle_date") or settle),
                "face_amount": round(face, 2),
                "face_base": round(face_base, 2),
                "fx_to_base": round(fx_to_base, 6),
                "fx_note": fx_note,
                "clean_price_curr": round(clean_curr, 4),
                "price_source": item.get("price_source") or "QUOTE",
                "avg_cost": round(float(avg_cost), 4) if (avg_cost is not None and float(avg_cost) > 0) else None,
                "principal_factor": round(factor, 6),
                "dirty_price_orig": round(dirty_orig, 4),
                "mv_native": round(mv_native, 2),
                "mv_base": round(mv_base, 2),
                "clean_mv_base": round(clean_mv_base, 2),
                "accrued_base": round(accrued_base, 2),
                "clean_pnl_base": round(clean_pnl_base, 2) if clean_pnl_base is not None else None,
                "clean_pnl_pct": round(clean_pnl_pct, 2) if clean_pnl_pct is not None else None,
                "_cost_basis_base": cost_basis_base,
                "dollar_dv01": round(dollar_dv01_base, 2),
                "dollar_cs01": round(dollar_cs01_base, 2),
                "mod_dur": round(mod_dur, 4),
                "convexity": round(convexity, 4),
                "wal_years": round(wal, 4) if wal is not None else None,
                "ytm_icma_pct": round(ytm_icma, 4),
                "ytm_street_pct": round(ytm_street, 4),
                "g_spread_bps": round(g_sprd, 2) if g_sprd is not None else None,
                "z_spread_bps": round(z_sprd, 2) if z_sprd is not None else None,
                "krds": krds,
                "mv_weight_pct": 0.0,
                "dv01_weight_pct": 0.0,
            }
        )

    total_mv = sum(p["mv_base"] for p in positions)
    total_clean_mv = sum(p["clean_mv_base"] for p in positions)
    total_accrued = sum(p["accrued_base"] for p in positions)
    total_face_base = sum(p["face_base"] for p in positions)
    total_dv01 = sum(p["dollar_dv01"] for p in positions)
    total_cs01 = sum(p["dollar_cs01"] for p in positions)

    pnl_pos = [p for p in positions if p["clean_pnl_base"] is not None]
    total_pnl = sum(p["clean_pnl_base"] for p in pnl_pos) if pnl_pos else None
    total_cost_basis = sum(p["_cost_basis_base"] for p in pnl_pos if p["_cost_basis_base"]) if pnl_pos else None
    total_pnl_pct = ((total_pnl / total_cost_basis) * 100.0) if (total_pnl is not None and total_cost_basis and total_cost_basis > 0) else None

    # Compute exact MV weights and DV01 weights
    for p in positions:
        p["mv_weight_pct"] = round((p["mv_base"] / total_mv) * 100.0, 2) if total_mv > 0 else 0.0
        p["dv01_weight_pct"] = round((p["dollar_dv01"] / total_dv01) * 100.0, 2) if total_dv01 > 0 else p["mv_weight_pct"]

    def _wavg(key: str, weight_key: str) -> float | None:
        num = 0.0
        den = 0.0
        for p in positions:
            v = p.get(key)
            w = float(p.get(weight_key) or 0.0)
            if v is not None and w > 0:
                num += float(v) * w
                den += w
        return (num / den) if den > 1e-12 else None

    port_mod_dur = _wavg("mod_dur", "mv_base")
    port_convexity = _wavg("convexity", "mv_base")
    port_wal = _wavg("wal_years", "mv_base")

    # Institutional DV01-weighted yields & spreads (plus MV-weighted for transparency)
    dv01_w_key = "dollar_dv01" if total_dv01 > 1e-9 else "mv_base"
    ytm_icma_dv01 = _wavg("ytm_icma_pct", dv01_w_key)
    ytm_street_dv01 = _wavg("ytm_street_pct", dv01_w_key)
    g_sprd_dv01 = _wavg("g_spread_bps", dv01_w_key)
    z_sprd_dv01 = _wavg("z_spread_bps", dv01_w_key)

    ytm_icma_mv = _wavg("ytm_icma_pct", "mv_base")
    g_sprd_mv = _wavg("g_spread_bps", "mv_base")
    z_sprd_mv = _wavg("z_spread_bps", "mv_base")

    # MV-weighted Portfolio KRDs (and exact $DV01 per tenor bucket!)
    port_krds: dict[str, float] = {}
    port_krd_dollars: dict[str, float] = {}
    if include_krd and total_mv > 0:
        for lbl, _ in KRD_TENOR_SPEC:
            k_num = sum(float(p["krds"].get(lbl, 0.0)) * p["mv_base"] for p in positions if p.get("krds"))
            k_val = k_num / total_mv
            port_krds[lbl] = round(k_val, 4)
            port_krd_dollars[lbl] = round(total_mv * k_val * 1e-4, 2)

    # Allocations (by Currency, Issuer, Sub-Type)
    def _breakdown(field: str) -> list[dict[str, Any]]:
        agg: dict[str, dict[str, float]] = {}
        for p in positions:
            k = str(p.get(field) or "OTHER")
            b = agg.setdefault(k, {"mv_base": 0.0, "dollar_dv01": 0.0, "count": 0.0})
            b["mv_base"] += p["mv_base"]
            b["dollar_dv01"] += p["dollar_dv01"]
            b["count"] += 1.0
        out_rows = []
        for k, v in sorted(agg.items(), key=lambda kv: kv[1]["mv_base"], reverse=True):
            out_rows.append(
                {
                    "name": k,
                    "count": int(v["count"]),
                    "mv_base": round(v["mv_base"], 2),
                    "mv_weight_pct": round((v["mv_base"] / total_mv) * 100.0, 2) if total_mv > 0 else 0.0,
                    "dollar_dv01": round(v["dollar_dv01"], 2),
                }
            )
        return out_rows

    monthly_ladder = [
        {
            "period": ym,
            "coupon": round(v["coupon"], 2),
            "principal": round(v["principal"], 2),
            "total": round(v["coupon"] + v["principal"], 2),
        }
        for ym, v in sorted(monthly_buckets.items())
    ]
    annual_ladder = [
        {
            "period": yr,
            "coupon": round(v["coupon"], 2),
            "principal": round(v["principal"], 2),
            "total": round(v["coupon"] + v["principal"], 2),
        }
        for yr, v in sorted(annual_buckets.items())
    ]

    for p in positions:
        p.pop("_cost_basis_base", None)

    return {
        "base_currency": base_ccy,
        "position_count": len(positions),
        "skipped": skipped,
        "summary": {
            "total_mv": round(total_mv, 2),
            "total_clean_mv": round(total_clean_mv, 2),
            "total_accrued": round(total_accrued, 2),
            "total_face_base": round(total_face_base, 2),
            "total_clean_pnl": round(total_pnl, 2) if total_pnl is not None else None,
            "total_clean_pnl_pct": round(total_pnl_pct, 2) if total_pnl_pct is not None else None,
            "total_dollar_dv01": round(total_dv01, 2),
            "total_dollar_cs01": round(total_cs01, 2),
            "mod_dur": round(port_mod_dur, 4) if port_mod_dur is not None else None,
            "convexity": round(port_convexity, 4) if port_convexity is not None else None,
            "wal_years": round(port_wal, 4) if port_wal is not None else None,
            "ytm_icma_dv01_weighted_pct": round(ytm_icma_dv01, 4) if ytm_icma_dv01 is not None else None,
            "ytm_street_dv01_weighted_pct": round(ytm_street_dv01, 4) if ytm_street_dv01 is not None else None,
            "g_spread_dv01_weighted_bps": round(g_sprd_dv01, 2) if g_sprd_dv01 is not None else None,
            "z_spread_dv01_weighted_bps": round(z_sprd_dv01, 2) if z_sprd_dv01 is not None else None,
            "ytm_icma_mv_weighted_pct": round(ytm_icma_mv, 4) if ytm_icma_mv is not None else None,
            "g_spread_mv_weighted_bps": round(g_sprd_mv, 2) if g_sprd_mv is not None else None,
            "z_spread_mv_weighted_bps": round(z_sprd_mv, 2) if z_sprd_mv is not None else None,
            "next_12m_coupons": round(next_12m_cpn, 2),
            "next_12m_principal": round(next_12m_prin, 2),
            "next_12m_total": round(next_12m_cpn + next_12m_prin, 2),
        },
        "krds": port_krds,
        "krd_dollars": port_krd_dollars,
        "allocations": {
            "currency": _breakdown("currency"),
            "issuer": _breakdown("issuer"),
            "sub_type": _breakdown("sub_type"),
        },
        "cashflow_ladder": {
            "monthly": monthly_ladder,
            "annual": annual_ladder,
        },
        "positions": positions,
    }


def compute_fast_carry_rolldown_12m(
    parsed: ParsedBond,
    settle_date: date | str,
    clean_curr: float,
    ytm_street_dec: float,
    fixing_store: FixingStore | None = None,
) -> float | None:
    """Fast 12M Carry + Pull-to-Par + Curve Roll-Down (%) matching Phase 6.3 TRA (excluding reinvestment & shock)."""
    if parsed.leg_type == "Floating" or parsed.is_fx_linked or parsed.is_inflation_linked:
        return None
    if clean_curr <= 0.0:
        return None
    try:
        ql_t0 = to_ql_date(settle_date)
        t0_py = parse_iso_date(ql_t0.ISO())
        t_h_py = _add_calendar_months(t0_py, 12)
        ql_th = to_ql_date(t_h_py)
        bond = parsed.bond
        dc = parsed.day_counter
        store = fixing_store or get_default_fixing_store()

        ORE.Settings.instance().evaluationDate = ql_t0
        factor_0 = 1.0 if parsed.is_perpetual else (float(bond.notional(ql_t0)) / parsed.initial_notional)
        if factor_0 <= 1e-12:
            return None
        accr_0 = float(bond.accruedAmount(ql_t0))
        v0 = (float(clean_curr) + accr_0) * factor_0
        if v0 <= 1e-9:
            return None

        wal_0 = _wal_at_ql_date(parsed, bond, ql_t0)
        matured = (not parsed.is_perpetual) and parsed.maturity_date is not None and t_h_py >= parsed.maturity_date

        # Sum interim cashflows strictly after t0 and on/before t_H (netting PIK capitalization automatically)
        by_date: dict[date, dict[str, float]] = {}
        for cf in bond.cashflows():
            cd = cf.date()
            if cd <= ql_t0 or cd > ql_th:
                continue
            d_py = parse_iso_date(cd.ISO())
            b = by_date.setdefault(d_py, {"cpn": 0.0, "prin": 0.0})
            if ORE.as_coupon(cf) is not None:
                b["cpn"] += float(cf.amount())
            else:
                b["prin"] += float(cf.amount())

        c_cash = 0.0
        for b in by_date.values():
            raw_prin = 0.0 if parsed.is_perpetual else b["prin"]
            pik_cap = max(0.0, -raw_prin)
            c_cash += max(0.0, b["cpn"] - pik_cap) + max(0.0, raw_prin)

        ORE.Settings.instance().evaluationDate = ql_th
        if matured:
            p_roll_orig = 0.0
        else:
            factor_h = 1.0 if parsed.is_perpetual else (float(bond.notional(ql_th)) / parsed.initial_notional)
            accr_h = float(bond.accruedAmount(ql_th))
            wal_h = _wal_at_ql_date(parsed, bond, ql_th)
            dy_roll = 0.0
            ccy = (parsed.currency or "USD").strip().upper()
            if wal_0 and wal_h and ccy in ("USD", "EUR"):
                g0 = store.interpolate_nominal_yield(ccy, wal_0).get("rate")
                gh = store.interpolate_nominal_yield(ccy, wal_h).get("rate")
                if g0 is not None and gh is not None:
                    dy_roll = float(gh) - float(g0)

            y_h = float(ytm_street_dec) + dy_roll
            if parsed.is_perpetual:
                cpn_dec_h, alpha_h, freq_n_h = _perpetual_coupon_and_alpha(parsed, ql_th)
                p_roll_orig = _perpetual_dirty_price(cpn_dec_h, max(1e-5, y_h), alpha_h, freq_n_h)
            else:
                ir = ORE.InterestRate(y_h, dc, parsed.compounding, parsed.frequency)
                c_h = float(ORE.BondFunctions.cleanPrice(bond, ir, ql_th))
                p_roll_orig = (c_h + accr_h) * factor_h

        ret_pct = (((p_roll_orig + c_cash) - v0) / v0) * 100.0
        return round(ret_pct, 2) if math.isfinite(ret_pct) else None
    except Exception:
        return None


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Parse an ORE bond XML and compute QuantLib analytics.")
    parser.add_argument("xml_file", help="Path to ORE bond XML file")
    parser.add_argument("--date", default="2026-12-22", help="Settlement date (YYYY-MM-DD)")
    parser.add_argument("--price", type=float, default=100.00, help="Market quote price")
    parser.add_argument("--price-type", choices=["Clean", "Dirty"], default="Clean")
    parser.add_argument("--face-basis", choices=["CurrentFace", "OriginalFace"], default="CurrentFace")
    parser.add_argument("--guess", type=float, default=0.10, help="Initial YTM guess (decimal, e.g. 0.10)")
    parser.add_argument("--index-rate", type=float, default=None, help="Optional benchmark rate override (decimal, e.g. 0.043)")
    args = parser.parse_args()

    parsed_bond = parse_ore_bond_file(args.xml_file)
    print("=== 1. Forward Pricing at Initial Guess ===")
    print(json.dumps(price_from_yield(parsed_bond, args.date, args.guess, index_rate=args.index_rate), indent=2))
    print("\n=== 2. Solved Analytics & Risk Metrics ===")
    print(
        json.dumps(
            analyze_from_price(
                parsed_bond,
                args.date,
                args.price,
                price_type=args.price_type,
                face_basis=args.face_basis,
                guess=args.guess,
                index_rate=args.index_rate,
            ),
            indent=2,
        )
    )

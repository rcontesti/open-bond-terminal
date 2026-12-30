"""Official U.S. Treasury Fiscal Data API sync, ORE XML generator & safe maturity pruner.

Fetches active marketable U.S. Treasury Bills, Notes, Bonds, and FRNs from the free,
zero-auth Fiscal Data API (`api.fiscaldata.treasury.gov`), deduplicates reopenings by
CUSIP, generates XSD-validated ORE XML files into `data/treasuries/` (gitignored),
identifies On-the-Run (OTR) benchmarks (4W -> 30Y), and safely prunes matured synced
files past a configurable grace period (`prune_after_days`, default 7).

Never modifies or deletes curated files in `bond-data/bonds/`.
"""

from __future__ import annotations

import calendar
import json
import re
import ssl
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from bond_parser import ParsedBond, parse_ore_bond_file

FISCAL_DATA_AUCTIONS_URL = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/auctions_query"
)

# Canonical On-the-Run curve ordering (short bills -> long bonds -> FRN)
OTR_TENOR_ORDER: list[str] = [
    "4-Week",
    "8-Week",
    "13-Week",
    "17-Week",
    "26-Week",
    "52-Week",
    "2-Year",
    "3-Year",
    "5-Year",
    "7-Year",
    "10-Year",
    "20-Year",
    "30-Year",
    "2-Year FRN",
    "5-Year TIPS",
    "10-Year TIPS",
    "30-Year TIPS",
]

_BILL_TENOR_SET = {"4-Week", "8-Week", "13-Week", "17-Week", "26-Week", "52-Week"}
_NOTE_BOND_TENOR_SET = {"2-Year", "3-Year", "5-Year", "7-Year", "10-Year", "20-Year", "30-Year"}
_TIPS_TENOR_SET = {"5-Year TIPS", "10-Year TIPS", "30-Year TIPS"}
_CUSIP_RE = re.compile(r"^[A-Z0-9]{9}$")
_FNAME_MAT_RE = re.compile(r"_(\d{8})_GOVT-([A-Z0-9]{12})\.xml$", re.IGNORECASE)


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def isin_check_digit(isin11: str) -> str:
    """Compute ISO 6166 Luhn check digit for an 11-character ISIN prefix."""
    digits = ""
    for ch in isin11.upper():
        digits += ch if ch.isdigit() else str(ord(ch) - ord("A") + 10)
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        n = int(ch)
        if idx % 2 == 0:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return str((10 - (total % 10)) % 10)


def cusip_to_us_isin(cusip9: str) -> str:
    """Convert a 9-character U.S. Treasury CUSIP into its exact 12-character US ISIN."""
    c = cusip9.strip().upper()
    if not _CUSIP_RE.match(c):
        raise ValueError(f"Invalid 9-char CUSIP: {cusip9!r}")
    prefix = f"US{c}"
    return prefix + isin_check_digit(prefix)


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _http_get_json(url: str, timeout: float = 15.0) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "open-bond-terminal/1.0 (+local-analytics)",
            "Accept": "application/json, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() == "null":
        return None
    return s


def _clean_date(val: Any) -> date | None:
    s = _clean_str(val)
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _clean_float(val: Any) -> float | None:
    s = _clean_str(val)
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _is_month_end(d: date) -> bool:
    return d.day == calendar.monthrange(d.year, d.month)[1]


def _fmt_coupon_token(rate_pct: float) -> str:
    s = f"{rate_pct:.4f}".rstrip("0")
    if s.endswith("."):
        s += "00"
    elif len(s.split(".")[1]) == 1:
        s += "0"
    return s.replace(".", "p")


def _normalize_term(sec_type: str, raw_term: str | None) -> str | None:
    if not raw_term:
        return None
    t = raw_term.strip()
    # Fiscal Data sometimes appends "(CMB)" or re-opening labels like "9-Year 10-Month"
    if sec_type == "FRN":
        return "2-Year FRN" if "2-Year" in t else t
    m = re.match(r"^(\d+)-(Week|Year)", t, re.IGNORECASE)
    if m:
        unit = "Week" if m.group(2).lower() == "week" else "Year"
        base = f"{int(m.group(1))}-{unit}"
        return f"{base} TIPS" if sec_type == "TIPS" else base
    return t


def fetch_active_treasury_auctions(
    as_of: date | None = None,
    prune_after_days: int = 7,
    max_pages: int = 12,
    page_size: int = 500,
    timeout: float = 15.0,
    fetcher: Callable[[str], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Fetch active U.S. Treasury auction records from Fiscal Data API (paginated)."""
    today = as_of or date.today()
    cutoff = (today - timedelta(days=max(0, int(prune_after_days)))).isoformat()
    get_json = fetcher or (lambda u: _http_get_json(u, timeout=timeout))

    fields = ",".join(
        [
            "cusip",
            "security_type",
            "security_term",
            "original_security_term",
            "issue_date",
            "original_issue_date",
            "dated_date",
            "original_dated_date",
            "maturity_date",
            "first_int_payment_date",
            "int_rate",
            "spread",
            "reopening",
            "inflation_index_security",
            "ref_cpi_on_dated_date",
            "floating_rate",
            "record_date",
        ]
    )

    records: list[dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        params = urllib.parse.urlencode(
            {
                "fields": fields,
                "filter": f"maturity_date:gt:{cutoff}",
                "sort": "-issue_date,-maturity_date",
                "page[number]": str(page),
                "page[size]": str(page_size),
            }
        )
        payload = get_json(f"{FISCAL_DATA_AUCTIONS_URL}?{params}")
        batch = payload.get("data") or []
        if not batch:
            break
        records.extend(batch)
        meta = payload.get("meta") or {}
        total_pages = int(meta.get("total-pages") or meta.get("total_pages") or 1)
        if page >= total_pages:
            break
    return records


def consolidate_auctions(
    raw_records: list[dict[str, Any]],
    as_of: date | None = None,
    prune_after_days: int = 7,
    include_bills: bool = True,
    include_notes_bonds: bool = True,
    include_frns: bool = True,
    include_tips: bool = True,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Deduplicate reopenings by CUSIP and determine On-the-Run (OTR) benchmarks.

    Returns:
      (securities_by_isin, otr_by_tenor)
    """
    today = as_of or date.today()
    cutoff = today - timedelta(days=max(0, int(prune_after_days)))

    by_cusip: dict[str, dict[str, Any]] = {}
    for rec in raw_records:
        cusip = _clean_str(rec.get("cusip"))
        if not cusip or not _CUSIP_RE.match(cusip.upper()):
            continue
        cusip = cusip.upper()

        is_tips = (_clean_str(rec.get("inflation_index_security")) or "").lower() == "yes"
        sec_type_raw = _clean_str(rec.get("security_type")) or ""
        is_floating = (_clean_str(rec.get("floating_rate")) or "").lower() == "yes"
        if is_tips:
            sec_type_raw = "TIPS"
        elif is_floating or sec_type_raw == "FRN":
            sec_type_raw = "FRN"
        if sec_type_raw not in {"Bill", "Note", "Bond", "FRN", "TIPS"}:
            continue
        if sec_type_raw == "Bill" and not include_bills:
            continue
        if sec_type_raw in {"Note", "Bond"} and not include_notes_bonds:
            continue
        if sec_type_raw == "FRN" and not include_frns:
            continue
        if sec_type_raw == "TIPS" and not include_tips:
            continue

        mat = _clean_date(rec.get("maturity_date"))
        if mat is None or mat <= cutoff:
            continue

        issue_d = _clean_date(rec.get("issue_date"))
        orig_issue_d = _clean_date(rec.get("original_issue_date"))
        dated_d = _clean_date(rec.get("original_dated_date")) or _clean_date(rec.get("dated_date"))
        first_cpn_d = _clean_date(rec.get("first_int_payment_date")) or _clean_date(rec.get("first_interest_payment_date"))
        int_rate = _clean_float(rec.get("int_rate"))
        spread = _clean_float(rec.get("spread"))
        ref_cpi_dated = _clean_float(rec.get("ref_cpi_on_dated_date"))
        reopening = (_clean_str(rec.get("reopening")) or "").lower() == "yes"
        raw_term = _clean_str(rec.get("security_term"))
        orig_term = _clean_str(rec.get("original_security_term")) or raw_term

        # Skip announced-but-unpriced Notes/Bonds/FRNs/TIPS (no coupon, spread, or BaseCPI set yet)
        if sec_type_raw in {"Note", "Bond"} and int_rate is None:
            continue
        if sec_type_raw == "FRN" and spread is None:
            continue
        if sec_type_raw == "TIPS" and (int_rate is None or ref_cpi_dated is None or ref_cpi_dated <= 0):
            continue

        # Effective accrual start date: dated_date -> original_issue_date -> issue_date
        accrual_start = dated_d or orig_issue_d or issue_d
        if accrual_start is None or accrual_start >= mat:
            continue

        isin = cusip_to_us_isin(cusip)
        existing = by_cusip.get(cusip)
        if existing is None:
            by_cusip[cusip] = {
                "cusip": cusip,
                "isin": isin,
                "security_type": sec_type_raw,
                "issue_date": accrual_start,
                "latest_auction_issue_date": issue_d or accrual_start,
                "maturity_date": mat,
                "first_coupon_date": first_cpn_d,
                "int_rate_pct": int_rate,
                "spread_pct": spread,
                "base_cpi": ref_cpi_dated,
                "terms_seen": set(),
                "latest_issue_by_term": {},
                "original_term": _normalize_term(sec_type_raw, orig_term),
                "reopening_count": 1 if reopening else 0,
            }
            if raw_term:
                norm_t = _normalize_term(sec_type_raw, raw_term)
                if norm_t:
                    by_cusip[cusip]["terms_seen"].add(norm_t)
                    if issue_d:
                        by_cusip[cusip]["latest_issue_by_term"][norm_t] = issue_d
            if not reopening and orig_term:
                norm_o = _normalize_term(sec_type_raw, orig_term)
                if norm_o:
                    by_cusip[cusip]["original_term"] = norm_o
        else:
            # Always keep earliest accrual start / original issue date across reopenings
            if accrual_start < existing["issue_date"]:
                existing["issue_date"] = accrual_start
            if issue_d and issue_d > existing["latest_auction_issue_date"]:
                existing["latest_auction_issue_date"] = issue_d
            if first_cpn_d and (existing["first_coupon_date"] is None or first_cpn_d < existing["first_coupon_date"]):
                existing["first_coupon_date"] = first_cpn_d
            if existing["int_rate_pct"] is None and int_rate is not None:
                existing["int_rate_pct"] = int_rate
            if existing["spread_pct"] is None and spread is not None:
                existing["spread_pct"] = spread
            if existing.get("base_cpi") is None and ref_cpi_dated is not None:
                existing["base_cpi"] = ref_cpi_dated
            if raw_term:
                norm_t = _normalize_term(sec_type_raw, raw_term)
                if norm_t:
                    existing["terms_seen"].add(norm_t)
                    if issue_d:
                        prev_td = existing["latest_issue_by_term"].get(norm_t)
                        if prev_td is None or issue_d > prev_td:
                            existing["latest_issue_by_term"][norm_t] = issue_d
            if not reopening and orig_term:
                norm_o = _normalize_term(sec_type_raw, orig_term)
                if norm_o:
                    existing["original_term"] = norm_o
            if reopening:
                existing["reopening_count"] += 1

    # Identify On-the-Run (OTR) benchmark per standard tenor (must be strictly unmatured > today)
    otr_candidates: dict[str, tuple[date, date, str]] = {}
    securities_by_isin: dict[str, dict[str, Any]] = {}

    for sec in by_cusip.values():
        isin = sec["isin"]
        sec["terms_seen"] = sorted(sec["terms_seen"])
        securities_by_isin[isin] = sec

        if sec["maturity_date"] <= today:
            continue

        sec_type = sec["security_type"]
        # For Bills, a reopened 52W bill auctioned this week as a 13W bill IS the on-the-run 13W bill!
        if sec_type == "Bill":
            candidate_terms = [t for t in sec["terms_seen"] if t in _BILL_TENOR_SET]
            for tenor in candidate_terms:
                # Use the auction issue date FOR THAT SPECIFIC TENOR so a reopened 52W->13W bill
                # only competes for 13-Week with its recent reopening date, not for 52-Week!
                term_issue_d = sec["latest_issue_by_term"].get(tenor) or sec["issue_date"]
                key = (term_issue_d, sec["maturity_date"], isin)
                prev = otr_candidates.get(tenor)
                if prev is None or (key[0], key[1]) > (prev[0], prev[1]):
                    otr_candidates[tenor] = key
        elif sec_type in {"Note", "Bond"}:
            tenor = sec.get("original_term")
            if tenor in _NOTE_BOND_TENOR_SET:
                key = (sec["issue_date"], sec["maturity_date"], isin)
                prev = otr_candidates.get(tenor)
                if prev is None or (key[0], key[1]) > (prev[0], prev[1]):
                    otr_candidates[tenor] = key
        elif sec_type == "FRN":
            tenor = "2-Year FRN"
            key = (sec["issue_date"], sec["maturity_date"], isin)
            prev = otr_candidates.get(tenor)
            if prev is None or (key[0], key[1]) > (prev[0], prev[1]):
                otr_candidates[tenor] = key
        elif sec_type == "TIPS":
            tenor = sec.get("original_term")
            if tenor in _TIPS_TENOR_SET:
                key = (sec["issue_date"], sec["maturity_date"], isin)
                prev = otr_candidates.get(tenor)
                if prev is None or (key[0], key[1]) > (prev[0], prev[1]):
                    otr_candidates[tenor] = key

    otr_by_tenor: dict[str, str] = {}
    for tenor in OTR_TENOR_ORDER:
        if tenor in otr_candidates:
            otr_by_tenor[tenor] = otr_candidates[tenor][2]

    # Annotate OTR metadata onto securities
    isin_to_otr_tenor: dict[str, str] = {}
    for tenor, isin in otr_by_tenor.items():
        # If one CUSIP is OTR for multiple bill tenors (rare reopening overlap), keep shorter label first
        isin_to_otr_tenor.setdefault(isin, tenor)
    for isin, sec in securities_by_isin.items():
        sec["is_otr"] = isin in isin_to_otr_tenor
        sec["otr_tenor"] = isin_to_otr_tenor.get(isin)

    return securities_by_isin, otr_by_tenor


def render_treasury_xml(sec: dict[str, Any]) -> tuple[str, str]:
    """Render ORE XSD-valid XML and canonical filename for a consolidated U.S. Treasury dict."""
    isin = sec["isin"]
    cusip = sec["cusip"]
    sec_type = sec["security_type"]
    issue_iso = sec["issue_date"].isoformat()
    mat_iso = sec["maturity_date"].isoformat()
    mat_tok = mat_iso.replace("-", "")
    term_lbl = sec.get("otr_tenor") or sec.get("original_term") or sec_type

    if sec_type == "Bill":
        filename = f"USTB_0p00_{mat_tok}_GOVT-{isin}.xml"
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<ReferenceData
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xsi:noNamespaceSchemaLocation="../../bond-data/schema/ore/input.xsd">
  <ReferenceDatum id="{isin}">
    <Type>Bond</Type>
    <BondReferenceData>
      <!-- United States Treasury Bill 0.000% due {mat_iso} (CUSIP {cusip}, {term_lbl}) -->
      <!-- Source: Auto-synced from U.S. Treasury Fiscal Data API (auctions_query); Issued {issue_iso} -->
      <!-- Structure: Zero-coupon discount T-Bill (ORE ZeroCouponFixed); ACT/360 Bank Discount Rate & 31 CFR 356 BEY -->
      <IssuerId>USGOV</IssuerId>
      <SettlementDays>1</SettlementDays>
      <Calendar>US-GOV</Calendar>
      <IssueDate>{issue_iso}</IssueDate>
      <PriceQuoteMethod>PERCENTAGE_OF_PAR</PriceQuoteMethod>
      <PriceQuoteBaseValue>1</PriceQuoteBaseValue>
      <LegData>
        <Payer>false</Payer>
        <LegType>ZeroCouponFixed</LegType>
        <Currency>USD</Currency>
        <PaymentConvention>Following</PaymentConvention>
        <DayCounter>A360</DayCounter>
        <Notionals>
          <Notional>100.00</Notional>
        </Notionals>
        <ScheduleData>
          <Dates>
            <Calendar>US-GOV</Calendar>
            <Dates>
              <Date>{issue_iso}</Date>
              <Date>{mat_iso}</Date>
            </Dates>
          </Dates>
        </ScheduleData>
        <ZeroCouponFixedLegData>
          <Rates>
            <Rate>0.0</Rate>
          </Rates>
          <Compounding>Compounded</Compounding>
          <SubtractNotional>true</SubtractNotional>
        </ZeroCouponFixedLegData>
      </LegData>
      <SubType>GOVT</SubType>
      <PriceType>Clean</PriceType>
    </BondReferenceData>
  </ReferenceDatum>
</ReferenceData>
"""
        return filename, xml

    if sec_type in {"Note", "Bond"}:
        cpn_pct = float(sec["int_rate_pct"])
        cpn_dec = cpn_pct / 100.0
        cpn_tok = _fmt_coupon_token(cpn_pct)
        filename = f"UST_{cpn_tok}_{mat_tok}_GOVT-{isin}.xml"
        eom = "true" if _is_month_end(sec["maturity_date"]) else "false"
        first_cpn: date | None = sec.get("first_coupon_date")
        first_line = ""
        if first_cpn is not None and sec["issue_date"] < first_cpn < sec["maturity_date"]:
            # Include <FirstDate> only when first coupon differs from standard 6M roll
            days_first = (first_cpn - sec["issue_date"]).days
            if abs(days_first - 182) > 7:
                first_line = f"\n            <FirstDate>{first_cpn.isoformat()}</FirstDate>"
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<ReferenceData
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xsi:noNamespaceSchemaLocation="../../bond-data/schema/ore/input.xsd">
  <ReferenceDatum id="{isin}">
    <Type>Bond</Type>
    <BondReferenceData>
      <!-- United States Treasury {sec_type} {cpn_pct:.3f}% due {mat_iso} (CUSIP {cusip}, {term_lbl}) -->
      <!-- Source: Auto-synced from U.S. Treasury Fiscal Data API (auctions_query); Dated/Issued {issue_iso} -->
      <!-- Structure: Fixed-rate US Treasury bullet; semi-annual Actual/Actual (ICMA); US-GOV T+1 -->
      <IssuerId>USGOV</IssuerId>
      <SettlementDays>1</SettlementDays>
      <Calendar>US-GOV</Calendar>
      <IssueDate>{issue_iso}</IssueDate>
      <PriceQuoteMethod>PERCENTAGE_OF_PAR</PriceQuoteMethod>
      <PriceQuoteBaseValue>1</PriceQuoteBaseValue>
      <LegData>
        <Payer>false</Payer>
        <LegType>Fixed</LegType>
        <Currency>USD</Currency>
        <PaymentConvention>Unadjusted</PaymentConvention>
        <DayCounter>Actual/Actual (ICMA)</DayCounter>
        <Notionals>
          <Notional>100.00</Notional>
        </Notionals>
        <ScheduleData>
          <Rules>
            <StartDate>{issue_iso}</StartDate>
            <EndDate>{mat_iso}</EndDate>
            <Tenor>6M</Tenor>
            <Calendar>NullCalendar</Calendar>
            <Convention>Unadjusted</Convention>
            <TermConvention>Unadjusted</TermConvention>
            <Rule>Backward</Rule>
            <EndOfMonth>{eom}</EndOfMonth>{first_line}
          </Rules>
        </ScheduleData>
        <FixedLegData>
          <Rates>
            <Rate>{cpn_dec:.6f}</Rate>
          </Rates>
        </FixedLegData>
      </LegData>
      <SubType>GOVT</SubType>
      <PriceType>Clean</PriceType>
    </BondReferenceData>
  </ReferenceDatum>
</ReferenceData>
"""
        return filename, xml

    if sec_type == "FRN":
        spread_pct = float(sec["spread_pct"])
        spread_dec = spread_pct / 100.0
        filename = f"UST_FLR_{mat_tok}_GOVT-{isin}.xml"
        eom = "true" if _is_month_end(sec["maturity_date"]) else "false"
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<ReferenceData
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xsi:noNamespaceSchemaLocation="../../bond-data/schema/ore/input.xsd">
  <ReferenceDatum id="{isin}">
    <Type>Bond</Type>
    <BondReferenceData>
      <!-- United States Treasury FRN (13W T-Bill + {spread_pct * 100:.1f} bps) due {mat_iso} (CUSIP {cusip}) -->
      <!-- Source: Auto-synced from U.S. Treasury Fiscal Data API (auctions_query); Issued {issue_iso} -->
      <!-- Structure: Floating-rate US Treasury (USD-TBILL-13W); quarterly A360; 0% floor; US-GOV T+1 -->
      <IssuerId>USGOV</IssuerId>
      <SettlementDays>1</SettlementDays>
      <Calendar>US-GOV</Calendar>
      <IssueDate>{issue_iso}</IssueDate>
      <PriceQuoteMethod>PERCENTAGE_OF_PAR</PriceQuoteMethod>
      <PriceQuoteBaseValue>1</PriceQuoteBaseValue>
      <LegData>
        <Payer>false</Payer>
        <LegType>Floating</LegType>
        <Currency>USD</Currency>
        <PaymentConvention>Following</PaymentConvention>
        <DayCounter>A360</DayCounter>
        <Notionals>
          <Notional>100.00</Notional>
        </Notionals>
        <ScheduleData>
          <Rules>
            <StartDate>{issue_iso}</StartDate>
            <EndDate>{mat_iso}</EndDate>
            <Tenor>3M</Tenor>
            <Calendar>US-GOV</Calendar>
            <Convention>Unadjusted</Convention>
            <TermConvention>Unadjusted</TermConvention>
            <Rule>Backward</Rule>
            <EndOfMonth>{eom}</EndOfMonth>
          </Rules>
        </ScheduleData>
        <FloatingLegData>
          <Index>USD-TBILL-13W</Index>
          <IsInArrears>true</IsInArrears>
          <Lookback>0D</Lookback>
          <ObservationShift>false</ObservationShift>
          <RateCutoff>2</RateCutoff>
          <IsAveraged>true</IsAveraged>
          <IncludeSpread>false</IncludeSpread>
          <Spreads>
            <Spread>{spread_dec:.6f}</Spread>
          </Spreads>
          <Floors>
            <Floor>0.00</Floor>
          </Floors>
          <Gearings>
            <Gearing>1.0</Gearing>
          </Gearings>
        </FloatingLegData>
      </LegData>
      <SubType>GOVT</SubType>
      <PriceType>Clean</PriceType>
    </BondReferenceData>
  </ReferenceDatum>
</ReferenceData>
"""
        return filename, xml

    if sec_type == "TIPS":
        cpn_pct = float(sec["int_rate_pct"])
        cpn_dec = cpn_pct / 100.0
        base_cpi = float(sec["base_cpi"])
        cpn_tok = _fmt_coupon_token(cpn_pct)
        filename = f"UST_TIPS_{cpn_tok}_{mat_tok}_GOVT-{isin}.xml"
        first_cpn: date | None = sec.get("first_coupon_date")
        first_line = ""
        if first_cpn is not None and sec["issue_date"] < first_cpn < sec["maturity_date"]:
            days_first = (first_cpn - sec["issue_date"]).days
            if abs(days_first - 182) > 7:
                first_line = f"\n            <FirstDate>{first_cpn.isoformat()}</FirstDate>"
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<ReferenceData
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xsi:noNamespaceSchemaLocation="../../bond-data/schema/ore/input.xsd">
  <ReferenceDatum id="{isin}">
    <Type>Bond</Type>
    <BondReferenceData>
      <!-- United States Treasury Inflation-Protected Security (TIPS) {cpn_pct:.3f}% due {mat_iso} (CUSIP {cusip}, {term_lbl}) -->
      <!-- Source: Auto-synced from U.S. Treasury Fiscal Data API (auctions_query); Dated {issue_iso}; Base CPI-U {base_cpi:.5f} -->
      <!-- Structure: Inflation-linked TIPS (ORE CPI leg, USCPI 3M-lag linear, 100 par deflation floor); semi-annual Act/Act ICMA -->
      <IssuerId>USGOV</IssuerId>
      <SettlementDays>1</SettlementDays>
      <Calendar>US-GOV</Calendar>
      <IssueDate>{issue_iso}</IssueDate>
      <PriceQuoteMethod>PERCENTAGE_OF_PAR</PriceQuoteMethod>
      <PriceQuoteBaseValue>1</PriceQuoteBaseValue>
      <LegData>
        <Payer>false</Payer>
        <LegType>CPI</LegType>
        <Currency>USD</Currency>
        <PaymentConvention>Unadjusted</PaymentConvention>
        <DayCounter>Actual/Actual (ICMA)</DayCounter>
        <Notionals>
          <Notional>100.00</Notional>
        </Notionals>
        <ScheduleData>
          <Rules>
            <StartDate>{issue_iso}</StartDate>
            <EndDate>{mat_iso}</EndDate>
            <Tenor>6M</Tenor>
            <Calendar>NullCalendar</Calendar>
            <Convention>Unadjusted</Convention>
            <TermConvention>Unadjusted</TermConvention>
            <Rule>Backward</Rule>
            <EndOfMonth>false</EndOfMonth>{first_line}
          </Rules>
        </ScheduleData>
        <CPILegData>
          <Index>USCPI</Index>
          <Rates>
            <Rate>{cpn_dec:.6f}</Rate>
          </Rates>
          <BaseCPI>{base_cpi:.5f}</BaseCPI>
          <ObservationLag>3M</ObservationLag>
          <Interpolation>Linear</Interpolation>
          <SubtractInflationNotional>false</SubtractInflationNotional>
          <FinalFlowFloor>100.0</FinalFlowFloor>
        </CPILegData>
      </LegData>
      <SubType>GOVT</SubType>
      <PriceType>Clean</PriceType>
    </BondReferenceData>
  </ReferenceDatum>
</ReferenceData>
"""
        return filename, xml

    raise ValueError(f"Unsupported Treasury security_type: {sec_type!r}")


def prune_matured_synced_treasuries(
    treasuries_dir: Path,
    as_of: date | None = None,
    prune_after_days: int = 7,
) -> list[str]:
    """Delete ONLY matured XML files inside `treasuries_dir` older than `prune_after_days`.

    Returns list of pruned ISINs. Never touches `bond-data/bonds/`.
    """
    if not treasuries_dir.exists():
        return []
    today = as_of or date.today()
    cutoff = today - timedelta(days=max(0, int(prune_after_days)))
    pruned_isins: list[str] = []

    for xml_path in sorted(treasuries_dir.glob("*.xml")):
        m = _FNAME_MAT_RE.search(xml_path.name)
        mat_d: date | None = None
        isin: str | None = None
        if m:
            ymd, isin = m.group(1), m.group(2).upper()
            try:
                mat_d = date(int(ymd[0:4]), int(ymd[4:6]), int(ymd[6:8]))
            except ValueError:
                mat_d = None
        if mat_d is None:
            try:
                parsed = parse_ore_bond_file(xml_path)
                mat_d = parsed.maturity_date
                isin = parsed.isin.upper()
            except Exception:
                continue
        if mat_d is not None and mat_d < cutoff:
            xml_path.unlink(missing_ok=True)
            if isin:
                pruned_isins.append(isin)
    return pruned_isins


def sync_us_treasuries(
    treasuries_dir: Path,
    curated_isins: set[str] | None = None,
    as_of: date | None = None,
    prune_after_days: int = 7,
    include_bills: bool = True,
    include_notes_bonds: bool = True,
    include_frns: bool = True,
    include_tips: bool = True,
    otr_only_notes_bonds: bool = True,
    validate_xml: bool = True,
    timeout: float = 15.0,
    fetcher: Callable[[str], dict[str, Any]] | None = None,
    ql_lock: Any | None = None,
) -> dict[str, Any]:
    """Sync active U.S. Treasuries into `treasuries_dir` and safely prune matured bills.

    Args:
      treasuries_dir: Ephemeral gitignored directory (`data/treasuries`).
      curated_isins: ISINs already present in `bond-data/bonds/` (skipped from file overwrite;
                     still eligible for OTR manifest references!).
      prune_after_days: Grace period after maturity before removing synced XMLs (default 7d).
      otr_only_notes_bonds: When True (default), writes all active Bills + OTR Notes/Bonds/FRNs
                            so the synced folder stays lean (~60-75 files instead of 400+ off-the-run notes).
    """
    today = as_of or date.today()
    curated_u = {i.upper() for i in (curated_isins or set())}
    treasuries_dir.mkdir(parents=True, exist_ok=True)

    raw_records = fetch_active_treasury_auctions(
        as_of=today,
        prune_after_days=prune_after_days,
        timeout=timeout,
        fetcher=fetcher,
    )
    secs_by_isin, otr_by_tenor = consolidate_auctions(
        raw_records,
        as_of=today,
        prune_after_days=prune_after_days,
        include_bills=include_bills,
        include_notes_bonds=include_notes_bonds,
        include_frns=include_frns,
        include_tips=include_tips,
    )

    added = 0
    updated = 0
    unchanged = 0
    skipped_curated = 0
    invalid: list[dict[str, str]] = []
    synced_isins: list[str] = []

    for isin, sec in sorted(secs_by_isin.items(), key=lambda kv: (kv[1]["maturity_date"], kv[0])):
        sec_type = sec["security_type"]
        if otr_only_notes_bonds and sec_type in {"Note", "Bond", "FRN", "TIPS"} and not sec.get("is_otr"):
            continue

        if isin in curated_u:
            skipped_curated += 1
            synced_isins.append(isin)
            continue

        filename, xml_text = render_treasury_xml(sec)
        target = treasuries_dir / filename

        # Remove any stale filename for the same ISIN inside treasuries_dir (e.g., coupon updated)
        for dup in treasuries_dir.glob(f"*-{isin}.xml"):
            if dup != target:
                dup.unlink(missing_ok=True)

        existed = target.exists()
        if existed and target.read_text(encoding="utf-8") == xml_text:
            unchanged += 1
            synced_isins.append(isin)
            continue

        tmp = treasuries_dir / f".tmp_{filename}"
        tmp.write_text(xml_text, encoding="utf-8")
        try:
            if validate_xml:
                if ql_lock is not None:
                    with ql_lock:
                        parsed = parse_ore_bond_file(tmp)
                else:
                    parsed = parse_ore_bond_file(tmp)
                if parsed.validation.status == "ERROR":
                    raise ValueError("; ".join(parsed.validation.errors))
            tmp.replace(target)
            if existed:
                updated += 1
            else:
                added += 1
            synced_isins.append(isin)
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            invalid.append({"isin": isin, "error": str(exc)})

    pruned_isins = prune_matured_synced_treasuries(
        treasuries_dir,
        as_of=today,
        prune_after_days=prune_after_days,
    )

    # Deduplicated ordered OTR ISIN list (4W -> 30Y -> 2Y FRN)
    otr_isins: list[str] = []
    for tenor in OTR_TENOR_ORDER:
        isin = otr_by_tenor.get(tenor)
        if isin and isin not in otr_isins:
            otr_isins.append(isin)

    # Ordered active Bills (by maturity) for convenience
    active_bill_isins = [
        isin
        for isin, sec in sorted(secs_by_isin.items(), key=lambda kv: (kv[1]["maturity_date"], kv[0]))
        if sec["security_type"] == "Bill" and sec["maturity_date"] > today
    ]

    manifest = {
        "synced_at": _now_utc_iso(),
        "as_of": today.isoformat(),
        "prune_after_days": prune_after_days,
        "otr_isins": otr_isins,
        "otr_by_tenor": otr_by_tenor,
        "active_bill_isins": active_bill_isins,
        "all_synced_isins": synced_isins,
        "counts": {
            "fetched_records": len(raw_records),
            "consolidated_securities": len(secs_by_isin),
            "added": added,
            "updated": updated,
            "unchanged": unchanged,
            "skipped_curated": skipped_curated,
            "pruned": len(pruned_isins),
            "invalid": len(invalid),
            "otr_count": len(otr_isins),
            "active_bills": len(active_bill_isins),
        },
        "pruned_isins": pruned_isins,
        "invalid": invalid,
    }
    (treasuries_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def load_treasury_manifest(
    treasuries_dir: Path,
    loaded_bonds: dict[str, ParsedBond] | None = None,
    as_of: date | None = None,
) -> dict[str, Any]:
    """Load synced Treasury manifest, falling back gracefully to curated US Treasuries if unsynced."""
    today = as_of or date.today()
    manifest_path = treasuries_dir / "manifest.json"
    loaded = loaded_bonds or {}

    if manifest_path.exists():
        try:
            m = json.loads(manifest_path.read_text(encoding="utf-8"))
            # Filter to ISINs actually loaded in BondRepository and not matured
            otr_live = [
                isin
                for isin in (m.get("otr_isins") or [])
                if isin in loaded and (loaded[isin].maturity_date is None or loaded[isin].maturity_date > today)
            ]
            if otr_live:
                m["otr_isins"] = otr_live
                m["source"] = "treasury_sync"
                return m
        except Exception:
            pass

    # Offline / first-boot fallback: collect curated USGOV bonds (T-Bills, Notes, Bonds, FRNs, STRIPS)
    curated_ust: list[tuple[date, str]] = []
    for isin, b in loaded.items():
        if b.issuer_id.upper() in {"USGOV", "UST", "US TREASURY"} and b.maturity_date is not None and b.maturity_date > today:
            curated_ust.append((b.maturity_date, isin))
    curated_ust.sort(key=lambda x: (x[0], x[1]))
    fallback_isins = [isin for _, isin in curated_ust]
    return {
        "synced_at": None,
        "as_of": today.isoformat(),
        "source": "curated_fallback",
        "otr_isins": fallback_isins,
        "otr_by_tenor": {},
        "active_bill_isins": [
            isin for isin in fallback_isins if loaded[isin].is_zero_coupon and (loaded[isin].maturity_date - today).days <= 370
        ],
        "all_synced_isins": fallback_isins,
        "counts": {
            "otr_count": len(fallback_isins),
            "active_bills": sum(
                1 for isin in fallback_isins if loaded[isin].is_zero_coupon and (loaded[isin].maturity_date - today).days <= 370
            ),
            "pruned": 0,
        },
    }

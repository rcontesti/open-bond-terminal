"""Tests for Callable & Puttable ORE Bonds, Deterministic YTW/YTC/YTP Engine, and FastAPI/WS integration."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import ORE
from fastapi.testclient import TestClient

from bond_parser import (
    _build_truncated_leg,
    analyze_from_price,
    compute_daily_static,
    parse_ore_bond_file,
    solve_price_fast,
    to_ql_date,
)

CALLABLE_ISINS = [
    "USP7464EAT30",
    "US697660AF56",
    "USP989MJBY67",
    "USP9028NCA74",
    "US879273AV26",
    "USP9659RAB44",
    "US92841RAB69",
]


def _find_xml(isin: str) -> Path:
    matches = list((ROOT / "bond-data" / "bonds").glob(f"*-{isin}.xml"))
    assert len(matches) == 1, f"Expected 1 XML for {isin}, found {matches}"
    return matches[0]


def test_all_callable_xmls_validate_and_parse() -> None:
    for isin in CALLABLE_ISINS:
        parsed = parse_ore_bond_file(_find_xml(isin))
        assert parsed.validation.status == "VALID", (isin, parsed.validation)
        assert not parsed.validation.warnings, (isin, parsed.validation.warnings)
        assert parsed.is_callable is True
        assert parsed.is_puttable is False
        assert len(parsed.call_schedule) >= 3

        st = compute_daily_static(parsed, "2026-12-22")
        assert st["is_callable"] is True
        assert st["next_call_date"] is not None
        assert st["next_call_price"] is not None and st["next_call_price"] > 100.0
    print(f"PASS: test_all_callable_xmls_validate_and_parse ({len(CALLABLE_ISINS)} bonds)")


def test_discount_vs_premium_ytw_switching_and_npv_check() -> None:
    parsed = parse_ore_bond_file(_find_xml("USP7464EAT30"))  # Pampa 7.875% 2034 10NC5

    # Discount price -> Maturity wins (YTW == YTM)
    disc = analyze_from_price(parsed, "2026-12-22", 92.00, guess=0.09)
    assert disc["workout_type"] == "Maturity"
    assert disc["workout_date"] == "2034-12-16"
    assert disc["ytw_street_pct"] == disc["ytm_street_bond_functions_pct"]
    assert disc["ytw_icma_pct"] == disc["ytm_annual_icma_pct"]
    assert disc["mod_dur_worst"] == disc["modified_duration"]
    assert disc["ytc_street_pct"] > disc["ytm_street_bond_functions_pct"]

    # Premium price -> Call wins (YTW == YTC < YTM, duration shrinks sharply)
    prem = analyze_from_price(parsed, "2026-12-22", 108.00, guess=0.06)
    assert prem["workout_type"] == "Call"
    assert prem["workout_date"] == "2029-12-16"
    assert prem["workout_price"] == 103.938
    assert prem["ytw_street_pct"] == prem["ytc_street_pct"]
    assert prem["ytw_street_pct"] < prem["ytm_street_bond_functions_pct"] - 0.30
    assert prem["mod_dur_worst"] < prem["modified_duration"] * 0.55
    assert prem["dv01_worst"] < prem["dv01_per_100_curr"] * 0.55

    # Exact truncated-leg NPV verification at solved YTW
    ql_settle = to_ql_date("2026-12-22")
    ORE.Settings.instance().evaluationDate = ql_settle
    first_call = parsed.call_schedule[0]
    leg = _build_truncated_leg(parsed, ql_settle, first_call.exercise_date, first_call)
    ir = ORE.InterestRate(prem["ytw_street_pct"] / 100.0, parsed.day_counter, parsed.compounding, parsed.frequency)
    npv = float(ORE.CashFlows.npv(leg, ir, False, ql_settle, ql_settle))
    assert abs(npv - prem["dirty_price_orig"]) < 1e-4, (npv, prem["dirty_price_orig"])

    # Fast hot path matches full analyze_from_price
    fast = solve_price_fast(parsed, "2026-12-22", 108.00, compute_risk=True, guess=0.06)
    assert abs(fast["ytw_street_pct"] - prem["ytw_street_pct"]) < 1e-3
    assert abs(fast["ytw_icma_pct"] - prem["ytw_icma_pct"]) < 1e-3
    assert fast["workout_type"] == "Call"
    assert fast["workout_date"] == "2029-12-16"
    assert abs(fast["mod_dur_worst"] - prem["mod_dur_worst"]) < 1e-3
    print("PASS: test_discount_vs_premium_ytw_switching_and_npv_check")


def test_amortizing_multi_step_callable_and_american_notice() -> None:
    parsed = parse_ore_bond_file(_find_xml("USP989MJBY67"))  # YPF 8.25% 2034 (30/30/40 amort + 9NC4)

    # At 108.00 on 2026-12-22, the 2nd step-down call (2030-01-17 @ 102.063) beats the 1st call (2029 @ 104.125)
    res = analyze_from_price(parsed, "2026-12-22", 108.00, guess=0.06)
    assert res["workout_type"] == "Call"
    assert res["workout_date"] == "2030-01-17"
    assert res["workout_price"] == 102.063
    assert len(res["option_yields"]) == 4  # 3 call dates + maturity
    worst_rows = [r for r in res["option_yields"] if r["is_worst"]]
    assert len(worst_rows) == 1 and worst_rows[0]["date"] == "2030-01-17"

    # Inside active American call window (2030-04-15, past 2030-01-17 step @ 102.063):
    # Should evaluate immediate 30-day notice call (2030-05-15) with stub accrued!
    in_win = analyze_from_price(parsed, "2030-04-15", 105.00, guess=0.05)
    assert in_win["workout_type"] == "Call"
    assert in_win["workout_date"] == "2030-05-15"  # 30d notice American call wins when trading above 102.063!
    assert in_win["ytw_street_pct"] < 0.0  # Deep negative YTC when buying at 105 and called in 30d at 102.063
    print("PASS: test_amortizing_multi_step_callable_and_american_notice")


def test_puttable_and_combined_callable_puttable_bond() -> None:
    xml_text = """<?xml version="1.0" encoding="UTF-8"?>
<ReferenceData
    xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
    xsi:noNamespaceSchemaLocation="../schema/ore/input.xsd">
  <ReferenceDatum id="US040114HV54">
    <Type>CallableBond</Type>
    <CallableBondReferenceData>
      <BondData>
        <IssuerId>TESTCP</IssuerId>
        <SettlementDays>1</SettlementDays>
        <Calendar>US</Calendar>
        <IssueDate>2025-06-15</IssueDate>
        <PriceQuoteMethod>PERCENTAGE_OF_PAR</PriceQuoteMethod>
        <PriceQuoteBaseValue>1</PriceQuoteBaseValue>
        <LegData>
          <Payer>false</Payer>
          <LegType>Fixed</LegType>
          <Currency>USD</Currency>
          <PaymentConvention>Unadjusted</PaymentConvention>
          <DayCounter>30/360 (Bond Basis)</DayCounter>
          <Notionals><Notional>100.00</Notional></Notionals>
          <ScheduleData>
            <Rules>
              <StartDate>2025-06-15</StartDate>
              <EndDate>2035-06-15</EndDate>
              <Tenor>6M</Tenor>
              <Calendar>NullCalendar</Calendar>
              <Convention>Unadjusted</Convention>
              <TermConvention>Unadjusted</TermConvention>
              <Rule>Backward</Rule>
              <EndOfMonth>false</EndOfMonth>
            </Rules>
          </ScheduleData>
          <FixedLegData><Rates><Rate>0.0600</Rate></Rates></FixedLegData>
        </LegData>
        <SubType>CORP</SubType>
        <PriceType>Clean</PriceType>
      </BondData>
      <CallData>
        <ScheduleData>
          <Dates>
            <Dates>
              <Date>2030-06-15</Date>
              <Date>2032-03-15</Date>
            </Dates>
          </Dates>
        </ScheduleData>
        <Styles><Style>Bermudan</Style></Styles>
        <Prices>
          <Price>1.0300</Price>
          <Price startDate="2032-03-15">1.0000</Price>
        </Prices>
        <PriceTypes><PriceType>Clean</PriceType></PriceTypes>
        <IncludeAccruals><IncludeAccrual>true</IncludeAccrual></IncludeAccruals>
      </CallData>
      <PutData>
        <ScheduleData>
          <Dates>
            <Dates>
              <Date>2028-06-15</Date>
              <Date>2031-06-15</Date>
            </Dates>
          </Dates>
        </ScheduleData>
        <Styles><Style>Bermudan</Style></Styles>
        <Prices>
          <Price>1.0000</Price>
        </Prices>
        <PriceTypes><PriceType>Clean</PriceType></PriceTypes>
        <IncludeAccruals><IncludeAccrual>true</IncludeAccrual></IncludeAccruals>
      </PutData>
    </CallableBondReferenceData>
  </ReferenceDatum>
</ReferenceData>
"""
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "TESTCP_6p00_20350615_CORP-US040114HV54.xml"
        p.write_text(xml_text)
        parsed = parse_ore_bond_file(p)
        assert parsed.validation.status == "VALID"
        assert parsed.is_callable is True
        assert parsed.is_puttable is True

        # Cheap price (88.00): Put protects downside (YTP >> YTM), while conservative YTW == YTM
        cheap = analyze_from_price(parsed, "2026-12-22", 88.00, guess=0.08)
        assert cheap["workout_type"] == "Maturity"
        assert cheap["ytw_street_pct"] == cheap["ytm_street_bond_functions_pct"]
        assert cheap["best_put_date"] == "2028-06-15"
        assert cheap["ytp_street_pct"] > cheap["ytm_street_bond_functions_pct"] + 5.0

        # Rich price (110.00): Issuer calls -> YTW == YTC < YTM, off-coupon par call 2032-03-15 evaluated cleanly
        rich = analyze_from_price(parsed, "2026-12-22", 110.00, guess=0.04)
        assert rich["workout_type"] == "Call"
        assert rich["ytw_street_pct"] == rich["ytc_street_pct"]
        assert rich["ytw_street_pct"] < rich["ytm_street_bond_functions_pct"]
        assert any(r["date"] == "2032-03-15" and r["option_type"] == "Call" for r in rich["option_yields"])

        # Layer 2 guard: invalid price > 2.5 (e.g. 103.0 instead of 1.03) must fail
        bad_p = Path(td) / "TESTCP_6p00_20350615_CORP-US040114HV54.xml"
        bad_p.write_text(xml_text.replace("<Price>1.0300</Price>", "<Price>103.00</Price>"))
        try:
            parse_ore_bond_file(bad_p)
            raise AssertionError("Expected ValueError for out-of-range ORE <Price> 103.00")
        except ValueError as exc:
            assert "fraction-of-par" in str(exc)
    print("PASS: test_puttable_and_combined_callable_puttable_bond")


def test_api_rest_and_websocket_callable_end_to_end() -> None:
    os.environ["FEED_MODE"] = "mock"
    import api_server

    with TestClient(api_server.app) as client:
        # 1. Bond detail exposes call_schedule
        r_det = client.get("/v1/bonds/USP7464EAT30")
        assert r_det.status_code == 200
        det = r_det.json()
        assert det["is_callable"] is True
        assert len(det["call_schedule"]) == 4
        assert det["call_schedule"][0]["date"] == "2029-12-16"
        assert det["call_schedule"][0]["price_pct"] == 103.938

        # 2. One-off calculate returns YTW, YTC, aliases, workout info, and option_yields
        r_calc = client.post(
            "/v1/analytics/calculate",
            json={
                "isin": "USP7464EAT30",
                "date": "2026-12-22",
                "quote": 108.00,
                "quote_type": "clean_price",
            },
        )
        assert r_calc.status_code == 200
        m = r_calc.json()["metrics"]
        assert m["workout_type"] == "Call"
        assert m["workout_date"] == "2029-12-16"
        assert abs(m["ytw_icma"] - m["ytw_icma_pct"]) < 1e-6
        assert m["ytw_icma"] < m["ytm_icma"]
        assert m["mod_dur_worst"] < m["mod_dur"]
        assert len(m["option_yields"]) == 5

        # 3. WebSocket live stream emits YTW and workout fields
        with client.websocket_connect("/v1/stream/analytics") as ws:
            _ = ws.receive_json()  # initial status
            ws.send_json({"action": "subscribe", "isins": ["USP7464EAT30", "USP989MJBY67"]})
            seen: dict[str, dict] = {}
            for _ in range(25):
                msg = ws.receive_json()
                if msg.get("type") == "analytics_update" and msg.get("isin") in ("USP7464EAT30", "USP989MJBY67"):
                    flds = msg["fields"]
                    if flds.get("bid_ytw_icma") is not None:
                        seen[msg["isin"]] = flds
                if len(seen) == 2:
                    break
            assert len(seen) == 2, f"Missing WS callable ticks: {seen.keys()}"
            for isin, flds in seen.items():
                assert flds["is_callable"] is True
                assert flds["bid_ytw_icma"] is not None
                assert flds["ask_ytw_icma"] is not None
                assert flds["workout_type"] in ("Maturity", "Call")
                assert flds["workout_date"] is not None
                assert flds["mod_dur_worst"] is not None
    print("PASS: test_api_rest_and_websocket_callable_end_to_end")


if __name__ == "__main__":
    test_all_callable_xmls_validate_and_parse()
    test_discount_vs_premium_ytw_switching_and_npv_check()
    test_amortizing_multi_step_callable_and_american_notice()
    test_puttable_and_combined_callable_puttable_bond()
    test_api_rest_and_websocket_callable_end_to_end()
    print("\nALL CALLABLE/PUTTABLE YTW TESTS PASSED!")

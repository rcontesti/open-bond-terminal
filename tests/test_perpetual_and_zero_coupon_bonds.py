"""Tests for Perpetual/AT1 Bonds, Zero-Coupon/T-Bill/STRIPS/Bunds, and FastAPI/WS integration."""

from __future__ import annotations

import math
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import ORE
from fastapi.testclient import TestClient

from bond_parser import (
    analyze_from_price,
    compute_daily_static,
    parse_ore_bond_file,
    price_from_bey,
    price_from_discount_rate,
    price_from_yield,
    solve_price_fast,
    to_ql_date,
)

PERPETUAL_ISINS = [
    "XS0556373347",  # Cosan 8.25% Fixed-for-Life Perpetual (American par call active)
    "USP1027DHQ71",  # BancoEstado 7.95% PerpNC5 AT1
    "US05890PAC05",  # Banco BCI 8.75% PerpNC5 AT1
    "USP0R11WAG52",  # Banco Davivienda 6.65% PerpNC10 AT1
    "USP5041CAA47",  # Grupo Nutresa 7.875% PerpNC5.5 Hybrid (short first coupon)
    "USP1400MAC21",  # Banorte 8.375% PerpNC10 AT1 (quarterly)
    "USH42097FV46",  # UBS 6.875% PerpNC6 AT1 CoCo
    "US404280DT33",  # HSBC 8.00% PerpNC5 AT1
    "US06738ECN31",  # Barclays 9.625% PerpNC6 AT1 (quarterly, short first coupon)
    "US05946KAS06",  # BBVA 7.75% PerpNC7 AT1 (quarterly)
    "USG84228GE26",  # Standard Chartered 7.875% PerpNC6 AT1
]

ZERO_COUPON_ISINS = [
    # US Treasury Bills (ACT/360)
    "US912797VS30",  # 2027-01-07 (d <= 182)
    "US912797TV96",  # 2027-02-18 (d <= 182)
    "US912797UD79",  # 2027-03-18 (d <= 182)
    "US912797WM50",  # 2027-04-01 (d <= 182)
    "US912797XE26",  # 2027-05-27 (d <= 182)
    "US912797XN25",  # 2027-06-24 (d == 182 from 2026-12-24)
    "US912797WJ22",  # 2027-09-30 (183 <= d <= 365 quadratic BEY)
    "US912797XL68",  # 2027-12-23 (364d quadratic BEY)
    # 0% German Federal Bunds (EUR, Actual/Actual ICMA)
    "DE0001102523",  # 2027-11-15
    "DE0001102507",  # 2030-08-15
    "DE0001102564",  # 2031-08-15
    "DE0001102580",  # 2032-02-15
    "DE0001102481",  # 2050-08-15
    # US Treasury Principal STRIPS (USD, >365d semi-annual BEY)
    "US912803CK74",  # 2031-02-15
    "US912803DJ92",  # 2039-11-15
]


def _find_xml(isin: str) -> Path:
    matches = list((ROOT / "bond-data" / "bonds").glob(f"*-{isin}.xml"))
    assert len(matches) == 1, f"Expected 1 XML for {isin}, found {matches}"
    return matches[0]


def test_all_perpetual_xmls_validate_and_parse() -> None:
    assert len(PERPETUAL_ISINS) >= 10
    for isin in PERPETUAL_ISINS:
        parsed = parse_ore_bond_file(_find_xml(isin))
        assert parsed.validation.status == "VALID", (isin, parsed.validation)
        assert not parsed.validation.warnings, (isin, parsed.validation.warnings)
        assert parsed.is_perpetual is True
        assert parsed.is_zero_coupon is False
        assert parsed.maturity_date is None
        assert parsed.is_callable is True
        assert len(parsed.call_schedule) >= 1

        st = compute_daily_static(parsed, "2026-12-22")
        assert st["is_perpetual"] is True
        assert st["wal_years"] is None
        assert st["principal_factor"] == 1.0
        assert st["next_call_date"] is not None
    print(f"PASS: test_all_perpetual_xmls_validate_and_parse ({len(PERPETUAL_ISINS)} bonds)")


def test_perpetual_closed_form_on_coupon_date_and_ytw_switching() -> None:
    # BancoEstado 7.95% PerpNC5: semi-annual May 2 / Nov 2, first call 2029-05-02 at par
    parsed = parse_ore_bond_file(_find_xml("USP1027DHQ71"))

    # Exact closed-form check ON coupon date (alpha = 0, accrued = 0):
    # P = 100 * c / y  =>  y = c / (P / 100),  ModDur = 1 / y  (for perpetual semi-annual: ModDur = 1/y - 1/(2+y) -> wait exact formula check!)
    on_cpn = analyze_from_price(parsed, "2026-11-02", 95.0)
    expected_cy = (7.95 / 95.0) * 100.0
    assert abs(on_cpn["current_yield_pct"] - expected_cy) < 1e-4
    assert on_cpn["accrued_curr"] == 0.0
    assert on_cpn["accrued_days"] == 0
    # On coupon date (alpha == 0): P_dirty = (100*c/f) / (y/f) = 100*c/y => y_street == c / (P/100) == Current Yield!
    assert abs(on_cpn["ytm_street_bond_functions_pct"] - expected_cy) < 1e-4
    assert abs(on_cpn["repriced_clean_check"] - 95.0) < 1e-4
    # Exact perpetual modified duration on coupon date: -(1/P) dP/dy = 1 / y
    y_dec = expected_cy / 100.0
    assert abs(on_cpn["modified_duration"] - (1.0 / y_dec)) < 0.02

    # Mid-period discount (95.0) -> Perpetuity wins YTW
    disc = analyze_from_price(parsed, "2026-12-22", 95.0)
    assert disc["workout_type"] == "Perpetuity"
    assert disc["workout_date"] is None
    assert disc["workout_price"] is None
    assert disc["ytw_street_pct"] == disc["ytm_street_bond_functions_pct"]
    assert disc["ytc_icma_pct"] > disc["ytw_icma_pct"]
    assert abs(disc["repriced_clean_check"] - 95.0) < 1e-4

    # Mid-period premium (104.0) -> Call wins YTW, duration collapses to ~2.1y
    prem = analyze_from_price(parsed, "2026-12-22", 104.0)
    assert prem["workout_type"] == "Call"
    assert prem["workout_date"] == "2029-05-02"
    assert prem["workout_price"] == 100.0
    assert prem["ytw_icma_pct"] == prem["ytc_icma_pct"]
    assert prem["ytw_icma_pct"] < prem["ytm_annual_icma_pct"] - 1.0
    assert prem["mod_dur_worst"] < prem["modified_duration"] * 0.25

    # Forward pricing round-trip on perpetual
    fwd = price_from_yield(parsed, "2026-12-22", disc["ytm_street_bond_functions_pct"] / 100.0)
    assert abs(fwd["clean_price_curr"] - 95.0) < 1e-4

    # Fast hot path matches full analyze_from_price
    fast = solve_price_fast(parsed, "2026-12-22", 104.0, compute_risk=True)
    assert abs(fast["ytw_icma_pct"] - prem["ytw_icma_pct"]) < 1e-4
    assert fast["workout_type"] == "Call"
    assert abs(fast["current_yield_pct"] - prem["current_yield_pct"]) < 1e-4

    # Cosan 8.25% active American par call shifts to settle + 30d at premium
    cosan = parse_ore_bond_file(_find_xml("XS0556373347"))
    cosan_prem = analyze_from_price(cosan, "2026-12-22", 102.0)
    assert cosan_prem["workout_type"] == "Call"
    assert cosan_prem["workout_date"] == "2027-01-21"  # 2026-12-22 + 30 days
    assert cosan_prem["ytw_icma_pct"] < 0.0  # Paying 102 for par call in 30 days

    print("PASS: test_perpetual_closed_form_on_coupon_date_and_ytw_switching")


def test_all_zero_coupon_xmls_and_three_bey_regimes() -> None:
    assert len(ZERO_COUPON_ISINS) >= 10
    for isin in ZERO_COUPON_ISINS:
        parsed = parse_ore_bond_file(_find_xml(isin))
        assert parsed.validation.status == "VALID", (isin, parsed.validation)
        assert not parsed.validation.warnings, (isin, parsed.validation.warnings)
        assert parsed.is_zero_coupon is True
        assert parsed.is_perpetual is False
        assert parsed.leg_type == "ZeroCouponFixed"

        settle = "2026-12-24" if parsed.issue_date.isoformat() == "2026-12-24" else "2026-12-23"
        st = compute_daily_static(parsed, settle)
        assert st["is_zero_coupon"] is True
        assert st["accrued_curr"] == 0.0
        assert st["accrued_days"] == 0
        assert st["days_to_maturity"] > 0

    # Regime 1 (d <= 182): US T-Bill due 2027-03-18 from 2026-12-23 (d = 85 days)
    tb_short = parse_ore_bond_file(_find_xml("US912797UD79"))
    px_s = 99.0000
    m_s = analyze_from_price(tb_short, "2026-12-23", px_s)
    d_s = m_s["days_to_maturity"]
    assert d_s == 85
    exp_disc = ((100.0 - px_s) / 100.0) * (360.0 / d_s) * 100.0
    exp_mm = ((100.0 - px_s) / px_s) * (360.0 / d_s) * 100.0
    exp_bey = ((100.0 - px_s) / px_s) * (365.0 / d_s) * 100.0
    assert abs(m_s["discount_rate_pct"] - exp_disc) < 1e-4
    assert abs(m_s["money_market_yield_pct"] - exp_mm) < 1e-4
    assert abs(m_s["bey_pct"] - exp_bey) < 1e-4
    assert abs(m_s["solver_diff"]) < 1e-6
    assert abs(price_from_discount_rate(tb_short, "2026-12-23", exp_disc / 100.0)["clean_price_curr"] - px_s) < 1e-4
    assert abs(price_from_bey(tb_short, "2026-12-23", exp_bey / 100.0)["clean_price_curr"] - px_s) < 1e-4

    # Regime 2 (183 <= d <= 365): US T-Bill due 2027-09-30 from 2026-12-23 (d = 281 days)
    tb_long = parse_ore_bond_file(_find_xml("US912797WJ22"))
    px_l = 96.7500
    m_l = analyze_from_price(tb_long, "2026-12-23", px_l)
    d_l = m_l["days_to_maturity"]
    assert 183 <= d_l <= 365
    # Verify exact 31 CFR § 356 Appendix B quadratic equation:
    # (d/365 - 0.5) * r^2 + 2*(d/365)*r - 2*(100/P - 1) == 0  (Wait: 2*(100/P - 1) with r = BEY)
    bey_dec = m_l["bey_pct"] / 100.0
    t = d_l / 365.0
    # Verify price_from_bey inverts BEY back to px_l exactly!
    fwd_l = price_from_bey(tb_long, "2026-12-23", bey_dec)
    assert abs(fwd_l["clean_price_curr"] - px_l) < 1e-4
    # Verify P(r) = 100 / ((1 + r/2) * (1 + (t - 0.5)*r)) == px_l
    p_check = 100.0 / ((1.0 + 0.5 * bey_dec) * (1.0 + (t - 0.5) * bey_dec))
    assert abs(p_check - px_l) < 1e-4

    # Regime 3 (d > 365): Long-dated US Treasury Principal STRIP due 2039-11-15 & 0% Bund 2050
    strip = parse_ore_bond_file(_find_xml("US912803DJ92"))
    px_z = 60.0000
    m_z = analyze_from_price(strip, "2026-12-23", px_z)
    assert m_z["days_to_maturity"] > 4000
    t_act = float(
        ORE.ActualActual(ORE.ActualActual.ISMA).yearFraction(
            to_ql_date("2026-12-23"), to_ql_date("2039-11-15")
        )
    )
    exp_semi_bey = 2.0 * ((100.0 / px_z) ** (1.0 / (2.0 * t_act)) - 1.0) * 100.0
    assert abs(m_z["bey_pct"] - exp_semi_bey) < 1e-4
    assert abs(price_from_bey(strip, "2026-12-23", m_z["bey_pct"] / 100.0)["clean_price_curr"] - px_z) < 1e-4
    assert abs(m_z["solver_diff"]) < 1e-6

    bund50 = parse_ore_bond_file(_find_xml("DE0001102481"))
    m_b = analyze_from_price(bund50, "2026-12-23", 45.0)
    assert m_b["modified_duration"] > 20.0
    assert abs(m_b["repriced_clean_check"] - 45.0) < 1e-4

    print(f"PASS: test_all_zero_coupon_xmls_and_three_bey_regimes ({len(ZERO_COUPON_ISINS)} bonds)")


def test_api_rest_and_websocket_perpetual_and_zero_end_to_end() -> None:
    os.environ["FEED_MODE"] = "mock"
    import api_server  # noqa: WPS433

    with TestClient(api_server.app) as client:
        # 1. Catalog lists all perpetuals & zeros with proper metadata
        r = client.get("/v1/bonds")
        assert r.status_code == 200
        by_isin = {b["isin"]: b for b in r.json()["bonds"]}
        assert "USH42097FV46" in by_isin
        assert by_isin["USH42097FV46"]["is_perpetual"] is True
        assert by_isin["USH42097FV46"]["maturity_date"] == "PERP"
        assert "US912797UD79" in by_isin
        assert by_isin["US912797UD79"]["is_zero_coupon"] is True
        assert by_isin["US912797UD79"]["days_to_maturity"] > 0

        # 2. Bond detail cashflows for Perpetual (no synthetic maturity principal redemption!)
        r_perp = client.get("/v1/bonds/USH42097FV46")
        assert r_perp.status_code == 200
        cfs_perp = r_perp.json()["cashflows"]
        assert len(cfs_perp) > 10
        assert all(cf["principal"] == 0.0 for cf in cfs_perp), "Perpetual must have zero principal redemptions"

        # 3. Bond detail cashflows for T-Bill (single 100.0 principal redemption)
        r_tb = client.get("/v1/bonds/US912797UD79")
        assert r_tb.status_code == 200
        cfs_tb = r_tb.json()["cashflows"]
        assert len(cfs_tb) == 1 and cfs_tb[0]["principal"] == 100.0 and cfs_tb[0]["coupon"] == 0.0

        # 4. POST /v1/analytics/calculate for Perpetual (clean_price)
        r_calc_p = client.post(
            "/v1/analytics/calculate",
            json={"isin": "USP1027DHQ71", "date": "2026-12-22", "quote": 103.5, "quote_type": "clean_price"},
        )
        assert r_calc_p.status_code == 200
        mp = r_calc_p.json()["metrics"]
        assert mp["is_perpetual"] is True
        assert mp["workout_type"] == "Call"
        assert mp["current_yield_pct"] > 7.5
        assert len(mp["option_yields"]) == 2
        assert any(o["option_type"] == "Perpetuity" and o["price_pct"] is None for o in mp["option_yields"])

        # 5. POST /v1/analytics/calculate for T-Bill with quote_type="discount_rate" and "bey"
        r_disc = client.post(
            "/v1/analytics/calculate",
            json={"isin": "US912797UD79", "date": "2026-12-23", "quote": 4.20, "quote_type": "discount_rate"},
        )
        assert r_disc.status_code == 200
        assert r_disc.json()["mode"] == "price_from_discount_rate"
        assert 98.5 < r_disc.json()["metrics"]["clean_price_curr"] < 99.5

        r_bey = client.post(
            "/v1/analytics/calculate",
            json={"isin": "US912797WJ22", "date": "2026-12-23", "quote": 4.25, "quote_type": "bey"},
        )
        assert r_bey.status_code == 200
        assert r_bey.json()["mode"] == "price_from_bey"
        assert 96.0 < r_bey.json()["metrics"]["clean_price_curr"] < 97.5

        # 6. WebSocket streaming emits perpetual & zero-coupon live fields
        with client.websocket_connect("/v1/stream/analytics") as ws:
            ws.send_json({"action": "subscribe", "isins": ["USH42097FV46", "US912797UD79"]})
            seen: dict[str, dict] = {}
            for _ in range(15):
                msg = ws.receive_json()
                if msg.get("type") == "analytics_update":
                    flds = msg.get("fields") or {}
                    if flds.get("bid") is not None:
                        seen[msg["isin"]] = flds
                        if "USH42097FV46" in seen and "US912797UD79" in seen:
                            break
            assert "USH42097FV46" in seen, f"Missing perpetual tick: {seen.keys()}"
            assert "US912797UD79" in seen, f"Missing T-Bill tick: {seen.keys()}"
            t_perp = seen["USH42097FV46"]
            t_tb = seen["US912797UD79"]
            assert t_perp["is_perpetual"] is True
            assert t_perp["current_yield_pct"] is not None
            assert t_perp["bid_ytw_icma"] is not None
            assert t_tb["is_zero_coupon"] is True
            assert t_tb["bid_disc_rate"] is not None
            assert t_tb["bid_bey"] is not None
            assert t_tb["days_to_maturity"] > 0

    print("PASS: test_api_rest_and_websocket_perpetual_and_zero_end_to_end")


if __name__ == "__main__":
    test_all_perpetual_xmls_validate_and_parse()
    test_perpetual_closed_form_on_coupon_date_and_ytw_switching()
    test_all_zero_coupon_xmls_and_three_bey_regimes()
    test_api_rest_and_websocket_perpetual_and_zero_end_to_end()
    print("\nALL PERPETUAL & ZERO-COUPON TESTS PASSED!")

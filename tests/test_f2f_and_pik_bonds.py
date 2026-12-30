"""Tests for Fixed-to-Floating Multi-Leg Bonds, PIK & PIK-Toggle Bonds, and FastAPI/WS integration."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from bond_parser import (
    analyze_from_price,
    compute_daily_static,
    parse_ore_bond_file,
    price_from_discount_margin,
    price_from_yield,
    solve_price_fast,
)

F2F_ISINS = [
    "US38141GB292",  # Goldman Sachs 5.049% 6NC5 (SOFR+121)
    "US46647PBE51",  # JPMorgan 2.739% 11NC10 (SOFR+151)
    "US06051GNA30",  # Bank of America 4.695% 6NC5 (SOFR+104)
    "US61747YFE05",  # Morgan Stanley 5.250% 11NC10 (SOFR+187)
    "US06738ECK91",  # Barclays 6.490% 6NC5 (SOFR+222)
    "US06738ECP88",  # Barclays 5.674% 4NC3 (SOFR+149, flips 2027-03-12)
]

PIK_TOGGLE_ISINS = [
    "US12878AAA97",  # Calderys 11.75% / 12.50% USD PIK Toggle 2028
    "XS3049411971",  # LHMC Finco 2 8.625% / 9.375% EUR PIK Toggle 2030
    "XS2905387697",  # IHO Verwaltungs 7.00% / 7.75% EUR PIK Toggle 2031
    "US00191AAD81",  # ARD Finance 6.50% / 7.25% USD PIK Toggle 2027
]

CONTRACTUAL_PIK_ISIN = "US53222MAC64"  # Light SESA 2.26% 2nd Lien PIK/Cash + Amortizer 2037


def _find_xml(isin: str) -> Path:
    matches = list((ROOT / "bond-data" / "bonds").glob(f"*-{isin}.xml"))
    assert len(matches) == 1, f"Expected 1 XML for {isin}, found {matches}"
    return matches[0]


def test_all_f2f_xmls_validate_and_pre_vs_post_flip() -> None:
    for isin in F2F_ISINS:
        parsed = parse_ore_bond_file(_find_xml(isin))
        assert parsed.validation.status == "VALID", (isin, parsed.validation)
        assert not parsed.validation.warnings, (isin, parsed.validation.warnings)
        assert parsed.leg_type == "FixedToFloating"
        assert parsed.is_fixed_to_floating is True
        assert parsed.flip_date is not None
        assert parsed.floating is not None
        assert parsed.is_callable is True

        st = compute_daily_static(parsed, "2026-12-23")
        assert st["is_fixed_to_floating"] is True
        assert st["flip_date"] == parsed.flip_date.isoformat()
        assert st["index_name"] == "USD-SOFR"
        assert st["quoted_margin_bps"] is not None and st["quoted_margin_bps"] > 50.0

    # Barclays 5.674% 4NC3 (flips 2027-03-12): test BEFORE flip vs AFTER flip!
    barc = parse_ore_bond_file(_find_xml("US06738ECP88"))

    # Pre-flip (2026-12-23): multi-leg YTM + exact YTC to flip date; sensitive to SOFR index override
    pre_lo = analyze_from_price(barc, "2026-12-23", 100.0, index_rate=0.0300)
    pre_hi = analyze_from_price(barc, "2026-12-23", 100.0, index_rate=0.0600)
    assert pre_lo["in_floating_period"] is False
    assert abs(pre_lo["solver_diff"]) < 1e-6
    assert abs(pre_lo["repriced_clean_check"] - 100.0) < 1e-4
    # Higher post-flip SOFR raises projected floating tail coupons -> higher YTM at same price
    assert pre_hi["ytm_annual_icma_pct"] > pre_lo["ytm_annual_icma_pct"] + 1.5
    # YTC to flip date depends ONLY on fixed leg -> identical regardless of SOFR override!
    assert abs(pre_hi["ytc_icma_pct"] - pre_lo["ytc_icma_pct"]) < 1e-4

    # Post-flip (2027-04-01 >= 2027-03-12): automatically transitions to full FRN Discount Margin engine!
    post = analyze_from_price(barc, "2027-04-01", 99.75, index_rate=0.0430)
    assert post["in_floating_period"] is True
    assert post["leg_type"] == "FixedToFloating"
    assert post["discount_margin_bps"] > 149.0  # Discount price -> DM > QM (149 bps)
    assert abs(post["repriced_clean_check"] - 99.75) < 1e-4
    assert abs(post["rate_duration"]) < 0.15  # Near-zero rate duration once floating on SOFR!
    fwd_dm = price_from_discount_margin(barc, "2027-04-01", post["discount_margin_bps"] / 10000.0, index_rate=0.0430)
    assert abs(fwd_dm["clean_price_curr"] - 99.75) < 1e-4

    # Fast hot path matches full analyze_from_price both pre-flip and post-flip
    fast_pre = solve_price_fast(barc, "2026-12-23", 101.0, compute_risk=True)
    full_pre = analyze_from_price(barc, "2026-12-23", 101.0)
    assert abs(fast_pre["ytm_icma_pct"] - full_pre["ytm_annual_icma_pct"]) < 1e-3
    assert abs(fast_pre["ytw_icma_pct"] - full_pre["ytw_icma_pct"]) < 1e-3

    fast_post = solve_price_fast(barc, "2027-04-01", 99.75, compute_risk=True, index_rate=0.0430)
    assert abs(fast_post["dm_bps"] - post["discount_margin_bps"]) < 0.05

    print(f"PASS: test_all_f2f_xmls_validate_and_pre_vs_post_flip ({len(F2F_ISINS)} bonds)")


def test_all_pik_and_pik_toggle_xmls_and_elections() -> None:
    # 1. PIK-Toggle bonds: Cash vs PIK capitalization election
    for isin in PIK_TOGGLE_ISINS:
        parsed = parse_ore_bond_file(_find_xml(isin))
        assert parsed.validation.status == "VALID", (isin, parsed.validation)
        assert not parsed.validation.warnings, (isin, parsed.validation.warnings)
        assert parsed.is_pik is True
        assert parsed.is_pik_toggle is True
        assert parsed.pik_stepup_bps == 75.0

        m_cash = analyze_from_price(parsed, "2026-12-23", 98.5, pik_election="cash")
        m_pik = analyze_from_price(parsed, "2026-12-23", 98.5, pik_election="pik")
        assert abs(m_cash["solver_diff"]) < 1e-6
        assert abs(m_pik["solver_diff"]) < 1e-6
        assert abs(m_cash["repriced_clean_check"] - 98.5) < 1e-4
        assert abs(m_pik["repriced_clean_check"] - 98.5) < 1e-4
        assert m_cash["final_accreted_factor"] == 1.0
        assert m_pik["final_accreted_factor"] > 1.03
        # PIK adds +75 bps step-up AND zero interim cashflows -> higher YTM and longer duration!
        assert m_pik["ytm_street_bond_functions_pct"] > m_cash["ytm_street_bond_functions_pct"] + 0.50
        assert m_pik["modified_duration"] >= m_cash["modified_duration"]

        # Exact forward pricing round-trip under PIK election
        fwd_pik = price_from_yield(
            parsed, "2026-12-23", m_pik["ytm_street_bond_functions_pct"] / 100.0, pik_election="pik"
        )
        assert abs(fwd_pik["clean_price_curr"] - 98.5) < 1e-4
        assert abs(fwd_pik["final_accreted_factor"] - m_pik["final_accreted_factor"]) < 1e-5

    # 2. Contractual Capitalizing PIK + Amortizer (Light SESA 2.26% 2037)
    light = parse_ore_bond_file(_find_xml(CONTRACTUAL_PIK_ISIN))
    assert light.validation.status == "VALID", light.validation
    assert not light.validation.warnings, light.validation.warnings
    assert light.is_pik is True and light.is_pik_toggle is False

    m_l = analyze_from_price(light, "2026-12-23", 55.0)
    # 2025 contractual PIK capitalized 100 -> 102.253723
    assert abs(m_l["principal_factor"] - 1.022537) < 1e-4
    # WAL must be strictly between 1.5y (first amort) and 11y (maturity) — excludes negative PIK offsets!
    assert 5.5 < m_l["wal_years"] < 7.0
    assert abs(m_l["solver_diff"]) < 1e-6
    assert abs(m_l["repriced_clean_check"] - 55.0) < 1e-4

    print(f"PASS: test_all_pik_and_pik_toggle_xmls_and_elections ({len(PIK_TOGGLE_ISINS) + 1} bonds)")


def test_api_rest_and_websocket_f2f_and_pik_end_to_end() -> None:
    os.environ["FEED_MODE"] = "mock"
    import api_server  # noqa: WPS433

    with TestClient(api_server.app) as client:
        # 1. Catalog exposes F2F & PIK metadata
        r_cat = client.get("/v1/bonds")
        assert r_cat.status_code == 200
        by_isin = {b["isin"]: b for b in r_cat.json()["bonds"]}
        assert by_isin["US38141GB292"]["is_fixed_to_floating"] is True
        assert by_isin["US38141GB292"]["flip_date"] == "2029-07-23"
        assert by_isin["XS3049411971"]["is_pik"] is True
        assert by_isin["XS3049411971"]["is_pik_toggle"] is True
        assert by_isin["US53222MAC64"]["principal_factor"] > 1.02

        # 2. Bond detail cashflows for PIK-Toggle under pik_election=pik shows capitalized interim coupons!
        r_cf = client.get("/v1/bonds/XS3049411971?pik_election=pik")
        assert r_cf.status_code == 200
        cfs = r_cf.json()["cashflows"]
        fut_mid = [c for c in cfs if not c["is_past"]][:-1]
        assert any(c["pik_capitalized"] > 0.0 and c["cash_coupon"] == 0.0 for c in fut_mid)
        assert cfs[-1]["principal"] > 125.0

        # 3. POST /v1/analytics/calculate for F2F and PIK-Toggle
        r_f2f = client.post(
            "/v1/analytics/calculate",
            json={"isin": "US38141GB292", "date": "2026-12-23", "quote": 102.0, "quote_type": "clean_price"},
        )
        assert r_f2f.status_code == 200
        mf = r_f2f.json()["metrics"]
        assert mf["is_fixed_to_floating"] is True
        assert mf["workout_type"] == "Call"
        assert mf["workout_date"] == "2029-07-23"

        r_pik_c = client.post(
            "/v1/analytics/calculate",
            json={"isin": "XS2905387697", "date": "2026-12-23", "quote": 99.0, "pik_election": "cash"},
        )
        r_pik_p = client.post(
            "/v1/analytics/calculate",
            json={"isin": "XS2905387697", "date": "2026-12-23", "quote": 99.0, "pik_election": "pik"},
        )
        assert r_pik_c.status_code == 200 and r_pik_p.status_code == 200
        assert r_pik_p.json()["metrics"]["ytm_annual_icma_pct"] > r_pik_c.json()["metrics"]["ytm_annual_icma_pct"]
        assert r_pik_p.json()["metrics"]["final_accreted_factor"] > 1.35

        # 4. WebSocket streaming emits F2F & PIK live fields
        with client.websocket_connect("/v1/stream/analytics") as ws:
            ws.send_json({"action": "subscribe", "isins": ["US38141GB292", "XS3049411971"]})
            seen: dict[str, dict] = {}
            for _ in range(15):
                msg = ws.receive_json()
                if msg.get("type") == "analytics_update":
                    flds = msg.get("fields") or {}
                    if flds.get("bid") is not None:
                        seen[msg["isin"]] = flds
                        if "US38141GB292" in seen and "XS3049411971" in seen:
                            break
            assert "US38141GB292" in seen and "XS3049411971" in seen
            assert seen["US38141GB292"]["is_fixed_to_floating"] is True
            assert seen["US38141GB292"]["flip_date"] == "2029-07-23"
            assert seen["XS3049411971"]["is_pik"] is True
            assert seen["XS3049411971"]["pik_rate_pct"] == 9.375

    print("PASS: test_api_rest_and_websocket_f2f_and_pik_end_to_end")


if __name__ == "__main__":
    test_all_f2f_xmls_validate_and_pre_vs_post_flip()
    test_all_pik_and_pik_toggle_xmls_and_elections()
    test_api_rest_and_websocket_f2f_and_pik_end_to_end()
    print("\nALL FIXED-TO-FLOATING & PIK TESTS PASSED!")

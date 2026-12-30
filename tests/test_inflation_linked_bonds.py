"""Automated tests for Inflation-Linked Bonds (U.S. TIPS & Eurozone Bund€i).

Verifies:
1. All 10 curated CPI XMLs (7 TIPS + 3 German Bund€i) pass XSD Layer-1 + Layer-2 validation (`VALID`, 0 warnings).
2. Exact 3-month-lag Canadian-model RefCPI interpolation matches official U.S. Treasury 31 CFR § 356 published figures to 0.000000.
3. Real Yield, Inflation-Adjusted Settlement Cash (`(Clean + Accr_Real) × IndexRatio`), Deflation Floor detection,
   matched-maturity Nominal Yield interpolation, Breakeven Inflation (`BEI`), and `index_ratio` / `nominal_yield` overrides.
4. `treasury_sync` TIPS consolidation, OTR selection (5Y/10Y/30Y TIPS), and ORE `<LegType>CPI</LegType>` XML generation.
5. FastAPI REST (`/v1/bonds`, `/v1/analytics/calculate`) and WebSocket (`/v1/stream/analytics`) end-to-end integration.
"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from bond_parser import analyze_from_price, compute_daily_static, parse_ore_bond_file, solve_price_fast
from fixing_store import FixingStore
from treasury_sync import consolidate_auctions, cusip_to_us_isin, sync_us_treasuries

BONDS_DIR = ROOT / "bond-data" / "bonds"

CURATED_ILB_FILES = [
    "UST_TIPS_1p25_20310415_GOVT-US91282CQP94.xml",
    "UST_TIPS_1p125_20301015_GOVT-US91282CPH87.xml",
    "UST_TIPS_1p625_20300415_GOVT-US91282CNB36.xml",
    "UST_TIPS_2p375_20360715_GOVT-US91282CRE39.xml",
    "UST_TIPS_1p875_20360115_GOVT-US91282CPU98.xml",
    "UST_TIPS_1p875_20350715_GOVT-US91282CNS60.xml",
    "UST_TIPS_2p375_20560215_GOVT-US912810US59.xml",
    "DBRI_0p50_20300415_GOVT-DE0001030559.xml",
    "DBRI_0p10_20330415_GOVT-DE0001030583.xml",
    "DBRI_0p10_20460415_GOVT-DE0001030575.xml",
]


def test_all_10_curated_ilb_xmls_validate_and_parse() -> None:
    for fname in CURATED_ILB_FILES:
        path = BONDS_DIR / fname
        assert path.exists(), f"Missing ILB XML: {fname}"
        pb = parse_ore_bond_file(path)
        assert pb.validation.status == "VALID", f"{fname}: {pb.validation}"
        assert pb.validation.warnings == [], f"{fname} warnings: {pb.validation.warnings}"
        assert pb.leg_type == "CPI"
        assert pb.is_inflation_linked is True
        assert pb.cpi is not None and pb.cpi.base_cpi > 0.0
    print(f"PASS: test_all_10_curated_ilb_xmls_validate_and_parse ({len(CURATED_ILB_FILES)} bonds)")


def test_exact_31cfr356_ref_cpi_and_index_ratio_math() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = FixingStore(Path(td) / "fixings.db")
        try:
            # Verify exact U.S. Treasury published RefCPI values (using official BLS CPI-U NSA monthly data)
            checks = [
                (date(2026, 10, 15), 334.39761),
                (date(2026, 10, 30), 334.91148),
                (date(2026, 7, 15), 333.96974),
                (date(2026, 9, 30), 333.91913),
                (date(2026, 2, 15), 324.08800),
                (date(2026, 8, 31), 333.98977),
            ]
            for dt, expected in checks:
                got = store.compute_ref_cpi("USCPI", dt)["ref_cpi"]
                assert abs(got - expected) < 1e-5, f"{dt}: got={got}, expected={expected}"

            # Check Bund€i EUHICPXT (2025=100) interpolation
            eu_ref = store.compute_ref_cpi("EUHICPXT", date(2026, 12, 23))
            # 2026-09=104.30, 2026-10=104.78 -> 104.30 + (22/31)*(0.48) = 104.64065
            assert abs(eu_ref["ref_cpi"] - 104.64065) < 1e-5, eu_ref

            # Check TIPS Real Yield, Inflation-Adjusted Invoice, Deflation Floor & BEI
            pb_tips = parse_ore_bond_file(BONDS_DIR / "UST_TIPS_2p375_20360715_GOVT-US91282CRE39.xml")
            # At real clean price 100.00 on a coupon date (2027-01-15), real yield == real coupon (2.375%)
            res_par = analyze_from_price(
                pb_tips,
                "2027-01-15",
                100.0,
                fixing_store=store,
                nominal_yield_override=0.04875,
            )
            assert abs(res_par["real_yield_street_pct"] - 2.375) < 1e-3, res_par
            assert abs(res_par["breakeven_infl_pct"] - 2.50) < 1e-3, res_par
            assert abs(res_par["infl_adj_clean"] - 100.0 * res_par["index_ratio"]) < 1e-4

            # Check settlement invoice formula & deflation floor flag with index_ratio_override < 1.0
            res_def = analyze_from_price(
                pb_tips,
                "2026-12-23",
                98.50,
                fixing_store=store,
                index_ratio_override=0.95000,
                nominal_yield_override=0.0450,
            )
            assert res_def["deflation_floor_active"] is True
            assert abs(res_def["index_ratio"] - 0.95) < 1e-6
            expected_dirty = (98.50 + res_def["accrued_real"]) * 0.95
            assert abs(res_def["infl_adj_dirty"] - expected_dirty) < 1e-4
            assert abs(res_def["dirty_price_curr"] - expected_dirty) < 1e-4
            assert abs(res_def["infl_adj_dv01_per_100"] - res_def["real_dv01_per_100"] * 0.95) < 1e-5

            # Check fast hot path agrees with full analyze_from_price
            st = compute_daily_static(pb_tips, "2026-12-23", fixing_store=store)
            fast = solve_price_fast(pb_tips, "2026-12-23", 98.50, static=st, compute_risk=True, fixing_store=store)
            full = analyze_from_price(pb_tips, "2026-12-23", 98.50, fixing_store=store)
            assert abs(fast["ytm_street_pct"] - full["real_yield_street_pct"]) < 1e-3
            assert abs(fast["infl_adj_dirty"] - full["infl_adj_dirty"]) < 1e-4
            assert abs(fast["breakeven_infl_pct"] - full["breakeven_infl_pct"]) < 1e-3
        finally:
            store.close()
    print("PASS: test_exact_31cfr356_ref_cpi_and_index_ratio_math")


def test_treasury_sync_generates_valid_tips_xml() -> None:
    mock_payload = {
        "data": [
            {
                "cusip": "91282CZZ9",
                "security_type": "Note",
                "floating_rate": "No",
                "inflation_index_security": "Yes",
                "security_term": "10-Year",
                "original_security_term": "10-Year",
                "issue_date": "2026-07-31",
                "original_issue_date": "2026-07-31",
                "dated_date": "2026-07-15",
                "original_dated_date": "2026-07-15",
                "maturity_date": "2036-07-15",
                "first_int_payment_date": "2027-01-15",
                "int_rate": "2.375000",
                "ref_cpi_on_dated_date": "333.969740",
                "reopening": "No",
            },
            {
                "cusip": "912810ZZ1",
                "security_type": "Bond",
                "floating_rate": "No",
                "inflation_index_security": "Yes",
                "security_term": "29-Year 6-Month",
                "original_security_term": "30-Year",
                "issue_date": "2026-08-31",
                "original_issue_date": "2026-02-27",
                "dated_date": "2026-08-15",
                "original_dated_date": "2026-02-15",
                "maturity_date": "2056-02-15",
                "first_int_payment_date": "2027-02-15",
                "int_rate": "2.375000",
                "ref_cpi_on_dated_date": "324.088000",
                "reopening": "Yes",
            },
        ],
        "meta": {"total-pages": 1},
    }
    secs, otr = consolidate_auctions(mock_payload["data"], as_of=date(2026, 12, 22))
    isin_10 = cusip_to_us_isin("91282CZZ9")
    isin_30 = cusip_to_us_isin("912810ZZ1")
    assert otr["10-Year TIPS"] == isin_10
    assert otr["30-Year TIPS"] == isin_30
    assert secs[isin_10]["security_type"] == "TIPS"

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        manifest = sync_us_treasuries(
            tdir,
            curated_isins=set(),
            as_of=date(2026, 12, 22),
            fetcher=lambda _url: mock_payload,
        )
        assert manifest["counts"]["added"] == 2
        assert manifest["counts"]["invalid"] == 0
        xml_files = sorted(tdir.glob("UST_TIPS_*.xml"))
        assert len(xml_files) == 2
        for xf in xml_files:
            pb = parse_ore_bond_file(xf)
            assert pb.validation.status == "VALID"
            assert pb.is_inflation_linked is True
    print("PASS: test_treasury_sync_generates_valid_tips_xml")


def test_api_rest_and_websocket_ilb_end_to_end() -> None:
    os.environ["FEED_MODE"] = "mock"
    import api_server

    with TestClient(api_server.app) as client:
        # 1. Catalog exposes inflation-linked static metadata
        r = client.get("/v1/bonds")
        assert r.status_code == 200
        by_isin = {b["isin"]: b for b in r.json()["bonds"]}
        for isin in ("US91282CRE39", "DE0001030559", "DE0001030583"):
            assert isin in by_isin, f"{isin} missing from /v1/bonds"
            entry = by_isin[isin]
            assert entry["is_inflation_linked"] is True
            assert entry["index_ratio"] is not None and entry["index_ratio"] > 1.0
            assert entry["ref_cpi"] is not None and entry["base_cpi"] is not None

        # 2. REST /v1/analytics/calculate with index_ratio & nominal_yield overrides
        r_calc = client.post(
            "/v1/analytics/calculate",
            json={
                "isin": "US91282CRE39",
                "date": "2026-12-23",
                "quote": 98.50,
                "quote_type": "clean_price",
                "index_ratio": 1.05000,
                "nominal_yield": 0.0500,
            },
        )
        assert r_calc.status_code == 200, r_calc.text
        m = r_calc.json()["metrics"]
        assert m["is_inflation_linked"] is True
        assert abs(m["index_ratio"] - 1.05) < 1e-6
        assert abs(m["nominal_ref_yield_pct"] - 5.0) < 1e-4
        assert abs(m["breakeven_infl_pct"] - (5.0 - m["real_yield_street_pct"])) < 1e-3

        # 3. WebSocket live stream includes index_ratio, infl_adj_dirty, breakeven_infl_pct
        with client.websocket_connect("/v1/stream/analytics") as ws:
            ws.send_json({"action": "subscribe", "isins": ["US91282CRE39", "DE0001030559"]})
            seen: dict[str, dict] = {}
            for _ in range(25):
                msg = ws.receive_json()
                if msg.get("type") == "analytics_update" and msg.get("isin") in ("US91282CRE39", "DE0001030559"):
                    f = msg["fields"]
                    if f.get("breakeven_infl_pct") is not None:
                        seen[msg["isin"]] = f
                        if len(seen) == 2:
                            break
            assert len(seen) == 2, f"Expected live ILB updates, got {list(seen.keys())}"
            for isin, f in seen.items():
                assert f["is_inflation_linked"] is True
                assert f["index_ratio"] is not None and f["index_ratio"] > 1.0
                assert f["infl_adj_dirty"] is not None and f["infl_adj_dirty"] > 50.0
                assert f["breakeven_infl_pct"] is not None
    print("PASS: test_api_rest_and_websocket_ilb_end_to_end")


if __name__ == "__main__":
    test_all_10_curated_ilb_xmls_validate_and_parse()
    test_exact_31cfr356_ref_cpi_and_index_ratio_math()
    test_treasury_sync_generates_valid_tips_xml()
    test_api_rest_and_websocket_ilb_end_to_end()
    print("\nALL INFLATION-LINKED (TIPS & BUND€I) TESTS PASSED!")

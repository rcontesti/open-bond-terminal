"""Comprehensive tests for Floating-Rate Bonds (FRNs), Fixing Store, QuantLib DM/Z-DM engine, and FastAPI endpoints."""

from __future__ import annotations

import os
import sys
import tempfile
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
from fixing_store import FixingStore

FRN_ISINS = {
    "USD-SOFR": ["US459058LG65", "US459058KX08", "US459058LX98"],
    "EUR-EURIBOR-3M": ["XS2804483381", "DE000A460NY9", "XS3480669517"],
    "USD-TBILL-13W": ["US91282CNQ05", "US91282CPG05", "US91282CPX38"],
}


def _find_xml(isin: str) -> Path:
    matches = list((ROOT / "bond-data" / "bonds").glob(f"*-{isin}.xml"))
    assert len(matches) == 1, f"Expected 1 XML for {isin}, found {matches}"
    return matches[0]


def test_all_9_frn_xmls_parse_and_roundtrip() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = FixingStore(Path(td) / "fixings.db")
        store.upsert_fixings("USD-SOFR", {"2026-10-01": 0.0430, "2026-12-21": 0.0430}, source="test")
        store.upsert_fixings("EUR-EURIBOR-3M", {"2026-09-01": 0.0250, "2026-12-21": 0.0250}, source="test")
        store.upsert_fixings("USD-TBILL-13W", {"2026-10-01": 0.0420, "2026-12-21": 0.0420}, source="test")

        for idx_name, isins in FRN_ISINS.items():
            for isin in isins:
                parsed = parse_ore_bond_file(_find_xml(isin))
                assert parsed.validation.status == "VALID", (isin, parsed.validation)
                assert not parsed.validation.warnings, (isin, parsed.validation.warnings)
                assert parsed.leg_type == "Floating"
                assert parsed.floating is not None
                assert parsed.floating.index_name == idx_name

                st = compute_daily_static(parsed, "2026-12-22", fixing_store=store)
                assert st["principal_factor"] == 1.0
                assert st["current_coupon_pct"] is not None and st["current_coupon_pct"] > 0

                # Solve DM at 99.50 and verify exact roundtrip
                res = analyze_from_price(parsed, "2026-12-22", 99.50, fixing_store=store)
                assert abs(res["repriced_clean_check"] - 99.50) < 1e-4
                assert res["discount_margin_bps"] > res["quoted_margin_bps"], "Discount price must have DM > QM"

                rt = price_from_discount_margin(
                    parsed, "2026-12-22", res["discount_margin_bps"] / 10000.0, fixing_store=store
                )
                assert abs(rt["clean_price_curr"] - 99.50) < 1e-4

                # Verify spread duration > rate duration on every FRN
                assert res["spread_duration"] > 0.2
                assert abs(res["rate_duration"]) < 0.30
                assert res["spread_duration"] > abs(res["rate_duration"])

                # Verify fast hot path agrees with full solver
                fast = solve_price_fast(parsed, "2026-12-22", 99.50, static=st, compute_risk=True, fixing_store=store)
                assert abs(fast["dm_bps"] - res["discount_margin_bps"]) < 0.05
                assert abs(fast["spread_dur"] - res["spread_duration"]) < 1e-3
        store.close()


def test_euribor_zero_floor_handles_negative_index() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = FixingStore(Path(td) / "fixings.db")
        parsed = parse_ore_bond_file(_find_xml("XS2804483381"))  # 3M EURIBOR + 60bp, 0% floor
        # Negative index (-1.50% + 0.60% = -0.90% -> floored at 0.00%) must NOT crash
        res = analyze_from_price(parsed, "2026-12-22", 99.00, index_rate=-0.015, fixing_store=store)
        assert abs(res["repriced_clean_check"] - 99.00) < 1e-4
        store.close()


def test_forward_curve_zdm_differs_from_flat_dm() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = FixingStore(Path(td) / "fixings.db")
        store.upsert_fixings("USD-SOFR", {"2026-10-01": 0.0430, "2026-12-21": 0.0430}, source="test")
        # Downward-sloping SOFR futures strip (4.30% -> 3.30%)
        store.replace_forward_curve(
            "USD-SOFR",
            [
                {"pillar_date": "2027-03-17", "rate": 0.0410, "contract_sym": "SR3H7"},
                {"pillar_date": "2027-06-16", "rate": 0.0385, "contract_sym": "SR3M7"},
                {"pillar_date": "2027-12-15", "rate": 0.0355, "contract_sym": "SR3Z7"},
                {"pillar_date": "2028-12-20", "rate": 0.0330, "contract_sym": "SR3Z8"},
            ],
            source="test_futures",
        )
        parsed = parse_ore_bond_file(_find_xml("US459058KX08"))
        flat = analyze_from_price(parsed, "2026-12-22", 99.50, use_forward_curve=False, fixing_store=store)
        zdm = analyze_from_price(parsed, "2026-12-22", 99.50, use_forward_curve=True, fixing_store=store)
        assert flat["curve_mode"] == "flat_index"
        assert zdm["curve_mode"] == "forward_curve"
        assert abs(zdm["repriced_clean_check"] - 99.50) < 1e-4
        assert abs(zdm["discount_margin_bps"] - flat["discount_margin_bps"]) > 0.1
        store.close()


def test_fixed_amortizer_golden_regression() -> None:
    parsed = parse_ore_bond_file(_find_xml("XS2385150334"))
    res = analyze_from_price(parsed, "2026-12-08", 67.50)
    assert parsed.leg_type == "Fixed"
    assert abs(res["accrued_orig"] - 1.535874) < 1e-5
    assert abs(res["ytm_annual_icma_pct"] - 16.925122) < 1e-4
    assert res["solver_diff"] == 0.0


def test_api_rest_and_websocket_frn_end_to_end() -> None:
    os.environ["FEED_MODE"] = "mock"
    import api_server

    api_server.hub.mode = "mock"
    with TestClient(api_server.app) as client:
        # 1. Health & catalog
        r_h = client.get("/v1/health")
        assert r_h.status_code == 200
        assert r_h.json()["loaded_bonds"] >= 497

        # 2. Benchmark fixings endpoint
        r_f = client.get("/v1/rates/fixings")
        assert r_f.status_code == 200
        indices = r_f.json()["indices"]
        for idx in ("USD-SOFR", "EUR-EURIBOR-3M", "USD-TBILL-13W"):
            assert idx in indices

        # 3. Bond detail + cashflows for SOFR FRN
        r_d = client.get("/v1/bonds/US459058KX08")
        assert r_d.status_code == 200
        d = r_d.json()
        assert d["leg_type"] == "Floating"
        assert d["index_name"] == "USD-SOFR"
        assert len(d["cashflows"]) >= 20

        # 4. Calculate price -> DM and DM -> price roundtrip
        r_c = client.post(
            "/v1/analytics/calculate",
            json={"isin": "US459058KX08", "date": "2026-12-22", "quote": 99.60, "quote_type": "clean_price"},
        )
        assert r_c.status_code == 200
        m = r_c.json()["metrics"]
        assert r_c.json()["mode"] == "discount_margin_from_price"
        dm_bps = m["discount_margin_bps"]

        r_p = client.post(
            "/v1/analytics/calculate",
            json={"isin": "US459058KX08", "date": "2026-12-22", "quote": dm_bps, "quote_type": "discount_margin"},
        )
        assert r_p.status_code == 200
        assert abs(r_p.json()["metrics"]["clean_price_curr"] - 99.60) < 1e-4

        # 5. WebSocket live stream returns FRN DM & dual durations
        with client.websocket_connect("/v1/stream/analytics") as ws:
            ws.send_json({"action": "subscribe", "isins": ["US459058KX08", "XS2804483381", "US91282CPX38"]})
            seen = {}
            for _ in range(25):
                msg = ws.receive_json()
                if (
                    msg.get("type") == "analytics_update"
                    and msg.get("isin") in ("US459058KX08", "XS2804483381", "US91282CPX38")
                    and msg.get("fields", {}).get("bid") is not None
                ):
                    seen[msg["isin"]] = msg["fields"]
                    if len(seen) == 3:
                        break
            assert len(seen) == 3, f"Expected all 3 FRNs streamed, saw {list(seen.keys())}"
            for isin, flds in seen.items():
                assert flds["leg_type"] == "Floating"
                assert flds["bid_dm"] is not None
                assert flds["spread_dur"] is not None
                assert flds["rate_dur"] is not None


if __name__ == "__main__":
    test_all_9_frn_xmls_parse_and_roundtrip()
    print("PASS: test_all_9_frn_xmls_parse_and_roundtrip")
    test_euribor_zero_floor_handles_negative_index()
    print("PASS: test_euribor_zero_floor_handles_negative_index")
    test_forward_curve_zdm_differs_from_flat_dm()
    print("PASS: test_forward_curve_zdm_differs_from_flat_dm")
    test_fixed_amortizer_golden_regression()
    print("PASS: test_fixed_amortizer_golden_regression")
    test_api_rest_and_websocket_frn_end_to_end()
    print("PASS: test_api_rest_and_websocket_frn_end_to_end")
    print("\nALL FRN TESTS PASSED!")

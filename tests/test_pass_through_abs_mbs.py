"""Automated tests for Pass-Through ABS & Dynamic-Prepayment MBS (CPR / PSA / Pool Factor Store)."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from bond_parser import analyze_from_price, compute_daily_static, parse_ore_bond_file, solve_price_fast
from fixing_store import FixingStore
from treasury_sync import cusip_to_us_isin

BONDS_DIR = ROOT / "bond-data" / "bonds"

FNMA_5138_ISIN = cusip_to_us_isin("31418EV80")
FNMA_5328_ISIN = cusip_to_us_isin("31418E4N7")

CURATED_PT_FILES = [
    f"FNMA_MBS_5p50_20530901_MBS-{FNMA_5138_ISIN}.xml",
    f"FNMA_MBS_6p00_20540401_MBS-{FNMA_5328_ISIN}.xml",
    "CHILE_ABS_5p58_20351020_ABS-US16882LAA08.xml",
    "RIO_ABS_8p20_20280406_ABS-USU76673AC39.xml",
]


def test_all_4_curated_pass_through_xmls_validate_and_parse() -> None:
    for fname in CURATED_PT_FILES:
        path = BONDS_DIR / fname
        assert path.exists(), f"Missing Pass-Through XML: {fname}"
        pb = parse_ore_bond_file(path)
        assert pb.validation.status == "VALID", f"{fname}: {pb.validation}"
        assert pb.validation.warnings == [], f"{fname} warnings: {pb.validation.warnings}"
        assert pb.is_pass_through is True
        assert pb.pass_through is not None
    print(f"PASS: test_all_4_curated_pass_through_xmls_validate_and_parse ({len(CURATED_PT_FILES)} bonds)")


def test_mbs_psa_contraction_extension_and_discount_vs_premium_yield() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = FixingStore(Path(td) / "fixings.db")
        try:
            pb_disc = parse_ore_bond_file(BONDS_DIR / f"FNMA_MBS_5p50_20530901_MBS-{FNMA_5138_ISIN}.xml")
            # 1. Higher PSA strictly contracts WAL and shortens Modified Duration
            r_0 = analyze_from_price(pb_disc, "2026-12-23", 95.0, fixing_store=store, psa_speed=0.0)
            r_150 = analyze_from_price(pb_disc, "2026-12-23", 95.0, fixing_store=store, psa_speed=150.0)
            r_400 = analyze_from_price(pb_disc, "2026-12-23", 95.0, fixing_store=store, psa_speed=400.0)
            assert r_0["wal_years"] > r_150["wal_years"] > r_400["wal_years"] > 1.0
            assert r_0["modified_duration"] > r_150["modified_duration"] > r_400["modified_duration"]

            # 2. Discount MBS (px=95): faster prepayment INCREASES yield (par returned sooner!)
            assert r_400["ytm_street_bond_functions_pct"] > r_150["ytm_street_bond_functions_pct"] > r_0["ytm_street_bond_functions_pct"]

            # 3. Premium MBS (px=105): faster prepayment DECREASES yield (premium amortized faster!)
            p_150 = analyze_from_price(pb_disc, "2026-12-23", 105.0, fixing_store=store, psa_speed=150.0)
            p_400 = analyze_from_price(pb_disc, "2026-12-23", 105.0, fixing_store=store, psa_speed=400.0)
            assert p_400["ytm_street_bond_functions_pct"] < p_150["ytm_street_bond_functions_pct"]

            # 4. Pool Factor store update changes principal_factor & original-face dirty price dynamically
            store.upsert_pool_factor(FNMA_5138_ISIN, factor=0.7200, as_of_date="2026-12-01", psa_speed=200.0, source="fnma_remittance")
            r_pf = analyze_from_price(pb_disc, "2026-12-23", 98.0, fixing_store=store)
            assert abs(r_pf["pool_factor"] - 0.72) < 1e-6
            assert abs(r_pf["psa_speed"] - 200.0) < 1e-6
            assert abs(r_pf["clean_price_orig"] - 98.0 * 0.72) < 1e-4

            # 5. Fast hot path agrees with full analyze_from_price
            st = compute_daily_static(pb_disc, "2026-12-23", fixing_store=store)
            fast = solve_price_fast(pb_disc, "2026-12-23", 98.0, static=st, compute_risk=True, fixing_store=store)
            assert abs(fast["ytm_street_pct"] - r_pf["ytm_street_bond_functions_pct"]) < 1e-3
            assert abs(fast["wal_years"] - r_pf["wal_years"]) < 1e-4
        finally:
            store.close()
    print("PASS: test_mbs_psa_contraction_extension_and_discount_vs_premium_yield")


def test_api_rest_and_websocket_pass_through_end_to_end() -> None:
    os.environ["FEED_MODE"] = "mock"
    import api_server

    with TestClient(api_server.app) as client:
        r = client.get("/v1/bonds")
        assert r.status_code == 200
        by_isin = {b["isin"]: b for b in r.json()["bonds"]}
        for isin in (FNMA_5138_ISIN, "US16882LAA08", "USU76673AC39"):
            assert isin in by_isin
            assert by_isin[isin]["is_pass_through"] is True
            assert by_isin[isin]["pool_factor"] is not None

        # Push trustee pool factor via REST & verify calculation overrides
        r_pf = client.post(
            "/v1/pools/factor",
            json={"isin": "USU76673AC39", "factor": 0.3650, "cpr_pct": 5.0},
        )
        assert r_pf.status_code == 200
        assert abs(r_pf.json()["pool_factor"]["factor"] - 0.3650) < 1e-6

        r_calc = client.post(
            "/v1/analytics/calculate",
            json={
                "isin": FNMA_5138_ISIN,
                "date": "2026-12-23",
                "quote": 98.75,
                "quote_type": "clean_price",
                "psa_speed": 250.0,
                "pool_factor": 0.8000,
            },
        )
        assert r_calc.status_code == 200, r_calc.text
        m = r_calc.json()["metrics"]
        assert m["is_pass_through"] is True
        assert abs(m["psa_speed"] - 250.0) < 1e-4
        assert abs(m["pool_factor"] - 0.80) < 1e-6
        assert m["i_spread_bps"] is not None

        with client.websocket_connect("/v1/stream/analytics") as ws:
            ws.send_json({"action": "subscribe", "isins": [FNMA_5138_ISIN, "US16882LAA08"]})
            seen: dict[str, dict] = {}
            for _ in range(25):
                msg = ws.receive_json()
                if msg.get("type") == "analytics_update" and msg.get("isin") in (FNMA_5138_ISIN, "US16882LAA08"):
                    f = msg["fields"]
                    if f.get("i_spread_bps") is not None:
                        seen[msg["isin"]] = f
                        if len(seen) == 2:
                            break
            assert len(seen) == 2, f"Expected live MBS/ABS updates, got {list(seen.keys())}"
    print("PASS: test_api_rest_and_websocket_pass_through_end_to_end")


if __name__ == "__main__":
    test_all_4_curated_pass_through_xmls_validate_and_parse()
    test_mbs_psa_contraction_extension_and_discount_vs_premium_yield()
    test_api_rest_and_websocket_pass_through_end_to_end()
    print("\nALL PASS-THROUGH ABS & MBS TESTS PASSED!")

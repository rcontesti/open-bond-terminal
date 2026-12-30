"""Automated tests for Dual-Currency / FX-Linked Eurobonds (ORE LegData/Indexings + BCB PTAX & ECB FX)."""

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

BONDS_DIR = ROOT / "bond-data" / "bonds"

CURATED_FX_FILES = [
    "IBRD_FX_5p75_20280114_SUPRA-XS2285181074.xml",
    "IBRD_FX_5p35_20290209_SUPRA-XS2439526547.xml",
    "CAF_FX_7p50_20300408_SUPRA-XS2798262999.xml",
    "EBRD_FX_6p75_20310314_SUPRA-XS2783648012.xml",
]


def test_all_4_curated_fx_linked_xmls_validate_and_parse() -> None:
    for fname in CURATED_FX_FILES:
        path = BONDS_DIR / fname
        assert path.exists(), f"Missing FX-linked XML: {fname}"
        pb = parse_ore_bond_file(path)
        assert pb.validation.status == "VALID", f"{fname}: {pb.validation}"
        assert pb.validation.warnings == [], f"{fname} warnings: {pb.validation.warnings}"
        assert pb.is_fx_linked is True
        assert pb.fx_linked is not None
        assert pb.fx_linked.settlement_currency == "USD"
        assert pb.fx_linked.denomination_currency in {"BRL", "IDR", "INR"}
    print(f"PASS: test_all_4_curated_fx_linked_xmls_validate_and_parse ({len(CURATED_FX_FILES)} bonds)")


def test_fx_linked_usd_yield_and_breakeven_identities() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = FixingStore(Path(td) / "fixings.db")
        try:
            store.upsert_fx_fixings("USD-BRL", {"2026-12-22": 5.6632}, source="bcb_ptax")
            pb_brl = parse_ore_bond_file(BONDS_DIR / "IBRD_FX_5p75_20280114_SUPRA-XS2285181074.xml")

            # 1. Flat spot (0% FX depreciation): USD yield == local ICMA yield
            res0 = analyze_from_price(pb_brl, "2026-12-23", 92.50, fixing_store=store, fx_depreciation_pct=0.0)
            assert abs(res0["usd_yield_pct"] - res0["ytm_annual_icma_pct"]) < 1e-3
            assert abs(res0["fx_spot"] - 5.6632) < 1e-5
            expected_usd_dirty = (res0["dirty_price_curr"] * 10.0) / 5.6632
            assert abs(res0["settle_dirty_per_1k_local"] - expected_usd_dirty) < 1e-3

            # 2. Plugging fx_breakeven_dep_pct back as fx_depreciation_pct gives usd_yield_pct == usd_ref_yield_pct!
            be_dep = res0["fx_breakeven_dep_pct"]
            res_be = analyze_from_price(pb_brl, "2026-12-23", 92.50, fixing_store=store, fx_depreciation_pct=be_dep)
            assert abs(res_be["usd_yield_pct"] - res_be["usd_ref_yield_pct"]) < 1e-2, res_be

            # 3. FX spot override scales USD dirty cash inversely
            res_ov = analyze_from_price(pb_brl, "2026-12-23", 92.50, fixing_store=store, fx_spot=6.0000)
            assert abs(res_ov["fx_spot"] - 6.0) < 1e-6
            assert res_ov["settle_dirty_per_1k_local"] < res0["settle_dirty_per_1k_local"]

            # 4. Fast hot path agrees with full analyze_from_price
            st = compute_daily_static(pb_brl, "2026-12-23", fixing_store=store)
            fast = solve_price_fast(pb_brl, "2026-12-23", 92.50, static=st, compute_risk=True, fixing_store=store)
            assert abs(fast["fx_breakeven_dep_pct"] - res0["fx_breakeven_dep_pct"]) < 1e-3
            assert abs(fast["fx_breakeven_rate"] - res0["fx_breakeven_rate"]) < 1e-3
        finally:
            store.close()
    print("PASS: test_fx_linked_usd_yield_and_breakeven_identities")


def test_api_rest_and_websocket_fx_linked_end_to_end() -> None:
    os.environ["FEED_MODE"] = "mock"
    import api_server

    with TestClient(api_server.app) as client:
        r = client.get("/v1/bonds")
        assert r.status_code == 200
        by_isin = {b["isin"]: b for b in r.json()["bonds"]}
        for isin, pair in (("XS2285181074", "USD-BRL"), ("XS2439526547", "USD-IDR"), ("XS2798262999", "USD-INR")):
            assert isin in by_isin
            assert by_isin[isin]["is_fx_linked"] is True
            assert by_isin[isin]["fx_pair"] == pair
            assert by_isin[isin]["fx_spot"] > 0

        r_fx = client.get("/v1/fx/fixings")
        assert r_fx.status_code == 200
        assert "USD-BRL" in r_fx.json()["fx_fixings"]

        r_calc = client.post(
            "/v1/analytics/calculate",
            json={
                "isin": "XS2285181074",
                "date": "2026-12-23",
                "quote": 92.50,
                "quote_type": "clean_price",
                "fx_spot": 5.80,
                "fx_depreciation_pct": 5.0,
            },
        )
        assert r_calc.status_code == 200, r_calc.text
        m = r_calc.json()["metrics"]
        assert m["is_fx_linked"] is True
        assert abs(m["fx_spot"] - 5.80) < 1e-5
        assert m["usd_yield_pct"] < m["ytm_annual_icma_pct"]

        with client.websocket_connect("/v1/stream/analytics") as ws:
            ws.send_json({"action": "subscribe", "isins": ["XS2285181074", "XS2783648012"]})
            seen: dict[str, dict] = {}
            for _ in range(25):
                msg = ws.receive_json()
                if msg.get("type") == "analytics_update" and msg.get("isin") in ("XS2285181074", "XS2783648012"):
                    f = msg["fields"]
                    if f.get("fx_breakeven_dep_pct") is not None:
                        seen[msg["isin"]] = f
                        if len(seen) == 2:
                            break
            assert len(seen) == 2, f"Expected live FX updates, got {list(seen.keys())}"
            for f in seen.values():
                assert f["is_fx_linked"] is True
                assert f["fx_spot"] > 0
                assert f["fx_breakeven_rate"] > 0
    print("PASS: test_api_rest_and_websocket_fx_linked_end_to_end")


if __name__ == "__main__":
    test_all_4_curated_fx_linked_xmls_validate_and_parse()
    test_fx_linked_usd_yield_and_breakeven_identities()
    test_api_rest_and_websocket_fx_linked_end_to_end()
    print("\nALL DUAL-CURRENCY / FX-LINKED TESTS PASSED!")

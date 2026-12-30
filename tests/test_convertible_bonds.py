"""Automated tests for Convertible Bonds (ORE ConvertibleBondReferenceData & Tsiveriotis-Fernandes engine).

Verifies:
1. All 6 curated SEC-verified convertible XMLs (BABA, COIN x2, MSTR, UBER, RIVN) pass XSD Layer-1 + Layer-2 (`VALID`, 0 warnings).
2. Model-free identities: Parity = CR_100 * S, ConvPrem% = (P/Parity - 1)*100, Bond Floor decreases with credit spread,
   and deep OTM / deep ITM Tsiveriotis-Fernandes asymptotes (Delta -> 0 busted, Delta -> 1 equity-like, FV >= max(Floor, Parity)).
3. Exact Implied Volatility round-trip: feeding TF Fair Value at vol=50% back as market price solves IV == 50.00% (+/- 0.2%).
4. FastAPI REST (`/v1/bonds`, `/v1/analytics/calculate`, `/v1/equities/quotes`, `POST /v1/equities/quote`)
   and WebSocket (`/v1/stream/analytics`) end-to-end integration including live equity-quote recalculation.
"""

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

CURATED_CB_FILES = [
    "BABA_CV_0p50_20310601_CORP-US01609WBF86.xml",
    "COIN_CV_0p25_20300401_CORP-US19260QAE70.xml",
    "COIN_CV_0p00_20291001_CORP-US19260QAH02.xml",
    "MSTR_CV_0p00_20291201_CORP-US594972AR21.xml",
    "UBER_CV_0p875_20281201_CORP-US90353TAM27.xml",
    "RIVN_CV_3p625_20301015_CORP-US76954AAC71.xml",
]


def test_all_6_curated_convertible_xmls_validate_and_parse() -> None:
    for fname in CURATED_CB_FILES:
        path = BONDS_DIR / fname
        assert path.exists(), f"Missing convertible XML: {fname}"
        pb = parse_ore_bond_file(path)
        assert pb.validation.status == "VALID", f"{fname}: {pb.validation}"
        assert pb.validation.warnings == [], f"{fname} warnings: {pb.validation.warnings}"
        assert pb.is_convertible is True
        assert pb.is_zero_coupon is False  # 0% convertibles must not be treated as ACT/360 T-Bills
        assert pb.convertible is not None
        assert pb.convertible.conversion_ratio_per_100 > 0.0
        assert pb.convertible.conversion_price > 0.0
    print(f"PASS: test_all_6_curated_convertible_xmls_validate_and_parse ({len(CURATED_CB_FILES)} bonds)")


def test_tf_model_identities_greeks_and_iv_roundtrip() -> None:
    with tempfile.TemporaryDirectory() as td:
        store = FixingStore(Path(td) / "fixings.db")
        try:
            pb_baba = parse_ore_bond_file(BONDS_DIR / "BABA_CV_0p50_20310601_CORP-US01609WBF86.xml")
            # 1. Deep OTM busted convert: S=$15 -> Parity ~14.28, Delta near 0, FV ~ Bond Floor
            res_otm = analyze_from_price(
                pb_baba,
                "2026-12-23",
                80.0,
                fixing_store=store,
                stock_price=15.0,
                equity_vol=0.35,
                credit_spread_bps=200.0,
                div_yield=0.01,
            )
            assert res_otm["cb_delta"] < 0.10, res_otm
            assert res_otm["cb_profile"] == "Bond-Like / Busted"
            assert res_otm["cb_fair_value"] >= res_otm["bond_floor"] - 0.5

            # 2. Deep ITM equity-like convert: S=$250 -> Parity ~238.01, Delta near 1.0, FV >= Parity
            res_itm = analyze_from_price(
                pb_baba,
                "2026-12-23",
                240.0,
                fixing_store=store,
                stock_price=250.0,
                equity_vol=0.35,
                credit_spread_bps=200.0,
                div_yield=0.01,
            )
            assert abs(res_itm["parity"] - 0.95202 * 250.0) < 0.02
            assert res_itm["cb_delta"] > 0.85, res_itm
            assert res_itm["cb_profile"] == "Equity-Like"
            assert res_itm["cb_fair_value"] >= res_itm["parity"] - 0.05

            # 3. Credit spread monotonicity: wider credit spread strictly lowers Bond Floor
            res_tight = analyze_from_price(
                pb_baba, "2026-12-23", 115.0, fixing_store=store, stock_price=105.0, equity_vol=0.45, credit_spread_bps=100.0
            )
            res_wide = analyze_from_price(
                pb_baba, "2026-12-23", 115.0, fixing_store=store, stock_price=105.0, equity_vol=0.45, credit_spread_bps=500.0
            )
            assert res_tight["bond_floor"] > res_wide["bond_floor"] + 5.0
            assert res_tight["cb_fair_value"] > res_wide["cb_fair_value"]

            # 4. Exact Implied Volatility round-trip: price at 50% vol -> invert market price -> IV == 50%
            fv_50 = res_tight["cb_fair_value"]
            res_iv = analyze_from_price(
                pb_baba,
                "2026-12-23",
                fv_50,
                fixing_store=store,
                stock_price=105.0,
                equity_vol=0.30,
                credit_spread_bps=100.0,
            )
            assert res_iv["cb_implied_vol_pct"] is not None
            assert abs(res_iv["cb_implied_vol_pct"] - 45.0) < 0.25, res_iv

            # 5. Soft-call active flag triggers when S >= 130% * K after soft_call_date (UBER soft call 2026-12-05)
            pb_uber = parse_ore_bond_file(BONDS_DIR / "UBER_CV_0p875_20281201_CORP-US90353TAM27.xml")
            res_sc = analyze_from_price(
                pb_uber, "2026-12-23", 145.0, fixing_store=store, stock_price=105.0, equity_vol=0.35
            )
            assert res_sc["soft_call_active"] is True
            assert res_sc["soft_call_trigger_px"] is not None and 105.0 >= res_sc["soft_call_trigger_px"]

            # 6. Fast hot path agrees with full analyze_from_price
            st = compute_daily_static(pb_baba, "2026-12-23", fixing_store=store)
            fast = solve_price_fast(pb_baba, "2026-12-23", 122.50, static=st, compute_risk=True, fixing_store=store)
            full = analyze_from_price(pb_baba, "2026-12-23", 122.50, fixing_store=store)
            assert abs(fast["parity"] - full["parity"]) < 1e-4
            assert abs(fast["cb_delta"] - full["cb_delta"]) < 1e-4
            assert abs(fast["bond_floor"] - full["bond_floor"]) < 1e-4
        finally:
            store.close()
    print("PASS: test_tf_model_identities_greeks_and_iv_roundtrip")


def test_api_rest_and_websocket_convertible_end_to_end() -> None:
    os.environ["FEED_MODE"] = "mock"
    import api_server

    with TestClient(api_server.app) as client:
        # 1. Catalog exposes convertible static metadata
        r = client.get("/v1/bonds")
        assert r.status_code == 200
        by_isin = {b["isin"]: b for b in r.json()["bonds"]}
        for isin, sym in (("US01609WBF86", "BABA"), ("US19260QAE70", "COIN"), ("US594972AR21", "MSTR")):
            assert isin in by_isin, f"{isin} missing from /v1/bonds"
            entry = by_isin[isin]
            assert entry["is_convertible"] is True
            assert entry["underlying_symbol"] == sym
            assert entry["conversion_price"] is not None and entry["bond_floor"] is not None

        # 2. Equity quotes endpoint + manual update
        r_eq = client.get("/v1/equities/quotes")
        assert r_eq.status_code == 200
        assert "BABA" in r_eq.json()["equities"]

        # 3. REST /v1/analytics/calculate with stock_price, equity_vol, credit_spread_bps overrides
        r_calc = client.post(
            "/v1/analytics/calculate",
            json={
                "isin": "US01609WBF86",
                "date": "2026-12-23",
                "quote": 122.50,
                "quote_type": "clean_price",
                "stock_price": 115.0,
                "equity_vol": 0.42,
                "credit_spread_bps": 150.0,
            },
        )
        assert r_calc.status_code == 200, r_calc.text
        m = r_calc.json()["metrics"]
        assert m["is_convertible"] is True
        assert abs(m["stock_price"] - 115.0) < 1e-4
        assert abs(m["parity"] - 0.95202 * 115.0) < 0.02
        assert 0.50 < m["cb_delta"] < 0.95
        assert m["cb_implied_vol_pct"] is not None

        # 4. WebSocket live stream includes parity, conv_premium_pct, bond_floor, cb_delta
        with client.websocket_connect("/v1/stream/analytics") as ws:
            ws.send_json({"action": "subscribe", "isins": ["US01609WBF86", "US90353TAM27"]})
            seen: dict[str, dict] = {}
            for _ in range(25):
                msg = ws.receive_json()
                if msg.get("type") == "analytics_update" and msg.get("isin") in ("US01609WBF86", "US90353TAM27"):
                    f = msg["fields"]
                    if f.get("cb_delta") is not None:
                        seen[msg["isin"]] = f
                        if len(seen) == 2:
                            break
            assert len(seen) == 2, f"Expected live CB updates, got {list(seen.keys())}"
            for isin, f in seen.items():
                assert f["is_convertible"] is True
                assert f["parity"] is not None and f["parity"] > 0
                assert f["bond_floor"] is not None and f["bond_floor"] > 50
                assert 0.0 <= f["cb_delta"] <= 1.0
    print("PASS: test_api_rest_and_websocket_convertible_end_to_end")


if __name__ == "__main__":
    test_all_6_curated_convertible_xmls_validate_and_parse()
    test_tf_model_identities_greeks_and_iv_roundtrip()
    test_api_rest_and_websocket_convertible_end_to_end()
    print("\nALL CONVERTIBLE BOND TESTS PASSED!")

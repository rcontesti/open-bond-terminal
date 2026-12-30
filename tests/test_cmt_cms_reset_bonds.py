"""Tests for CMT/CMS Fixed-to-Fixed Reset Bonds, Treasury Par Yield FixingStore, and API/WS integration."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from bond_parser import analyze_from_price, compute_daily_static, parse_ore_bond_file, solve_price_fast
from fixing_store import FixingStore

CMT_RESET_ISINS = [
    "USP1027DHQ71",  # BancoEstado 7.95% PerpNC5 (5Y + 322)
    "US05890PAC05",  # Banco BCI 8.75% PerpNC5 (5Y + 494)
    "USP0R11WAG52",  # Davivienda 6.65% PerpNC10 (10Y + 509)
    "USP5041CAA47",  # Nutresa 7.875% PerpNC5.5 (5Y + 410.3)
    "USP1400MAC21",  # Banorte 8.375% PerpNC10 (10Y + 776)
    "USH42097FV46",  # UBS 6.875% PerpNC6 (5Y + 309)
    "US404280DT33",  # HSBC 8.00% PerpNC5 (5Y + 385.8)
    "US06738ECN31",  # Barclays 9.625% PerpNC6 (5Y + 577.5)
    "US05946KAS06",  # BBVA 7.75% PerpNC7 (5Y + 324.9)
    "USG84228GE26",  # Standard Chartered 7.875% PerpNC6 (5Y + 357.4)
    "USN15516AF97",  # Braskem 12.004% 2081 Hybrid (5Y + 822, +25bp 2046)
    "US92857WBQ24",  # Vodafone 7.00% 2079 Hybrid (5Y + 487.3, +75bp 2049)
]


def _find_xml(isin: str) -> Path:
    matches = list((ROOT / "bond-data" / "bonds").glob(f"*-{isin}.xml"))
    assert len(matches) == 1, f"Expected 1 XML for {isin}, found {matches}"
    return matches[0]


def test_all_12_cmt_reset_xmls_validate_and_parse() -> None:
    for isin in CMT_RESET_ISINS:
        parsed = parse_ore_bond_file(_find_xml(isin))
        assert parsed.validation.status == "VALID", (isin, parsed.validation)
        assert not parsed.validation.warnings, (isin, parsed.validation.warnings)
        assert parsed.is_cmt_reset is True
        assert parsed.cmt_reset is not None

        st = compute_daily_static(parsed, "2026-12-23")
        assert st["is_cmt_reset"] is True
        assert st["cmt_index_name"] in {"USD-CMT-5Y", "USD-CMT-10Y"}
        assert st["reset_coupon_pct"] is not None and st["reset_coupon_pct"] > 5.0
    print(f"PASS: test_all_12_cmt_reset_xmls_validate_and_parse ({len(CMT_RESET_ISINS)} bonds)")


def test_two_phase_perpetuity_identity_and_call_economics() -> None:
    # BancoEstado 7.95% PerpNC5: 5Y UST + 322 bps, first reset 2029-05-02
    banest = parse_ore_bond_file(_find_xml("USP1027DHQ71"))

    # 1. Exact identity check: when CMT + 322 bps == 7.95% (i.e. CMT = 4.73%),
    #    two-phase Extension Yield MUST equal static Yield-to-Perpetuity!
    m_flat = analyze_from_price(banest, "2026-12-23", 98.5, cmt_rate=0.0473)
    assert abs(m_flat["reset_coupon_pct"] - 7.95) < 1e-4
    assert abs(m_flat["reset_coupon_delta_bps"]) < 0.5
    assert abs(m_flat["extension_yield_street_pct"] - m_flat["yield_to_perpetuity_street_pct"]) < 0.02
    assert m_flat["call_economics"] == "Neutral / Borderline"

    # 2. Higher CMT (5.50% -> reset 8.72%, +77 bps) -> High Call Incentive, ExtYld > Static Y-Perp
    m_hi = analyze_from_price(banest, "2026-12-23", 98.5, cmt_rate=0.0550)
    assert abs(m_hi["reset_coupon_pct"] - 8.72) < 1e-3
    assert m_hi["call_economics"] == "High Call Incentive"
    assert m_hi["extension_yield_icma_pct"] > m_flat["extension_yield_icma_pct"] + 0.40

    # 3. Lower CMT (3.00% -> reset 6.22%, -173 bps) -> Extension Risk, ExtYld < Static Y-Perp
    m_lo = analyze_from_price(banest, "2026-12-23", 98.5, cmt_rate=0.0300)
    assert abs(m_lo["reset_coupon_pct"] - 6.22) < 1e-3
    assert m_lo["call_economics"] == "Extension Risk"
    assert m_lo["extension_yield_icma_pct"] < m_flat["extension_yield_icma_pct"] - 0.80

    # 4. Dated corporate hybrid (Vodafone 7.00% 2079, 5Y + 487.3bp + 75bp step-up 2049)
    vod = parse_ore_bond_file(_find_xml("US92857WBQ24"))
    vod_lo = analyze_from_price(vod, "2026-12-23", 102.0, cmt_rate=0.0200)  # 6.873% -> ~neutral
    vod_hi = analyze_from_price(vod, "2026-12-23", 102.0, cmt_rate=0.0486)  # 9.733% -> +273 bp step-up
    assert vod_hi["call_economics"] == "High Call Incentive"
    assert vod_hi["extension_yield_icma_pct"] > vod_lo["extension_yield_icma_pct"] + 2.0
    assert vod_hi["extension_pickup_bps"] > 200.0  # Extension pays much more than YTC @ 102

    # 5. Fast hot path populates extension_yield_icma_pct on both Perp and Dated Hybrids
    fast_p = solve_price_fast(banest, "2026-12-23", 101.0, compute_risk=True)
    assert fast_p["extension_yield_icma_pct"] is not None
    fast_v = solve_price_fast(vod, "2026-12-23", 102.0, compute_risk=True)
    assert fast_v["extension_yield_icma_pct"] is not None

    print("PASS: test_two_phase_perpetuity_identity_and_call_economics")


def test_fixing_store_ust_cmt_csv_parser() -> None:
    sample_csv = (
        'Date,"1 Mo","2 Mo","3 Mo","6 Mo","1 Yr","2 Yr","3 Yr","5 Yr","7 Yr","10 Yr","20 Yr","30 Yr"\n'
        "12/21/2026,4.25,4.22,4.20,4.15,4.10,4.55,4.60,4.72,4.81,4.90,5.15,5.08\n"
        "12/18/2026,4.24,4.21,4.19,4.14,4.09,4.52,4.58,4.70,4.79,4.88,5.12,5.05\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        fs = FixingStore(Path(tmp) / "fixings.db")
        with patch("fixing_store._http_get_text", return_value=sample_csv):
            counts = fs.fetch_ust_cmt(year=2026)
        assert counts["USD-CMT-5Y"] == 2
        assert counts["USD-CMT-10Y"] == 2
        assert abs(fs.get_latest("USD-CMT-5Y")["rate_pct"] - 4.72) < 1e-4
        assert abs(fs.get_latest("USD-CMT-10Y")["rate_pct"] - 4.90) < 1e-4
        fs.close()
    print("PASS: test_fixing_store_ust_cmt_csv_parser")


def test_api_rest_and_websocket_cmt_reset_end_to_end() -> None:
    os.environ["FEED_MODE"] = "mock"
    import api_server  # noqa: WPS433

    with TestClient(api_server.app) as client:
        # 1. Catalog exposes CMT reset metadata
        r = client.get("/v1/bonds")
        assert r.status_code == 200
        by_isin = {b["isin"]: b for b in r.json()["bonds"]}
        assert by_isin["USH42097FV46"]["is_cmt_reset"] is True
        assert by_isin["USH42097FV46"]["cmt_index_name"] == "USD-CMT-5Y"
        assert by_isin["USH42097FV46"]["reset_spread_bps"] == 309.0

        # 2. POST /v1/analytics/calculate with live cmt_rate override
        r_lo = client.post(
            "/v1/analytics/calculate",
            json={"isin": "USP1027DHQ71", "date": "2026-12-23", "quote": 100.0, "cmt_rate": 0.0300},
        )
        r_hi = client.post(
            "/v1/analytics/calculate",
            json={"isin": "USP1027DHQ71", "date": "2026-12-23", "quote": 100.0, "cmt_rate": 0.0550},
        )
        assert r_lo.status_code == 200 and r_hi.status_code == 200
        assert r_lo.json()["metrics"]["call_economics"] == "Extension Risk"
        assert r_hi.json()["metrics"]["call_economics"] == "High Call Incentive"
        assert r_hi.json()["metrics"]["extension_yield_icma_pct"] > r_lo.json()["metrics"]["extension_yield_icma_pct"]

        # 3. WebSocket streaming emits extension_yield_icma_pct & reset_coupon_pct
        with client.websocket_connect("/v1/stream/analytics") as ws:
            ws.send_json({"action": "subscribe", "isins": ["USH42097FV46", "US92857WBQ24"]})
            seen: dict[str, dict] = {}
            for _ in range(15):
                msg = ws.receive_json()
                if msg.get("type") == "analytics_update":
                    flds = msg.get("fields") or {}
                    if flds.get("bid") is not None:
                        seen[msg["isin"]] = flds
                        if "USH42097FV46" in seen and "US92857WBQ24" in seen:
                            break
            assert "USH42097FV46" in seen and "US92857WBQ24" in seen
            assert seen["USH42097FV46"]["is_cmt_reset"] is True
            assert seen["USH42097FV46"]["extension_yield_icma_pct"] is not None
            assert seen["US92857WBQ24"]["extension_yield_icma_pct"] is not None

    print("PASS: test_api_rest_and_websocket_cmt_reset_end_to_end")


if __name__ == "__main__":
    test_all_12_cmt_reset_xmls_validate_and_parse()
    test_two_phase_perpetuity_identity_and_call_economics()
    test_fixing_store_ust_cmt_csv_parser()
    test_api_rest_and_websocket_cmt_reset_end_to_end()
    print("\nALL CMT / CMS RESET TESTS PASSED!")

"""Automated unit & integration tests for Phase 6.4:
Local Tab Portfolio Risk & Cashflow Ladder (PORT):
- Exact MV, Clean P&L (amortizer-safe), and MV * ModDur * 1e-4 == Total $DV01 identity
- Institutional DV01-weighted vs MV-weighted YTM & Spreads
- Multi-currency USD + EUR FX conversion into USD or EUR base currency
- Portfolio KRD decomposition (years + $DV01 per bucket)
- Monthly (24M) & Annual aggregated coupon + principal cashflow ladder
- FastAPI POST /v1/portfolio/analyze end-to-end integration
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "src"))

from bond_parser import compute_portfolio_analytics, parse_ore_bond_file
from market_cache import MarketCache

BUEPRO_XML = ROOT_DIR / "bond-data" / "bonds" / "BUEPRO_6p625_20370901_GOVT-XS2385150334.xml"
PAMPAR_XML = ROOT_DIR / "bond-data" / "bonds" / "PAMPAR_7p875_20341216_CORP-USP7464EAT30.xml"
CHILE_EUR_XML = ROOT_DIR / "bond-data" / "bonds" / "CHILE_4p125_20340705_GOVT-XS2645248225.xml"


def test_multicurrency_portfolio_identities_and_pnl() -> None:
    """Verify exact MV * ModDur * 1e-4 == Total $DV01, amortizer Clean P&L, DV01-wt YTM & KRDs."""
    buepro = parse_ore_bond_file(BUEPRO_XML)
    pampar = parse_ore_bond_file(PAMPAR_XML)
    chile = parse_ore_bond_file(CHILE_EUR_XML)

    holdings = [
        {
            "parsed": buepro,
            "face_amount": 100_000.0,
            "quote_price": 67.50,
            "avg_cost": 62.00,
            "settle_date": "2026-12-08",
            "description": "BUEPRO 6.625 2037",
        },
        {
            "parsed": pampar,
            "face_amount": 100_000.0,
            "quote_price": 101.25,
            "avg_cost": 99.00,
            "settle_date": "2026-12-08",
            "description": "PAMPAR 7.875 2034",
        },
        {
            "parsed": chile,
            "face_amount": 100_000.0,
            "quote_price": 98.50,
            "avg_cost": 97.00,
            "settle_date": "2026-12-08",
            "description": "CHILE 4.125 2034 EUR",
        },
    ]

    res = compute_portfolio_analytics(holdings, base_currency="USD", include_krd=True)
    s = res["summary"]
    assert res["position_count"] == 3
    assert len(res["skipped"]) == 0

    # 1. Exact MV * ModDur * 1e-4 == Total $DV01 identity
    implied_dv01 = s["total_mv"] * s["mod_dur"] * 1e-4
    assert abs(implied_dv01 - s["total_dollar_dv01"]) < 0.05, (
        f"Implied $DV01 ({implied_dv01:.2f}) != Total $DV01 ({s['total_dollar_dv01']:.2f})"
    )

    # 2. Amortizer Clean P&L must scale by factor (0.8604), NOT 1.0!
    p_bue = next(p for p in res["positions"] if p["isin"] == "XS2385150334")
    expected_bue_pnl = 100_000.0 * p_bue["principal_factor"] * ((67.50 - 62.00) / 100.0)
    assert abs(p_bue["clean_pnl_base"] - expected_bue_pnl) < 0.05

    # 3. EUR bond converted to USD (> 100k face since 1 EUR > 1 USD)
    p_chl = next(p for p in res["positions"] if p["isin"] == "XS2645248225")
    assert p_chl["fx_to_base"] > 1.0
    assert p_chl["mv_base"] > p_chl["mv_native"]

    # 4. DV01-weighted YTM < MV-weighted YTM because lower-yield PAMPAR/CHILE have longer ModDur than high-yield BUEPRO
    assert s["ytm_icma_dv01_weighted_pct"] < s["ytm_icma_mv_weighted_pct"]
    assert s["g_spread_dv01_weighted_bps"] < s["g_spread_mv_weighted_bps"]

    # 5. Portfolio weights sum to 100%
    assert abs(sum(p["mv_weight_pct"] for p in res["positions"]) - 100.0) < 0.05
    assert abs(sum(p["dv01_weight_pct"] for p in res["positions"]) - 100.0) < 0.05

    # 6. Portfolio KRDs and $DV01 per bucket
    assert len(res["krds"]) == 9
    assert sum(res["krds"].values()) > 4.0
    assert abs(sum(res["krd_dollars"].values()) - s["total_mv"] * sum(res["krds"].values()) * 1e-4) < 0.5

    # 7. Cashflow ladders populated (annual has maturity spikes in 2034 & 2037)
    assert len(res["cashflow_ladder"]["monthly"]) > 0
    ann_by_yr = {r["period"]: r for r in res["cashflow_ladder"]["annual"]}
    assert "2034" in ann_by_yr and ann_by_yr["2034"]["principal"] > 200_000.0
    assert s["next_12m_principal"] > 0.0  # BUEPRO scheduled amortization
    assert s["next_12m_coupons"] > 0.0

    # 8. EUR base currency conversion works cleanly in reverse
    res_eur = compute_portfolio_analytics(holdings, base_currency="EUR", include_krd=False)
    assert res_eur["base_currency"] == "EUR"
    assert res_eur["summary"]["total_mv"] < s["total_mv"]  # EUR is stronger than USD
    print(f"[PASS] test_multicurrency_portfolio_identities_and_pnl (MV=${s['total_mv']:,.2f}, $DV01=${s['total_dollar_dv01']:.2f})")


def test_fastapi_portfolio_endpoint_end_to_end() -> None:
    """End-to-end POST /v1/portfolio/analyze test with isolated temp SQLite cache."""
    os.environ["FEED_MODE"] = "mock"
    from fastapi.testclient import TestClient
    import api_server

    orig_cache = api_server.cache
    orig_mode = api_server.hub.mode
    with tempfile.TemporaryDirectory() as tmp:
        tmp_cache = MarketCache(Path(tmp) / "port_test_cache.db")
        api_server.cache = tmp_cache
        api_server.repo.cache = tmp_cache
        api_server.hub.cache = tmp_cache
        api_server.hub.mode = "mock"
        try:
            with TestClient(api_server.app) as client:
                r = client.post(
                    "/v1/portfolio/analyze",
                    json={
                        "base_currency": "USD",
                        "quote_mode": "mid",
                        "include_krd": True,
                        "positions": [
                            {"isin": "XS2385150334", "face_amount": 100000, "quote": 67.50, "avg_cost": 62.00},
                            {"isin": "USP7464EAT30", "face_amount": 150000, "quote": 101.25, "avg_cost": 99.50},
                            {"isin": "ZZ0000000000", "face_amount": 50000, "quote": 100.00},
                        ],
                    },
                )
                assert r.status_code == 200, r.text
                d = r.json()
                assert d["position_count"] == 2
                assert len(d["skipped"]) == 1 and d["skipped"][0]["isin"] == "ZZ0000000000"
                assert d["summary"]["total_mv"] > 200_000.0
                assert d["summary"]["total_clean_pnl"] > 0.0
                assert d["summary"]["total_dollar_dv01"] > 50.0
                assert len(d["allocations"]["issuer"]) == 2
                assert len(d["cashflow_ladder"]["annual"]) >= 5
        finally:
            tmp_cache.close()
            api_server.cache = orig_cache
            api_server.repo.cache = orig_cache
            api_server.hub.cache = orig_cache
            api_server.hub.mode = orig_mode
    print("[PASS] test_fastapi_portfolio_endpoint_end_to_end")


if __name__ == "__main__":
    test_multicurrency_portfolio_identities_and_pnl()
    test_fastapi_portfolio_endpoint_end_to_end()
    print("\nALL PHASE 6.4 PORTFOLIO ANALYTICS (PORT) TESTS PASSED!")

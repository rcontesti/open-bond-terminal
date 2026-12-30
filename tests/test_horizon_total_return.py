"""Automated unit & integration tests for Phase 6.3:
Horizon & Scenario Total-Return Analysis (TRA):
- Exact 4-way Original-Face P&L identity (< 1e-12) on amortizing & bullet bonds
- Exact Brent Breakeven Widening verification (total return == 0.0% at breakeven shock)
- Curve Roll-Down toggle & sign verification
- Matured-before-horizon safeguard (zero exit price risk, full redemption reinvested)
- Perpetual bond Horizon TRA support
- FastAPI POST /v1/analytics/horizon end-to-end integration
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "src"))

from bond_parser import compute_horizon_total_return, parse_ore_bond_file
from market_cache import MarketCache

BUEPRO_XML = ROOT_DIR / "bond-data" / "bonds" / "BUEPRO_6p625_20370901_GOVT-XS2385150334.xml"
PAMPAR_XML = ROOT_DIR / "bond-data" / "bonds" / "PAMPAR_7p875_20341216_CORP-USP7464EAT30.xml"
COSAN_PERP_XML = ROOT_DIR / "bond-data" / "bonds" / "CSANBZ_8p25_PERP_CORP-XS0556373347.xml"


def test_exact_4way_identity_amortizer_and_bullet() -> None:
    """Carry + Reinv + RollDown + Shock must equal Total P&L to machine precision (< 1e-12)."""
    for label, xml_path, px in [
        ("AMORTIZER_BUEPRO", BUEPRO_XML, 67.50),
        ("BULLET_PAMPAR", PAMPAR_XML, 101.25),
    ]:
        parsed = parse_ore_bond_file(xml_path)
        res = compute_horizon_total_return(
            parsed,
            settle_date="2026-12-08",
            quote_price=px,
            horizon_months=12,
            reinv_rate_dec=0.042,
            include_rolldown=True,
        )
        assert res["identity_max_residual"] < 1e-12, f"{label}: residual {res['identity_max_residual']}"
        assert len(res["scenarios"]) == 7

        # Verify monotonicity: lower yield shock (-100bp) beats higher yield shock (+100bp)
        rets = [s["total_return_pct"] for s in res["scenarios"]]
        assert rets[0] > rets[-1], f"{label}: expected rally return > selloff return, got {rets}"

        # Check amortizer actually collected interim principal amortization and reduced factor
        if label == "AMORTIZER_BUEPRO":
            assert res["horizon_state"]["interim_principal"] > 0.0
            assert res["horizon_state"]["principal_factor"] < res["initial"]["principal_factor"]
        else:
            assert res["horizon_state"]["interim_principal"] == 0.0
            assert res["horizon_state"]["principal_factor"] == 1.0
    print("[PASS] test_exact_4way_identity_amortizer_and_bullet")


def test_breakeven_widening_exact_zero_return() -> None:
    """Evaluating Horizon TRA at the Brent-solved breakeven shock must return exactly 0.00%."""
    for xml_path, px in [(BUEPRO_XML, 67.50), (PAMPAR_XML, 101.25)]:
        parsed = parse_ore_bond_file(xml_path)
        res = compute_horizon_total_return(parsed, "2026-12-08", px, horizon_months=12, reinv_rate_dec=0.042)
        be_bps = res["breakeven_widening_bps"]
        assert be_bps is not None and be_bps > 0.0

        check = compute_horizon_total_return(
            parsed,
            "2026-12-08",
            px,
            horizon_months=12,
            reinv_rate_dec=0.042,
            shocks_bps=[be_bps],
        )
        ret_at_be = check["scenarios"][0]["total_return_pct"]
        assert abs(ret_at_be) < 0.01, f"Expected ~0% total return at breakeven {be_bps}bp, got {ret_at_be}%"
    print(f"[PASS] test_breakeven_widening_exact_zero_return (PAMPAR BE={be_bps} bps)")


def test_rolldown_toggle_and_matured_before_horizon() -> None:
    """Roll-down toggle must zero roll P&L; horizon past maturity must collect full redemption with 0 exit risk."""
    pampar = parse_ore_bond_file(PAMPAR_XML)

    r_off = compute_horizon_total_return(pampar, "2026-12-08", 101.25, horizon_months=12, include_rolldown=False)
    assert r_off["horizon_state"]["rolldown_bps"] == 0.0
    assert r_off["base_scenario"]["rolldown_pts"] == 0.0

    # Horizon after 2034-12-16 maturity (e.g. 2035-06-08)
    r_mat = compute_horizon_total_return(
        pampar,
        settle_date="2034-06-08",
        quote_price=99.50,
        horizon_months=12,
        reinv_rate_dec=0.04,
    )
    assert r_mat["matured_before_horizon"] is True
    assert r_mat["horizon_state"]["principal_factor"] == 0.0
    assert r_mat["horizon_state"]["interim_principal"] == 100.0
    assert r_mat["breakeven_widening_bps"] is None
    # All shocks must produce identical total return since bond already matured!
    rets = {s["total_return_pct"] for s in r_mat["scenarios"]}
    assert len(rets) == 1, f"Expected identical return across shocks after maturity, got {rets}"
    assert r_mat["identity_max_residual"] < 1e-12
    print("[PASS] test_rolldown_toggle_and_matured_before_horizon")


def test_perpetual_bond_horizon_tra() -> None:
    """Perpetual bond must compute exact Horizon TRA and breakeven widening cleanly."""
    perp = parse_ore_bond_file(COSAN_PERP_XML)
    res = compute_horizon_total_return(perp, "2026-12-08", 100.50, horizon_months=12, reinv_rate_dec=0.04)
    assert res["identity_max_residual"] < 1e-12
    assert res["horizon_state"]["interim_coupons"] > 0.0
    assert res["breakeven_widening_bps"] is not None and res["breakeven_widening_bps"] > 0.0
    print(f"[PASS] test_perpetual_bond_horizon_tra (BE={res['breakeven_widening_bps']} bps)")


def test_fastapi_horizon_endpoint_end_to_end() -> None:
    """End-to-end POST /v1/analytics/horizon test with isolated temp SQLite cache."""
    os.environ["FEED_MODE"] = "mock"
    from fastapi.testclient import TestClient
    import api_server

    orig_cache = api_server.cache
    orig_mode = api_server.hub.mode
    with tempfile.TemporaryDirectory() as tmp:
        tmp_cache = MarketCache(Path(tmp) / "horizon_test_cache.db")
        api_server.cache = tmp_cache
        api_server.repo.cache = tmp_cache
        api_server.hub.cache = tmp_cache
        api_server.hub.mode = "mock"
        try:
            with TestClient(api_server.app) as client:
                r = client.post(
                    "/v1/analytics/horizon",
                    json={
                        "isin": "XS2385150334",
                        "quote": 67.50,
                        "settle_date": "2026-12-08",
                        "horizon_months": 12,
                        "reinv_rate_pct": 4.25,
                        "include_rolldown": True,
                    },
                )
                assert r.status_code == 200, r.text
                d = r.json()
                assert d["isin"] == "XS2385150334"
                assert d["identity_max_residual"] < 1e-12
                assert d["breakeven_widening_bps"] > 400.0
                assert len(d["scenarios"]) == 7
                assert d["horizon_state"]["reinv_rate_pct"] == 4.25

                r_404 = client.post("/v1/analytics/horizon", json={"isin": "ZZ0000000000", "quote": 100.0})
                assert r_404.status_code == 404
        finally:
            tmp_cache.close()
            api_server.cache = orig_cache
            api_server.repo.cache = orig_cache
            api_server.hub.cache = orig_cache
            api_server.hub.mode = orig_mode
    print("[PASS] test_fastapi_horizon_endpoint_end_to_end")


if __name__ == "__main__":
    test_exact_4way_identity_amortizer_and_bullet()
    test_breakeven_widening_exact_zero_return()
    test_rolldown_toggle_and_matured_before_horizon()
    test_perpetual_bond_horizon_tra()
    test_fastapi_horizon_endpoint_end_to_end()
    print("\nALL PHASE 6.3 HORIZON TOTAL-RETURN (TRA) TESTS PASSED!")

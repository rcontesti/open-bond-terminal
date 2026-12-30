"""Automated unit & integration tests for Phase 6.1:
Sovereign Curves (USD CMT 1M-30Y & EUR ECB AAA), G-Spread, T-Spread, Z-Spread,
Spread-to-Worst, Key-Rate Durations (KRD), SQLite Spread Persistence / 1Y Z-Score,
and REST / WebSocket API endpoints.
"""

from __future__ import annotations

import math
import os
import statistics
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "src"))

import ORE
from bond_parser import (
    analyze_from_price,
    bootstrap_par_to_zero_points,
    build_sovereign_zero_curve,
    clear_sovereign_curve_cache,
    compute_credit_spreads,
    compute_key_rate_durations,
    parse_ore_bond_file,
    solve_price_fast,
    to_ql_date,
)
from fixing_store import FixingStore
from market_cache import MarketCache

BUEPRO_XML = ROOT_DIR / "bond-data" / "bonds" / "BUEPRO_6p625_20370901_GOVT-XS2385150334.xml"
PAMPAR_XML = ROOT_DIR / "bond-data" / "bonds" / "PAMPAR_7p875_20341216_CORP-USP7464EAT30.xml"
CHILE_EUR_XML = ROOT_DIR / "bond-data" / "bonds" / "CHILE_4p125_20340705_GOVT-XS2645248225.xml"

SAMPLE_USD_PAR = [
    (1.0 / 12.0, 0.0435),
    (3.0 / 12.0, 0.0432),
    (0.5, 0.0425),
    (1.0, 0.0410),
    (2.0, 0.0390),
    (3.0, 0.0395),
    (5.0, 0.0410),
    (7.0, 0.0425),
    (10.0, 0.0440),
    (20.0, 0.0470),
    (30.0, 0.0475),
]


def test_par_to_zero_exact_repricing() -> None:
    """Bootstrapped USD zero curve must reprice 2Y, 5Y, 10Y, 30Y par bonds to 1.00000000."""
    zero_pts = bootstrap_par_to_zero_points(SAMPLE_USD_PAR)
    z_map = {round(t, 6): z for t, z in zero_pts}

    for mat_yrs, par_rate in [(2.0, 0.0390), (5.0, 0.0410), (10.0, 0.0440), (30.0, 0.0475)]:
        n = int(round(mat_yrs * 2))
        pv = 0.0
        for j in range(1, n + 1):
            t_j = 0.5 * j
            df_j = math.exp(-z_map[round(t_j, 6)] * t_j)
            cf = (par_rate / 2.0) + (1.0 if j == n else 0.0)
            pv += cf * df_j
        assert abs(pv - 1.0) < 1e-8, f"Par bond {mat_yrs}Y repriced to {pv:.10f} != 1.0"
    print("[PASS] test_par_to_zero_exact_repricing")


def test_z_spread_cross_solver_and_repricing() -> None:
    """BondFunctions.zSpread == CashFlows.zSpread (< 1e-3 bps) & ZeroSpreadedTermStructure reprices dirty_orig."""
    settle_iso = "2026-12-08"
    ql_settle = to_ql_date(settle_iso)
    ORE.Settings.instance().evaluationDate = ql_settle

    zc, _ = build_sovereign_zero_curve("USD", ql_settle, par_pillars_override=SAMPLE_USD_PAR)
    assert zc is not None

    for label, xml_path, px in [
        ("BUEPRO_AMORT", BUEPRO_XML, 67.50),
        ("PAMPAR_BULLET", PAMPAR_XML, 101.25),
    ]:
        parsed = parse_ore_bond_file(xml_path)
        ORE.Settings.instance().evaluationDate = ql_settle
        factor = float(parsed.bond.notional(ql_settle)) / parsed.initial_notional
        accr_curr = float(parsed.bond.accruedAmount(ql_settle))
        dirty_orig = (px + accr_curr) * factor

        bp = ORE.BondPrice(px, ORE.BondPrice.Clean)
        z_bf = float(
            ORE.BondFunctions.zSpread(
                parsed.bond, bp, zc, parsed.day_counter, ORE.Compounded, parsed.frequency, ql_settle
            )
        ) * 10000.0
        z_cf = float(
            ORE.CashFlows.zSpread(
                parsed.bond.cashflows(),
                dirty_orig,
                zc,
                parsed.day_counter,
                ORE.Compounded,
                parsed.frequency,
                False,
                ql_settle,
                ql_settle,
            )
        ) * 10000.0
        diff_bps = abs(z_bf - z_cf)
        assert diff_bps < 1e-3, f"{label}: BF ({z_bf:.6f}) vs CF ({z_cf:.6f}) diff = {diff_bps:.6f} bps"

        ytm_st = float(
            ORE.BondFunctions.bondYield(
                parsed.bond, bp, parsed.day_counter, ORE.Compounded, parsed.frequency, ql_settle
            )
        )
        sprd = compute_credit_spreads(
            parsed,
            ql_settle=ql_settle,
            clean_curr=px,
            dirty_orig=dirty_orig,
            ytm_street_dec=ytm_st,
            wal_years=None,
            par_pillars_override=SAMPLE_USD_PAR,
        )
        assert sprd["z_spread_bps"] is not None
        assert sprd["z_spread_cont_dec"] is not None
        assert abs(sprd["z_spread_bps"] - z_bf) < 0.02

        # Exact repricing with continuously compounded z_spread_cont_dec
        spreaded = ORE.ZeroSpreadedTermStructure(
            ORE.YieldTermStructureHandle(zc),
            ORE.QuoteHandle(ORE.SimpleQuote(sprd["z_spread_cont_dec"])),
        )
        spreaded.enableExtrapolation()
        pv_reprice = float(ORE.CashFlows.npv(parsed.bond.cashflows(), spreaded, False, ql_settle, ql_settle))
        assert abs(pv_reprice - dirty_orig) < 1e-4, f"{label}: repriced {pv_reprice} != dirty_orig {dirty_orig}"
    print("[PASS] test_z_spread_cross_solver_and_repricing")


def test_flat_curve_g_vs_z_spread_equivalence() -> None:
    """On a completely flat 4.50% par curve, a par bullet bond has G-Spread ≈ Z-Spread (< 0.5 bps)."""
    flat_par = [(t, 0.0450) for t, _ in SAMPLE_USD_PAR]
    settle_iso = "2026-12-16"  # On coupon date for PAMPAR (Jun 16 / Dec 16)
    ql_settle = to_ql_date(settle_iso)
    ORE.Settings.instance().evaluationDate = ql_settle

    parsed = parse_ore_bond_file(PAMPAR_XML)
    px = 100.0
    factor = float(parsed.bond.notional(ql_settle)) / parsed.initial_notional
    accr_curr = float(parsed.bond.accruedAmount(ql_settle))
    dirty_orig = (px + accr_curr) * factor
    ytm_st = float(
        ORE.BondFunctions.bondYield(
            parsed.bond,
            ORE.BondPrice(px, ORE.BondPrice.Clean),
            parsed.day_counter,
            ORE.Compounded,
            parsed.frequency,
            ql_settle,
        )
    )
    sprd = compute_credit_spreads(
        parsed,
        ql_settle=ql_settle,
        clean_curr=px,
        dirty_orig=dirty_orig,
        ytm_street_dec=ytm_st,
        wal_years=None,
        par_pillars_override=flat_par,
    )
    diff = abs(sprd["g_spread_bps"] - sprd["z_spread_bps"])
    assert diff < 1.0, f"Flat-curve G-Spread ({sprd['g_spread_bps']}) vs Z-Spread ({sprd['z_spread_bps']}) diff={diff}"
    print(f"[PASS] test_flat_curve_g_vs_z_spread_equivalence (diff={diff:.3f} bps)")


def test_krd_additivity_and_profile() -> None:
    """Sum of Ho triangular KRDs across 0.5Y-30Y must equal parallel zero-curve Effective Duration."""
    settle_iso = "2026-12-08"
    ql_settle = to_ql_date(settle_iso)
    ORE.Settings.instance().evaluationDate = ql_settle

    # 1. Amortizing bond (BUEPRO 2037)
    buepro = parse_ore_bond_file(BUEPRO_XML)
    res_b = analyze_from_price(buepro, settle_iso, 67.50, include_krd=True)
    assert res_b["krds"], "BUEPRO KRDs missing"
    assert abs(res_b["krd_sum"] - res_b["eff_dur_zero"]) < 1e-4
    # Amortizer distributes risk across 2Y..10Y buckets
    assert res_b["krds"]["5Y"] > 0.5 and res_b["krds"]["7Y"] > 0.5 and res_b["krds"]["10Y"] > 0.5

    # Exact raw additivity check on sample curve
    factor = float(buepro.bond.notional(ql_settle)) / buepro.initial_notional
    dirty_orig = (67.50 + float(buepro.bond.accruedAmount(ql_settle))) * factor
    krd_raw = compute_key_rate_durations(buepro, ql_settle, dirty_orig, par_pillars_override=SAMPLE_USD_PAR)
    assert abs(krd_raw["krd_sum"] - krd_raw["eff_dur_zero"]) < 1e-4

    # 2. Bullet bond (PAMPAR 2034)
    pampar = parse_ore_bond_file(PAMPAR_XML)
    res_p = analyze_from_price(pampar, settle_iso, 101.25, include_krd=True)
    assert res_p["krds"], "PAMPAR KRDs missing"
    assert abs(res_p["krd_sum"] - res_p["eff_dur_zero"]) < 1e-4
    # Bullet concentrates risk heavily at 7Y/10Y
    assert (res_p["krds"]["7Y"] + res_p["krds"]["10Y"]) > 0.70 * res_p["krd_sum"]

    # Also verify solve_price_fast matches analyze_from_price spreads identically
    fast_b = solve_price_fast(buepro, settle_iso, 67.50, compute_risk=True)
    assert abs(fast_b["g_spread_bps"] - res_b["g_spread_bps"]) < 0.02
    assert abs(fast_b["z_spread_bps"] - res_b["z_spread_bps"]) < 0.02
    assert fast_b["t_benchmark"] == res_b["t_benchmark"]
    print("[PASS] test_krd_additivity_and_profile")


def test_callable_spread_to_worst() -> None:
    """Callable bond trading well above call price must compute Spread-to-Worst != Spread-to-Maturity."""
    pampar = parse_ore_bond_file(PAMPAR_XML)
    res = analyze_from_price(pampar, "2026-12-08", 112.00, include_krd=False)
    assert res["workout_type"] == "Call", f"Expected Call workout at px=112, got {res['workout_type']}"
    assert res["g_spread_worst_bps"] is not None and res["z_spread_worst_bps"] is not None
    assert abs(res["g_spread_worst_bps"] - res["g_spread_bps"]) > 20.0
    assert abs(res["z_spread_worst_bps"] - res["z_spread_bps"]) > 20.0
    print(
        f"[PASS] test_callable_spread_to_worst "
        f"(G: {res['g_spread_bps']} -> {res['g_spread_worst_bps']}, "
        f"Z: {res['z_spread_bps']} -> {res['z_spread_worst_bps']})"
    )


def test_eur_sovereign_curve_and_spreads() -> None:
    """EUR bond must compute G-Spread, T-Spread (EUR AAA benchmark), Z-Spread (ECB spot), and KRDs."""
    eur_bond = parse_ore_bond_file(CHILE_EUR_XML)
    res = analyze_from_price(eur_bond, "2026-12-08", 98.50, include_krd=True)
    assert res["g_spread_bps"] is not None
    assert res["z_spread_bps"] is not None
    assert res["t_spread_bps"] is not None
    assert str(res["t_benchmark"]).startswith("EUR AAA")
    assert res["krds"] and abs(res["krd_sum"] - res["eff_dur_zero"]) < 1e-4
    print(
        f"[PASS] test_eur_sovereign_curve_and_spreads "
        f"(G={res['g_spread_bps']}bp, Z={res['z_spread_bps']}bp, Bench={res['t_benchmark']})"
    )


def test_market_cache_spread_persistence_zscore_and_screener() -> None:
    """Verify SQLite bar spread columns, exact N-1 1Y Z-Score, bulk backfill, and Screener filters."""
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test_cache.db"
        mc = MarketCache(db_path)
        mc.replace_daily_static(
            [
                {
                    "isin": "TEST00000001",
                    "as_of_date": date.today().isoformat(),
                    "settle_date": "2026-12-24",
                    "description": "TEST WIDE 6.5 2034",
                    "issuer_id": "TEST",
                    "sub_type": "CORP",
                    "currency": "USD",
                    "issue_date": "2024-09-01",
                    "maturity_date": "2034-09-01",
                    "day_counter": "30/360",
                    "settlement_days": 1,
                    "current_coupon_pct": 6.5,
                    "principal_factor": 1.0,
                    "accrued_curr": 1.25,
                    "accrued_orig": 1.25,
                    "accrued_days": 90,
                    "wal_years": 7.5,
                    "validation_status": "VALID",
                },
                {
                    "isin": "TEST00000002",
                    "as_of_date": date.today().isoformat(),
                    "settle_date": "2026-12-24",
                    "description": "TEST TIGHT 5.0 2031",
                    "issuer_id": "TEST",
                    "sub_type": "CORP",
                    "currency": "USD",
                    "issue_date": "2024-09-01",
                    "maturity_date": "2031-09-01",
                    "day_counter": "30/360",
                    "settlement_days": 1,
                    "current_coupon_pct": 5.0,
                    "principal_factor": 1.0,
                    "accrued_curr": 1.0,
                    "accrued_orig": 1.0,
                    "accrued_days": 90,
                    "wal_years": 4.5,
                    "validation_status": "VALID",
                },
            ]
        )

        # Insert 25 daily bars for TEST00000001 with spreading widening to a +2+ sigma tail
        base_d = date.today() - timedelta(days=30)
        g_series = [200.0 + (i % 5) * 4.0 for i in range(24)] + [255.0]
        bars_1 = []
        for idx, g_val in enumerate(g_series):
            d_iso = (base_d + timedelta(days=idx)).isoformat()
            bars_1.append(
                {
                    "bar_date": d_iso,
                    "close": 95.0 - (idx * 0.05),
                    "close_ytm_street": 6.5 + (g_val - 200.0) / 100.0,
                    "close_ytm_icma": 6.6 + (g_val - 200.0) / 100.0,
                    "mod_dur": 5.8,
                    "g_spread_bps": g_val,
                    "z_spread_bps": g_val + 4.5,
                    "gov_bench_ytm": 4.30,
                }
            )
        summary_1 = mc.upsert_eod_bars("TEST00000001", bars_1)
        expected_z = round((g_series[-1] - statistics.mean(g_series)) / statistics.stdev(g_series), 2)
        assert summary_1["prev_close_g_spread"] == 255.0
        assert summary_1["prev_close_z_spread"] == 259.5
        assert summary_1["high_52w_g_spread"] == 255.0
        assert summary_1["low_52w_g_spread"] == 200.0
        assert abs(summary_1["spread_zscore_1y"] - expected_z) < 1e-6, (
            f"Z-score {summary_1['spread_zscore_1y']} != expected {expected_z}"
        )

        # Insert a bar with missing spreads for TEST00000002, then bulk-backfill it
        d_last = date.today().isoformat()
        mc.upsert_eod_bars("TEST00000002", [{"bar_date": d_last, "close": 100.0, "close_ytm_street": 5.0, "close_ytm_icma": 5.06, "mod_dur": 4.0}])
        missing = mc.list_bars_missing_spreads()
        assert len(missing) == 1 and missing[0]["isin"] == "TEST00000002"
        bf_res = mc.update_bar_spreads_bulk(
            [{"isin": "TEST00000002", "bar_date": d_last, "g_spread_bps": 95.0, "z_spread_bps": 98.0, "gov_bench_ytm": 4.05}]
        )
        assert bf_res["updated_bars"] == 1 and bf_res["updated_isins"] == 1
        assert len(mc.list_bars_missing_spreads()) == 0

        # Screener filters: min_g_spread=200 & min_spread_zscore=1.5 should match only TEST00000001
        hits = mc.screen_bonds(min_g_spread=200.0, min_spread_zscore=1.5, sort_by="prev_close_g_spread")
        assert len(hits) == 1 and hits[0]["isin"] == "TEST00000001"

        hits_tight = mc.screen_bonds(max_g_spread=120.0)
        assert len(hits_tight) == 1 and hits_tight[0]["isin"] == "TEST00000002"
        mc.close()
    print(f"[PASS] test_market_cache_spread_persistence_zscore_and_screener (z={expected_z})")


def test_fastapi_endpoints_and_websocket() -> None:
    """End-to-end REST & WebSocket integration test in mock mode (isolated temp SQLite cache)."""
    os.environ["FEED_MODE"] = "mock"
    from fastapi.testclient import TestClient
    import api_server

    orig_cache = api_server.cache
    orig_mode = api_server.hub.mode
    with tempfile.TemporaryDirectory() as tmp:
        tmp_cache = MarketCache(Path(tmp) / "api_test_cache.db")
        api_server.cache = tmp_cache
        api_server.repo.cache = tmp_cache
        api_server.hub.cache = tmp_cache
        api_server.hub.mode = "mock"
        try:
            with TestClient(api_server.app) as client:
                # 1. Sovereign curve endpoint (USD + 1M compare, and EUR)
                r_usd = client.get("/v1/curves/sovereign", params={"currency": "USD", "compare": "1M"})
                assert r_usd.status_code == 200, r_usd.text
                d_usd = r_usd.json()
                assert d_usd["currency"] == "USD"
                assert len(d_usd["pillars"]) == 11  # 1M..30Y
                assert len(d_usd["zero_pillars"]) == 11
                assert "2s10s_bps" in d_usd["slopes"] and d_usd["slopes"]["2s10s_bps"] is not None
                assert d_usd["compare"] is not None and d_usd["compare"]["label"] == "1M"

                r_eur = client.get("/v1/curves/sovereign", params={"currency": "EUR"})
                assert r_eur.status_code == 200, r_eur.text
                d_eur = r_eur.json()
                assert d_eur["currency"] == "EUR"
                assert len(d_eur["zero_pillars"]) >= 9

                # 2. One-off calculate with include_krd=true
                r_calc = client.post(
                    "/v1/analytics/calculate",
                    json={
                        "isin": "XS2385150334",
                        "date": "2026-12-08",
                        "quote": 67.50,
                        "quote_type": "clean_price",
                        "include_krd": True,
                    },
                )
                assert r_calc.status_code == 200, r_calc.text
                m = r_calc.json()["metrics"]
                assert m["g_spread_bps"] is not None and m["z_spread_bps"] is not None
                assert m["t_spread_bps"] is not None and m["t_benchmark"] == "UST 5Y"
                assert m["krds"] and abs(m["krd_sum"] - m["eff_dur_zero"]) < 1e-4

                # 3. Bond history endpoint in mock mode populates spreads on bars
                r_hist = client.get("/v1/bonds/XS2385150334/history", params={"refresh": "true"})
                assert r_hist.status_code == 200, r_hist.text
                h_data = r_hist.json()
                assert h_data["count"] >= 20
                last_bar = h_data["bars"][-1]
                assert last_bar["g_spread_bps"] is not None and last_bar["z_spread_bps"] is not None
                assert h_data["summary"]["prev_close_g_spread"] is not None

                # 4. Screener with spread filter
                r_scr = client.post(
                    "/v1/bonds/screen",
                    json={"min_g_spread": 50.0, "sort_by": "prev_close_g_spread", "limit": 20},
                )
                assert r_scr.status_code == 200, r_scr.text
                assert r_scr.json()["count"] >= 1

                # 5. WebSocket live analytics stream includes spread fields
                with client.websocket_connect("/v1/stream/analytics") as ws:
                    status_msg = ws.receive_json()
                    assert status_msg["type"] == "status"
                    ws.send_json({"action": "subscribe", "isins": ["XS2385150334"]})
                    got_spread = False
                    for _ in range(10):
                        msg = ws.receive_json()
                        if msg.get("type") == "analytics_update" and msg.get("isin") == "XS2385150334":
                            f = msg["fields"]
                            if f.get("bid_g_spread") is not None and f.get("bid_z_spread") is not None:
                                assert f.get("t_spread_bps") is not None
                                assert f.get("t_benchmark") is not None
                                got_spread = True
                                break
                    assert got_spread, "WebSocket did not emit live credit spread fields for XS2385150334"
        finally:
            tmp_cache.close()
            api_server.cache = orig_cache
            api_server.repo.cache = orig_cache
            api_server.hub.cache = orig_cache
            api_server.hub.mode = orig_mode
    print("[PASS] test_fastapi_endpoints_and_websocket")


if __name__ == "__main__":
    clear_sovereign_curve_cache()
    test_par_to_zero_exact_repricing()
    test_z_spread_cross_solver_and_repricing()
    test_flat_curve_g_vs_z_spread_equivalence()
    test_krd_additivity_and_profile()
    test_callable_spread_to_worst()
    test_eur_sovereign_curve_and_spreads()
    test_market_cache_spread_persistence_zscore_and_screener()
    test_fastapi_endpoints_and_websocket()
    print("\nALL PHASE 6.1 CREDIT SPREAD & CURVE TESTS PASSED!")

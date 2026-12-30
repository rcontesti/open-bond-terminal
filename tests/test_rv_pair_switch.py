"""Automated unit & integration tests for Phase 6.2:
Relative-Value Pair / Switch Analyzer (FIHG):
- Exact Original-Face DV01-neutral, CS01-neutral, Cash-neutral, Equal-Face sizing
- Amortizing-bond factor safety (DV01_orig = DV01_curr * Factor)
- Aligned historical pair spread series (exact + holiday gap tolerance) & ±1σ / ±2σ bands
- FastAPI POST /v1/analytics/pair end-to-end integration (isolated temp SQLite cache)
"""

from __future__ import annotations

import os
import statistics
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "src"))

from bond_parser import compute_pair_history, compute_pair_switch, parse_ore_bond_file
from market_cache import MarketCache

BUEPRO_6625_XML = ROOT_DIR / "bond-data" / "bonds" / "BUEPRO_6p625_20370901_GOVT-XS2385150334.xml"
BUEPRO_525_XML = ROOT_DIR / "bond-data" / "bonds" / "BUEPRO_5p25_20370901_GOVT-XS2385150847.xml"
PAMPAR_XML = ROOT_DIR / "bond-data" / "bonds" / "PAMPAR_7p875_20341216_CORP-USP7464EAT30.xml"
CHILE_EUR_XML = ROOT_DIR / "bond-data" / "bonds" / "CHILE_4p125_20340705_GOVT-XS2645248225.xml"
IBRD_FRN_XML = ROOT_DIR / "bond-data" / "bonds" / "IBRD_FLR_20301004_GOVT-US459058KX08.xml"


def test_amortizing_vs_bullet_sizing_identities() -> None:
    """Original-Face DV01-neutral, Cash-neutral & Equal-Face switches must satisfy exact zero-residual identities."""
    sell_b = parse_ore_bond_file(BUEPRO_6625_XML)  # Amortizer (factor ~0.8604)
    buy_b = parse_ore_bond_file(PAMPAR_XML)  # Bullet (factor 1.0000)

    # 1. DV01-neutral mode
    r_dv = compute_pair_switch(sell_b, buy_b, 67.50, 101.25, "2026-12-08", "2026-12-08", 100_000.0, "dv01_neutral")
    assert r_dv["sell"]["principal_factor"] < 0.90
    assert abs(r_dv["sell"]["dv01_orig"] - r_dv["sell"]["dv01_curr"] * r_dv["sell"]["principal_factor"]) < 1e-5
    assert abs(r_dv["cash_and_risk"]["net_dv01_dollar"]) < 0.02, f"Expected ~0 net $DV01, got {r_dv['cash_and_risk']}"
    assert r_dv["sizing"]["face_b"] == r_dv["sizing"]["face_b_dv01_neutral"]
    assert any("Amortizing factor applied" in w for w in r_dv["warnings"])

    # 2. Cash-neutral mode
    r_cash = compute_pair_switch(sell_b, buy_b, 67.50, 101.25, "2026-12-08", "2026-12-08", 100_000.0, "cash_neutral")
    assert abs(r_cash["cash_and_risk"]["net_cash"]) < 0.05, f"Expected ~0 net cash, got {r_cash['cash_and_risk']}"
    assert r_cash["sizing"]["face_b"] == r_cash["sizing"]["face_b_cash_neutral"]

    # 3. Equal-face mode
    r_eq = compute_pair_switch(sell_b, buy_b, 67.50, 101.25, "2026-12-08", "2026-12-08", 250_000.0, "equal_face")
    assert r_eq["sizing"]["face_b"] == 250_000.0
    assert r_eq["sizing"]["hedge_ratio"] == 1.0
    print("[PASS] test_amortizing_vs_bullet_sizing_identities")


def test_frn_cs01_neutral_and_cross_currency_warning() -> None:
    """FRN CS01-neutral sizing & cross-currency warning must work cleanly."""
    frn = parse_ore_bond_file(IBRD_FRN_XML)
    bullet = parse_ore_bond_file(PAMPAR_XML)
    r_frn = compute_pair_switch(frn, bullet, 99.60, 101.25, "2026-12-22", "2026-12-22", 100_000.0, "cs01_neutral")
    assert r_frn["sizing"]["face_b_cs01_neutral"] is not None and r_frn["sizing"]["face_b_cs01_neutral"] > 0
    assert abs(r_frn["cash_and_risk"]["net_cs01_dollar"]) < 0.02

    usd_b = parse_ore_bond_file(BUEPRO_6625_XML)
    eur_b = parse_ore_bond_file(CHILE_EUR_XML)
    r_xc = compute_pair_switch(usd_b, eur_b, 67.50, 98.50, "2026-12-08", "2026-12-08", 100_000.0, "dv01_neutral")
    assert any("Cross-currency switch" in w for w in r_xc["warnings"])
    print("[PASS] test_frn_cs01_neutral_and_cross_currency_warning")


def test_pair_history_alignment_and_statistical_bands() -> None:
    """Aligned historical spread series must compute exact N-1 Mean, Std, ±1σ/±2σ, Z-Score, and handle holiday gaps."""
    start_d = date(2026, 6, 1)
    bars_a = []
    bars_b = []
    # 20 trading days; skip day 5 on A (1-day holiday gap -> should still align!) and test gap > 2 days
    for i in range(20):
        d = (start_d + timedelta(days=i)).isoformat()
        ya = 15.00 + (i % 4) * 0.10
        yb = 16.00 + (i % 5) * 0.12
        ga = 1050.0 + (i % 4) * 10.0
        gb = 1150.0 + (i % 5) * 12.0
        if i != 5:
            bars_a.append({"bar_date": d, "close": 65.0 + i * 0.1, "close_ytm_icma": ya, "g_spread_bps": ga, "z_spread_bps": ga + 5.0})
        bars_b.append({"bar_date": d, "close": 55.0 + i * 0.1, "close_ytm_icma": yb, "g_spread_bps": gb, "z_spread_bps": gb + 3.0})

    # Add an isolated bar 10 days later on B only (gap > 2 days -> must NOT align)
    bars_b.append({"bar_date": (start_d + timedelta(days=35)).isoformat(), "close": 58.0, "close_ytm_icma": 16.5, "g_spread_bps": 1200.0, "z_spread_bps": 1203.0})

    h = compute_pair_history(bars_a, bars_b, metric="ytm_icma", current_diff=175.0, max_align_gap_days=2)
    assert h["unit"] == "bps"
    assert h["count"] == 20  # day 5 aligned with 1-day gap; day 35 excluded (> 2 days)
    assert any(not p["exact_match"] for p in h["series"])

    diffs = [p["diff"] for p in h["series"]]
    exp_mean = statistics.mean(diffs)
    exp_std = statistics.stdev(diffs)
    exp_z = (175.0 - exp_mean) / exp_std
    st = h["stats"]
    assert abs(st["mean"] - round(exp_mean, 2)) < 0.02
    assert abs(st["std"] - round(exp_std, 2)) < 0.02
    assert abs(st["plus_2s"] - round(exp_mean + 2 * exp_std, 2)) < 0.02
    assert abs(st["z_score"] - round(exp_z, 2)) < 0.02
    assert st["signal"] == "WIDE / ATTRACTIVE BUY B"

    # Also verify G-Spread & Price modes
    h_g = compute_pair_history(bars_a, bars_b, metric="g_spread", current_diff=20.0, max_align_gap_days=2)
    assert h_g["unit"] == "bps" and h_g["stats"]["signal"] == "TIGHT / RICH BUY B"
    h_px = compute_pair_history(bars_a, bars_b, metric="price", max_align_gap_days=2)
    assert h_px["unit"] == "pts" and h_px["count"] == 20
    print(f"[PASS] test_pair_history_alignment_and_statistical_bands (n={h['count']}, z={st['z_score']})")


def test_fastapi_pair_endpoint_end_to_end() -> None:
    """End-to-end POST /v1/analytics/pair test with isolated temp SQLite cache & mock 1Y history."""
    os.environ["FEED_MODE"] = "mock"
    from fastapi.testclient import TestClient
    import api_server

    orig_cache = api_server.cache
    orig_mode = api_server.hub.mode
    with tempfile.TemporaryDirectory() as tmp:
        tmp_cache = MarketCache(Path(tmp) / "pair_test_cache.db")
        api_server.cache = tmp_cache
        api_server.repo.cache = tmp_cache
        api_server.hub.cache = tmp_cache
        api_server.hub.mode = "mock"
        try:
            with TestClient(api_server.app) as client:
                # Populate 1Y mock history for BUEPRO 6.625 & BUEPRO 5.25 (sibling amortizers)
                r1 = client.get("/v1/bonds/XS2385150334/history", params={"refresh": "true"})
                r2 = client.get("/v1/bonds/XS2385150847/history", params={"refresh": "true"})
                assert r1.status_code == 200 and r2.status_code == 200

                # 1. DV01-neutral EOD switch with g_spread history
                resp = client.post(
                    "/v1/analytics/pair",
                    json={
                        "sell_isin": "XS2385150334",
                        "buy_isin": "XS2385150847",
                        "face_a": 100000,
                        "sizing_mode": "dv01_neutral",
                        "quote_mode": "eod",
                        "metric": "g_spread",
                        "days": 365,
                    },
                )
                assert resp.status_code == 200, resp.text
                d = resp.json()
                assert d["sell"]["isin"] == "XS2385150334"
                assert d["buy"]["isin"] == "XS2385150847"
                assert abs(d["cash_and_risk"]["net_dv01_dollar"]) < 0.02
                assert d["pickup"]["g_spread_bps"] is not None
                assert d["pickup"]["z_spread_bps"] is not None
                assert d["history"]["count"] >= 200
                assert d["history"]["stats"]["z_score"] is not None

                # 2. Cash-neutral switch with manual price overrides
                resp_m = client.post(
                    "/v1/analytics/pair",
                    json={
                        "sell_isin": "XS2385150334",
                        "buy_isin": "XS2385150847",
                        "face_a": 100000,
                        "sizing_mode": "cash_neutral",
                        "quote_mode": "executable",
                        "sell_price": 67.50,
                        "buy_price": 56.00,
                        "metric": "ytm_icma",
                    },
                )
                assert resp_m.status_code == 200, resp_m.text
                dm = resp_m.json()
                assert dm["sell"]["price_source"] == "MANUAL"
                assert dm["buy"]["price_source"] == "MANUAL"
                assert abs(dm["cash_and_risk"]["net_cash"]) < 0.05

                # 3. Unknown ISIN returns 404
                r_404 = client.post(
                    "/v1/analytics/pair",
                    json={"sell_isin": "ZZ0000000000", "buy_isin": "XS2385150847"},
                )
                assert r_404.status_code == 404
        finally:
            tmp_cache.close()
            api_server.cache = orig_cache
            api_server.repo.cache = orig_cache
            api_server.hub.cache = orig_cache
            api_server.hub.mode = orig_mode
    print("[PASS] test_fastapi_pair_endpoint_end_to_end")


if __name__ == "__main__":
    test_amortizing_vs_bullet_sizing_identities()
    test_frn_cs01_neutral_and_cross_currency_warning()
    test_pair_history_alignment_and_statistical_bands()
    test_fastapi_pair_endpoint_end_to_end()
    print("\nALL PHASE 6.2 RV PAIR / SWITCH TESTS PASSED!")

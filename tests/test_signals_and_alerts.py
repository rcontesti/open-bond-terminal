"""Automated unit & integration tests for Phase 6.5:
Quantitative Screener Signals (1Y YTM Z-Score, Spread/ModDur, 12M Carry+RollDown)
and REST/WS API exposure.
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

from bond_parser import (
    compute_fast_carry_rolldown_12m,
    compute_horizon_total_return,
    parse_ore_bond_file,
)
from market_cache import MarketCache

BUEPRO_XML = ROOT_DIR / "bond-data" / "bonds" / "BUEPRO_6p625_20370901_GOVT-XS2385150334.xml"
PAMPAR_XML = ROOT_DIR / "bond-data" / "bonds" / "PAMPAR_7p875_20341216_CORP-USP7464EAT30.xml"


def test_fast_carry_rolldown_matches_horizon_tra() -> None:
    """Fast 12M Carry+RollDown signal must match Phase 6.3 TRA (Carry + RollDown) to <= 0.01%."""
    for xml_path, px in [(BUEPRO_XML, 67.50), (PAMPAR_XML, 101.25)]:
        parsed = parse_ore_bond_file(xml_path)
        tra = compute_horizon_total_return(
            parsed,
            settle_date="2026-12-08",
            quote_price=px,
            horizon_months=12,
            reinv_rate_dec=0.0,
            include_rolldown=True,
            shocks_bps=[0.0],
        )
        expected = round(tra["base_scenario"]["carry_pct"] + tra["base_scenario"]["rolldown_pct"], 2)
        fast = compute_fast_carry_rolldown_12m(
            parsed,
            settle_date="2026-12-08",
            clean_curr=px,
            ytm_street_dec=tra["initial"]["ytm_street_pct"] / 100.0,
        )
        assert fast is not None and abs(fast - expected) <= 0.01, f"{parsed.isin}: fast={fast} != expected={expected}"
    print("[PASS] test_fast_carry_rolldown_matches_horizon_tra")


def test_market_cache_quant_signals_and_screener() -> None:
    """Verify 1Y YTM Z-Score, Spread/ModDur, 12M Carry+RollDown persistence and SQL Screener filters."""
    with tempfile.TemporaryDirectory() as tmp:
        mc = MarketCache(Path(tmp) / "sig_test_cache.db")
        today_iso = date.today().isoformat()
        mc.replace_daily_static(
            [
                {
                    "isin": "SIG000000001",
                    "as_of_date": today_iso,
                    "settle_date": today_iso,
                    "description": "HIGH EFFICIENCY 9.0 2030",
                    "issuer_id": "ALPHA",
                    "sub_type": "CORP",
                    "currency": "USD",
                    "issue_date": "2024-01-01",
                    "maturity_date": "2030-01-01",
                    "day_counter": "30/360",
                    "settlement_days": 1,
                    "current_coupon_pct": 9.0,
                    "principal_factor": 1.0,
                    "accrued_curr": 1.0,
                    "accrued_orig": 1.0,
                    "accrued_days": 40,
                    "wal_years": 3.0,
                    "validation_status": "VALID",
                },
                {
                    "isin": "SIG000000002",
                    "as_of_date": today_iso,
                    "settle_date": today_iso,
                    "description": "LOW EFFICIENCY 5.0 2036",
                    "issuer_id": "BETA",
                    "sub_type": "CORP",
                    "currency": "USD",
                    "issue_date": "2024-01-01",
                    "maturity_date": "2036-01-01",
                    "day_counter": "30/360",
                    "settlement_days": 1,
                    "current_coupon_pct": 5.0,
                    "principal_factor": 1.0,
                    "accrued_curr": 1.0,
                    "accrued_orig": 1.0,
                    "accrued_days": 40,
                    "wal_years": 9.0,
                    "validation_status": "VALID",
                },
            ]
        )

        # Populate 25 daily bars for SIG000000001 with YTM spiking to a wide +Z-Score
        base_d = date.today() - timedelta(days=30)
        ytm_series = [8.00 + (i % 4) * 0.05 for i in range(24)] + [9.20]
        bars_1 = [
            {
                "bar_date": (base_d + timedelta(days=i)).isoformat(),
                "close": 98.0,
                "close_ytm_street": y - 0.15,
                "close_ytm_icma": y,
                "mod_dur": 2.5,
                "g_spread_bps": 400.0 + (i % 4) * 5.0 + (120.0 if i == 24 else 0.0),
                "z_spread_bps": 425.0 if i == 24 else 405.0,
                "gov_bench_ytm": 4.20,
            }
            for i, y in enumerate(ytm_series)
        ]
        s1 = mc.upsert_eod_bars("SIG000000001", bars_1)
        exp_ytm_z = round((ytm_series[-1] - statistics.mean(ytm_series)) / statistics.stdev(ytm_series), 2)
        assert abs(s1["ytm_zscore_1y"] - exp_ytm_z) < 1e-6
        assert s1["spread_per_dur"] == round(425.0 / 2.5, 2)  # 170.0 bp/yr

        # Low-efficiency bond: z_spread=160, mod_dur=8.0 -> 20.0 bp/yr
        mc.upsert_eod_bars(
            "SIG000000002",
            [
                {
                    "bar_date": today_iso,
                    "close": 100.0,
                    "close_ytm_street": 5.5,
                    "close_ytm_icma": 5.58,
                    "mod_dur": 8.0,
                    "g_spread_bps": 155.0,
                    "z_spread_bps": 160.0,
                }
            ],
        )

        # Persist 12M carry+rolldown signals via bulk helper
        mc.update_summary_signals_bulk({"SIG000000001": 9.85, "SIG000000002": 5.40})

        # Screen by min_spread_per_dur=100 & min_carry_rolldown=8.0 & min_ytm_zscore=1.5
        hits = mc.screen_bonds(
            min_spread_per_dur=100.0,
            min_carry_rolldown=8.0,
            min_ytm_zscore=1.5,
            sort_by="spread_per_dur",
        )
        assert len(hits) == 1 and hits[0]["isin"] == "SIG000000001"
        assert hits[0]["carry_rolldown_12m"] == 9.85
        assert hits[0]["spread_per_dur"] == 170.0
        mc.close()
    print(f"[PASS] test_market_cache_quant_signals_and_screener (ytm_z={exp_ytm_z}, sprd/dur=170.0)")


def test_fastapi_signals_end_to_end() -> None:
    """Verify POST /v1/bonds/screen & WS stream expose Phase 6.5 quantitative signals cleanly."""
    os.environ["FEED_MODE"] = "mock"
    from fastapi.testclient import TestClient
    import api_server

    orig_cache = api_server.cache
    orig_mode = api_server.hub.mode
    with tempfile.TemporaryDirectory() as tmp:
        tmp_cache = MarketCache(Path(tmp) / "sig_api_cache.db")
        api_server.cache = tmp_cache
        api_server.repo.cache = tmp_cache
        api_server.hub.cache = tmp_cache
        api_server.hub.mode = "mock"
        try:
            with TestClient(api_server.app) as client:
                # Populate 1Y mock bars for XS2385150334, then refresh summary signals
                r_h = client.get("/v1/bonds/XS2385150334/history", params={"refresh": "true"})
                assert r_h.status_code == 200
                sig_res = api_server._refresh_summary_signals(force=True)
                assert sig_res["updated"] >= 1

                r_scr = client.post(
                    "/v1/bonds/screen",
                    json={"min_spread_per_dur": 50.0, "min_carry_rolldown": 5.0, "sort_by": "carry_rolldown_12m"},
                )
                assert r_scr.status_code == 200, r_scr.text
                bonds = r_scr.json()["bonds"]
                assert any(b["isin"] == "XS2385150334" and b["carry_rolldown_12m"] is not None and b["spread_per_dur"] is not None for b in bonds)

                # WebSocket emits live spread_per_dur
                with client.websocket_connect("/v1/stream/analytics") as ws:
                    ws.receive_json()
                    ws.send_json({"action": "subscribe", "isins": ["XS2385150334"]})
                    got_spd = False
                    for _ in range(10):
                        msg = ws.receive_json()
                        if msg.get("type") == "analytics_update" and msg.get("fields", {}).get("spread_per_dur") is not None:
                            got_spd = True
                            break
                    assert got_spd, "WebSocket did not emit spread_per_dur"
        finally:
            tmp_cache.close()
            api_server.cache = orig_cache
            api_server.repo.cache = orig_cache
            api_server.hub.cache = orig_cache
            api_server.hub.mode = orig_mode
    print("[PASS] test_fastapi_signals_end_to_end")


if __name__ == "__main__":
    test_fast_carry_rolldown_matches_horizon_tra()
    test_market_cache_quant_signals_and_screener()
    test_fastapi_signals_end_to_end()
    print("\nALL PHASE 6.5 QUANT SIGNALS TESTS PASSED!")

"""Automated tests for the External Dealer CSV EOD Price Importer."""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

import api_server
from eod_csv_importer import parse_eod_csv, parse_flexible_date
from market_cache import MarketCache


def _assert_raises(exc_type, substr: str | None, fn) -> None:
    try:
        fn()
    except exc_type as exc:
        if substr and substr.lower() not in str(exc).lower():
            raise AssertionError(f"Expected '{substr}' in {exc!r}")
        return
    raise AssertionError(f"Expected {exc_type.__name__} to be raised")


def test_parse_flexible_date() -> None:
    assert parse_flexible_date("2026-12-21").isoformat() == "2026-12-21"
    assert parse_flexible_date("21/12/2026").isoformat() == "2026-12-21"
    assert parse_flexible_date("20261221").isoformat() == "2026-12-21"
    _assert_raises(ValueError, "Unrecognized date", lambda: parse_flexible_date("not-a-date"))
    print("[PASS] test_parse_flexible_date")


def test_parse_eod_csv_formats_and_errors() -> None:
    csv1 = (
        "isin,date,close,open,high,low,source\n"
        "XS2385150334,2026-12-21,67.25,67.00,67.50,66.90,dealer_run\n"
        "XS2385150334,22/12/2026,67.60,,,,\n"
    )
    rows1 = parse_eod_csv(csv1, default_source="fallback_src")
    assert len(rows1) == 2
    assert rows1[0]["bar_date"] == "2026-12-21"
    assert rows1[0]["open"] == 67.0
    assert rows1[0]["source"] == "dealer_run"
    assert rows1[1]["bar_date"] == "2026-12-22"
    assert rows1[1]["source"] == "fallback_src"

    tsv2 = "2026-12-21\t98.50\n2026-12-22\t98.75\n"
    rows2 = parse_eod_csv(tsv2, default_isin="XS2385150334", default_source="desk_tsv")
    assert len(rows2) == 2
    assert all(r["isin"] == "XS2385150334" and r["source"] == "desk_tsv" for r in rows2)

    _assert_raises(ValueError, "ISIN", lambda: parse_eod_csv("isin,date,close\nBADISIN,2026-12-21,95.0\n"))
    _assert_raises(ValueError, "positive", lambda: parse_eod_csv("isin,date,close\nXS2385150334,2026-12-21,-5.0\n"))
    print("[PASS] test_parse_eod_csv_formats_and_errors")


def test_api_eod_csv_import_isolated_and_authoring_routes_removed() -> None:
    """End-to-end FastAPI TestClient check using isolated temp bonds_dir and temp SQLite cache."""
    orig_cache = api_server.cache
    orig_repo = api_server.repo
    orig_hub_cache = api_server.hub.cache
    orig_hub_repo = api_server.hub.repo

    with tempfile.TemporaryDirectory() as td:
        tmp_root = Path(td)
        tmp_bonds_dir = tmp_root / "bonds"
        tmp_bonds_dir.mkdir(parents=True, exist_ok=True)
        tmp_ust_dir = tmp_root / "treasuries"
        tmp_ust_dir.mkdir(parents=True, exist_ok=True)
        src_xml = ROOT / "bond-data" / "bonds" / "BUEPRO_6p625_20370901_GOVT-XS2385150334.xml"
        shutil.copy2(src_xml, tmp_bonds_dir / src_xml.name)

        tmp_cache = MarketCache(tmp_root / "test_cache.db")
        tmp_repo = api_server.BondRepository(cache=tmp_cache, bonds_dir=tmp_bonds_dir, treasuries_dir=tmp_ust_dir)
        tmp_repo.reload(True)
        try:
            api_server.cache = tmp_cache
            api_server.repo = tmp_repo
            api_server.hub.cache = tmp_cache
            api_server.hub.repo = tmp_repo

            client = TestClient(api_server.app)

            # Verify removed XML-authoring routes are absent from the FastAPI app
            route_paths = {getattr(r, "path", "") for r in api_server.app.routes}
            assert "/v1/bonds/lookup/{isin}" not in route_paths
            assert "/v1/bonds/draft" not in route_paths
            assert "/v1/bonds/save" not in route_paths
            assert client.get("/v1/bonds/lookup/XS2385150334").status_code == 404
            assert client.post("/v1/bonds/draft", json={}).status_code in (404, 405)
            assert client.post("/v1/bonds/save", json={}).status_code in (404, 405)

            eod_csv = (
                "isin,date,close,source\n"
                "XS2385150334,2026-12-18,67.10,dealer_csv\n"
                "XS2385150334,2026-12-21,67.50,dealer_csv\n"
                "XS0000000000,2026-12-21,50.00,dealer_csv\n"
            )
            r_eod = client.post("/v1/eod/import-csv", json={"csv_text": eod_csv, "source": "dealer_csv"})
            assert r_eod.status_code == 200, r_eod.text
            eod_json = r_eod.json()
            assert eod_json["imported_bars"] == 2
            assert eod_json["imported_isins"] == ["XS2385150334"]
            assert len(eod_json["skipped"]) == 1
            assert eod_json["skipped"][0]["isin"] == "XS0000000000"

            bars = tmp_cache.get_history("XS2385150334", days=365)
            assert len(bars) == 2
            assert bars[-1]["close"] == 67.5
            assert bars[-1]["close_ytm_icma"] is not None and bars[-1]["close_ytm_icma"] > 10.0
            assert bars[-1]["mod_dur"] is not None and bars[-1]["mod_dur"] > 2.0
            assert bars[-1]["source"] == "dealer_csv"
        finally:
            tmp_cache.close()
            api_server.cache = orig_cache
            api_server.repo = orig_repo
            api_server.hub.cache = orig_hub_cache
            api_server.hub.repo = orig_hub_repo
    print("[PASS] test_api_eod_csv_import_isolated_and_authoring_routes_removed")


if __name__ == "__main__":
    test_parse_flexible_date()
    test_parse_eod_csv_formats_and_errors()
    test_api_eod_csv_import_isolated_and_authoring_routes_removed()
    print("\nALL EOD CSV IMPORTER TESTS PASSED!")

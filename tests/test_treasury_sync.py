"""Tests for U.S. Treasury Fiscal Data sync, reopening deduplication, safe pruner & API routes."""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from fastapi.testclient import TestClient

from bond_parser import analyze_from_price, parse_ore_bond_file
from market_cache import MarketCache
from treasury_sync import (
    consolidate_auctions,
    cusip_to_us_isin,
    load_treasury_manifest,
    prune_matured_synced_treasuries,
    sync_us_treasuries,
)


def _mock_fiscal_data_payload() -> dict:
    """Realistic Fiscal Data API v1 auctions_query response covering Bills, Reopenings, Notes, Bonds & FRNs."""
    return {
        "data": [
            # 1. Reopened 52-Week Bill auctioned again as a 13-Week Bill (same CUSIP 912797UD7 -> US912797UD79)
            {
                "cusip": "912797UD7",
                "security_type": "Bill",
                "security_term": "13-Week",
                "original_security_term": "52-Week",
                "issue_date": "2026-12-17",
                "original_issue_date": "2026-03-19",
                "dated_date": None,
                "maturity_date": "2027-03-18",
                "first_interest_payment_date": None,
                "int_rate": None,
                "spread": None,
                "reopening": "Yes",
            },
            {
                "cusip": "912797UD7",
                "security_type": "Bill",
                "security_term": "52-Week",
                "original_security_term": "52-Week",
                "issue_date": "2026-03-19",
                "original_issue_date": "2026-03-19",
                "dated_date": None,
                "maturity_date": "2027-03-18",
                "first_interest_payment_date": None,
                "int_rate": None,
                "spread": None,
                "reopening": "No",
            },
            # 2. Fresh 4-Week Bill (unique CUSIP 912797AA1 -> auto-synced)
            {
                "cusip": "912797AA1",
                "security_type": "Bill",
                "security_term": "4-Week",
                "original_security_term": "4-Week",
                "issue_date": "2026-12-17",
                "original_issue_date": "2026-12-17",
                "dated_date": None,
                "maturity_date": "2027-01-14",
                "first_interest_payment_date": None,
                "int_rate": None,
                "spread": None,
                "reopening": "No",
            },
            # 3. Recently matured Bill INSIDE 7-day grace period (matured 2026-12-19, as_of=2026-12-22)
            {
                "cusip": "912797AB9",
                "security_type": "Bill",
                "security_term": "4-Week",
                "original_security_term": "4-Week",
                "issue_date": "2026-11-21",
                "original_issue_date": "2026-11-21",
                "dated_date": None,
                "maturity_date": "2026-12-19",
                "first_interest_payment_date": None,
                "int_rate": None,
                "spread": None,
                "reopening": "No",
            },
            # 4. On-the-Run 10-Year Treasury Note (dated 2026-11-15, semi-annual May/Nov 15)
            {
                "cusip": "91282CZZ5",
                "security_type": "Note",
                "security_term": "9-Year 11-Month",
                "original_security_term": "10-Year",
                "issue_date": "2026-12-15",
                "original_issue_date": "2026-11-16",
                "dated_date": "2026-11-15",
                "maturity_date": "2036-11-15",
                "first_interest_payment_date": "2027-05-15",
                "int_rate": "4.250",
                "spread": None,
                "reopening": "Yes",
            },
            # 5. Off-the-Run older 10-Year Note (should be skipped when otr_only_notes_bonds=True)
            {
                "cusip": "91282CYY9",
                "security_type": "Note",
                "security_term": "10-Year",
                "original_security_term": "10-Year",
                "issue_date": "2026-08-15",
                "original_issue_date": "2026-08-15",
                "dated_date": "2026-08-15",
                "maturity_date": "2036-08-15",
                "first_interest_payment_date": "2027-02-15",
                "int_rate": "4.125",
                "spread": None,
                "reopening": "No",
            },
            # 6. On-the-Run 2-Year Note (month-end maturity 2028-11-30, odd first coupon check)
            {
                "cusip": "91282CXX2",
                "security_type": "Note",
                "security_term": "2-Year",
                "original_security_term": "2-Year",
                "issue_date": "2026-11-30",
                "original_issue_date": "2026-11-30",
                "dated_date": "2026-11-30",
                "maturity_date": "2028-11-30",
                "first_interest_payment_date": "2027-05-31",
                "int_rate": "4.000",
                "spread": None,
                "reopening": "No",
            },
            # 7. On-the-Run 2-Year Treasury FRN (Fiscal Data tags FRNs as security_type="Note", floating_rate="Yes")
            {
                "cusip": "91282CWW5",
                "security_type": "Note",
                "floating_rate": "Yes",
                "inflation_index_security": "No",
                "security_term": "2-Year",
                "original_security_term": "2-Year",
                "issue_date": "2026-10-31",
                "original_issue_date": "2026-10-31",
                "dated_date": "2026-10-31",
                "original_dated_date": "2026-10-31",
                "maturity_date": "2028-10-31",
                "first_int_payment_date": "2027-01-31",
                "int_rate": None,
                "spread": "0.170",
                "reopening": "No",
            },
            # 8. TIPS inflation-indexed Note (must be skipped safely until Bucket 2 CPI support)
            {
                "cusip": "91282CRR4",
                "security_type": "Note",
                "floating_rate": "No",
                "inflation_index_security": "Yes",
                "security_term": "5-Year",
                "original_security_term": "5-Year",
                "issue_date": "2026-10-30",
                "original_issue_date": "2026-10-30",
                "dated_date": "2026-10-15",
                "original_dated_date": "2026-10-15",
                "maturity_date": "2031-10-15",
                "first_int_payment_date": "2027-04-15",
                "int_rate": "1.625",
                "spread": None,
                "reopening": "No",
            },
            # 9. Unpriced announced Note (null int_rate -> must be skipped safely)
            {
                "cusip": "91282CVV8",
                "security_type": "Note",
                "security_term": "5-Year",
                "original_security_term": "5-Year",
                "issue_date": "2026-12-31",
                "original_issue_date": "2026-12-31",
                "dated_date": "2026-12-31",
                "maturity_date": "2031-12-31",
                "first_interest_payment_date": "2027-06-30",
                "int_rate": "null",
                "spread": None,
                "reopening": "No",
            },
        ],
        "meta": {"total-pages": 1},
    }


def test_cusip_to_us_isin_and_consolidation() -> None:
    assert cusip_to_us_isin("912797TV9") == "US912797TV96"
    assert cusip_to_us_isin("912797UD7") == "US912797UD79"
    assert cusip_to_us_isin("912803CK7") == "US912803CK74"

    secs, otr = consolidate_auctions(
        _mock_fiscal_data_payload()["data"],
        as_of=date(2026, 12, 22),
        prune_after_days=7,
    )
    # Reopened 912797UD7 consolidated once with earliest original issue date
    ud7 = secs["US912797UD79"]
    assert ud7["issue_date"] == date(2026, 3, 19)
    assert ud7["latest_auction_issue_date"] == date(2026, 12, 17)
    assert otr["13-Week"] == "US912797UD79"
    assert otr["4-Week"] == cusip_to_us_isin("912797AA1")
    assert otr["2-Year"] == cusip_to_us_isin("91282CXX2")
    assert otr["10-Year"] == cusip_to_us_isin("91282CZZ5")
    assert otr["2-Year FRN"] == cusip_to_us_isin("91282CWW5")
    # Unpriced 5-Year Note skipped
    assert "5-Year" not in otr
    print("PASS: test_cusip_to_us_isin_and_consolidation")


def test_sync_xml_generation_idempotency_and_safe_pruning() -> None:
    payload = _mock_fiscal_data_payload()
    with tempfile.TemporaryDirectory() as tmp:
        tdir = Path(tmp) / "treasuries"
        tdir.mkdir()

        # Pre-seed an old matured synced bill (> 7 days past maturity on 2026-12-22)
        stale_isin = cusip_to_us_isin("912797ZZ0")
        stale_file = tdir / f"USTB_0p00_20261201_GOVT-{stale_isin}.xml"
        stale_file.write_text("<placeholder/>", encoding="utf-8")

        # Mark US912797UD79 as curated -> syncer must NOT duplicate it into data/treasuries/
        manifest = sync_us_treasuries(
            tdir,
            curated_isins={"US912797UD79"},
            as_of=date(2026, 12, 22),
            prune_after_days=7,
            otr_only_notes_bonds=True,
            fetcher=lambda _url: payload,
        )
        c = manifest["counts"]
        assert c["invalid"] == 0, manifest["invalid"]
        assert c["skipped_curated"] == 1
        assert c["pruned"] == 1 and stale_isin in manifest["pruned_isins"]
        assert not stale_file.exists(), "Stale matured bill must be pruned"

        # Verify generated XMLs exist, pass XSD + QuantLib pricing, and off-the-run 10Y Note was skipped
        assert not list(tdir.glob("*-US912797UD79.xml")), "Curated ISIN should not be duplicated"
        assert not list(tdir.glob(f"*-{cusip_to_us_isin('91282CYY9')}.xml")), "Off-the-run note skipped"

        # 4W Bill, grace-period Bill, 2Y Note, 10Y Note, 2Y FRN = 5 generated files
        gen_files = sorted(tdir.glob("*.xml"))
        assert len(gen_files) == 5, [p.name for p in gen_files]

        for fp in gen_files:
            parsed = parse_ore_bond_file(fp)
            assert parsed.validation.status == "VALID", (fp.name, parsed.validation)
            assert not parsed.validation.warnings, (fp.name, parsed.validation.warnings)
            if parsed.maturity_date > date(2026, 12, 23):
                m = analyze_from_price(parsed, "2026-12-23", 99.5)
                assert abs(m["repriced_clean_check"] - 99.5) < 1e-4

        # Second identical sync is 100% idempotent (0 added, 0 updated, 5 unchanged)
        m2 = sync_us_treasuries(
            tdir,
            curated_isins={"US912797UD79"},
            as_of=date(2026, 12, 22),
            prune_after_days=7,
            otr_only_notes_bonds=True,
            fetcher=lambda _url: payload,
        )
        assert m2["counts"]["added"] == 0
        assert m2["counts"]["updated"] == 0
        assert m2["counts"]["unchanged"] == 5

        # Advance clock to 2026-12-28 -> the 2026-12-19 bill is now > 7d past maturity and gets pruned!
        pruned_later = prune_matured_synced_treasuries(tdir, as_of=date(2026, 12, 28), prune_after_days=7)
        assert cusip_to_us_isin("912797AB9") in pruned_later
    print("PASS: test_sync_xml_generation_idempotency_and_safe_pruning")


def test_dual_dir_repository_and_api_endpoints() -> None:
    os.environ["FEED_MODE"] = "mock"
    import api_server  # noqa: WPS433

    payload = _mock_fiscal_data_payload()
    with tempfile.TemporaryDirectory() as tmp:
        tdir = Path(tmp) / "treasuries"
        db_path = Path(tmp) / "cache.db"
        tmp_cache = MarketCache(db_path)

        # 1. Verify dual-directory BondRepository loads both curated + synced and removes pruned bills
        tmp_repo = api_server.BondRepository(tmp_cache, bonds_dir=api_server.BONDS_DIR, treasuries_dir=tdir)
        r0 = tmp_repo.reload(force_full=True)
        base_cnt = r0["loaded"]
        assert base_cnt >= 543

        sync_us_treasuries(
            tdir,
            curated_isins=tmp_repo.curated_isins,
            as_of=date(2026, 12, 22),
            prune_after_days=7,
            fetcher=lambda _url: payload,
        )
        r1 = tmp_repo.reload(force_full=False)
        assert r1["treasury_synced"] == 5
        assert r1["loaded"] == base_cnt + 5
        note10_isin = cusip_to_us_isin("91282CZZ5")
        assert tmp_repo.get_static(note10_isin)["source_dir"] == "treasury_sync"
        assert tmp_repo.get_static(note10_isin)["is_treasury_otr"] is True
        assert tmp_repo.get_static(note10_isin)["treasury_tenor"] == "10-Year"
        assert tmp_repo.get_static("US912797UD79")["source_dir"] == "curated"

        # 2. Verify MarketCache.purge_eod_for_isins
        tmp_cache.upsert_eod_bars(
            "US912797ZZ00",
            [{"bar_date": "2026-11-30", "close": 99.9, "source": "mock"}],
        )
        deleted = tmp_cache.purge_eod_for_isins(["US912797ZZ00"])
        assert deleted == 1
        tmp_cache.close()

        # 3. FastAPI endpoints: GET /v1/bonds/us-treasuries & POST /v1/bonds/sync/us-treasuries
        orig_tdir = api_server.repo.treasuries_dir
        try:
            api_server.repo.treasuries_dir = tdir
            with TestClient(api_server.app) as client:
                r_get = client.get("/v1/bonds/us-treasuries")
                assert r_get.status_code == 200
                body = r_get.json()
                assert len(body["otr_isins"]) >= 4

                with patch("treasury_sync._http_get_json", return_value=payload):
                    r_post = client.post("/v1/bonds/sync/us-treasuries", json={"prune_after_days": 7})
                assert r_post.status_code == 200
                pbody = r_post.json()
                assert pbody["counts"]["invalid"] == 0
                assert "reload" in pbody
                assert len(pbody["otr_isins"]) >= 4
        finally:
            api_server.repo.treasuries_dir = orig_tdir

    print("PASS: test_dual_dir_repository_and_api_endpoints")


if __name__ == "__main__":
    test_cusip_to_us_isin_and_consolidation()
    test_sync_xml_generation_idempotency_and_safe_pruning()
    test_dual_dir_repository_and_api_endpoints()
    print("\nALL US TREASURY SYNC TESTS PASSED!")

"""Regression & verification tests for IBKR Flex XML/CSV Trade Ledger & FIFO P&L engine.

Covers:
  1. IBKR Flex XML parsing (skipping AssetSummary / SymbolSummary / Order + non-FI STK/ETF).
  2. IBKR Flex CSV & TSV parsing (skipping blank TransactionType summary rows).
  3. Multi-file upload Counter-union deduplication (overlapping files vs legitimate duplicates).
  4. Lossless IBKR TradeCancel + Rebook triplet consolidation (preserving original commission)
     and full-bust neutralization.
  5. Strict FIFO lot splitting across multi-lot buys & partial sells (T-Bills & Bonds).
  6. Inferred T-Bill maturity redemption at par 100.00 (even after treasury sync pruning).
  7. Exact ORE XML / QuantLib coupon inference, settlement entitlement boundaries, accrued
     interest paid/received, and multi-lot FIFO P&L accounting identity.
  8. Uncataloged coupon bond fallback (EST_DESC) maturity + final coupon accuracy.
  9. Amortizing bond partial principal paydown & factor step-down accuracy.
 10. Unmatched prior-period sell isolation (no P&L distortion).
 11. FastAPI TestClient end-to-end POST /v1/portfolio/trades/analyze & UI help wiring.
"""

from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

os.environ.setdefault("FEED_MODE", "mock")

from fastapi.testclient import TestClient

from bond_parser import parse_ore_bond_file
from trade_pnl import (
    analyze_trade_files,
    compute_trade_evolution,
    consolidate_trade_cancels,
    merge_multi_file_rows,
    parse_ibkr_flex_content,
)


def _load_ore(filename: str):
    return parse_ore_bond_file(ROOT / "bond-data" / "bonds" / filename)


SAMPLE_XML_MIXED = """<FlexQueryResponse queryName="Trades" type="AF">
<FlexStatements count="2">
<FlexStatement accountId="U000001" fromDate="20260101" toDate="20261223" period="YearToDate">
<Trades>
<AssetSummary accountId="U000001" acctAlias="Demo Alpha" symbol="" quantity="100" proceeds="-5000.00" transactionType="" assetCategory="STK" />
<SymbolSummary accountId="U000001" acctAlias="Demo Alpha" symbol="ACME" quantity="100" tradePrice="50.0" proceeds="-5000" ibCommission="-1.0" ibCommissionCurrency="USD" dateTime="" accruedInt="0" tradeDate="20260115" transactionType="" assetCategory="STK" subCategory="COMMON" />
<Order accountId="U000001" acctAlias="Demo Alpha" symbol="ACME" quantity="100" tradePrice="50.0" proceeds="-5000" ibCommission="-1.0" ibCommissionCurrency="USD" dateTime="20260115;100000" accruedInt="0" tradeDate="20260115" transactionType="" assetCategory="STK" subCategory="COMMON" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="ACME" quantity="100" tradePrice="50.0" proceeds="-5000" ibCommission="-1.0" ibCommissionCurrency="USD" dateTime="20260115;100000" accruedInt="0" tradeDate="20260115" transactionType="ExchTrade" assetCategory="STK" subCategory="COMMON" />

<!-- Synthetic T-Bill 912797TA1 (B 04/16/26): Cancel/Rebook triplets + partial sells + 20k held to maturity -->
<SymbolSummary accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="130000" tradePrice="99.33" proceeds="-129130.05" ibCommission="-5.0" ibCommissionCurrency="USD" isin="US912797TA11" accruedInt="0" tradeDate="MULTI" transactionType="" assetCategory="BILL" />
<Order accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="10000" tradePrice="99.10" proceeds="-9910.05" ibCommission="-1.0" ibCommissionCurrency="USD" isin="US912797TA11" dateTime="20260120;100000" accruedInt="0" tradeDate="20260120" transactionType="" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="10000" tradePrice="99.10" tradeMoney="9910.00" proceeds="-9910.00" taxes="0" ibCommission="-1.0" ibCommissionCurrency="USD" netCash="-9911.00" closePrice="99.10" notes="" isin="US912797TA11" dateTime="20260120;100000" accruedInt="0" tradeDate="20260120" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="-10000" tradePrice="99.10" tradeMoney="-9910.00" proceeds="9910.00" taxes="0" ibCommission="0" ibCommissionCurrency="USD" netCash="9910.00" closePrice="99.10" notes="Ca" isin="US912797TA11" dateTime="20260120;100000" accruedInt="0" tradeDate="20260120" transactionType="TradeCancel" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="10000" tradePrice="99.10" tradeMoney="9910.05" proceeds="-9910.05" taxes="0" ibCommission="0" ibCommissionCurrency="USD" netCash="-9910.05" closePrice="99.10" notes="" isin="US912797TA11" dateTime="20260120;100000" accruedInt="0" tradeDate="20260120" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="-10000" tradePrice="99.20" tradeMoney="-9920.00" proceeds="9920.00" taxes="0" ibCommission="-2.0" ibCommissionCurrency="USD" netCash="9918.00" isin="US912797TA11" dateTime="20260122;110000" accruedInt="0" tradeDate="20260122" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="100000" tradePrice="99.30" tradeMoney="99300.00" proceeds="-99300.00" taxes="0" ibCommission="-3.0" ibCommissionCurrency="USD" netCash="-99303.00" isin="US912797TA11" dateTime="20260202;100000" accruedInt="0" tradeDate="20260202" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="20000" tradePrice="99.60" tradeMoney="19920.00" proceeds="-19920.00" taxes="0" ibCommission="-1.0" ibCommissionCurrency="USD" netCash="-19921.00" isin="US912797TA11" dateTime="20260305;100000" accruedInt="0" tradeDate="20260305" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="-50000" tradePrice="99.85" tradeMoney="-49925.00" proceeds="49925.00" taxes="0" ibCommission="-2.0" ibCommissionCurrency="USD" netCash="49923.00" isin="US912797TA11" dateTime="20260401;100000" accruedInt="0" tradeDate="20260401" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="-25000" tradePrice="99.90" tradeMoney="-24975.00" proceeds="24975.00" taxes="0" ibCommission="-1.5" ibCommissionCurrency="USD" netCash="24973.50" isin="US912797TA11" dateTime="20260408;100000" accruedInt="0" tradeDate="20260408" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="25000" tradePrice="99.90" tradeMoney="24975.00" proceeds="-24975.00" taxes="0" ibCommission="0" ibCommissionCurrency="USD" netCash="-24975.00" notes="Ca" isin="US912797TA11" dateTime="20260408;100000" accruedInt="0" tradeDate="20260408" transactionType="TradeCancel" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="-25000" tradePrice="99.90" tradeMoney="-24975.05" proceeds="24975.05" taxes="0" ibCommission="0" ibCommissionCurrency="USD" netCash="24975.05" isin="US912797TA11" dateTime="20260408;100000" accruedInt="0" tradeDate="20260408" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TA1" description="B 04/16/26" quantity="-25000" tradePrice="99.95" tradeMoney="-24987.50" proceeds="24987.50" taxes="0" ibCommission="-1.5" ibCommissionCurrency="USD" netCash="24986.00" isin="US912797TA11" dateTime="20260413;100000" accruedInt="0" tradeDate="20260413" transactionType="ExchTrade" assetCategory="BILL" />

<!-- Synthetic T-Bill 912797TB2 (B 06/04/26): 2 buys (80k + 20k) + 2 sells (85k + 15k) -> exact FIFO split -->
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TB2" description="B 06/04/26" quantity="80000" tradePrice="99.20" tradeMoney="79360.00" proceeds="-79360.00" taxes="0" ibCommission="-2.0" ibCommissionCurrency="USD" netCash="-79362.00" isin="US912797TB22" dateTime="20260310;100000" accruedInt="0" tradeDate="20260310" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TB2" description="B 06/04/26" quantity="20000" tradePrice="99.30" tradeMoney="19860.00" proceeds="-19860.00" taxes="0" ibCommission="-1.0" ibCommissionCurrency="USD" netCash="-19861.00" isin="US912797TB22" dateTime="20260320;100000" accruedInt="0" tradeDate="20260320" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TB2" description="B 06/04/26" quantity="-85000" tradePrice="99.60" tradeMoney="-84660.00" proceeds="84660.00" taxes="0" ibCommission="-2.0" ibCommissionCurrency="USD" netCash="84658.00" isin="US912797TB22" dateTime="20260420;100000" accruedInt="0" tradeDate="20260420" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TB2" description="B 06/04/26" quantity="-15000" tradePrice="99.75" tradeMoney="-14962.50" proceeds="14962.50" taxes="0" ibCommission="-1.0" ibCommissionCurrency="USD" netCash="14961.50" isin="US912797TB22" dateTime="20260505;100000" accruedInt="0" tradeDate="20260505" transactionType="ExchTrade" assetCategory="BILL" />

<!-- Unmatched prior-period T-Bill sell -->
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797TC3" description="B 03/31/26" quantity="-100000" tradePrice="99.50" tradeMoney="-99500.00" proceeds="99500.00" taxes="0" ibCommission="-2.0" ibCommissionCurrency="USD" netCash="99498.00" isin="US912797TC33" dateTime="20260105;100000" accruedInt="0" tradeDate="20260105" transactionType="ExchTrade" assetCategory="BILL" />

<!-- Full bust test (should net to 0) -->
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797ZZ9" description="B 07/01/26" quantity="50000" tradePrice="99.50" proceeds="-49750" ibCommission="0" ibCommissionCurrency="USD" isin="US912797ZZ99" dateTime="20260201;100000" accruedInt="0" tradeDate="20260201" transactionType="ExchTrade" assetCategory="BILL" />
<Trade accountId="U000001" acctAlias="Demo Alpha" symbol="912797ZZ9" description="B 07/01/26" quantity="-50000" tradePrice="99.50" proceeds="49750" ibCommission="0" ibCommissionCurrency="USD" notes="Ca" isin="US912797ZZ99" dateTime="20260201;100000" accruedInt="0" tradeDate="20260201" transactionType="TradeCancel" assetCategory="BILL" />
</Trades>
</FlexStatement>
</FlexStatements>
</FlexQueryResponse>
"""


SAMPLE_TSV_BONDS = "\n".join(
    [
        "ClientAccountID\tAccountAlias\tSymbol\tDescription\tQuantity\tTradePrice\tTradeMoney\tProceeds\tTaxes\tIBCommission\tIBCommissionCurrency\tNetCash\tClosePrice\tOpen/CloseIndicator\tNotes/Codes\tCostBasis\tFifoPnlRealized\tMtmPnl\tOrderType\tInitialInvestment\tSecurityID\tCUSIP\tISIN\tDateTime\tAccruedInterest\tTradeDate\tPrincipalAdjustFactor\tTransactionType\tAssetClass\tSubCategory",
        # Summary row with blank TransactionType -> must be skipped!
        "U000001\tDemo Alpha\tAGRO 7 1/2 07/29/32\tAGRO 7 1/2 07/29/32\t20000\t99.00\t19800\t-19800\t0\t-10.0\tUSD\t-19810.0\t99.50\t\t\t19810.0\t0\t100\tLMT\t\tUSL00849AB20\t\tUSL00849AB20\t20260415;100000\t-300.00\t20260415\t1\t\tBOND\tCorp",
        # Lot 1 Buy AGRO 7.5% '32 (in ORE XML catalog)
        "U000001\tDemo Alpha\tAGRO 7 1/2 07/29/32\tAGRO 7 1/2 07/29/32\t20000\t99.00\t19800\t-19800\t0\t-10.0\tUSD\t-19810.0\t99.50\t\t\t19810.0\t0\t100\tLMT\t\tUSL00849AB20\t\tUSL00849AB20\t20260415;100000\t-300.00\t20260415\t1\tExchTrade\tBOND\tCorp",
        # Lot 2 Buy AGRO 7.5% '32 (after July 29 coupon!)
        "U000001\tDemo Alpha\tAGRO 7 1/2 07/29/32\tAGRO 7 1/2 07/29/32\t20000\t95.00\t19000\t-19000\t0\t-10.0\tUSD\t-19010.0\t94.00\t\t\t19010.0\t0\t-200\tLMT\t\tUSL00849AB20\t\tUSL00849AB20\t20261110;100000\t-450.00\t20261110\t1\tExchTrade\tBOND\tCorp",
        # Partial Sell 25,000 AGRO 7.5% '32 -> consumes 20k of Lot 1 + 5k of Lot 2 (leaving 15k open!)
        "U000001\tDemo Alpha\tAGRO 7 1/2 07/29/32\tAGRO 7 1/2 07/29/32\t-25000\t97.00\t-24250\t24250\t0\t-15.0\tUSD\t24235.0\t97.00\t\t\t-24235.0\t0\t0\tLMT\t\tUSL00849AB20\t\tUSL00849AB20\t20261210;110000\t675.00\t20261210\t1\tExchTrade\tBOND\tCorp",
        # Account 2: Synthetic uncataloged bond DEMOCO 6 1/4 05/12/26 -> matures 2026-05-12 with final coupon!
        "U000002\tDemo Beta\tDEMOCO 6 1/4 05/12/26\tDEMOCO 6 1/4 05/12/26\t100000\t99.50\t99500\t-99500\t0\t-25.0\tUSD\t-99525.0\t99.50\t\t\t99525.0\t0\t0\tLMT\t\tUSP99999AA11\t\tUSP99999AA11\t20260315;100000\t-2100.00\t20260315\t1\tExchTrade\tBOND\tCorp",
    ]
)


def test_xml_filtering_and_cancel_rebook_consolidation():
    rows, stats = parse_ibkr_flex_content(SAMPLE_XML_MIXED, filename="ytd.xml")
    assert stats["format"] == "xml"
    assert stats["summary_rows_skipped"] == 5  # AssetSummary + 2 SymbolSummary + 2 Order
    assert stats["non_fi_rows_skipped"] == 1  # ACME STK
    assert stats["fi_rows_parsed"] == 18

    consolidated, cstats = consolidate_trade_cancels(rows)
    assert cstats["rebooked_triplets_consolidated"] == 2  # 20260120 + 20260408
    assert cstats["full_busts_neutralized"] == 1  # 912797ZZ9
    assert cstats["orphan_cancels_remaining"] == 0
    # 18 raw - 4 absorbed from 2 triplets - 2 busted = 12 real consolidated executions
    assert len(consolidated) == 12

    # Verify first rebooked triplet preserved commission -1.0 and exact corrected proceeds
    tr_jan20 = [t for t in consolidated if t.isin == "US912797TA11" and t.trade_date == date(2026, 1, 20)][0]
    assert abs(tr_jan20.quantity - 10000.0) < 1e-6
    assert abs(tr_jan20.proceeds - (-9910.05)) < 1e-8
    assert abs(tr_jan20.commission - (-1.0)) < 1e-8
    assert tr_jan20.was_rebooked is True

    # Verify second rebooked triplet preserved commission -1.5
    tr_apr08 = [t for t in consolidated if t.isin == "US912797TA11" and t.trade_date == date(2026, 4, 8)][0]
    assert abs(tr_apr08.quantity - (-25000.0)) < 1e-6
    assert abs(tr_apr08.proceeds - 24975.05) < 1e-8
    assert abs(tr_apr08.commission - (-1.5)) < 1e-8


def test_multi_file_dedup_counter_union():
    r1, _ = parse_ibkr_flex_content(SAMPLE_XML_MIXED, filename="f1.xml")
    r2, _ = parse_ibkr_flex_content(SAMPLE_XML_MIXED, filename="f2.xml")
    merged, deduped = merge_multi_file_rows([r1, r2])
    assert len(merged) == len(r1)
    assert deduped == len(r1)


def test_tbill_fifo_splits_maturity_and_unmatched():
    res = analyze_trade_files(
        files=[{"filename": "ytd.xml", "content": SAMPLE_XML_MIXED}],
        repo_getter=lambda _isin: None,
        quote_resolver=lambda _isin: (None, "UNPRICED"),
        as_of_date=date(2026, 12, 24),
        base_currency="USD",
    )

    by_isin = {s["isin"]: s for s in res["securities"]}

    # 1. US912797TA11 (B 04/16/26): 130k bought, 110k sold, 20k inferred maturity @ 100
    ta1 = by_isin["US912797TA11"]
    assert ta1["bought_face"] == 130000.0
    assert ta1["sold_face"] == 110000.0
    assert ta1["matured_face"] == 20000.0
    assert ta1["open_face"] == 0.0
    assert ta1["status"] == "PARTIAL_MATURED"
    assert ta1["schedule_source"] == "TBILL_PARSED"
    expected_buy_proc = -9910.05 - 99300.0 - 19920.0
    expected_sell_proc = 9920.0 + 49925.0 + 24975.05 + 24987.50 + 20000.0
    expected_fees = -1.0 - 2.0 - 3.0 - 1.0 - 2.0 - 1.5 - 1.5
    assert abs(ta1["realized_price_pnl"] - (expected_buy_proc + expected_sell_proc)) < 0.02
    assert abs(ta1["realized_fees_pnl"] - expected_fees) < 0.02
    assert abs(ta1["realized_carry_pnl"] - 0.0) < 1e-6
    assert abs(ta1["realized_total_pnl"] - (expected_buy_proc + expected_sell_proc + expected_fees)) < 0.02

    # 2. US912797TB22 (B 06/04/26): 80k + 20k bought, 85k + 15k sold -> 3 FIFO closed slices
    tb2 = by_isin["US912797TB22"]
    assert tb2["status"] == "CLOSED"
    assert tb2["open_face"] == 0.0
    tb2_lots = [l for l in res["closed_lots"] if l["isin"] == "US912797TB22"]
    assert len(tb2_lots) == 3
    assert sorted([l["face_matched"] for l in tb2_lots]) == [5000.0, 15000.0, 80000.0]
    exp_tb2_price = (-79360.0 - 19860.0) + (84660.0 + 14962.50)
    exp_tb2_fees = -2.0 - 1.0 - 2.0 - 1.0
    assert abs(tb2["realized_price_pnl"] - exp_tb2_price) < 0.02
    assert abs(tb2["realized_total_pnl"] - (exp_tb2_price + exp_tb2_fees)) < 0.02

    # 3. US912797TC33 (B 03/31/26): unmatched prior-period sell
    tc3 = by_isin["US912797TC33"]
    assert tc3["status"] == "UNMATCHED"
    assert tc3["unmatched_face"] == 100000.0
    assert tc3["realized_total_pnl"] == 0.0
    assert len(res["unmatched_sells"]) == 1
    assert res["unmatched_sells"][0]["isin"] == "US912797TC33"


def test_ore_coupon_bond_fifo_and_uncataloged_maturity_fallback():
    agro = _load_ore("AGRO_7p50_20320729_CORP-USL00849AB20.xml")
    catalog = {agro.isin: agro}

    res = analyze_trade_files(
        files=[{"filename": "bonds.tsv", "content": SAMPLE_TSV_BONDS}],
        repo_getter=lambda isin: catalog.get(isin),
        quote_resolver=lambda isin: (97.0, "LIVE MID") if isin == agro.isin else (None, "UNPRICED"),
        as_of_date=date(2026, 12, 24),
        base_currency="USD",
    )

    assert len(res["accounts"]) == 2
    by_key = {(s["account_id"], s["isin"]): s for s in res["securities"]}

    # 1. AGRO 7.5% '32 (exact ORE schedule):
    # Lot 1 (20k bought Apr 14) receives exact $750.00 coupon on 2026-07-29; Lot 2 (20k bought Nov 19) does NOT.
    # Sell 25k on Dec 10 closes 20k of Lot 1 (full $750 coupon) + 5k of Lot 2 ($0 coupon), leaving 15k open!
    ag = by_key[("U000001", "USL00849AB20")]
    assert ag["schedule_source"] == "ORE"
    assert ag["has_ore_xml"] is True
    assert ag["open_face"] == 15000.0
    assert ag["coupons_received"] == 750.0

    ag_closed = [l for l in res["closed_lots"] if l["isin"] == "USL00849AB20"]
    assert len(ag_closed) == 2
    l1_slice = [l for l in ag_closed if l["face_matched"] == 20000.0][0]
    l2_slice = [l for l in ag_closed if l["face_matched"] == 5000.0][0]
    assert l1_slice["coupons_received"] == 750.0
    assert l2_slice["coupons_received"] == 0.0
    # Lot 1 realized: sell_proc=19400 + buy_proc=-19800 = -400 price; carry = -300 + 750 + 540 = +990; fees = -10 - 12 = -22
    assert abs(l1_slice["price_pnl"] - (-400.0)) < 0.02
    assert abs(l1_slice["carry_pnl"] - 990.0) < 0.02
    assert abs(l1_slice["fees_pnl"] - (-22.0)) < 0.02
    assert abs(l1_slice["total_pnl"] - (l1_slice["price_pnl"] + l1_slice["carry_pnl"] + l1_slice["fees_pnl"])) < 0.02

    # Open 15k lot marked at 97.00 + exact QuantLib accrued
    ag_open = [l for l in res["open_lots"] if l["isin"] == "USL00849AB20"]
    assert len(ag_open) == 1
    assert ag_open[0]["face_remaining"] == 15000.0
    assert ag_open[0]["current_price"] == 97.0
    assert ag_open[0]["current_accrued"] > 450.0  # ~5 months accrued on 15k @ 7.5%
    assert abs(
        ag_open[0]["total_pnl"]
        - (ag_open[0]["unrealized_price_pnl"] + ag_open[0]["carry_pnl"] + ag_open[0]["fees_pnl"])
    ) < 0.02

    # Exact rollup identity
    assert abs(ag["total_pnl"] - (ag["total_price_pnl"] + ag["total_carry_pnl"] + ag["total_fees_pnl"])) < 0.03

    # 2. DEMOCO 6 1/4 05/12/26 (EST_DESC fallback): matures 2026-05-12
    bb = by_key[("U000002", "USP99999AA11")]
    assert bb["schedule_source"] == "EST_DESC"
    assert bb["status"] == "MATURED"
    assert bb["matured_face"] == 100000.0
    assert bb["open_face"] == 0.0
    assert abs(bb["coupons_received"] - 3125.0) < 0.02
    assert abs(bb["realized_carry_pnl"] - 1025.0) < 0.02  # -2100 + 3125
    assert abs(bb["realized_price_pnl"] - 500.0) < 0.02  # 100000 - 99500
    assert abs(bb["realized_fees_pnl"] - (-25.0)) < 0.02
    assert abs(bb["realized_total_pnl"] - 1500.0) < 0.02
    assert len(res["missing_xml_isins"]) == 1
    assert res["missing_xml_isins"][0]["isin"] == "USP99999AA11"


def test_amortizing_bond_partial_principal_paydown():
    # BUEPRO 6.625% 2037 (XS2385150334) amortizes 2.90% on 2026-09-01 (factor 0.8894 -> 0.8604)
    buepro = _load_ore("BUEPRO_6p625_20370901_GOVT-XS2385150334.xml")
    catalog = {buepro.isin: buepro}
    # Buy 100,000 original face on 2026-08-01 (factor = 0.8894) at clean price 65.00
    # Proceeds = -(100000 * 0.8894 * 0.65) = -57811.00
    csv_amort = "\n".join(
        [
            "ClientAccountID,AccountAlias,Symbol,Description,Quantity,TradePrice,Proceeds,Taxes,IBCommission,IBCommissionCurrency,ISIN,DateTime,AccruedInterest,TradeDate,PrincipalAdjustFactor,TransactionType,AssetClass",
            f"U000003,Demo Amort,BUEPRO,BUEPRO 6.625 09/01/37,100000,65.0,-57811.00,0,-20,USD,{buepro.isin},20260801;100000,-2400,20260801,0.8894,ExchTrade,BOND",
        ]
    )
    res = analyze_trade_files(
        files=[{"filename": "amort.csv", "content": csv_amort}],
        repo_getter=lambda isin: catalog.get(isin),
        quote_resolver=lambda isin: (65.0, "EOD PREV") if isin == buepro.isin else (None, "UNPRICED"),
        as_of_date=date(2026, 10, 15),
        base_currency="USD",
    )
    sec = res["securities"][0]
    assert sec["schedule_source"] == "ORE"
    assert sec["open_face"] == 100000.0
    # Sep 1 2026: exact $2,900.00 amortization + $2,946.14 coupon; pull-to-par gain = 2900 * (1 - 0.65) = +$1,015.00
    assert len(res["coupon_payments"]) == 1
    assert abs(res["coupon_payments"][0]["amort_principal_cash"] - 2900.0) < 0.05
    assert abs(res["coupon_payments"][0]["coupon_cash"] - 2946.14) < 0.05
    assert abs(sec["unrealized_price_pnl"] - 1015.0) < 0.10
    assert abs(res["open_lots"][0]["current_factor"] - 0.8604) < 1e-4


def test_api_endpoint_and_help_wiring():
    import api_server

    with TestClient(api_server.app) as client:
        resp = client.post(
            "/v1/portfolio/trades/analyze",
            json={
                "files": [
                    {"filename": "ytd.xml", "content": SAMPLE_XML_MIXED},
                    {"filename": "bonds.tsv", "content": SAMPLE_TSV_BONDS},
                ],
                "base_currency": "USD",
                "quote_mode": "eod",
                "as_of_date": "2026-12-24",
            },
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["lot_method"] == "FIFO"
        assert data["grand_total"]["account_count"] == 2
        assert data["parse_summary"]["rebooked_triplets_consolidated"] == 2
        assert data["parse_summary"]["full_busts_neutralized"] == 1

        # Verify UI & Help Guide assets serve cleanly with TOOL_GUIDES + PORT Trade Ledger hooks
        r_help = client.get("/static/help_content.js")
        assert r_help.status_code == 200
        assert "TOOL_GUIDES" in r_help.text
        assert "trade-ledger-fifo" in r_help.text

        r_html = client.get("/")
        assert r_html.status_code == 200
        assert 'data-help-tab="tools"' in r_html.text
        assert "portHelpBtn" in r_html.text
        assert "portWideBtn" in r_html.text
        assert "/v1/portfolio/trades/analyze" in r_html.text
        assert "/v1/portfolio/trades/evolution" in r_html.text
        assert 'data-tl-sec-grp="combined"' in r_html.text
        # Zero persistence: trade data must never be written to localStorage/sessionStorage
        assert "LS_TRADE_FILES" not in r_html.text
        assert "wipeEphemeralTradeSession" in r_html.text
        assert 'localStorage.removeItem("fi_term_trade_files_v1")' in r_html.text

        # Sticky column headers on scrollable tables
        r_css = client.get("/static/terminal.css")
        assert r_css.status_code == 200
        assert ".pair-table thead th" in r_css.text
        assert "position: sticky;" in r_css.text

        # Dedicated HTML Guides Hub & PORT Reference Handbook routes
        r_hub = client.get("/guides")
        assert r_hub.status_code == 200
        assert "/guides/port" in r_hub.text

        r_port_guide = client.get("/guides/port")
        assert r_port_guide.status_code == 200
        assert "Effective Dollar-Years" in r_port_guide.text
        assert "Kaplan-Schoar" in r_port_guide.text
        assert "TradeCancel" in r_port_guide.text

        r_guide_css = client.get("/static/guides/guide.css")
        assert r_guide_css.status_code == 200

        # Invalid or missing guide slugs must 404 cleanly
        assert client.get("/guides/nonexistent").status_code == 404
        assert client.get("/guides/..%2Fterminal").status_code == 404

        # Test POST /v1/portfolio/trades/evolution endpoint end-to-end with rf_mode
        r_evo = client.post(
            "/v1/portfolio/trades/evolution",
            json={
                "files": [
                    {"filename": "ytd.xml", "content": SAMPLE_XML_MIXED},
                    {"filename": "bonds.tsv", "content": SAMPLE_TSV_BONDS},
                ],
                "base_currency": "USD",
                "quote_mode": "eod",
                "rf_mode": "matched_tbill",
                "isin": "USL00849AB20",
                "as_of_date": "2026-12-24",
            },
        )
        assert r_evo.status_code == 200, r_evo.text
        evo_data = r_evo.json()
        assert evo_data["is_single_security"] is True
        assert evo_data["rf_mode"] == "matched_tbill"
        assert evo_data["security_isin"] == "USL00849AB20"
        assert len(evo_data["series"]) > 50
        assert "rf_pnl_base" in evo_data["series"][-1]
        assert "excess_pnl_base" in evo_data["series"][-1]
        ev_types = {e["type"] for e in evo_data["events"]}
        assert {"BUY", "SELL", "COUPON"}.issubset(ev_types)


def test_combined_across_accounts_timeframe_and_evolution_identity():
    agro = _load_ore("AGRO_7p50_20320729_CORP-USL00849AB20.xml")
    catalog = {agro.isin: agro}

    # Same security held across TWO accounts (U000001 and U000002)
    csv_two_accts = "\n".join(
        [
            "ClientAccountID,AccountAlias,Symbol,Description,Quantity,TradePrice,Proceeds,Taxes,IBCommission,IBCommissionCurrency,ISIN,DateTime,AccruedInterest,TradeDate,PrincipalAdjustFactor,TransactionType,AssetClass",
            f"U000001,Demo Alpha,AGRO,AGRO 7 1/2 07/29/32,20000,98.0,-19600,0,-10,USD,{agro.isin},20260414;090000,-316.67,20260414,1,ExchTrade,BOND",
            f"U000002,Demo Beta,AGRO,AGRO 7 1/2 07/29/32,40000,101.0,-40400,0,-20,USD,{agro.isin},20260515;100000,-883.33,20260515,1,ExchTrade,BOND",
            f"U000001,Demo Alpha,AGRO,AGRO 7 1/2 07/29/32,-10000,102.0,10200,0,-10,USD,{agro.isin},20261015;110000,158.33,20261015,1,ExchTrade,BOND",
        ]
    )

    # 1. Cross-account combined security rollup
    res = analyze_trade_files(
        files=[{"filename": "two.csv", "content": csv_two_accts}],
        repo_getter=lambda isin: catalog.get(isin),
        quote_resolver=lambda isin: (100.5, "LIVE MID"),
        as_of_date=date(2026, 12, 24),
        base_currency="USD",
    )
    assert len(res["securities"]) == 2
    assert len(res["securities_combined"]) == 1
    comb = res["securities_combined"][0]
    assert comb["account_count"] == 2
    assert comb["open_face"] == 50000.0  # 10k remaining in U000001 + 40k in U000002
    # Face-weighted avg cost: (10000*98 + 40000*101) / 50000 = 100.40
    assert abs(comb["open_avg_cost"] - 100.40) < 1e-4
    assert abs(comb["total_pnl"] - sum(s["total_pnl"] for s in res["securities"])) < 0.02

    # 2. Historical as_of_date (2026-06-30): Oct 15 sell & Jul 29 coupon haven't happened yet!
    res_jun = analyze_trade_files(
        files=[{"filename": "two.csv", "content": csv_two_accts}],
        repo_getter=lambda isin: catalog.get(isin),
        quote_resolver=lambda isin: (99.5, "HIST EOD"),
        as_of_date=date(2026, 6, 30),
        base_currency="USD",
    )
    assert res_jun["securities_combined"][0]["open_face"] == 60000.0
    assert res_jun["securities_combined"][0]["coupons_received"] == 0.0
    assert res_jun["parse_summary"]["after_as_of_skipped"] == 1

    # 3. Timeframe from_date=2026-09-01..2026-12-24: preserves Apr 14 FIFO cost basis for Oct 15 sell!
    res_q4 = analyze_trade_files(
        files=[{"filename": "two.csv", "content": csv_two_accts}],
        repo_getter=lambda isin: catalog.get(isin),
        quote_resolver=lambda isin: (100.5, "LIVE MID"),
        from_date=date(2026, 9, 1),
        as_of_date=date(2026, 12, 24),
        base_currency="USD",
    )
    assert len(res_q4["trades"]) == 1  # Only Oct 15 sell in Q4 window
    assert len(res_q4["closed_lots"]) == 1
    # Clean gain on 10k sold @ 102 vs Apr 14 cost @ 98 = +400.00!
    assert abs(res_q4["closed_lots"][0]["price_pnl"] - 400.0) < 0.02

    # 4. Daily evolution curve with synthetic EOD bars matches final total_pnl_base exactly!
    fake_bars = [
        {"bar_date": "2026-05-01", "close": 99.0},
        {"bar_date": "2026-07-01", "close": 100.0},
        {"bar_date": "2026-09-01", "close": 101.5},
        {"bar_date": "2026-11-01", "close": 100.2},
    ]
    evo = compute_trade_evolution(
        files=[{"filename": "two.csv", "content": csv_two_accts}],
        repo_getter=lambda isin: catalog.get(isin),
        history_getter=lambda isin: fake_bars if isin == agro.isin else [],
        quote_resolver=lambda isin: (100.5, "LIVE MID"),
        isin=agro.isin,
        as_of_date=date(2026, 12, 24),
        base_currency="USD",
    )
    assert evo["is_single_security"] is True
    assert evo["eod_bars_used"] == 4
    last_pt = evo["series"][-1]
    assert abs(last_pt["total_pnl_base"] - res["grand_total"]["total_pnl_base"]) < 0.05
    assert abs(last_pt["rf_pnl_base"] - res["grand_total"]["rf_pnl_base"]) < 0.05
    assert abs(last_pt["excess_pnl_base"] - res["grand_total"]["excess_pnl_base"]) < 0.05
    assert last_pt["clean_price"] == 100.5
    assert abs(last_pt["avg_cost"] - 100.40) < 0.01


def test_annualized_roaic_additivity_and_currency_matched_rf_excess():
    # Test 1: 10% in 10 days vs 10% in ~10 months, exact Dollar-Years additivity & PME excess return
    csv_horizon = "\n".join(
        [
            "ClientAccountID,AccountAlias,Symbol,Description,Quantity,TradePrice,Proceeds,Taxes,IBCommission,IBCommissionCurrency,ISIN,DateTime,AccruedInterest,TradeDate,PrincipalAdjustFactor,TransactionType,AssetClass",
            # Trade A: $9,000 T-Bill held ~10 days earning +$900 (+10% simple -> ~365% RoAIC, tiny dollar-years!)
            "U000010,Perf Acct,912797AA1,B 06/01/26,10000,90.0,-9000,0,0,USD,US912797AA11,20260105;100000,0,20260105,1,ExchTrade,BILL",
            "U000010,Perf Acct,912797AA1,B 06/01/26,-10000,99.0,9900,0,0,USD,US912797AA11,20260115;100000,0,20260115,1,ExchTrade,BILL",
            # Trade B: $90,000 T-Bill held ~300 days earning +$9,000 (+10% simple -> ~12.2% RoAIC, large dollar-years!)
            "U000010,Perf Acct,912797BB2,B 12/31/26,100000,90.0,-90000,0,0,USD,US912797BB22,20260105;100000,0,20260105,1,ExchTrade,BILL",
            "U000010,Perf Acct,912797BB2,B 12/31/26,-100000,99.0,99000,0,0,USD,US912797BB22,20261101;100000,0,20261101,1,ExchTrade,BILL",
        ]
    )

    for rf_mode in ("tbill_3m", "matched_tbill", "overnight"):
        res = analyze_trade_files(
            files=[{"filename": "perf.csv", "content": csv_horizon}],
            repo_getter=lambda _isin: None,
            quote_resolver=lambda _isin: (None, "UNPRICED"),
            as_of_date=date(2026, 12, 24),
            base_currency="USD",
            rf_mode=rf_mode,
        )
        g = res["grand_total"]
        by_isin = {s["isin"]: s for s in res["securities"]}
        a = by_isin["US912797AA11"]
        b = by_isin["US912797BB22"]

        # Same +10% simple return, dramatically different annualized RoAIC!
        assert abs(a["return_pct"] - 10.0) < 0.01
        assert abs(b["return_pct"] - 10.0) < 0.01
        assert a["ann_return_pct"] > 300.0
        assert 10.0 < b["ann_return_pct"] < 15.0

        # EXACT additivity: sum of security contributions == portfolio Annualized Return & Excess Ann Return!
        sum_contrib = sum(s["contrib_ann_pct"] for s in res["securities"])
        sum_ex_contrib = sum(s["excess_contrib_ann_pct"] for s in res["securities"])
        assert abs(sum_contrib - g["ann_return_pct"]) < 0.05
        assert abs(sum_ex_contrib - g["excess_ann_pct"]) < 0.05

        # EXACT PME identities: Excess$ == Total P&L - RF P&L, and Excess Ann % == Ann % - RF Ann %
        assert abs(g["excess_pnl_base"] - (g["total_pnl_base"] - g["rf_pnl_base"])) < 0.05
        assert abs(g["excess_ann_pct"] - (g["ann_return_pct"] - g["rf_ann_return_pct"])) < 0.05
        assert 2.0 < g["rf_ann_return_pct"] < 7.0
        assert g["xirr_pct"] is not None and g["xirr_pct"] > 10.0

    # Test 2: Sequential T-Bill Roll (rolling same $100k across two back-to-back ~91d bills @ ~4.5% p.a.)
    csv_roll = "\n".join(
        [
            "ClientAccountID,AccountAlias,Symbol,Description,Quantity,TradePrice,Proceeds,Taxes,IBCommission,IBCommissionCurrency,ISIN,DateTime,AccruedInterest,TradeDate,PrincipalAdjustFactor,TransactionType,AssetClass",
            "U000011,Roll Acct,912797R11,B 04/06/26,100000,98.875,-98875,0,0,USD,US912797R111,20260105;100000,0,20260105,1,ExchTrade,BILL",
            "U000011,Roll Acct,912797R22,B 07/06/26,100000,98.875,-98875,0,0,USD,US912797R222,20260406;100000,0,20260406,1,ExchTrade,BILL",
        ]
    )
    res_roll = analyze_trade_files(
        files=[{"filename": "roll.csv", "content": csv_roll}],
        repo_getter=lambda _isin: None,
        quote_resolver=lambda _isin: (None, "UNPRICED"),
        as_of_date=date(2026, 12, 24),
        base_currency="USD",
        rf_mode="tbill_3m",
    )
    # Simple Ret % on summed buys ($197.75k) is ~1.14%, whereas RoAIC Ann % correctly recovers ~4.55% p.a.!
    assert res_roll["grand_total"]["return_pct"] < 1.5
    assert 4.2 < res_roll["grand_total"]["ann_return_pct"] < 4.9
    # Market-rate T-Bills have near-zero excess return against the 3M T-Bill benchmark!
    assert abs(res_roll["grand_total"]["excess_ann_pct"]) < 1.0

    # Test 3: Currency-matched benchmark check (EUR bond compares against EUR AAA 3M Bill, NOT USD T-Bill!)
    csv_eur = "\n".join(
        [
            "ClientAccountID,AccountAlias,Symbol,Description,Quantity,TradePrice,Proceeds,Taxes,IBCommission,IBCommissionCurrency,ISIN,DateTime,AccruedInterest,TradeDate,PrincipalAdjustFactor,TransactionType,AssetClass",
            "U000012,Euro Acct,DE00011024,BUND 2 1/2 08/15/26,100000,99.50,-99500,0,0,EUR,DE0001102400,20260215;100000,0,20260215,1,ExchTrade,BOND",
        ]
    )
    res_eur = analyze_trade_files(
        files=[{"filename": "eur.csv", "content": csv_eur}],
        repo_getter=lambda _isin: None,
        quote_resolver=lambda _isin: (None, "UNPRICED"),
        as_of_date=date(2026, 12, 24),
        base_currency="USD",
        rf_mode="tbill_3m",
    )
    eur_sec = res_eur["securities"][0]
    assert eur_sec["currency"] == "EUR"
    assert "EUR" in eur_sec["rf_benchmark"]
    assert 1.0 < eur_sec["rf_ann_return_pct"] < 3.6


def test_corporate_actions_tenders_early_calls_maturities_and_default_guard() -> None:
    """Verify synthetic IBKR Flex <CorporateActions> patterns:
    1. TM (T-Bill maturity) settles on reportDate at actual proceeds.
    2. BM (Early Call on CALLA 5 months early) closes on reportDate with stub accrued.
    3. 2-step TO -> contra ISIN -> BM cash tender offers (both row orders: TENDA & TENDB)
       collapse onto original ISIN, capture +1.00 / +1.50 tender premium, zero orphan ISINs.
    4. Default / unpaid maturity inside CA statement window suppresses par-100 auto-maturity
       and emits corporate_action_warnings.
    """
    xml = """<FlexQueryResponse queryName="Corporate Actions and Trades" type="AF">
<FlexStatements count="1">
<FlexStatement accountId="U000099" fromDate="20260101" toDate="20261223" period="YearToDate">
<Trades>
  <Trade accountId="U000099" acctAlias="CA Test" assetCategory="BILL" symbol="912797TA1" description="B 04/16/26" isin="US912797TA11" tradeDate="20260115" dateTime="20260115;100000" settleDateTarget="20260116" quantity="20000" tradePrice="99.00" proceeds="-19800" ibCommission="0" taxes="0" accruedInt="0" currency="USD" principalAdjustFactor="1" transactionType="ExchTrade" levelOfDetail="EXECUTION" />
  <Trade accountId="U000099" acctAlias="CA Test" assetCategory="BOND" symbol="TENDA 6.5 11/04/26" description="TENDA 6.5 11/04/26" isin="US999001AA11" tradeDate="20260105" dateTime="20260105;100000" settleDateTarget="20260106" quantity="100000" tradePrice="99.50" proceeds="-99500" ibCommission="-10" taxes="0" accruedInt="-1100.00" currency="USD" principalAdjustFactor="1" transactionType="ExchTrade" levelOfDetail="EXECUTION" />
  <Trade accountId="U000099" acctAlias="CA Test" assetCategory="BOND" symbol="CALLA 8 07/18/26" description="CALLA 8 07/18/26" isin="US999002AA22" tradeDate="20260105" dateTime="20260105;100000" settleDateTarget="20260106" quantity="10000" tradePrice="100.10" proceeds="-10010" ibCommission="-2" taxes="0" accruedInt="-370.00" currency="USD" principalAdjustFactor="1" transactionType="ExchTrade" levelOfDetail="EXECUTION" />
  <Trade accountId="U000099" acctAlias="CA Test" assetCategory="BOND" symbol="TENDB 7 07/21/27" description="TENDB 7 07/21/27" isin="US999003AA33" tradeDate="20260801" dateTime="20260801;100000" settleDateTarget="20260803" quantity="100000" tradePrice="100.50" proceeds="-100500" ibCommission="-10" taxes="0" accruedInt="-230.00" currency="USD" principalAdjustFactor="1" transactionType="ExchTrade" levelOfDetail="EXECUTION" />
  <Trade accountId="U000099" acctAlias="CA Test" assetCategory="BOND" symbol="DEFCO 9 06/01/26" description="DEFCO 9 06/01/26" isin="US999999DEF1" tradeDate="20260201" dateTime="20260201;100000" settleDateTarget="20260202" quantity="50000" tradePrice="40.00" proceeds="-20000" ibCommission="0" taxes="0" accruedInt="0" currency="USD" principalAdjustFactor="1" transactionType="ExchTrade" levelOfDetail="EXECUTION" />
</Trades>
<CorporateActions>
  <CorporateAction accountId="U000099" acctAlias="CA Test" currency="USD" assetCategory="BILL" symbol="912797TA1" description="(US912797TA11) TBILL MATURITY" isin="US912797TA11" principalAdjustFactor="" reportDate="20260416" dateTime="20260415;200000" actionDescription="(US912797TA11) TBILL MATURITY" amount="-20000" proceeds="20000" value="0" quantity="-20000" type="TM" transactionID="9000001" actionID="800001" levelOfDetail="DETAIL" />
  <CorporateAction accountId="U000099" acctAlias="CA Test" currency="USD" assetCategory="BOND" symbol="TENDA 6.5 11/04/26" description="TENDA TENDERED TO US999001TN11" isin="US999001AA11" principalAdjustFactor="1" reportDate="20260126" dateTime="20260126;180000" actionDescription="TENDA TENDERED TO US999001TN11 1 FOR 1" amount="0" proceeds="0" value="0" quantity="-100000" type="TO" transactionID="9000002" actionID="800002" levelOfDetail="DETAIL" />
  <CorporateAction accountId="U000099" acctAlias="CA Test" currency="USD" assetCategory="BOND" symbol="TENDA 6.5 11/04/26 - TENDER" description="TENDA TENDERED TO US999001TN11" isin="US999001TN11" principalAdjustFactor="1" reportDate="20260126" dateTime="20260126;180000" actionDescription="TENDA TENDERED TO US999001TN11 1 FOR 1" amount="0" proceeds="0" value="0" quantity="100000" type="TO" transactionID="9000003" actionID="800002" levelOfDetail="DETAIL" />
  <CorporateAction accountId="U000099" acctAlias="CA Test" currency="USD" assetCategory="BOND" symbol="TENDA 6.5 11/04/26 - TENDER" description="(US999001TN11) BOND MATURITY FOR USD 1.01 PER BOND" isin="US999001TN11" principalAdjustFactor="1" reportDate="20260128" dateTime="20260127;200000" actionDescription="(US999001TN11) BOND MATURITY FOR USD 1.01 PER BOND" amount="-101000" proceeds="101000" value="0" quantity="-100000" type="BM" transactionID="9000004" actionID="800003" levelOfDetail="DETAIL" />
  <CorporateAction accountId="U000099" acctAlias="CA Test" currency="USD" assetCategory="BOND" symbol="CALLA 8 07/18/26" description="(999002AA2) FULL CALL / EARLY REDEMPTION FOR USD 1.00 PER BOND" isin="US999002AA22" principalAdjustFactor="1" reportDate="20260225" dateTime="20260224;200000" actionDescription="(999002AA2) FULL CALL / EARLY REDEMPTION FOR USD 1.00 PER BOND" amount="-10000" proceeds="10000" value="0" quantity="-10000" type="BM" transactionID="9000005" actionID="800004" levelOfDetail="DETAIL" />
  <CorporateAction accountId="U000099" acctAlias="CA Test" currency="USD" assetCategory="BOND" symbol="TENDB 7 07/21/27 - TENDER" description="TENDB TENDERED TO US999003TN33" isin="US999003TN33" principalAdjustFactor="1" reportDate="20260916" dateTime="20260916;170000" actionDescription="TENDB TENDERED TO US999003TN33 1 FOR 1" amount="0" proceeds="0" value="0" quantity="100000" type="TO" transactionID="9000006" actionID="800005" levelOfDetail="DETAIL" />
  <CorporateAction accountId="U000099" acctAlias="CA Test" currency="USD" assetCategory="BOND" symbol="TENDB 7 07/21/27" description="TENDB TENDERED TO US999003TN33" isin="US999003AA33" principalAdjustFactor="1" reportDate="20260916" dateTime="20260916;170000" actionDescription="TENDB TENDERED TO US999003TN33 1 FOR 1" amount="0" proceeds="0" value="0" quantity="-100000" type="TO" transactionID="9000007" actionID="800005" levelOfDetail="DETAIL" />
  <CorporateAction accountId="U000099" acctAlias="CA Test" currency="USD" assetCategory="BOND" symbol="TENDB 7 07/21/27 - TENDER" description="(US999003TN33) BOND MATURITY FOR USD 1.015 PER BOND" isin="US999003TN33" principalAdjustFactor="1" reportDate="20260918" dateTime="20260917;200000" actionDescription="(US999003TN33) BOND MATURITY FOR USD 1.015 PER BOND" amount="-101500" proceeds="101500" value="0" quantity="-100000" type="BM" transactionID="9000008" actionID="800006" levelOfDetail="DETAIL" />
</CorporateActions>
</FlexStatement>
</FlexStatements>
</FlexQueryResponse>"""

    res = analyze_trade_files(
        files=[{"filename": "ca_and_trades.xml", "content": xml}],
        repo_getter=lambda _isin: None,
        quote_resolver=lambda isin: (25.0, "EOD") if isin == "US999999DEF1" else (None, "UNPRICED"),
        as_of_date=date(2026, 12, 23),
        base_currency="USD",
    )

    ps = res["parse_summary"]
    assert ps["corporate_actions_parsed"] == 8
    assert ps["ca_tenders_resolved"] == 2
    assert ps["ca_early_calls"] == 1
    assert ps["ca_maturities"] == 1
    assert ps["ca_accounts_covered"] == 1

    secs = {s["isin"]: s for s in res["securities"]}
    # Zero orphan contra ISINs!
    assert "US999001TN11" not in secs
    assert "US999003TN33" not in secs

    # 1. T-Bill TM matured cleanly at par $20,000 -> +$200 realized price P&L
    tb = secs["US912797TA11"]
    assert tb["status"] == "MATURED"
    assert abs(tb["realized_price_pnl"] - 200.0) < 1e-6

    # 2. TENDA 2-step tender at 101.00 ($101,000 proceeds vs -$99,500 buy = +$1,500 price P&L!)
    tenda = secs["US999001AA11"]
    assert tenda["status"] == "TENDERED"
    assert tenda["open_face"] == 0.0
    assert abs(tenda["realized_price_pnl"] - 1500.0) < 1e-4
    # Stub accrued up to 2026-01-28 > buy accrued (-1100.00) -> positive net carry (~+$416 for 22 days held!)
    assert tenda["realized_carry_pnl"] > 350.0

    # 3. TENDB reversed-order 2-step tender at 101.50 ($101,500 proceeds vs -$100,500 buy = +$1,000 price P&L!)
    tendb = secs["US999003AA33"]
    assert tendb["status"] == "TENDERED"
    assert tendb["open_face"] == 0.0
    assert abs(tendb["realized_price_pnl"] - 1000.0) < 1e-4
    assert tendb["realized_carry_pnl"] > 700.0  # ~45 days of 7% carry

    # 4. CALLA early call on 2026-02-25 at 100.00 ($10,000 proceeds vs -$10,010 buy = -$10 price P&L; stopped before July!)
    calla = secs["US999002AA22"]
    assert calla["status"] == "CALLED"
    assert calla["open_face"] == 0.0
    assert abs(calla["realized_price_pnl"] - (-10.0)) < 1e-4
    # Collected Jan 18 coupon ($400) + stub accrued Jan 18 -> Feb 25 (~$82.22) - buy accrued ($370) > $90
    assert calla["realized_carry_pnl"] > 90.0

    # 5. DEFCO matured 2026-06-01 inside CA window with NO redemption -> NOT auto-matured at 100!
    defco = secs["US999999DEF1"]
    assert defco["status"] == "PAST_MATURITY"
    assert defco["open_face"] == 50000.0
    assert len(res["corporate_action_warnings"]) == 1
    assert res["corporate_action_warnings"][0]["isin"] == "US999999DEF1"

    # Verify daily evolution chart reflects TENDER & CALL events
    evo = compute_trade_evolution(
        files=[{"filename": "ca_and_trades.xml", "content": xml}],
        repo_getter=lambda _isin: None,
        quote_resolver=lambda isin: (25.0, "EOD") if isin == "US999999DEF1" else (None, "UNPRICED"),
        as_of_date=date(2026, 12, 23),
        base_currency="USD",
    )
    ev_types = {e["type"] for e in evo["events"]}
    assert "TENDER" in ev_types
    assert "CALL" in ev_types
    assert "MATURITY" in ev_types


def test_cash_transactions_coupons_partial_principal_contra_rehoming_and_missed_coupon() -> None:
    """Verify synthetic IBKR Flex <CashTransactions> uploaded alongside <Trades> + <CorporateActions>:
    1. Filters out STK dividends/taxes, Advisor Fees, Deposits/Withdrawals, Broker Interest Paid,
       AND trade-linked PURCHASE ACCRUED INT (tradeID != '').
    2. Aggregates split same-day coupon legs (AGRO $749.50 + $0.50 = $750.00).
    3. Applies BOND Partial Principal Payment (type='Dividends', dividendType='Partial Principal Payment',
       ARGENT 29 $1,000 with factor 0.7 -> 0.6) without double-counting.
    4. Re-homes contra '- TENDER' accrued coupon (TENDB US999003TN33 $1,100.00) onto original ISIN
       US999003AA33 and suppresses inferred stub accrued -> exact Carry P&L = -$230.00 + $1,100.00 = $870.00.
    5. Defaulted bond whose scheduled coupon falls inside CashTransactions window receives $0 (no phantom coupon).
    """
    trades_ca_xml = """<FlexQueryResponse queryName="Trades and CA" type="AF">
<FlexStatements count="1">
<FlexStatement accountId="U000088" fromDate="20260101" toDate="20261223">
<Trades>
  <Trade accountId="U000088" acctAlias="Cash Test" assetCategory="BOND" symbol="AGRO 7 1/2 07/29/32" description="AGRO 7 1/2 07/29/32" isin="USL00849AB20" tradeDate="20260601" dateTime="20260601;100000" settleDateTarget="20260602" quantity="20000" tradePrice="100.00" proceeds="-20000" ibCommission="0" taxes="0" accruedInt="-510.00" currency="USD" principalAdjustFactor="1" transactionType="ExchTrade" levelOfDetail="EXECUTION" />
  <Trade accountId="U000088" acctAlias="Cash Test" assetCategory="BOND" symbol="ARGENT 1 07/09/29" description="ARGENT 1 07/09/29" isin="US040114HX11" tradeDate="20260601" dateTime="20260601;100000" settleDateTarget="20260602" quantity="10000" tradePrice="70.00" proceeds="-4900.00" ibCommission="0" taxes="0" accruedInt="-28.00" currency="USD" principalAdjustFactor="0.7" transactionType="ExchTrade" levelOfDetail="EXECUTION" />
  <Trade accountId="U000088" acctAlias="Cash Test" assetCategory="BOND" symbol="TENDB 7 07/21/27" description="TENDB 7 07/21/27" isin="US999003AA33" tradeDate="20260801" dateTime="20260801;100000" settleDateTarget="20260803" quantity="100000" tradePrice="100.50" proceeds="-100500" ibCommission="-10" taxes="0" accruedInt="-230.00" currency="USD" principalAdjustFactor="1" transactionType="ExchTrade" levelOfDetail="EXECUTION" />
  <Trade accountId="U000088" acctAlias="Cash Test" assetCategory="BOND" symbol="MISS 8 08/15/30" description="MISS 8 08/15/30" isin="US999999MIS1" tradeDate="20260601" dateTime="20260601;100000" settleDateTarget="20260602" quantity="10000" tradePrice="50.00" proceeds="-5000" ibCommission="0" taxes="0" accruedInt="0" currency="USD" principalAdjustFactor="1" transactionType="ExchTrade" levelOfDetail="EXECUTION" />
</Trades>
<CorporateActions>
  <CorporateAction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="BOND" symbol="TENDB 7 07/21/27 - TENDER" description="TENDB TENDERED" isin="US999003TN33" principalAdjustFactor="1" reportDate="20260916" dateTime="20260916;170000" actionDescription="TENDB TENDERED TO US999003TN33 1 FOR 1" amount="0" proceeds="0" value="0" quantity="100000" type="TO" transactionID="9100001" actionID="810001" levelOfDetail="DETAIL" />
  <CorporateAction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="BOND" symbol="TENDB 7 07/21/27" description="TENDB TENDERED" isin="US999003AA33" principalAdjustFactor="1" reportDate="20260916" dateTime="20260916;170000" actionDescription="TENDB TENDERED TO US999003TN33 1 FOR 1" amount="0" proceeds="0" value="0" quantity="-100000" type="TO" transactionID="9100002" actionID="810001" levelOfDetail="DETAIL" />
  <CorporateAction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="BOND" symbol="TENDB 7 07/21/27 - TENDER" description="(US999003TN33) BOND MATURITY FOR USD 1.015 PER BOND" isin="US999003TN33" principalAdjustFactor="1" reportDate="20260918" dateTime="20260917;200000" actionDescription="(US999003TN33) BOND MATURITY FOR USD 1.015 PER BOND" amount="-101500" proceeds="101500" value="0" quantity="-100000" type="BM" transactionID="9100003" actionID="810002" levelOfDetail="DETAIL" />
</CorporateActions>
</FlexStatement>
</FlexStatements>
</FlexQueryResponse>"""

    cash_q3_xml = """<FlexQueryResponse queryName="Cash Transactions" type="AF">
<FlexStatements count="1">
<FlexStatement accountId="U000088" fromDate="20260701" toDate="20260930" period="LastQuarter">
<CashTransactions>
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="STK" symbol="ACME" description="ACME CASH DIVIDEND" isin="US000000ACME" settleDate="20260709" reportDate="20260710" amount="50.00" type="Dividends" dividendType="Ordinary Dividend" tradeID="" transactionID="9200001" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="" symbol="" description="Demo Advisor Fee" isin="" settleDate="20260701" reportDate="20260701" amount="-100.00" type="Advisor Fees" tradeID="" transactionID="9200002" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="" symbol="" description="Demo Withdrawal" isin="" settleDate="20260703" reportDate="20260702" amount="-500.00" type="Deposits/Withdrawals" tradeID="" transactionID="9200003" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="" symbol="" description="USD DEBIT INT" isin="" settleDate="20260706" reportDate="20260706" amount="-10.00" type="Broker Interest Paid" tradeID="" transactionID="9200004" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="BOND" symbol="DEMOB" description="PURCHASE ACCRUED INT DEMOB" isin="US999004AA44" settleDate="20260811" reportDate="20260811" amount="-250.00" type="Bond Interest Paid" tradeID="700001" transactionID="9200005" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="BOND" symbol="ARGENT 1 07/09/29" description="ARGENT 1 07/09/29 Partial Principal Payment USD 0.10 PER SHARE" isin="US040114HX11" principalAdjustFactor="0.6" settleDate="20260709" reportDate="20260710" amount="1000.00" type="Dividends" dividendType="Partial Principal Payment" tradeID="" transactionID="9200006" actionID="810003" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="BOND" symbol="ARGENT 1 07/09/29" description="BOND COUPON PAYMENT" isin="US040114HX11" principalAdjustFactor="0.6" settleDate="20260709" reportDate="20260710" amount="35.00" type="Bond Interest Received" tradeID="" transactionID="9200007" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="BOND" symbol="AGRO 7 1/2 07/29/32" description="BOND COUPON PAYMENT" isin="USL00849AB20" principalAdjustFactor="1" settleDate="20260729" reportDate="20260729" amount="749.50" type="Bond Interest Received" tradeID="" transactionID="9200008" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="BOND" symbol="AGRO 7 1/2 07/29/32" description="BOND COUPON PAYMENT" isin="USL00849AB20" principalAdjustFactor="1" settleDate="20260729" reportDate="20260729" amount="0.50" type="Bond Interest Received" tradeID="" transactionID="9200009" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="BOND" symbol="AGRO 7 1/2 07/29/32" description="AGRO COUPON WITHHOLDING TAX" isin="USL00849AB20" principalAdjustFactor="1" settleDate="20260729" reportDate="20260729" amount="-15.00" type="Withholding Tax" tradeID="" transactionID="9200010" levelOfDetail="DETAIL" />
  <CashTransaction accountId="U000088" acctAlias="Cash Test" currency="USD" assetCategory="BOND" symbol="TENDB 7 07/21/27 - TENDER" description="BOND COUPON PAYMENT (TENDER)" isin="US999003TN33" principalAdjustFactor="1" settleDate="20260918" reportDate="20260918" amount="1100.00" type="Bond Interest Received" tradeID="" transactionID="9200011" levelOfDetail="DETAIL" />
</CashTransactions>
</FlexStatement>
</FlexStatements>
</FlexQueryResponse>"""

    res = analyze_trade_files(
        files=[
            {"filename": "trades_ca.xml", "content": trades_ca_xml},
            {"filename": "cash_q3.xml", "content": cash_q3_xml},
        ],
        repo_getter=lambda _isin: None,
        quote_resolver=lambda isin: (
            (100.0, "EOD") if isin == "USL00849AB20"
            else ((70.0, "EOD") if isin == "US040114HX11" else (40.0, "EOD"))
        ),
        as_of_date=date(2026, 9, 30),
        base_currency="USD",
    )

    ps = res["parse_summary"]
    assert ps["cash_transactions_parsed"] == 6  # 11 rows - 4 non-FI - 1 trade-linked accrued
    assert ps["cash_contra_rehomed"] == 1
    assert ps["cash_amorts_resolved"] == 1
    assert ps["cash_tax_fees_resolved"] == 1

    secs = {s["isin"]: s for s in res["securities"]}
    # 1. AGRO: split coupon $749.50 + $0.50 = $750.00 exact, plus -$15.00 withholding tax in fees!
    agro = secs["USL00849AB20"]
    assert abs(agro["coupons_received"] - 750.00) < 1e-4
    assert abs(agro["total_fees_pnl"] - (-15.00)) < 1e-4

    # 2. ARGENT 29: actual coupon $35.00 + actual $1,000 partial principal (factor 0.7 -> 0.6)!
    # Bought 10,000 @ 70.00 (factor 0.7 -> cost $4,900.00). 1/7th amortized -> cost_slice = -$700.00 -> amort gain = +$300.00!
    arg29 = secs["US040114HX11"]
    assert abs(arg29["coupons_received"] - 35.00) < 1e-4
    arg29_open = [l for l in res["open_lots"] if l["isin"] == "US040114HX11"][0]
    assert abs(arg29_open["current_factor"] - 0.6) < 1e-6
    assert abs(arg29["unrealized_price_pnl"] - 300.00) < 0.05

    # 3. TENDB: contra coupon $1,100.00 re-homed onto US999003AA33, inferred stub suppressed (ZERO double-count!)
    tendb = secs["US999003AA33"]
    assert tendb["status"] == "TENDERED"
    assert abs(tendb["realized_price_pnl"] - 1000.0) < 1e-4
    assert abs(tendb["coupons_received"] - 1100.00) < 1e-4
    assert abs(tendb["realized_carry_pnl"] - (1100.00 - 230.00)) < 1e-2  # EXACT $870.00!
    assert abs(tendb["realized_fees_pnl"] - (-10.0)) < 1e-4

    # 4. MISS 8 08/15/30: Aug 15 coupon fell inside Q3 CashTransactions window with NO receipt -> $0.00!
    miss = secs["US999999MIS1"]
    assert miss["coupons_received"] == 0.0

    # Verify daily evolution matches final TENDB exact realized P&L ($1,000 + $870 - $10 = $1,860.00)
    evo_tendb = compute_trade_evolution(
        files=[
            {"filename": "trades_ca.xml", "content": trades_ca_xml},
            {"filename": "cash_q3.xml", "content": cash_q3_xml},
        ],
        repo_getter=lambda _isin: None,
        isin="US999003AA33",
        as_of_date=date(2026, 9, 30),
        base_currency="USD",
    )
    assert abs(evo_tendb["series"][-1]["total_pnl_base"] - 1860.00) < 0.05


if __name__ == "__main__":
    test_xml_filtering_and_cancel_rebook_consolidation()
    test_multi_file_dedup_counter_union()
    test_tbill_fifo_splits_maturity_and_unmatched()
    test_ore_coupon_bond_fifo_and_uncataloged_maturity_fallback()
    test_amortizing_bond_partial_principal_paydown()
    test_combined_across_accounts_timeframe_and_evolution_identity()
    test_annualized_roaic_additivity_and_currency_matched_rf_excess()
    test_corporate_actions_tenders_early_calls_maturities_and_default_guard()
    test_cash_transactions_coupons_partial_principal_contra_rehoming_and_missed_coupon()
    test_api_endpoint_and_help_wiring()
    print("ALL TRADE PNL TESTS PASSED!")

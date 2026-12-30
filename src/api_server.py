"""Fixed Income API Service — FastAPI REST + WebSocket Server with SQLite Cache & Lean TWS Feed.

Endpoints:
  - GET  /                          : Live Terminal Dashboard (with Screener & YTM Chart)
  - GET  /terminal                  : Terminal alias
  - GET  /v1/health                 : Server, feed, TWS line usage & SQLite cache stats
  - GET  /v1/bonds                  : Cached bond catalog + latest EOD / 52W metrics
  - GET  /v1/bonds/{isin}           : Full bond detail + cashflow schedule + latest EOD summary
  - GET  /v1/bonds/{isin}/history   : Daily OHLC + YTM + ModDur history for charts (optional TWS 1Y refresh)
  - POST /v1/bonds/reload           : Incremental hot-reload of ORE XML files from bond-data/bonds/
  - POST /v1/bonds/screen           : Sub-millisecond SQL screener (YTM, ModDur, WAL, Ccy, Issuer, 52W)
  - POST /v1/eod/sweep              : Paced TWS snapshot=True EOD sweep across universe
  - POST /v1/eod/backfill           : Paced background 1Y historical bar backfill (60 req/10min safe)
  - POST /v1/eod/cancel             : Cancel any running EOD sweep or 1Y backfill job
  - GET  /v1/eod/status             : Live progress of EOD sweep & backfill jobs + cache stats
  - POST /v1/analytics/calculate    : One-off QuantLib calculation (Clean/Dirty/Yield)
  - POST /v1/analytics/historical   : Historical IBKR daily bar + QuantLib analytics
  - WS   /v1/stream/analytics       : Coalesced live bond analytics stream (BID / ASK / LAST)

Security:
  - Binds strictly to 127.0.0.1 by default.
  - Connects to TWS strictly on loopback (`127.0.0.1` / `localhost`) in `readonly=True`
    mode with `StartupFetchNONE` (never reads account balances, positions, or orders).
"""

from __future__ import annotations

import asyncio
import math
import os
import random
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import ib_async
import ORE
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "src"))
load_dotenv(ROOT_DIR / ".env")

from bond_parser import (
    ParsedBond,
    _build_pik_election_bond,
    _prepare_floating_bond,
    analyze_from_price,
    build_sovereign_zero_curve,
    clear_sovereign_curve_cache,
    compute_credit_spreads,
    compute_daily_static,
    compute_fast_carry_rolldown_12m,
    compute_horizon_total_return,
    compute_key_rate_durations,
    compute_pair_history,
    compute_pair_switch,
    compute_portfolio_analytics,
    parse_iso_date,
    parse_ore_bond_file,
    parse_ore_bond_xml,
    price_from_bey,
    price_from_discount_margin,
    price_from_discount_rate,
    price_from_yield,
    solve_price_fast,
    to_ql_date,
)
from fixing_store import get_default_fixing_store
from eod_csv_importer import parse_eod_csv
from market_cache import MarketCache
from trade_pnl import analyze_trade_files, compute_trade_evolution
from treasury_sync import (
    load_treasury_manifest,
    sync_us_treasuries,
)
from xml_service_client import XmlServiceClient

BONDS_DIR = ROOT_DIR / "bond-data" / "bonds"
TREASURIES_DIR = ROOT_DIR / "data" / "treasuries"
MAPPINGS_PATH = ROOT_DIR / "config" / "provider_mappings.yaml"
DB_PATH = ROOT_DIR / "data" / "market_cache.db"
STATIC_DIR = ROOT_DIR / "static"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

MKT_DATA_LABELS = {1: "Live", 2: "Frozen", 3: "Delayed", 4: "Delayed-Frozen"}

# QuantLib's evaluationDate is a process-wide singleton — serialize QL calls safely.
QL_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Pydantic Schemas (REST API)
# ---------------------------------------------------------------------------
class CalculateRequest(BaseModel):
    isin: str = Field(..., description="12-character Bond ISIN (e.g. XS2385150334 or US459058KX08)")
    date: str | None = Field(None, description="Settlement date YYYY-MM-DD (defaults to T+N from today)")
    quote: float = Field(..., description="Market quote (price per 100, yield/discount_rate/bey in %, or discount_margin in bps)")
    quote_type: Literal["clean_price", "dirty_price", "yield", "yield_icma", "discount_margin", "discount_rate", "bey"] = "clean_price"
    face_basis: Literal["CurrentFace", "OriginalFace"] = "CurrentFace"
    initial_guess: float = Field(0.10, description="Initial YTM guess in decimal (e.g. 0.10)")
    index_rate: float | None = Field(None, description="Optional FRN benchmark rate override (decimal, e.g. 0.0430)")
    fixing_overrides: dict[str, float] | None = Field(None, description="Optional FRN historical fixing overrides {YYYY-MM-DD: decimal_rate}")
    use_forward_curve: bool = Field(False, description="If true and forward curve points exist, compute Z-DM over forward curve")
    pik_election: Literal["contractual", "cash", "pik"] = Field("contractual", description="PIK / PIK-Toggle election: contractual XML schedule, Cash, or PIK capitalization from settle_date forward")
    cmt_rate: float | None = Field(None, description="Optional CMT/CMS benchmark rate override (decimal, e.g. 0.0425) for resettable AT1/hybrid bonds")
    index_ratio: float | None = Field(None, description="Optional CPI Index Ratio override (e.g. 1.05000) for inflation-linked bonds (TIPS / Bund€i)")
    nominal_yield: float | None = Field(None, description="Optional matched-maturity nominal sovereign yield override (decimal, e.g. 0.0485) for Breakeven Inflation")
    stock_price: float | None = Field(None, description="Optional underlying equity spot price override (e.g. 112.00) for convertible bonds")
    equity_vol: float | None = Field(None, description="Optional equity annualized volatility override (decimal, e.g. 0.45) for convertible valuation")
    credit_spread_bps: float | None = Field(None, description="Optional issuer credit spread override (bps, e.g. 200) for convertible Bond Floor & TF model")
    div_yield: float | None = Field(None, description="Optional continuous dividend yield override (decimal, e.g. 0.01) for convertible valuation")
    fx_spot: float | None = Field(None, description="Optional FX spot rate override (local units per 1 settle ccy, e.g. 5.75 BRL/USD) for dual-currency bonds")
    fx_depreciation_pct: float | None = Field(None, description="Optional assumed annualized local-FX depreciation % (e.g. 4.0) for USD-equivalent yield")
    psa_speed: float | None = Field(None, ge=0, description="Optional PSA prepayment speed override (e.g. 150 = 150% PSA) for Agency MBS pass-throughs")
    cpr_pct: float | None = Field(None, ge=0, lt=100, description="Optional flat annual CPR prepayment rate override (%, e.g. 8.0) for ABS/MBS pass-throughs")
    pool_factor: float | None = Field(None, gt=0, le=1.0, description="Optional remaining trustee pool factor override in (0, 1] for ABS/MBS pass-throughs")
    include_krd: bool = Field(False, description="If true, compute Ho (1992) Key-Rate Durations across 0.5Y–30Y sovereign zero-curve buckets")


class SovereignCurveRefreshRequest(BaseModel):
    currencies: list[str] | None = Field(None, description="Sovereign curve currencies to refresh (defaults to ['USD', 'EUR'])")
    backfill_spreads: bool = Field(True, description="Recompute missing G-Spread / Z-Spread on cached SQLite EOD bars (0 IBKR requests)")
    force_recompute: bool = Field(False, description="If true, recompute spreads across all cached EOD bars even if already populated")


class PairSwitchRequest(BaseModel):
    sell_isin: str = Field(..., description="Bond A (Sell leg) 12-char ISIN")
    buy_isin: str = Field(..., description="Bond B (Buy leg) 12-char ISIN")
    face_a: float = Field(100_000.0, gt=0, description="Original Face of Sell leg Bond A (default 100,000)")
    sizing_mode: Literal["dv01_neutral", "cs01_neutral", "cash_neutral", "equal_face"] = "dv01_neutral"
    quote_mode: Literal["executable", "mid", "eod"] = "executable"
    sell_price: float | None = Field(None, gt=0, description="Optional manual clean price override for Sell leg A")
    buy_price: float | None = Field(None, gt=0, description="Optional manual clean price override for Buy leg B")
    settle_date: str | None = Field(None, description="Optional settlement date YYYY-MM-DD override for both legs")
    metric: Literal["ytm_icma", "ytm_street", "g_spread", "z_spread", "price"] = "ytm_icma"
    days: int = Field(365, ge=7, le=3650, description="Historical lookback window in calendar days")
    max_align_gap_days: int = Field(2, ge=0, le=7, description="Max forward-fill alignment gap in calendar days")


class HorizonRequest(BaseModel):
    isin: str = Field(..., description="12-character Bond ISIN")
    quote: float | None = Field(None, gt=0, description="Starting Clean Price (Current Face); auto-resolved from live/EOD if omitted")
    settle_date: str | None = Field(None, description="Starting settlement date YYYY-MM-DD (defaults to T+N)")
    horizon_months: int = Field(12, ge=1, le=120, description="Holding horizon in calendar months (e.g. 3, 6, 12, 24)")
    horizon_date: str | None = Field(None, description="Optional explicit horizon date YYYY-MM-DD (overrides horizon_months)")
    reinv_rate_pct: float | None = Field(None, ge=-5.0, le=50.0, description="Optional reinvestment rate override in % (defaults to live SOFR/€STR)")
    include_rolldown: bool = Field(True, description="Include sovereign curve roll-down P&L from WAL(t0) to WAL(tH)")
    shocks_bps: list[float] | None = Field(None, description="Yield/spread shock grid in bps (defaults to [-100, -50, -25, 0, +25, +50, +100])")
    pik_election: Literal["contractual", "cash", "pik"] = "contractual"


class PortfolioPositionInput(BaseModel):
    isin: str = Field(..., description="12-character Bond ISIN")
    face_amount: float = Field(..., gt=0, description="Original Face amount in bond's native currency")
    quote: float | None = Field(None, gt=0, description="Optional clean price override (Current Face); auto-resolved from live/EOD if omitted")
    avg_cost: float | None = Field(None, gt=0, description="Optional clean average cost price (Current Face) for unrealized Clean P&L")
    settle_date: str | None = Field(None, description="Optional settlement date YYYY-MM-DD override")


class PortfolioAnalyzeRequest(BaseModel):
    positions: list[PortfolioPositionInput] = Field(..., min_length=1, max_length=250)
    base_currency: Literal["USD", "EUR"] = "USD"
    quote_mode: Literal["mid", "eod", "bid"] = "mid"
    include_krd: bool = True


class TradeFileInput(BaseModel):
    filename: str = Field("trades.xml", description="Uploaded file name (XML or CSV/TSV)")
    content: str = Field(..., min_length=1, description="Raw text content of the IBKR Flex XML or CSV/TSV file")


class TradeLedgerAnalyzeRequest(BaseModel):
    files: list[TradeFileInput] = Field(..., min_length=1, max_length=20)
    base_currency: Literal["USD", "EUR"] = "USD"
    quote_mode: Literal["mid", "eod", "bid"] = "mid"
    rf_mode: Literal["tbill_3m", "matched_tbill", "overnight"] = Field(
        "tbill_3m",
        description="Currency-matched risk-free benchmark: 'tbill_3m' (rolling 3M T-Bill), 'matched_tbill' (entry-locked 1M-1Y T-Bill), or 'overnight' (SOFR/ESTR)",
    )
    from_date: str | None = Field(None, description="Optional timeframe start date YYYY-MM-DD")
    as_of_date: str | None = Field(None, description="Optional valuation / end date YYYY-MM-DD (defaults to today)")


class TradeEvolutionRequest(BaseModel):
    files: list[TradeFileInput] = Field(..., min_length=1, max_length=20)
    base_currency: Literal["USD", "EUR"] = "USD"
    quote_mode: Literal["mid", "eod", "bid"] = "mid"
    rf_mode: Literal["tbill_3m", "matched_tbill", "overnight"] = "tbill_3m"
    account_id: str | None = Field(None, description="Optional account filter ('ALL' or ClientAccountID)")
    isin: str | None = Field(None, description="Optional security ISIN filter ('ALL' or 12-char ISIN)")
    asset_class: str | None = Field(None, description="Optional asset class filter ('ALL', 'BOND', or 'BILL')")
    from_date: str | None = Field(None, description="Optional chart start date YYYY-MM-DD")
    as_of_date: str | None = Field(None, description="Optional valuation / end date YYYY-MM-DD (defaults to today)")


class EodCsvImportRequest(BaseModel):
    csv_text: str = Field(..., description="CSV/TSV text with columns: isin, date, close[, open, high, low, source]")
    default_isin: str | None = Field(None, description="Optional ISIN if importing a 2-column (date, close) single-bond CSV")
    source: str = Field("dealer_csv", description="Source label stored in bond_eod_bars")


class PoolFactorRequest(BaseModel):
    isin: str = Field(..., description="12-character ABS/MBS ISIN")
    factor: float = Field(..., gt=0, le=1.0, description="Remaining pool factor in (0, 1]")
    as_of_date: str | None = Field(None, description="Factor / remittance date YYYY-MM-DD (defaults to today)")
    cpr_pct: float | None = Field(None, ge=0, lt=100, description="Optional realized/assumed annual CPR (%)")
    psa_speed: float | None = Field(None, ge=0, description="Optional PSA speed (e.g. 150)")
    wac_pct: float | None = Field(None, gt=0, description="Optional collateral WAC (%)")
    wam_months: int | None = Field(None, gt=0, description="Optional remaining WAM (months)")


class EquityQuoteRequest(BaseModel):
    symbol: str = Field(..., description="Underlying equity ticker (e.g. BABA, COIN, MSTR, UBER, RIVN)")
    price: float = Field(..., gt=0, description="Spot share price in underlying currency")
    exchange: str | None = Field(None, description="Optional primary exchange (e.g. NYSE, NASDAQ)")
    currency: str | None = Field(None, description="Optional currency (default USD)")
    div_yield: float | None = Field(None, ge=0, description="Optional annual dividend yield (decimal)")
    hist_vol: float | None = Field(None, gt=0, description="Optional annualized volatility (decimal)")
    credit_spread_bps: float | None = Field(None, ge=0, description="Optional issuer credit spread (bps)")


class TreasurySyncRequest(BaseModel):
    prune_after_days: int = Field(7, ge=0, le=365, description="Grace period (days after maturity) before pruning matured synced T-Bills")
    include_bills: bool = Field(True, description="Sync active U.S. Treasury Bills (4W..52W)")
    include_notes_bonds: bool = Field(True, description="Sync On-the-Run U.S. Treasury Notes & Bonds (2Y..30Y)")
    include_frns: bool = Field(True, description="Sync On-the-Run U.S. Treasury 2Y FRN (USD-TBILL-13W)")
    include_tips: bool = Field(True, description="Sync On-the-Run U.S. Treasury TIPS (5Y, 10Y, 30Y CPI-linked)")
    otr_only_notes_bonds: bool = Field(True, description="When true, only store OTR Notes/Bonds/FRNs/TIPS alongside all active Bills")
    prune_eod: bool = Field(False, description="Also purge cached SQLite EOD bars for pruned matured bills")


class FixingsRefreshRequest(BaseModel):
    indices: list[str] | None = Field(None, description="Subset of indices to refresh (defaults to USD-SOFR, EUR-EURIBOR-3M, EUR-ESTR, USD-TBILL-13W)")


class ForwardCurveRefreshRequest(BaseModel):
    indices: list[str] | None = Field(None, description="Indices to pull IBKR futures forward curves for (e.g. ['USD-SOFR', 'EUR-EURIBOR-3M'])")
    max_quarters: int = Field(8, ge=1, le=20, description="Number of front quarterly futures contracts to snapshot")


class HistoricalRequest(BaseModel):
    isin: str = Field(..., description="12-character Bond ISIN (e.g. XS2385150334)")
    date: str = Field(..., description="Historical valuation/trade date YYYY-MM-DD")
    date_type: Literal["settlement", "trade"] = "trade"
    what_to_show: Literal["AUTO", "TRADES", "MIDPOINT", "BID", "ASK"] = "AUTO"
    face_basis: Literal["CurrentFace", "OriginalFace"] = "CurrentFace"
    initial_guess: float = Field(0.10, description="Initial YTM guess in decimal")


class ScreenRequest(BaseModel):
    min_ytm: float | None = Field(None, description="Minimum YTM (%)")
    max_ytm: float | None = Field(None, description="Maximum YTM (%)")
    ytm_basis: Literal["icma", "street"] = "icma"
    min_mod_dur: float | None = Field(None, description="Minimum Modified Duration (years)")
    max_mod_dur: float | None = Field(None, description="Maximum Modified Duration (years)")
    min_wal: float | None = Field(None, description="Minimum Weighted Average Life (years)")
    max_wal: float | None = Field(None, description="Maximum Weighted Average Life (years)")
    min_coupon: float | None = Field(None, description="Minimum current coupon (%)")
    max_coupon: float | None = Field(None, description="Maximum current coupon (%)")
    min_price: float | None = Field(None, description="Minimum previous close price")
    max_price: float | None = Field(None, description="Maximum previous close price")
    min_g_spread: float | None = Field(None, description="Minimum previous close G-Spread (bps)")
    max_g_spread: float | None = Field(None, description="Maximum previous close G-Spread (bps)")
    min_z_spread: float | None = Field(None, description="Minimum previous close Z-Spread (bps)")
    max_z_spread: float | None = Field(None, description="Maximum previous close Z-Spread (bps)")
    min_spread_zscore: float | None = Field(None, description="Minimum 1Y G-Spread Z-Score (std devs)")
    max_spread_zscore: float | None = Field(None, description="Maximum 1Y G-Spread Z-Score (std devs)")
    min_ytm_zscore: float | None = Field(None, description="Minimum 1Y YTM Z-Score (std devs)")
    max_ytm_zscore: float | None = Field(None, description="Maximum 1Y YTM Z-Score (std devs)")
    min_spread_per_dur: float | None = Field(None, description="Minimum Z-Spread / ModDur credit efficiency (bps/yr)")
    max_spread_per_dur: float | None = Field(None, description="Maximum Z-Spread / ModDur credit efficiency (bps/yr)")
    min_carry_rolldown: float | None = Field(None, description="Minimum 12M Carry + Roll-Down (%)")
    max_carry_rolldown: float | None = Field(None, description="Maximum 12M Carry + Roll-Down (%)")
    currencies: list[str] | None = None
    sub_types: list[str] | None = None
    query: str | None = Field(None, description="Substring match on ISIN, description, or issuer")
    active_only: bool = True
    only_with_price: bool = False
    sort_by: str = "prev_close_ytm_icma"
    sort_dir: Literal["asc", "desc"] = "desc"
    limit: int = Field(250, ge=1, le=2000)


class EodSweepRequest(BaseModel):
    isins: list[str] | None = Field(None, description="Optional subset of ISINs; defaults to all active bonds")
    force: bool = Field(False, description="If false, skip bonds that already have today's EOD bar")
    batch_size: int = Field(25, ge=1, le=40, description="Concurrent snapshot batch size")


class BackfillRequest(BaseModel):
    isins: list[str] | None = Field(None, description="Optional subset of ISINs; defaults to active bonds missing 1Y bars")
    duration: str = Field("1 Y", description="IBKR historical duration string (e.g. '1 Y', '6 M')")
    min_bars_threshold: int = Field(20, description="Skip bonds that already have >= this many daily bars")
    pace_seconds: float = Field(2.5, ge=0.5, le=30.0, description="Minimum seconds between IBKR historical requests (60 req/10min window enforced automatically)")
    what_to_show: str = Field("AUTO", description="AUTO (MIDPOINT -> BID) or explicit MIDPOINT/BID/ASK/TRADES")


class HistorySnapshotRequest(BaseModel):
    isins: list[str] = Field(..., description="List of bond ISINs to query")
    target_date: str = Field(..., description="Historical target date YYYY-MM-DD")
    tolerance_days: int = Field(14, ge=0, le=90, description="Max +/- calendar days to match nearest cached bar")


def add_metric_aliases(metrics: dict[str, Any]) -> dict[str, Any]:
    """Attach concise spreadsheet-friendly aliases alongside canonical metric keys."""
    out = dict(metrics)
    aliases = {
        "ytm": out.get("ytm_street_bond_functions_pct"),
        "ytm_street": out.get("ytm_street_bond_functions_pct"),
        "ytm_icma": out.get("ytm_annual_icma_pct"),
        "ytw": out.get("ytw_street_pct"),
        "ytw_street": out.get("ytw_street_pct"),
        "ytw_icma": out.get("ytw_icma_pct"),
        "ytc": out.get("ytc_street_pct"),
        "ytc_street": out.get("ytc_street_pct"),
        "ytc_icma": out.get("ytc_icma_pct"),
        "ytp": out.get("ytp_street_pct"),
        "ytp_street": out.get("ytp_street_pct"),
        "ytp_icma": out.get("ytp_icma_pct"),
        "dm": out.get("discount_margin_bps"),
        "dm_bps": out.get("discount_margin_bps"),
        "simple_margin": out.get("simple_margin_bps"),
        "current_yield": out.get("current_yield_pct"),
        "disc_rate": out.get("discount_rate_pct"),
        "bey": out.get("bey_pct"),
        "mm_yield": out.get("money_market_yield_pct"),
        "days_to_mat": out.get("days_to_maturity"),
        "clean": out.get("clean_price_curr"),
        "dirty": out.get("dirty_price_curr"),
        "clean_orig": out.get("clean_price_orig"),
        "dirty_orig": out.get("dirty_price_orig"),
        "factor": out.get("principal_factor"),
        "mod_dur": out.get("modified_duration"),
        "mod_dur_worst": out.get("mod_dur_worst"),
        "mac_dur": out.get("macaulay_duration"),
        "spread_dur": out.get("spread_duration"),
        "rate_dur": out.get("rate_duration"),
        "cs01": out.get("cs01_per_100_curr"),
        "dv01": out.get("dv01_per_100_curr"),
        "dv01_worst": out.get("dv01_worst"),
        "wal": out.get("wal_years"),
        "index_rate": out.get("index_rate_pct"),
        "g_spread": out.get("g_spread_bps"),
        "z_spread": out.get("z_spread_bps"),
        "t_spread": out.get("t_spread_bps"),
        "g_spread_worst": out.get("g_spread_worst_bps"),
        "z_spread_worst": out.get("z_spread_worst_bps"),
        "gov_bench_ytm": out.get("gov_bench_ytm_pct"),
    }
    for k, v in aliases.items():
        if v is not None:
            out.setdefault(k, v)
    return out


# ---------------------------------------------------------------------------
# Settlement & Description Helpers
# ---------------------------------------------------------------------------
def resolve_settlement_date(
    parsed: ParsedBond,
    explicit_settle: str | None = None,
    trade_date_iso: str | None = None,
) -> str:
    if explicit_settle:
        return explicit_settle
    cal_name = parsed.calendar.name()
    cal = (
        ORE.parseCalendar("US,TARGET")
        if (cal_name == "Null" and parsed.isin.startswith("XS"))
        else parsed.calendar
    )
    ref_date = to_ql_date(trade_date_iso) if trade_date_iso else to_ql_date(date.today())
    settle_days = parsed.settlement_days if parsed.settlement_days > 0 else 2
    return cal.advance(ref_date, settle_days, ORE.Days).ISO()


INDEX_SHORT_LABELS: dict[str, str] = {
    "USD-SOFR": "SOFR",
    "EUR-EURIBOR-3M": "EUR3M",
    "EUR-EURIBOR-6M": "EUR6M",
    "EUR-ESTR": "ESTR",
    "GBP-SONIA": "SONIA",
    "USD-TBILL-13W": "TB13W",
}


def format_bond_description(parsed: ParsedBond) -> str:
    """Build a readable institutional desk description from filename or XML metadata."""
    mat_lbl = "PERP" if parsed.is_perpetual or parsed.maturity_date is None else parsed.maturity_date.strftime("%m/%d/%Y")
    if parsed.leg_type == "Floating" and parsed.floating is not None:
        idx_short = INDEX_SHORT_LABELS.get(parsed.floating.index_name, parsed.floating.index_name)
        qm = parsed.quoted_margin_bps
        if qm is not None:
            qm_str = f"{int(qm)}" if float(qm).is_integer() else f"{qm:g}"
            cpn_label = f"{idx_short}+{qm_str}" if qm >= 0 else f"{idx_short}{qm_str}"
        else:
            cpn_label = f"{idx_short} FLR"
        sub = f" {parsed.sub_type}" if parsed.sub_type else ""
        return f"{parsed.issuer_id} {cpn_label} {mat_lbl}{sub}"

    if parsed.source_path is not None:
        stem = parsed.source_path.stem
        if "-" in stem:
            prefix = stem.rsplit("-", 1)[0]
            parts = prefix.split("_")
            if len(parts) == 4:
                ticker, cpn_p, ymd, sec_type = parts
                cpn = cpn_p.replace("p", ".")
                if ymd.upper() == "PERP":
                    return f"{ticker} {cpn} PERP {sec_type}"
                if len(ymd) == 8 and ymd.isdigit():
                    mm_dd_yyyy = f"{ymd[4:6]}/{ymd[6:8]}/{ymd[0:4]}"
                    return f"{ticker} {cpn} {mm_dd_yyyy} {sec_type}"
    sub = f" {parsed.sub_type}" if parsed.sub_type else ""
    return f"{parsed.issuer_id} {mat_lbl}{sub}"


# ---------------------------------------------------------------------------
# Bond Repository (Incremental ORE XML Loader + Daily Static Cache)
# ---------------------------------------------------------------------------
class BondRepository:
    def __init__(
        self,
        cache: MarketCache,
        bonds_dir: Path | None = None,
        treasuries_dir: Path | None = None,
    ) -> None:
        self.cache = cache
        self.bonds_dir = bonds_dir or BONDS_DIR
        self.treasuries_dir = treasuries_dir or TREASURIES_DIR
        self.bonds: dict[str, ParsedBond] = {}
        self.errors: dict[str, str] = {}
        self.static_by_isin: dict[str, dict[str, Any]] = {}
        self.curated_isins: set[str] = set()
        self.treasury_sync_isins: set[str] = set()
        self.ephemeral_isins: set[str] = set()
        self._file_sigs: dict[Path, tuple[int, int]] = {}
        self._path_to_isin: dict[Path, str] = {}
        self._static_date: date | None = None

    def reload(self, force_full: bool = False) -> dict[str, Any]:
        """Incrementally reload modified/added XML files from curated + auto-synced directories."""
        t0 = time.perf_counter()
        curated_files = sorted(self.bonds_dir.glob("*.xml")) if self.bonds_dir.exists() else []
        synced_files = sorted(self.treasuries_dir.glob("*.xml")) if self.treasuries_dir.exists() else []

        # Curated files always take precedence over auto-synced treasury files on ISIN collision
        ordered_files: list[tuple[Path, bool]] = [(p, True) for p in curated_files] + [(p, False) for p in synced_files]
        current_set = {p for p, _ in ordered_files}

        # Remove deleted XML files (e.g., pruned matured T-Bills)
        removed_any = False
        for old_path in list(self._file_sigs.keys()):
            if old_path not in current_set:
                self._file_sigs.pop(old_path, None)
                old_isin = self._path_to_isin.pop(old_path, None)
                if (
                    old_isin
                    and old_isin not in self.ephemeral_isins
                    and old_isin not in {self._path_to_isin[p] for p in self._path_to_isin}
                ):
                    self.bonds.pop(old_isin, None)
                    self.static_by_isin.pop(old_isin, None)
                self.errors.pop(old_path.name, None)
                removed_any = True

        reparsed = 0
        seen_curated: set[str] = set()
        seen_synced: set[str] = set()

        for xml_file, is_curated in ordered_files:
            st = xml_file.stat()
            sig = (st.st_mtime_ns, st.st_size)
            cached_isin = self._path_to_isin.get(xml_file)
            if not force_full and self._file_sigs.get(xml_file) == sig and cached_isin and cached_isin in self.bonds:
                if is_curated:
                    seen_curated.add(cached_isin)
                elif cached_isin not in seen_curated:
                    seen_synced.add(cached_isin)
                continue
            try:
                with QL_LOCK:
                    parsed = parse_ore_bond_file(xml_file)
                isin_u = parsed.isin.upper()
                if is_curated:
                    self.bonds[isin_u] = parsed
                    seen_curated.add(isin_u)
                    self.ephemeral_isins.discard(isin_u)
                else:
                    if isin_u not in seen_curated:
                        self.bonds[isin_u] = parsed
                        seen_synced.add(isin_u)
                        self.ephemeral_isins.discard(isin_u)
                self._file_sigs[xml_file] = sig
                self._path_to_isin[xml_file] = isin_u
                self.errors.pop(xml_file.name, None)
                reparsed += 1
            except Exception as exc:
                self.errors[xml_file.name] = str(exc)

        self.curated_isins = seen_curated
        self.treasury_sync_isins = seen_synced

        self.refresh_daily_static(force=reparsed > 0 or removed_any or force_full)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "loaded": len(self.bonds),
            "curated": len(self.curated_isins),
            "treasury_synced": len(self.treasury_sync_isins),
            "ephemeral": len(self.ephemeral_isins),
            "errors": len(self.errors),
            "reparsed": reparsed,
            "elapsed_ms": elapsed_ms,
        }

    def _build_static_row_and_entry(
        self,
        isin: str,
        b: ParsedBond,
        today_iso: str,
        otr_set: set[str],
        otr_by_isin: dict[str, str],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Compute daily static SQLite row + rich in-memory dict for one ParsedBond (call under QL_LOCK)."""
        settle = resolve_settlement_date(b)
        st = compute_daily_static(b, settle)
        desc = format_bond_description(b)
        row = {
            "isin": isin,
            "as_of_date": today_iso,
            "settle_date": st["settle_date"],
            "description": desc,
            "issuer_id": b.issuer_id,
            "sub_type": b.sub_type,
            "currency": b.currency,
            "issue_date": b.issue_date.isoformat(),
            "maturity_date": "PERP" if b.is_perpetual or b.maturity_date is None else b.maturity_date.isoformat(),
            "day_counter": b.day_counter_name,
            "settlement_days": b.settlement_days,
            "current_coupon_pct": st["current_coupon_pct"],
            "principal_factor": st["principal_factor"],
            "accrued_curr": st["accrued_curr"],
            "accrued_orig": st["accrued_orig"],
            "accrued_days": st["accrued_days"],
            "wal_years": st["wal_years"],
            "validation_status": b.validation.status,
        }
        is_ephem = isin in self.ephemeral_isins
        source_dir = (
            "remote_session"
            if is_ephem
            else ("treasury_sync" if isin in self.treasury_sync_isins else "curated")
        )
        entry = {
            **row,
            "validation_warnings": b.validation.warnings,
            "leg_type": st.get("leg_type", b.leg_type),
            "is_perpetual": st.get("is_perpetual", b.is_perpetual),
            "is_zero_coupon": st.get("is_zero_coupon", b.is_zero_coupon),
            "is_fixed_to_floating": st.get("is_fixed_to_floating", b.is_fixed_to_floating),
            "flip_date": st.get("flip_date"),
            "is_pik": st.get("is_pik", b.is_pik),
            "is_pik_toggle": st.get("is_pik_toggle", b.is_pik_toggle),
            "pik_cash_rate_pct": st.get("pik_cash_rate_pct"),
            "pik_rate_pct": st.get("pik_rate_pct"),
            "pik_stepup_bps": st.get("pik_stepup_bps"),
            "final_accreted_factor": st.get("final_accreted_factor"),
            "is_cmt_reset": st.get("is_cmt_reset", b.is_cmt_reset),
            "cmt_index_name": st.get("cmt_index_name"),
            "cmt_rate_pct": st.get("cmt_rate_pct"),
            "first_reset_date": st.get("first_reset_date"),
            "reset_spread_bps": st.get("reset_spread_bps"),
            "reset_coupon_pct": st.get("reset_coupon_pct"),
            "reset_coupon_delta_bps": st.get("reset_coupon_delta_bps"),
            "is_inflation_linked": st.get("is_inflation_linked", b.is_inflation_linked),
            "cpi_index_name": st.get("cpi_index_name"),
            "base_cpi": st.get("base_cpi"),
            "ref_cpi": st.get("ref_cpi"),
            "index_ratio": st.get("index_ratio"),
            "cpi_source": st.get("cpi_source"),
            "accrued_real": st.get("accrued_real"),
            "nominal_ref_yield_pct": st.get("nominal_ref_yield_pct"),
            "is_convertible": st.get("is_convertible", b.is_convertible),
            "underlying_symbol": st.get("underlying_symbol"),
            "underlying_exchange": st.get("underlying_exchange"),
            "underlying_currency": st.get("underlying_currency"),
            "stock_price": st.get("stock_price"),
            "conversion_ratio_per_100": st.get("conversion_ratio_per_100"),
            "conversion_ratio_per_1000": st.get("conversion_ratio_per_1000"),
            "conversion_price": st.get("conversion_price"),
            "parity": st.get("parity"),
            "bond_floor": st.get("bond_floor"),
            "soft_call_date": st.get("soft_call_date"),
            "soft_call_trigger_px": st.get("soft_call_trigger_px"),
            "is_fx_linked": st.get("is_fx_linked", b.is_fx_linked),
            "fx_index": st.get("fx_index"),
            "fx_pair": st.get("fx_pair"),
            "settlement_currency": st.get("settlement_currency"),
            "fx_spot": st.get("fx_spot"),
            "fx_source": st.get("fx_source"),
            "is_pass_through": st.get("is_pass_through", b.is_pass_through),
            "pass_through_kind": st.get("pass_through_kind"),
            "pool_factor": st.get("pool_factor"),
            "psa_speed": st.get("psa_speed"),
            "cpr_pct": st.get("cpr_pct"),
            "wac_pct": st.get("wac_pct"),
            "wam_months": st.get("wam_months"),
            "delay_days": st.get("delay_days"),
            "days_to_maturity": st.get("days_to_maturity"),
            "index_name": st.get("index_name"),
            "index_rate_pct": st.get("index_rate_pct"),
            "index_rate_date": st.get("index_rate_date"),
            "fixing_source": st.get("fixing_source"),
            "quoted_margin_bps": st.get("quoted_margin_bps"),
            "next_reset_date": st.get("next_reset_date"),
            "is_callable": st.get("is_callable", False),
            "is_puttable": st.get("is_puttable", False),
            "next_call_date": st.get("next_call_date"),
            "next_call_price": st.get("next_call_price"),
            "next_put_date": st.get("next_put_date"),
            "next_put_price": st.get("next_put_price"),
            "source_dir": source_dir,
            "ephemeral": is_ephem,
            "is_treasury_otr": isin in otr_set,
            "treasury_tenor": otr_by_isin.get(isin),
        }
        return row, entry

    def register_ephemeral_bond(self, parsed: ParsedBond) -> dict[str, Any]:
        """Store a remotely fetched bond strictly in RAM (never written to disk or SQLite)."""
        isin_u = parsed.isin.upper()
        # Local disk bonds always take precedence if present
        if isin_u in self.curated_isins or isin_u in self.treasury_sync_isins:
            existing = self.get_static(isin_u)
            if existing is not None:
                return existing
        self.bonds[isin_u] = parsed
        self.ephemeral_isins.add(isin_u)
        today_iso = date.today().isoformat()
        with QL_LOCK:
            _, entry = self._build_static_row_and_entry(isin_u, parsed, today_iso, set(), {})
        self.static_by_isin[isin_u] = entry
        return entry

    def clear_ephemeral_bonds(self) -> list[str]:
        """Evict all session-only remote bonds from RAM immediately."""
        removed = sorted(self.ephemeral_isins)
        for isin_u in removed:
            self.bonds.pop(isin_u, None)
            self.static_by_isin.pop(isin_u, None)
        self.ephemeral_isins.clear()
        return removed

    def refresh_daily_static(self, force: bool = False) -> None:
        """Compute daily price-independent metrics ONCE per trading day and sync local bonds to SQLite."""
        today = date.today()
        if not force and self._static_date == today and len(self.static_by_isin) == len(self.bonds):
            return

        today_iso = today.isoformat()
        new_static: dict[str, dict[str, Any]] = {}
        db_rows: list[dict[str, Any]] = []
        manifest = load_treasury_manifest(self.treasuries_dir, self.bonds, as_of=today)
        otr_by_isin: dict[str, str] = {}
        for tenor, o_isin in (manifest.get("otr_by_tenor") or {}).items():
            otr_by_isin.setdefault(str(o_isin).upper(), tenor)
        otr_set = {str(i).upper() for i in (manifest.get("otr_isins") or [])}

        with QL_LOCK:
            for isin, b in sorted(self.bonds.items()):
                row, entry = self._build_static_row_and_entry(isin, b, today_iso, otr_set, otr_by_isin)
                new_static[isin] = entry
                # Strictly never persist ephemeral remote XML data to SQLite on disk
                if isin not in self.ephemeral_isins:
                    db_rows.append(row)

        self.static_by_isin = new_static
        self._static_date = today
        self.cache.replace_daily_static(db_rows)

    def get(self, isin: str) -> ParsedBond | None:
        return self.bonds.get(isin.upper())

    def get_static(self, isin: str) -> dict[str, Any] | None:
        if self._static_date != date.today():
            self.refresh_daily_static(force=True)
        return self.static_by_isin.get(isin.upper())


# ---------------------------------------------------------------------------
# Lean Analytics & EOD Bar Computation
# ---------------------------------------------------------------------------
def _clean_num(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return None if (math.isnan(f) or math.isinf(f) or f <= 0) else f


def _clean_size(val: Any) -> str:
    f = _clean_num(val)
    if f is None:
        return "-"
    return f"{int(f)}" if f.is_integer() else f"{f:.2f}"


def compute_eod_bar_analytics(
    parsed: ParsedBond,
    bar_date: str,
    close_px: float,
    open_px: float | None = None,
    high_px: float | None = None,
    low_px: float | None = None,
    what_to_show: str = "SNAPSHOT",
    source: str = "ibkr_tws",
    guess: float = 0.10,
) -> dict[str, Any]:
    """Compute EOD YTM (Street & ICMA) + risk metrics ONCE for a daily bar."""
    settle = resolve_settlement_date(parsed, trade_date_iso=bar_date)
    bar_row: dict[str, Any] = {
        "bar_date": bar_date[:10],
        "open": round(open_px, 4) if open_px is not None else None,
        "high": round(high_px, 4) if high_px is not None else None,
        "low": round(low_px, 4) if low_px is not None else None,
        "close": round(close_px, 4),
        "what_to_show": what_to_show,
        "source": source,
        "settle_date": settle,
    }
    try:
        res = solve_price_fast(parsed, settle, close_px, compute_risk=True, guess=guess)
        bar_row.update(
            {
                "close_ytm_street": res["ytm_street_pct"],
                "close_ytm_icma": res["ytm_icma_pct"],
                "mod_dur": res["mod_dur"],
                "mac_dur": res["mac_dur"],
                "convexity": res["convexity"],
                "dv01": res["dv01"],
                "g_spread_bps": res.get("g_spread_bps"),
                "z_spread_bps": res.get("z_spread_bps"),
                "gov_bench_ytm": res.get("gov_bench_ytm_pct"),
                "_ytm_dec": res["ytm_street_dec"],
            }
        )
    except Exception:
        pass
    return bar_row


# ---------------------------------------------------------------------------
# Streaming Hub (Ref-Counted TWS + Coalesced WS + EOD Sweeper + 1Y Backfill)
# ---------------------------------------------------------------------------
class StreamHub:
    def __init__(self, repo: BondRepository, cache: MarketCache, mode: str) -> None:
        self.repo = repo
        self.cache = cache
        self.mode = mode  # "tws" or "mock"
        self.max_live_lines = int(os.getenv("IBKR_MAX_LIVE_LINES", "80"))

        # WebSocket clients & coalesced fan-out
        self.clients: dict[WebSocket, set[str]] = {}
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.active_isins: set[str] = set()
        self.feed_status: str = "starting"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._bg_task: asyncio.Task[None] | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._dirty_isins: set[str] = set()

        # TWS state & rate limiting
        self._ib: ib_async.IB | None = None
        self._tws_tickers: dict[str, ib_async.Ticker] = {}
        self._tws_equity_tickers: dict[str, ib_async.Ticker] = {}
        self._tws_equity_px: dict[str, float] = {}
        self._tws_price_sig: dict[str, tuple[float | None, float | None, float | None, float | None]] = {}
        self._tws_meta_sig: dict[str, tuple[Any, ...]] = {}
        self._mkt_data_type: int = 4
        self._sub_lock = asyncio.Lock()
        self._pace_lock = asyncio.Lock()
        self._last_tws_req_ts: float = 0.0
        self._hist_pace_lock = asyncio.Lock()
        self._last_hist_req_ts: float = 0.0
        self._hist_req_times: deque[float] = deque()
        self._last_tws_error: tuple[float, int, str] | None = None

        # Per-side price memoization & warm-start guesses (zero redundant solves)
        self._price_memo: dict[tuple[str, str, float], dict[str, float]] = {}
        self._ytm_guess: dict[str, float] = {}
        self._memo_date: date = date.today()

        # Background EOD Sweep / Backfill job state
        self._eod_task: asyncio.Task[None] | None = None
        self.eod_job: dict[str, Any] = {
            "kind": None,
            "running": False,
            "total": 0,
            "processed": 0,
            "succeeded": 0,
            "skipped": 0,
            "not_found": 0,
            "errors": 0,
            "current_isin": None,
            "last_error": None,
            "recent_errors": [],
            "started_at": None,
            "finished_at": None,
            "message": "idle",
        }

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._flush_task = asyncio.create_task(self._flush_dirty_loop())
        if self.mode == "mock":
            self.feed_status = "mock_connected"
            self._bg_task = asyncio.create_task(self._run_mock_loop())
        else:
            self._bg_task = asyncio.create_task(self._tws_lifecycle_loop())

    async def stop(self) -> None:
        for task in (self._eod_task, self._flush_task, self._bg_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        if self._ib and self._ib.isConnected():
            for ticker in list(self._tws_tickers.values()) + list(self._tws_equity_tickers.values()):
                try:
                    self._ib.cancelMktData(ticker.contract)
                except Exception:
                    pass
            self._tws_tickers.clear()
            self._tws_equity_tickers.clear()
            self._ib.disconnect()

    # ------------------------------------------------------------------
    # TWS Connection Lifecycle (Loopback-only, Read-only, Auto-Reconnect)
    # ------------------------------------------------------------------
    async def _tws_lifecycle_loop(self) -> None:
        load_dotenv(ROOT_DIR / ".env")
        host = os.getenv("IBKR_TWS_HOST", "127.0.0.1").strip()
        if host.lower() not in LOOPBACK_HOSTS:
            self.feed_status = f"error: non-localhost host {host!r} rejected"
            await self._broadcast_status()
            return
        port = int(os.getenv("IBKR_TWS_PORT", "7497"))
        client_id = int(os.getenv("IBKR_TWS_CLIENT_ID", "102"))
        self._mkt_data_type = int(os.getenv("IBKR_MKT_DATA_TYPE", "4"))

        backoff = 5.0
        while True:
            ib = ib_async.IB()
            self._ib = ib
            disconnected_evt = asyncio.Event()

            def _on_disconnect() -> None:
                disconnected_evt.set()

            def _on_error(req_id: int, error_code: int, error_string: str, contract: Any) -> None:
                # Ignore routine farm connectivity info messages (2104, 2106, 2107, 2158)
                if error_code in (2104, 2106, 2107, 2158):
                    return
                self._last_tws_error = (time.monotonic(), int(error_code), str(error_string or "").strip())

            ib.disconnectedEvent += _on_disconnect
            ib.errorEvent += _on_error
            try:
                self.feed_status = f"connecting_tws ({host}:{port})"
                await self._broadcast_status()
                await ib.connectAsync(
                    host=host,
                    port=port,
                    clientId=client_id,
                    timeout=6.0,
                    readonly=True,
                    fetchFields=ib_async.StartupFetchNONE,
                )
                ib.reqMarketDataType(self._mkt_data_type)
                backoff = 5.0
                self.feed_status = f"tws_connected ({host}:{port})"
                await self._broadcast_status()

                # Re-subscribe active watchlist bonds after (re)connect
                self._tws_tickers.clear()
                await self._reconcile_tws_subscriptions()

                # Wait until TWS disconnects
                await disconnected_evt.wait()
                self.feed_status = f"tws_disconnected (reconnecting in {int(backoff)}s)"
                await self._broadcast_status()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.feed_status = f"tws_disconnected ({exc})"
                await self._broadcast_status()
            finally:
                self._tws_tickers.clear()
                try:
                    if ib.isConnected():
                        ib.disconnect()
                except Exception:
                    pass

            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 1.5)

    async def _pace_tws(self, min_interval_s: float = 0.035) -> None:
        """Keep TWS API requests safely below the 50 req/sec pacing cap (~28 req/s max)."""
        async with self._pace_lock:
            now = time.monotonic()
            wait = min_interval_s - (now - self._last_tws_req_ts)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_tws_req_ts = time.monotonic()

    async def _pace_historical(self, min_interval_s: float = 2.5) -> None:
        """Enforce both per-request spacing and IBKR's 60 req / 10 min HMDS sliding window."""
        window_s = 605.0
        max_in_window = 55
        async with self._hist_pace_lock:
            now = time.monotonic()
            while self._hist_req_times and (now - self._hist_req_times[0]) >= window_s:
                self._hist_req_times.popleft()

            wait = 0.0
            if self._last_hist_req_ts > 0.0:
                wait = max(wait, min_interval_s - (now - self._last_hist_req_ts))
            if len(self._hist_req_times) >= max_in_window:
                wait = max(wait, window_s - (now - self._hist_req_times[0]) + 0.5)

            if wait > 0:
                await asyncio.sleep(wait)

            ts = time.monotonic()
            while self._hist_req_times and (ts - self._hist_req_times[0]) >= window_s:
                self._hist_req_times.popleft()
            self._last_hist_req_ts = ts
            self._hist_req_times.append(ts)

    async def resolve_tws_contract(self, isin: str) -> tuple[ib_async.Contract | None, str | None]:
        """Resolve an ISIN to an IBKR Bond contract using SQLite conId cache first."""
        isin_u = isin.strip().upper()
        state, conid, desc = self.cache.get_conid(isin_u)
        if state == "resolved" and conid is not None:
            return (ib_async.Bond(conId=conid, exchange="SMART"), desc)
        if state == "not_found":
            return (None, None)

        if not self._ib or not self._ib.isConnected():
            return (None, None)

        await self._pace_tws(0.08)
        try:
            details = await self._ib.reqContractDetailsAsync(
                ib_async.Bond(secIdType="ISIN", secId=isin_u)
            )
        except Exception:
            return (None, None)

        if not details:
            self.cache.set_conid(isin_u, None, None, status="not_found")
            return (None, None)

        smart = [d for d in details if d.contract.exchange == "SMART"]
        chosen = smart[0] if smart else details[0]
        contract = chosen.contract
        if not contract.exchange:
            contract.exchange = "SMART"
        ib_desc = chosen.descAppend or chosen.longName or None
        self.cache.set_conid(isin_u, int(contract.conId), ib_desc, exchange=contract.exchange, status="resolved")
        return (contract, ib_desc)

    # ------------------------------------------------------------------
    # Lean Per-Tick Analytics (BID / ASK / LAST only; no MID; memoized)
    # ------------------------------------------------------------------
    def _solve_side_cached(
        self,
        parsed: ParsedBond,
        static: dict[str, Any],
        price: float,
    ) -> dict[str, float] | None:
        today = date.today()
        if today != self._memo_date:
            self._price_memo.clear()
            self._memo_date = today

        settle = static["settle_date"]
        px_key = round(price, 4)
        cache_key = (parsed.isin, settle, px_key)
        cached = self._price_memo.get(cache_key)
        if cached is not None:
            return cached

        guess = self._ytm_guess.get(parsed.isin, 0.10)
        try:
            res = solve_price_fast(
                parsed,
                settle,
                px_key,
                static=static,
                compute_risk=False,
                guess=guess,
            )
            self._ytm_guess[parsed.isin] = res["ytm_street_dec"]
            if len(self._price_memo) > 20000:
                self._price_memo.clear()
            self._price_memo[cache_key] = res
            return res
        except Exception:
            return None

    def _compute_live_snapshot(
        self,
        isin: str,
        bid: float | None,
        ask: float | None,
        last: float | None,
        close_tick: float | None,
        bid_size: str,
        ask_size: str,
        mkt_status: str,
        source: str,
        fallback_description: str | None = None,
        prices_changed: bool = True,
    ) -> dict[str, Any]:
        isin_u = isin.upper()
        now_local = datetime.now().astimezone().strftime("%H:%M:%S")
        existing = self.snapshots.get(isin_u)

        # Fast path: only size or market status changed — skip QuantLib completely!
        if not prices_changed and existing is not None:
            updated = dict(existing)
            updated["bid_size"] = bid_size
            updated["ask_size"] = ask_size
            updated["mkt_status"] = mkt_status
            updated["updated_at"] = now_local
            return updated

        parsed = self.repo.get(isin_u)
        static = self.repo.get_static(isin_u)
        eod = self.cache.get_latest_summary(isin_u)

        # If TWS delivered a previous close tick and we don't have yesterday's bar yet, save it ONCE
        if close_tick is not None and parsed is not None:
            prev_day = (date.today() - timedelta(days=1)).isoformat()
            if eod is None or (eod.get("last_bar_date") or "") < prev_day:
                with QL_LOCK:
                    bar = compute_eod_bar_analytics(
                        parsed,
                        prev_day,
                        close_tick,
                        what_to_show="TWS_CLOSE",
                        source=source,
                    )
                eod = self.cache.upsert_eod_bars(isin_u, [bar])

        description = (
            static["description"]
            if static is not None
            else (fallback_description or isin_u)
        )
        spread_px = (ask - bid) if (bid is not None and ask is not None) else None

        fields: dict[str, Any] = {
            "isin": isin_u,
            "description": description,
            "source": source,
            "mkt_status": mkt_status,
            "updated_at": now_local,
            "bid": round(bid, 4) if bid is not None else None,
            "ask": round(ask, 4) if ask is not None else None,
            "last": round(last, 4) if last is not None else None,
            "close": round(close_tick, 4) if close_tick is not None else (eod["prev_close"] if eod else None),
            "prev_close": eod["prev_close"] if eod else (round(close_tick, 4) if close_tick is not None else None),
            "spread_px": round(spread_px, 4) if spread_px is not None else None,
            "bid_size": bid_size,
            "ask_size": ask_size,
        }

        if eod is not None:
            fields.update(
                {
                    "last_bar_date": eod["last_bar_date"],
                    "prev_close_ytm": eod["prev_close_ytm_street"],
                    "prev_close_ytm_street": eod["prev_close_ytm_street"],
                    "prev_close_ytm_icma": eod["prev_close_ytm_icma"],
                    "close_ytm": eod["prev_close_ytm_street"],
                    "close_ytm_street": eod["prev_close_ytm_street"],
                    "close_ytm_icma": eod["prev_close_ytm_icma"],
                    "high_52w_px": eod["high_52w_px"],
                    "low_52w_px": eod["low_52w_px"],
                    "high_52w_ytm_icma": eod["high_52w_ytm_icma"],
                    "low_52w_ytm_icma": eod["low_52w_ytm_icma"],
                    "prev_close_g_spread": eod.get("prev_close_g_spread"),
                    "prev_close_z_spread": eod.get("prev_close_z_spread"),
                    "high_52w_g_spread": eod.get("high_52w_g_spread"),
                    "low_52w_g_spread": eod.get("low_52w_g_spread"),
                    "spread_zscore_1y": eod.get("spread_zscore_1y"),
                    "ytm_zscore_1y": eod.get("ytm_zscore_1y"),
                    "spread_per_dur": eod.get("spread_per_dur"),
                    "carry_rolldown_12m": eod.get("carry_rolldown_12m"),
                    "bar_count": eod["bar_count"],
                }
            )

        if parsed is None or static is None:
            return fields

        fields.update(
            {
                "issuer": static["issuer_id"],
                "currency": static["currency"],
                "maturity": static["maturity_date"],
                "day_counter": static["day_counter"],
                "settle_date": static["settle_date"],
                "factor": static["principal_factor"],
                "accrued_curr": static["accrued_curr"],
                "accrued_orig": static["accrued_orig"],
                "accrued_days": static["accrued_days"],
                "wal": static["wal_years"],
                "days_to_maturity": static.get("days_to_maturity"),
                "leg_type": static.get("leg_type", parsed.leg_type),
                "is_perpetual": static.get("is_perpetual", parsed.is_perpetual),
                "is_zero_coupon": static.get("is_zero_coupon", parsed.is_zero_coupon),
                "is_fixed_to_floating": static.get("is_fixed_to_floating", parsed.is_fixed_to_floating),
                "flip_date": static.get("flip_date"),
                "is_pik": static.get("is_pik", parsed.is_pik),
                "is_pik_toggle": static.get("is_pik_toggle", parsed.is_pik_toggle),
                "pik_cash_rate_pct": static.get("pik_cash_rate_pct"),
                "pik_rate_pct": static.get("pik_rate_pct"),
                "pik_stepup_bps": static.get("pik_stepup_bps"),
                "final_accreted_factor": static.get("final_accreted_factor"),
                "is_cmt_reset": static.get("is_cmt_reset", parsed.is_cmt_reset),
                "cmt_index_name": static.get("cmt_index_name"),
                "cmt_rate_pct": static.get("cmt_rate_pct"),
                "first_reset_date": static.get("first_reset_date"),
                "reset_spread_bps": static.get("reset_spread_bps"),
                "reset_coupon_pct": static.get("reset_coupon_pct"),
                "reset_coupon_delta_bps": static.get("reset_coupon_delta_bps"),
                "is_inflation_linked": static.get("is_inflation_linked", parsed.is_inflation_linked),
                "cpi_index_name": static.get("cpi_index_name"),
                "base_cpi": static.get("base_cpi"),
                "ref_cpi": static.get("ref_cpi"),
                "index_ratio": static.get("index_ratio"),
                "cpi_source": static.get("cpi_source"),
                "accrued_real": static.get("accrued_real"),
                "nominal_ref_yield_pct": static.get("nominal_ref_yield_pct"),
                "is_convertible": static.get("is_convertible", parsed.is_convertible),
                "underlying_symbol": static.get("underlying_symbol"),
                "underlying_exchange": static.get("underlying_exchange"),
                "underlying_currency": static.get("underlying_currency"),
                "stock_price": static.get("stock_price"),
                "conversion_ratio_per_100": static.get("conversion_ratio_per_100"),
                "conversion_ratio_per_1000": static.get("conversion_ratio_per_1000"),
                "conversion_price": static.get("conversion_price"),
                "parity": static.get("parity"),
                "bond_floor": static.get("bond_floor"),
                "soft_call_date": static.get("soft_call_date"),
                "soft_call_trigger_px": static.get("soft_call_trigger_px"),
                "is_fx_linked": static.get("is_fx_linked", parsed.is_fx_linked),
                "fx_index": static.get("fx_index"),
                "fx_pair": static.get("fx_pair"),
                "settlement_currency": static.get("settlement_currency"),
                "fx_spot": static.get("fx_spot"),
                "fx_source": static.get("fx_source"),
                "is_pass_through": static.get("is_pass_through", parsed.is_pass_through),
                "pass_through_kind": static.get("pass_through_kind"),
                "pool_factor": static.get("pool_factor"),
                "psa_speed": static.get("psa_speed"),
                "cpr_pct": static.get("cpr_pct"),
                "wac_pct": static.get("wac_pct"),
                "wam_months": static.get("wam_months"),
                "delay_days": static.get("delay_days"),
                "index_name": static.get("index_name"),
                "index_rate": static.get("index_rate_pct"),
                "quoted_margin_bps": static.get("quoted_margin_bps"),
                "current_coupon_pct": static.get("current_coupon_pct"),
                "next_reset_date": static.get("next_reset_date"),
                "fixing_source": static.get("fixing_source"),
                "is_callable": static.get("is_callable", False),
                "is_puttable": static.get("is_puttable", False),
                "next_call_date": static.get("next_call_date"),
                "next_call_price": static.get("next_call_price"),
                "next_put_date": static.get("next_put_date"),
                "next_put_price": static.get("next_put_price"),
            }
        )

        # Solve ONLY bid, ask, last (no MID!) using per-price memoization
        solved_sides: dict[str, dict[str, Any]] = {}
        with QL_LOCK:
            for side_name, px in (("bid", bid), ("ask", ask), ("last", last)):
                if px is None:
                    continue
                res = self._solve_side_cached(parsed, static, px)
                if res is not None:
                    solved_sides[side_name] = res
                    fields[f"{side_name}_ytm"] = res["ytm_street_pct"]
                    fields[f"{side_name}_ytm_street"] = res["ytm_street_pct"]
                    fields[f"{side_name}_ytm_icma"] = res["ytm_icma_pct"]
                    fields[f"{side_name}_ytw"] = res["ytw_street_pct"]
                    fields[f"{side_name}_ytw_street"] = res["ytw_street_pct"]
                    fields[f"{side_name}_ytw_icma"] = res["ytw_icma_pct"]
                    if res.get("ytc_icma_pct") is not None:
                        fields[f"{side_name}_ytc_street"] = res["ytc_street_pct"]
                        fields[f"{side_name}_ytc_icma"] = res["ytc_icma_pct"]
                    if res.get("ytp_icma_pct") is not None:
                        fields[f"{side_name}_ytp_street"] = res["ytp_street_pct"]
                        fields[f"{side_name}_ytp_icma"] = res["ytp_icma_pct"]
                    if "dm_bps" in res:
                        fields[f"{side_name}_dm"] = res["dm_bps"]
                    if res.get("current_yield_pct") is not None:
                        fields[f"{side_name}_current_yield"] = res["current_yield_pct"]
                    if res.get("discount_rate_pct") is not None:
                        fields[f"{side_name}_disc_rate"] = res["discount_rate_pct"]
                    if res.get("bey_pct") is not None:
                        fields[f"{side_name}_bey"] = res["bey_pct"]
                    if res.get("g_spread_bps") is not None:
                        fields[f"{side_name}_g_spread"] = res["g_spread_bps"]
                    if res.get("z_spread_bps") is not None:
                        fields[f"{side_name}_z_spread"] = res["z_spread_bps"]
                    if res.get("extension_yield_icma_pct") is not None:
                        fields["extension_yield_icma_pct"] = res["extension_yield_icma_pct"]
                        fields["extension_yield_street_pct"] = res.get("extension_yield_street_pct")
                        if res.get("extension_pickup_bps") is not None:
                            fields["extension_pickup_bps"] = res["extension_pickup_bps"]
                        if res.get("call_economics") is not None:
                            fields["call_economics"] = res["call_economics"]

            # Compute risk metrics ONCE from priority: last -> bid -> ask (fallback: cached EOD)
            ref_px = last if last is not None else (bid if bid is not None else ask)
            if ref_px is not None:
                guess = self._ytm_guess.get(isin_u, 0.10)
                try:
                    risk = solve_price_fast(
                        parsed,
                        static["settle_date"],
                        round(ref_px, 4),
                        static=static,
                        compute_risk=True,
                        guess=guess,
                    )
                    default_w_type = "Perpetuity" if parsed.is_perpetual else "Maturity"
                    default_w_px = None if parsed.is_perpetual else 100.0
                    fields.update(
                        {
                            "dirty_curr": risk["dirty_curr"],
                            "dirty_orig": risk["dirty_orig"],
                            "mac_dur": risk["mac_dur"],
                            "mod_dur": risk["mod_dur"],
                            "mod_dur_worst": risk.get("mod_dur_worst", risk["mod_dur"]),
                            "spread_dur": risk.get("spread_dur", risk["mod_dur"]),
                            "rate_dur": risk.get("rate_dur", risk["mod_dur"]),
                            "convexity": risk["convexity"],
                            "cs01": risk.get("cs01", risk["dv01"]),
                            "dv01": risk["dv01"],
                            "dv01_worst": risk.get("dv01_worst", risk["dv01"]),
                            "workout_type": risk.get("workout_type", default_w_type),
                            "workout_date": risk.get("workout_date", static["maturity_date"]),
                            "workout_price": risk.get("workout_price", default_w_px),
                        }
                    )
                    if "simple_margin_bps" in risk:
                        fields["simple_margin_bps"] = risk["simple_margin_bps"]
                    if risk.get("current_yield_pct") is not None:
                        fields["current_yield_pct"] = risk["current_yield_pct"]
                    if risk.get("discount_rate_pct") is not None:
                        fields["discount_rate_pct"] = risk["discount_rate_pct"]
                    if risk.get("money_market_yield_pct") is not None:
                        fields["money_market_yield_pct"] = risk["money_market_yield_pct"]
                    if risk.get("bey_pct") is not None:
                        fields["bey_pct"] = risk["bey_pct"]
                    if risk.get("index_ratio") is not None:
                        fields["index_ratio"] = risk["index_ratio"]
                        fields["ref_cpi"] = risk.get("ref_cpi")
                        fields["base_cpi"] = risk.get("base_cpi")
                        fields["infl_adj_clean"] = risk.get("infl_adj_clean")
                        fields["infl_adj_accrued"] = risk.get("infl_adj_accrued")
                        fields["infl_adj_dirty"] = risk.get("infl_adj_dirty")
                        fields["real_yield_street_pct"] = risk.get("real_yield_street_pct")
                        fields["real_yield_icma_pct"] = risk.get("real_yield_icma_pct")
                        fields["nominal_ref_yield_pct"] = risk.get("nominal_ref_yield_pct")
                        fields["breakeven_infl_pct"] = risk.get("breakeven_infl_pct")
                    if risk.get("parity") is not None:
                        fields["stock_price"] = risk.get("stock_price")
                        fields["parity"] = risk.get("parity")
                        fields["conv_premium_pct"] = risk.get("conv_premium_pct")
                        fields["bond_floor"] = risk.get("bond_floor")
                        fields["inv_premium_pct"] = risk.get("inv_premium_pct")
                        fields["cb_fair_value"] = risk.get("cb_fair_value")
                        fields["cb_delta"] = risk.get("cb_delta")
                        fields["cb_gamma"] = risk.get("cb_gamma")
                        fields["cb_vega"] = risk.get("cb_vega")
                        fields["cb_implied_vol_pct"] = risk.get("cb_implied_vol_pct")
                        fields["cb_profile"] = risk.get("cb_profile")
                        fields["soft_call_active"] = risk.get("soft_call_active")
                    if risk.get("fx_spot") is not None:
                        fields["fx_pair"] = risk.get("fx_pair")
                        fields["fx_spot"] = risk.get("fx_spot")
                        fields["usd_yield_pct"] = risk.get("usd_yield_pct")
                        fields["fx_breakeven_dep_pct"] = risk.get("fx_breakeven_dep_pct")
                        fields["fx_breakeven_rate"] = risk.get("fx_breakeven_rate")
                        fields["settle_dirty_per_1k_local"] = risk.get("settle_dirty_per_1k_local")
                    if risk.get("pool_factor") is not None:
                        fields["factor"] = risk.get("pool_factor")
                        fields["pool_factor"] = risk.get("pool_factor")
                        fields["wal"] = risk.get("wal_years")
                        fields["psa_speed"] = risk.get("psa_speed")
                        fields["cpr_pct"] = risk.get("cpr_pct")
                        fields["i_spread_bps"] = risk.get("i_spread_bps")
                        fields["prepay_model"] = risk.get("prepay_model")
                    if risk.get("gov_bench_ytm_pct") is not None:
                        fields["gov_bench_ytm_pct"] = risk.get("gov_bench_ytm_pct")
                    if risk.get("t_spread_bps") is not None:
                        fields["t_spread_bps"] = risk.get("t_spread_bps")
                    if risk.get("t_benchmark") is not None:
                        fields["t_benchmark"] = risk.get("t_benchmark")
                    if risk.get("g_spread_worst_bps") is not None:
                        fields["g_spread_worst"] = risk.get("g_spread_worst_bps")
                    if risk.get("z_spread_worst_bps") is not None:
                        fields["z_spread_worst"] = risk.get("z_spread_worst_bps")
                    live_sprd = risk.get("z_spread_bps") if risk.get("z_spread_bps") is not None else risk.get("g_spread_bps")
                    if live_sprd is not None and risk.get("mod_dur") and float(risk["mod_dur"]) > 0.1:
                        fields["spread_per_dur"] = round(float(live_sprd) / float(risk["mod_dur"]), 2)
                except Exception:
                    pass
            elif eod is not None:
                default_w_type = "Perpetuity" if parsed.is_perpetual else "Maturity"
                default_w_px = None if parsed.is_perpetual else 100.0
                fields.update(
                    {
                        "mac_dur": eod["mac_dur"],
                        "mod_dur": eod["mod_dur"],
                        "mod_dur_worst": eod["mod_dur"],
                        "convexity": eod["convexity"],
                        "dv01": eod["dv01"],
                        "dv01_worst": eod["dv01"],
                        "workout_type": default_w_type,
                        "workout_date": static["maturity_date"],
                        "workout_price": default_w_px,
                    }
                )
                if (parsed.is_callable or parsed.is_puttable or parsed.is_perpetual or parsed.is_zero_coupon) and eod.get("prev_close") is not None:
                    eod_opt = self._solve_side_cached(parsed, static, float(eod["prev_close"]))
                    if eod_opt is not None:
                        fields["prev_close_ytw_street"] = eod_opt["ytw_street_pct"]
                        fields["prev_close_ytw_icma"] = eod_opt["ytw_icma_pct"]
                        fields["workout_type"] = eod_opt.get("workout_type", default_w_type)
                        fields["workout_date"] = eod_opt.get("workout_date", static["maturity_date"])
                        fields["workout_price"] = eod_opt.get("workout_price", default_w_px)
                        if eod_opt.get("current_yield_pct") is not None:
                            fields["current_yield_pct"] = eod_opt["current_yield_pct"]
                        if eod_opt.get("discount_rate_pct") is not None:
                            fields["discount_rate_pct"] = eod_opt["discount_rate_pct"]
                        if eod_opt.get("bey_pct") is not None:
                            fields["bey_pct"] = eod_opt["bey_pct"]
                elif eod.get("prev_close_ytm_icma") is not None:
                    fields["prev_close_ytw_street"] = eod["prev_close_ytm_street"]
                    fields["prev_close_ytw_icma"] = eod["prev_close_ytm_icma"]

        if fields.get("bid_ytm_icma") is not None and fields.get("ask_ytm_icma") is not None:
            fields["spread_bps"] = round((fields["bid_ytm_icma"] - fields["ask_ytm_icma"]) * 100.0, 1)

        return fields

    # ------------------------------------------------------------------
    # Ref-Counted TWS Streaming Subscriptions (Auto-Cancel on Remove/Close)
    # ------------------------------------------------------------------
    async def _reconcile_tws_subscriptions(self) -> None:
        async with self._sub_lock:
            desired: set[str] = set()
            for subs in self.clients.values():
                desired.update(subs)
            self.active_isins = desired

            if self.mode != "tws" or not self._ib or not self._ib.isConnected():
                return

            # 1. Immediately cancel any TWS line no longer watched by any client!
            for isin_u in list(self._tws_tickers.keys()):
                if isin_u not in desired:
                    ticker = self._tws_tickers.pop(isin_u)
                    self._tws_price_sig.pop(isin_u, None)
                    self._tws_meta_sig.pop(isin_u, None)
                    try:
                        self._ib.cancelMktData(ticker.contract)
                    except Exception:
                        pass

            # 2. Subscribe new ISINs up to MAX_LIVE_LINES safety ceiling
            for isin_u in sorted(desired):
                if isin_u in self._tws_tickers:
                    continue
                if len(self._tws_tickers) + len(self._tws_equity_tickers) >= self.max_live_lines:
                    break
                await self._subscribe_tws_isin_locked(isin_u)

            # 3. Ref-counted underlying equity subscriptions for subscribed convertible bonds
            desired_equities: dict[str, tuple[str, str]] = {}
            for isin_u in desired:
                parsed = self.repo.get(isin_u)
                if parsed is not None and parsed.is_convertible and parsed.convertible is not None:
                    sym = parsed.convertible.underlying_symbol
                    desired_equities[sym] = (parsed.convertible.underlying_exchange, parsed.convertible.underlying_currency)

            for sym in list(self._tws_equity_tickers.keys()):
                if sym not in desired_equities:
                    eq_t = self._tws_equity_tickers.pop(sym)
                    self._tws_equity_px.pop(sym, None)
                    try:
                        self._ib.cancelMktData(eq_t.contract)
                    except Exception:
                        pass

            for sym, (exch, ccy) in sorted(desired_equities.items()):
                if sym in self._tws_equity_tickers:
                    continue
                if len(self._tws_tickers) + len(self._tws_equity_tickers) >= self.max_live_lines:
                    break
                await self._subscribe_tws_equity_locked(sym, exch, ccy)

    async def _subscribe_tws_equity_locked(self, symbol: str, exchange: str, currency: str) -> None:
        if not self._ib or not self._ib.isConnected() or symbol in self._tws_equity_tickers:
            return
        try:
            contract = ib_async.Stock(symbol=symbol, exchange="SMART", currency=currency or "USD")
            await self._pace_tws(0.04)
            qualified = await self._ib.qualifyContractsAsync(contract)
            if not qualified:
                return
            await self._pace_tws(0.04)
            ticker = self._ib.reqMktData(qualified[0], genericTickList="", snapshot=False)
            self._tws_equity_tickers[symbol] = ticker

            def _on_eq_update(t: ib_async.Ticker, target_sym: str = symbol) -> None:
                last = _clean_num(t.last)
                bid = _clean_num(t.bid)
                ask = _clean_num(t.ask)
                close_p = _clean_num(t.close)
                spot = last if last is not None else (
                    round((bid + ask) / 2.0, 4) if (bid is not None and ask is not None) else (bid or ask or close_p)
                )
                if spot is None or spot <= 0:
                    return
                prev_spot = self._tws_equity_px.get(target_sym)
                if prev_spot is not None and abs(spot - prev_spot) < 1e-4:
                    return
                self._tws_equity_px[target_sym] = spot
                get_default_fixing_store().upsert_equity_quote(target_sym, spot, source="ibkr_tws")
                self._refresh_convertibles_for_symbol(target_sym)

            ticker.updateEvent += _on_eq_update
        except Exception as exc:
            print(f"[StreamHub] Failed subscribing equity {symbol} on TWS: {exc}")

    def _refresh_convertibles_for_symbol(self, symbol: str) -> None:
        """Re-evaluate active convertible snapshots whenever their underlying equity spot moves."""
        sym_u = symbol.strip().upper()
        for isin_u in list(self.active_isins):
            parsed = self.repo.get(isin_u)
            if parsed is None or not parsed.is_convertible or parsed.convertible is None:
                continue
            if parsed.convertible.underlying_symbol != sym_u:
                continue
            # Evict stale price memo entries for this ISIN so TF Greeks & Parity recompute with new spot
            for k in [mk for mk in list(self._price_memo.keys()) if mk[0] == isin_u]:
                self._price_memo.pop(k, None)
            prev_snap = self.snapshots.get(isin_u)
            if prev_snap is None:
                continue
            fields = self._compute_live_snapshot(
                isin=isin_u,
                bid=prev_snap.get("bid"),
                ask=prev_snap.get("ask"),
                last=prev_snap.get("last"),
                close_tick=prev_snap.get("prev_close"),
                bid_size=str(prev_snap.get("bid_size") or "-"),
                ask_size=str(prev_snap.get("ask_size") or "-"),
                mkt_status=str(prev_snap.get("mkt_status") or "Live"),
                source=str(prev_snap.get("source") or "ibkr_tws"),
                prices_changed=True,
            )
            self.snapshots[isin_u] = fields
            self._dirty_isins.add(isin_u)

    async def _subscribe_tws_isin_locked(self, isin_u: str) -> None:
        if not self._ib or not self._ib.isConnected() or isin_u in self._tws_tickers:
            return
        try:
            contract, ib_desc = await self.resolve_tws_contract(isin_u)
            if contract is None:
                return

            await self._pace_tws(0.035)
            ticker = self._ib.reqMktData(contract, genericTickList="", snapshot=False)
            self._tws_tickers[isin_u] = ticker

            def _on_update(
                t: ib_async.Ticker,
                target_isin: str = isin_u,
                fallback_desc: str | None = ib_desc,
            ) -> None:
                bid = _clean_num(t.bid)
                ask = _clean_num(t.ask)
                last = _clean_num(t.last)
                close_tick = _clean_num(t.close)
                bsz = _clean_size(t.bidSize)
                asz = _clean_size(t.askSize)
                mt = t.marketDataType or self._mkt_data_type

                if not any(v is not None for v in (bid, ask, last, close_tick)):
                    return

                p_sig = (bid, ask, last, close_tick)
                m_sig = (bsz, asz, mt)
                prices_changed = self._tws_price_sig.get(target_isin) != p_sig
                meta_changed = self._tws_meta_sig.get(target_isin) != m_sig
                if not prices_changed and not meta_changed:
                    return

                self._tws_price_sig[target_isin] = p_sig
                self._tws_meta_sig[target_isin] = m_sig
                fields = self._compute_live_snapshot(
                    isin=target_isin,
                    bid=bid,
                    ask=ask,
                    last=last,
                    close_tick=close_tick,
                    bid_size=bsz,
                    ask_size=asz,
                    mkt_status=MKT_DATA_LABELS.get(mt, str(mt)),
                    source="ibkr_tws",
                    fallback_description=fallback_desc,
                    prices_changed=prices_changed,
                )
                self.snapshots[target_isin] = fields
                self._dirty_isins.add(target_isin)

            ticker.updateEvent += _on_update
        except Exception as exc:
            print(f"[StreamHub] Failed subscribing {isin_u} on TWS: {exc}")

    async def _flush_dirty_loop(self) -> None:
        """Coalesce tick bursts and flush dirty snapshots to WebSocket clients every 150 ms."""
        while True:
            await asyncio.sleep(0.15)
            if not self._dirty_isins:
                continue
            batch = list(self._dirty_isins)
            self._dirty_isins.clear()
            for isin in batch:
                fields = self.snapshots.get(isin)
                if fields is not None:
                    await self._broadcast_update(isin, fields)

    # ------------------------------------------------------------------
    # Mock Feed Simulator (Offline Development & Testing)
    # ------------------------------------------------------------------
    def _mock_base_price(self, isin: str) -> float:
        fixed = {
            "XS2385150334": 66.85,
            "XS2385150847": 54.90,
            "US040114HV54": 59.50,
            "US040114HS26": 71.20,
        }
        if isin in fixed:
            return fixed[isin]
        parsed = self.repo.get(isin)
        rng = random.Random(isin)
        if parsed is not None and parsed.leg_type == "Floating":
            return round(rng.uniform(99.35, 100.35), 3)
        if parsed is not None and parsed.is_zero_coupon and parsed.maturity_date is not None:
            days = max((parsed.maturity_date - date.today()).days, 1)
            if days <= 365:
                return round(100.0 * (1.0 - rng.uniform(0.036, 0.045) * (days / 360.0)), 4)
            yrs = days / 365.25
            r_z = rng.uniform(0.025, 0.048)
            return round(100.0 / ((1.0 + r_z) ** yrs), 3)
        if parsed is not None and parsed.is_perpetual:
            return round(rng.uniform(96.5, 104.0), 3)
        if parsed is not None and parsed.is_convertible and parsed.convertible is not None:
            eq = get_default_fixing_store().get_equity_quote(parsed.convertible.underlying_symbol)
            parity = parsed.convertible.conversion_ratio_per_100 * float(eq["price"])
            return round(max(parity * 1.15, 96.5), 2)
        return round(rng.uniform(76.0, 104.5), 2)

    async def refresh_ibkr_forward_curves(
        self,
        indices: list[str] | None = None,
        max_quarters: int = 8,
    ) -> dict[str, Any]:
        """Pull front quarterly rate futures strips from TWS to build forward curves.

        Maps:
          - USD-SOFR       -> CME 3M SOFR Futures (SR3)
          - EUR-EURIBOR-3M -> ICE/Eurex 3M EURIBOR Futures (FEU on EUREX, fallback ER on ICEEU)
        """
        store = get_default_fixing_store()
        targets = [i.upper() for i in (indices or ["USD-SOFR", "EUR-EURIBOR-3M"])]
        if self.mode != "tws" or self._ib is None or not self._ib.isConnected():
            return {
                "status": "tws_not_connected",
                "mode": self.mode,
                "curves": {idx: store.get_forward_curve(idx) for idx in targets},
            }

        # IMM quarterly months (Mar/Jun/Sep/Dec)
        today = date.today()
        imm_months: list[str] = []
        y, m = today.year, today.month
        while len(imm_months) < max_quarters:
            if m in (3, 6, 9, 12) and (y > today.year or m > today.month):
                imm_months.append(f"{y}{m:02d}")
            m += 1
            if m > 12:
                m = 1
                y += 1

        spec_map = {
            "USD-SOFR": [("SR3", "CME", "USD")],
            "EUR-EURIBOR-3M": [("FEU", "EUREX", "EUR"), ("ER", "ICEEU", "EUR")],
        }
        report: dict[str, Any] = {}
        for idx in targets:
            candidates = spec_map.get(idx, [])
            points: list[dict[str, Any]] = []
            for sym, exch, ccy in candidates:
                for ym in imm_months:
                    try:
                        await self._pace_tws(0.08)
                        c = ib_async.Future(symbol=sym, lastTradeDateOrContractMonth=ym, exchange=exch, currency=ccy)
                        cds = await self._ib.reqContractDetailsAsync(c)
                        if not cds:
                            continue
                        qc = cds[0].contract
                        await self._pace_tws(0.08)
                        ticker = self._ib.reqMktData(qc, "", True, False)
                        for _ in range(15):
                            await asyncio.sleep(0.15)
                            px = _clean_num(ticker.last) or _clean_num(ticker.close) or (
                                (_clean_num(ticker.bid) + _clean_num(ticker.ask)) / 2.0
                                if (_clean_num(ticker.bid) and _clean_num(ticker.ask))
                                else None
                            )
                            if px is not None and 70.0 < px < 105.0:
                                implied_rate = max(-0.05, (100.0 - px) / 100.0)
                                exp = qc.lastTradeDateOrContractMonth[:8]
                                pillar = f"{exp[:4]}-{exp[4:6]}-{exp[6:8]}" if len(exp) == 8 else f"{ym[:4]}-{ym[4:6]}-15"
                                points.append(
                                    {
                                        "pillar_date": pillar,
                                        "rate": round(implied_rate, 6),
                                        "contract_sym": qc.localSymbol or f"{sym}_{ym}",
                                    }
                                )
                                break
                    except Exception:
                        continue
                if points:
                    break
            stored = store.replace_forward_curve(idx, points, source="ibkr_tws_futures") if points else 0
            report[idx] = {
                "status": "ok" if stored > 0 else "no_futures_quotes",
                "stored": stored,
                "points": store.get_forward_curve(idx),
            }
        return {"status": "done", "curves": report}

    async def _run_mock_loop(self) -> None:
        while True:
            for isin in list(self.active_isins):
                base = self._mock_base_price(isin)
                jitter = random.uniform(-0.18, 0.18)
                bid = round(base - 0.35 + jitter, 3)
                ask = round(max(bid + 0.25, base + 0.35 + random.uniform(-0.18, 0.18)), 3)
                last = round((bid + ask) / 2.0 + random.uniform(-0.08, 0.08), 3)
                close_px = round(base - 0.12, 3)
                fields = self._compute_live_snapshot(
                    isin=isin,
                    bid=bid,
                    ask=ask,
                    last=last,
                    close_tick=close_px,
                    bid_size="400",
                    ask_size="5000",
                    mkt_status="Mock",
                    source="mock",
                    prices_changed=True,
                )
                self.snapshots[isin] = fields
                self._dirty_isins.add(isin)
            await asyncio.sleep(1.5)

    # ------------------------------------------------------------------
    # Fast Paced EOD Snapshot Sweeper (1,000+ Bonds Without Holding Lines)
    # ------------------------------------------------------------------
    def start_eod_sweep(self, req: EodSweepRequest) -> dict[str, Any]:
        if self._eod_task and not self._eod_task.done():
            raise RuntimeError(f"Another EOD job ({self.eod_job.get('kind')}) is already running.")
        self._eod_task = asyncio.create_task(self._run_eod_sweep(req))
        return self.eod_job

    async def _run_eod_sweep(self, req: EodSweepRequest) -> None:
        today_iso = date.today().isoformat()
        existing_eod = self.cache.get_all_latest_summaries()

        if req.isins:
            candidates = [i.strip().upper() for i in req.isins if self.repo.get(i.strip().upper())]
        else:
            candidates = [
                isin
                for isin, st in sorted(self.repo.static_by_isin.items())
                if st["principal_factor"] > 0
            ]

        if not req.force:
            todo = [
                i
                for i in candidates
                if not (existing_eod.get(i) and existing_eod[i].get("last_bar_date") == today_iso)
            ]
        else:
            todo = candidates

        self.eod_job = {
            "kind": "eod_sweep",
            "running": True,
            "total": len(todo),
            "processed": 0,
            "succeeded": 0,
            "skipped": len(candidates) - len(todo),
            "not_found": 0,
            "errors": 0,
            "current_isin": None,
            "started_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "finished_at": None,
            "message": f"Sweeping {len(todo)} bonds (batch={req.batch_size})...",
        }

        try:
            if self.mode == "mock":
                await asyncio.to_thread(self._run_mock_eod_sweep_sync, todo, today_iso)
                self.eod_job["message"] = f"Mock EOD sweep complete ({self.eod_job['succeeded']} priced)."
                return

            if not self._ib or not self._ib.isConnected():
                self.eod_job["message"] = "Error: TWS is not connected."
                self.eod_job["errors"] = len(todo)
                return

            # Respect free TWS line headroom: leave lines for active live watchlist
            free_lines = max(5, 90 - len(self._tws_tickers))
            batch_sz = min(req.batch_size, free_lines)
            prev_day = (date.today() - timedelta(days=1)).isoformat()

            for start_idx in range(0, len(todo), batch_sz):
                chunk = todo[start_idx : start_idx + batch_sz]
                active_snaps: list[tuple[str, ib_async.Ticker]] = []

                for isin_u in chunk:
                    self.eod_job["current_isin"] = isin_u
                    contract, _ = await self.resolve_tws_contract(isin_u)
                    if contract is None:
                        self.eod_job["processed"] += 1
                        self.eod_job["not_found"] += 1
                        continue
                    await self._pace_tws(0.04)
                    try:
                        t = self._ib.reqMktData(contract, genericTickList="", snapshot=True)
                        active_snaps.append((isin_u, t))
                    except Exception:
                        self.eod_job["processed"] += 1
                        self.eod_job["errors"] += 1

                # Wait up to 4.0s for snapshot ticks in this batch to settle
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline and active_snaps:
                    all_ready = all(
                        any(_clean_num(getattr(t, attr, None)) is not None for attr in ("close", "last", "bid", "ask"))
                        for _, t in active_snaps
                    )
                    if all_ready:
                        break
                    await asyncio.sleep(0.20)

                # Extract prices, cancel any lingering snapshot tickers, compute EOD analytics off-loop
                price_payloads: list[tuple[str, float, float | None, float | None, float | None, str]] = []
                for isin_u, t in active_snaps:
                    try:
                        self._ib.cancelMktData(t.contract)
                    except Exception:
                        pass
                    close_px = _clean_num(t.close)
                    last_px = _clean_num(t.last)
                    bid_px = _clean_num(t.bid)
                    ask_px = _clean_num(t.ask)
                    open_px = _clean_num(t.open)
                    high_px = _clean_num(t.high)
                    low_px = _clean_num(t.low)

                    chosen_px = close_px or last_px or bid_px or ask_px
                    src_tag = (
                        "TWS_CLOSE" if close_px
                        else ("TWS_LAST" if last_px else ("TWS_BID" if bid_px else "TWS_ASK"))
                    )
                    if chosen_px is not None:
                        if close_px is not None:
                            # TWS `close` is the prior session's close; do not mix today's intraday O/H/L onto prev_day
                            price_payloads.append((isin_u, chosen_px, None, None, None, f"{prev_day}|{src_tag}"))
                        else:
                            price_payloads.append((isin_u, chosen_px, open_px, high_px, low_px, f"{today_iso}|{src_tag}"))
                    else:
                        self.eod_job["processed"] += 1
                        self.eod_job["not_found"] += 1

                if price_payloads:
                    ok_cnt, err_cnt = await asyncio.to_thread(self._persist_sweep_batch_sync, price_payloads)
                    self.eod_job["processed"] += len(price_payloads)
                    self.eod_job["succeeded"] += ok_cnt
                    self.eod_job["errors"] += err_cnt

            self.eod_job["message"] = (
                f"EOD sweep finished: {self.eod_job['succeeded']} priced, "
                f"{self.eod_job['not_found']} unavailable, {self.eod_job['errors']} errors."
            )
        except asyncio.CancelledError:
            self.eod_job["message"] = "EOD sweep cancelled by user."
            raise
        finally:
            self.eod_job["running"] = False
            self.eod_job["current_isin"] = None
            self.eod_job["finished_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    def _persist_sweep_batch_sync(
        self,
        payloads: list[tuple[str, float, float | None, float | None, float | None, str]],
    ) -> tuple[int, int]:
        ok_cnt = 0
        err_cnt = 0
        with QL_LOCK:
            for isin_u, px, open_px, high_px, low_px, meta_str in payloads:
                parsed = self.repo.get(isin_u)
                if parsed is None:
                    err_cnt += 1
                    continue
                bar_d, src_tag = meta_str.split("|", 1)
                bar = compute_eod_bar_analytics(
                    parsed,
                    bar_date=bar_d,
                    close_px=px,
                    open_px=open_px,
                    high_px=high_px,
                    low_px=low_px,
                    what_to_show=src_tag,
                    source="ibkr_tws",
                )
                self.cache.upsert_eod_bars(isin_u, [bar])
                ok_cnt += 1
        return ok_cnt, err_cnt

    def _run_mock_eod_sweep_sync(self, isins: list[str], today_iso: str) -> None:
        with QL_LOCK:
            for isin_u in isins:
                parsed = self.repo.get(isin_u)
                if parsed is None:
                    self.eod_job["processed"] += 1
                    continue
                base = self._mock_base_price(isin_u)
                bar = compute_eod_bar_analytics(
                    parsed,
                    bar_date=today_iso,
                    close_px=base,
                    open_px=round(base - 0.15, 4),
                    high_px=round(base + 0.30, 4),
                    low_px=round(base - 0.35, 4),
                    what_to_show="MOCK_CLOSE",
                    source="mock",
                )
                self.cache.upsert_eod_bars(isin_u, [bar])
                self.eod_job["processed"] += 1
                self.eod_job["succeeded"] += 1

    # ------------------------------------------------------------------
    # 1Y Daily History Fetch & Background Paced Backfill (for 52W & Charts)
    # ------------------------------------------------------------------
    async def _push_eod_refresh(self, isin_u: str) -> None:
        """Push updated EOD/52W summary to subscribed WebSocket clients right after caching bars."""
        eod = self.cache.get_latest_summary(isin_u)
        if eod is None:
            return
        eod_fields = {
            "last_bar_date": eod["last_bar_date"],
            "prev_close": eod["prev_close"],
            "prev_close_ytm": eod["prev_close_ytm_street"],
            "prev_close_ytm_street": eod["prev_close_ytm_street"],
            "prev_close_ytm_icma": eod["prev_close_ytm_icma"],
            "close_ytm": eod["prev_close_ytm_street"],
            "close_ytm_street": eod["prev_close_ytm_street"],
            "close_ytm_icma": eod["prev_close_ytm_icma"],
            "high_52w_px": eod["high_52w_px"],
            "low_52w_px": eod["low_52w_px"],
            "high_52w_ytm_icma": eod["high_52w_ytm_icma"],
            "low_52w_ytm_icma": eod["low_52w_ytm_icma"],
            "prev_close_g_spread": eod.get("prev_close_g_spread"),
            "prev_close_z_spread": eod.get("prev_close_z_spread"),
            "high_52w_g_spread": eod.get("high_52w_g_spread"),
            "low_52w_g_spread": eod.get("low_52w_g_spread"),
            "spread_zscore_1y": eod.get("spread_zscore_1y"),
            "ytm_zscore_1y": eod.get("ytm_zscore_1y"),
            "spread_per_dur": eod.get("spread_per_dur"),
            "carry_rolldown_12m": eod.get("carry_rolldown_12m"),
            "bar_count": eod["bar_count"],
        }
        if isin_u in self.snapshots:
            updated = dict(self.snapshots[isin_u])
            updated.update(eod_fields)
            self.snapshots[isin_u] = updated
            await self._broadcast_update(isin_u, updated)
        elif isin_u in self.active_isins:
            st = self.repo.get_static(isin_u)
            if st is not None:
                initial = self._compute_live_snapshot(
                    isin=isin_u,
                    bid=None,
                    ask=None,
                    last=None,
                    close_tick=eod["prev_close"],
                    bid_size="-",
                    ask_size="-",
                    mkt_status="EOD Cache",
                    source=eod.get("source") or "sqlite",
                    prices_changed=True,
                )
                self.snapshots[isin_u] = initial
                await self._broadcast_update(isin_u, initial)

    async def fetch_and_cache_history(
        self,
        isin: str,
        duration: str = "1 Y",
        what_to_show: str = "AUTO",
        pace_seconds: float = 2.5,
    ) -> list[dict[str, Any]]:
        """Fetch daily bars for one bond (1 call = up to 1Y of data!), solve YTM/ModDur, save to SQLite."""
        isin_u = isin.upper()
        parsed = self.repo.get(isin_u)
        if parsed is None:
            raise RuntimeError(f"Bond {isin_u} not found in XML repository.")

        if self.mode == "mock":
            bars = await asyncio.to_thread(self._generate_mock_1y_history_sync, parsed)
            self.cache.upsert_eod_bars(isin_u, bars)
            await self._push_eod_refresh(isin_u)
            return self.cache.get_history(isin_u, days=400)

        if not self._ib or not self._ib.isConnected():
            raise RuntimeError("TWS is not connected; cannot fetch historical series.")

        contract, _ = await self.resolve_tws_contract(isin_u)
        if contract is None:
            raise RuntimeError(f"TWS found no bond contract for ISIN {isin_u}.")

        modes = ["MIDPOINT", "BID"] if what_to_show == "AUTO" else [what_to_show]
        raw_bars = []
        used_mode = modes[0]
        last_err_detail: str | None = None
        for mode_name in modes:
            await self._pace_historical(pace_seconds)
            req_start = time.monotonic()
            try:
                raw_bars = await self._ib.reqHistoricalDataAsync(
                    contract,
                    endDateTime="",
                    durationStr=duration,
                    barSizeSetting="1 day",
                    whatToShow=mode_name,
                    useRTH=False,
                    formatDate=1,
                )
            except Exception as exc:
                raw_bars = []
                last_err_detail = f"{mode_name}: {exc}"
            if raw_bars:
                used_mode = mode_name
                break
            if self._last_tws_error and self._last_tws_error[0] >= req_start:
                _, err_code, err_msg = self._last_tws_error
                last_err_detail = f"{mode_name}: TWS {err_code} - {err_msg}"

        if not raw_bars:
            suffix = f" ({last_err_detail})" if last_err_detail else ""
            raise RuntimeError(f"TWS returned no historical bars for {isin_u} (tried {', '.join(modes)}){suffix}.")

        parsed_rows = [
            (
                b.date.isoformat()[:10] if hasattr(b.date, "isoformat") else str(b.date)[:10],
                _clean_num(b.open),
                _clean_num(b.high),
                _clean_num(b.low),
                _clean_num(b.close),
            )
            for b in raw_bars
            if _clean_num(b.close) is not None
        ]
        computed = await asyncio.to_thread(
            self._solve_history_series_sync, parsed, parsed_rows, used_mode, "ibkr_tws"
        )
        self.cache.upsert_eod_bars(isin_u, computed)
        await self._push_eod_refresh(isin_u)
        return self.cache.get_history(isin_u, days=400)

    def _solve_history_series_sync(
        self,
        parsed: ParsedBond,
        raw_rows: list[tuple[str, float | None, float | None, float | None, float | None]],
        what_to_show: str,
        source: str,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        guess = 0.10
        with QL_LOCK:
            for bar_d, o_px, h_px, l_px, c_px in raw_rows:
                if c_px is None:
                    continue
                row = compute_eod_bar_analytics(
                    parsed,
                    bar_date=bar_d,
                    close_px=c_px,
                    open_px=o_px,
                    high_px=h_px,
                    low_px=l_px,
                    what_to_show=what_to_show,
                    source=source,
                    guess=guess,
                )
                if "_ytm_dec" in row:
                    guess = float(row.pop("_ytm_dec"))
                out.append(row)
        return out

    def _generate_mock_1y_history_sync(self, parsed: ParsedBond) -> list[dict[str, Any]]:
        rng = random.Random(f"hist:{parsed.isin}")
        px = self._mock_base_price(parsed.isin) * rng.uniform(0.92, 1.06)
        target_end = self._mock_base_price(parsed.isin)
        today = date.today()
        days_list: list[date] = []
        cur = today - timedelta(days=365)
        while cur <= today:
            if cur.weekday() < 5:
                days_list.append(cur)
            cur += timedelta(days=1)

        raw_rows: list[tuple[str, float | None, float | None, float | None, float | None]] = []
        n = max(1, len(days_list))
        for idx, d in enumerate(days_list):
            drift = (target_end - px) / max(1, (n - idx))
            step = drift + rng.uniform(-0.45, 0.45)
            o_px = round(max(10.0, px), 4)
            c_px = round(max(10.0, px + step), 4)
            h_px = round(max(o_px, c_px) + rng.uniform(0.05, 0.35), 4)
            l_px = round(max(5.0, min(o_px, c_px) - rng.uniform(0.05, 0.35)), 4)
            raw_rows.append((d.isoformat(), o_px, h_px, l_px, c_px))
            px = c_px
        return self._solve_history_series_sync(parsed, raw_rows, "MOCK_1Y", "mock")

    def start_history_backfill(self, req: BackfillRequest) -> dict[str, Any]:
        if self._eod_task and not self._eod_task.done():
            raise RuntimeError(f"Another EOD job ({self.eod_job.get('kind')}) is already running.")
        self._eod_task = asyncio.create_task(self._run_history_backfill(req))
        return self.eod_job

    async def _run_history_backfill(self, req: BackfillRequest) -> None:
        existing_eod = self.cache.get_all_latest_summaries()
        if req.isins:
            candidates = [i.strip().upper() for i in req.isins if self.repo.get(i.strip().upper())]
        else:
            candidates = [
                isin
                for isin, st in sorted(self.repo.static_by_isin.items())
                if st["principal_factor"] > 0
            ]

        todo = [
            i
            for i in candidates
            if (existing_eod.get(i) or {}).get("bar_count", 0) < req.min_bars_threshold
        ]
        self.eod_job = {
            "kind": "history_backfill",
            "running": True,
            "total": len(todo),
            "processed": 0,
            "succeeded": 0,
            "skipped": len(candidates) - len(todo),
            "not_found": 0,
            "errors": 0,
            "current_isin": None,
            "last_error": None,
            "recent_errors": [],
            "started_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "finished_at": None,
            "message": f"Backfilling {req.duration} daily bars for {len(todo)} bonds (pace={req.pace_seconds}s)...",
        }
        try:
            for isin_u in todo:
                self.eod_job["current_isin"] = isin_u
                try:
                    await self.fetch_and_cache_history(
                        isin_u,
                        duration=req.duration,
                        what_to_show=req.what_to_show,
                        pace_seconds=req.pace_seconds,
                    )
                    self.eod_job["succeeded"] += 1
                except Exception as exc:
                    err_text = str(exc)
                    self.eod_job["last_error"] = err_text
                    recent = self.eod_job["recent_errors"]
                    recent.append({"isin": isin_u, "error": err_text})
                    if len(recent) > 10:
                        del recent[:-10]
                    if "no bond contract" in err_text.lower():
                        self.eod_job["not_found"] += 1
                    else:
                        self.eod_job["errors"] += 1
                finally:
                    self.eod_job["processed"] += 1
            self.eod_job["message"] = (
                f"1Y backfill finished: {self.eod_job['succeeded']} backfilled, "
                f"{self.eod_job['skipped']} skipped, {self.eod_job['not_found']} not found, "
                f"{self.eod_job['errors']} errors."
            )
        except asyncio.CancelledError:
            self.eod_job["message"] = "1Y backfill cancelled by user."
            raise
        finally:
            self.eod_job["running"] = False
            self.eod_job["current_isin"] = None
            self.eod_job["finished_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    def cancel_eod_job(self) -> dict[str, Any]:
        if self._eod_task and not self._eod_task.done():
            self._eod_task.cancel()
            self.eod_job["message"] = "Cancelling..."
        return self.eod_job

    # ------------------------------------------------------------------
    # Historical Single-Date Lookup (Preserved for =BOND_HIST())
    # ------------------------------------------------------------------
    async def fetch_historical_price(
        self,
        isin: str,
        target_date_iso: str,
        what_to_show: str = "AUTO",
    ) -> dict[str, Any]:
        """Fetch historical daily close bar on or before target_date_iso (SQLite cache first!)."""
        isin_u = isin.upper()
        # Check SQLite first so repeated =BOND_HIST() queries are instant & free!
        cached_bars = self.cache.get_history(isin_u, days=3650)
        on_or_before = [b for b in cached_bars if b["bar_date"] <= target_date_iso]
        if on_or_before and (what_to_show == "AUTO" or on_or_before[-1].get("what_to_show") == what_to_show):
            # Use cached bar if within 5 calendar days of target date
            last_d = date.fromisoformat(on_or_before[-1]["bar_date"])
            req_d = date.fromisoformat(target_date_iso)
            if (req_d - last_d).days <= 5:
                b = on_or_before[-1]
                return {
                    "bar_date": b["bar_date"],
                    "open": b["open"] or b["close"],
                    "high": b["high"] or b["close"],
                    "low": b["low"] or b["close"],
                    "close": b["close"],
                    "what_to_show": b.get("what_to_show") or "CACHE",
                    "source": f"{b.get('source', 'sqlite')}_cache",
                }

        if self.mode == "mock":
            px = self._mock_base_price(isin_u)
            return {
                "bar_date": target_date_iso,
                "open": round(px - 0.15, 4),
                "high": round(px + 0.25, 4),
                "low": round(px - 0.30, 4),
                "close": px,
                "what_to_show": "MOCK",
                "source": "mock",
            }

        if not self._ib or not self._ib.isConnected():
            raise RuntimeError("TWS is not connected; cannot fetch historical prices.")

        contract, _ = await self.resolve_tws_contract(isin_u)
        if contract is None:
            raise RuntimeError(f"TWS found no bond contract for ISIN {isin_u}.")

        end_dt = target_date_iso.replace("-", "") + "-23:59:59"
        modes_to_try = ["MIDPOINT", "BID", "ASK", "TRADES"] if what_to_show == "AUTO" else [what_to_show]

        for mode_name in modes_to_try:
            await self._pace_historical(2.0)
            try:
                bars = await self._ib.reqHistoricalDataAsync(
                    contract,
                    endDateTime=end_dt,
                    durationStr="10 D",
                    barSizeSetting="1 day",
                    whatToShow=mode_name,
                    useRTH=False,
                    formatDate=1,
                )
            except Exception:
                bars = []
            if bars:
                bar = bars[-1]
                b_date = bar.date.isoformat() if hasattr(bar.date, "isoformat") else str(bar.date)
                return {
                    "bar_date": b_date[:10],
                    "open": round(float(bar.open), 4),
                    "high": round(float(bar.high), 4),
                    "low": round(float(bar.low), 4),
                    "close": round(float(bar.close), 4),
                    "what_to_show": mode_name,
                    "source": "ibkr_tws",
                }

        raise RuntimeError(
            f"TWS returned no historical bars for {isin_u} on/before {target_date_iso} "
            f"(tried {', '.join(modes_to_try)})."
        )

    # ------------------------------------------------------------------
    # WebSocket Client Registry & Fan-Out
    # ------------------------------------------------------------------
    async def register(self, ws: WebSocket) -> None:
        await ws.accept()
        self.clients[ws] = set()
        await ws.send_json(
            {
                "type": "status",
                "feed_status": self.feed_status,
                "mode": self.mode,
                "tws_lines_used": len(self._tws_tickers),
                "tws_lines_cap": self.max_live_lines,
            }
        )

    async def unregister(self, ws: WebSocket) -> None:
        self.clients.pop(ws, None)
        await self._reconcile_tws_subscriptions()

    async def subscribe(self, ws: WebSocket, isins: list[str]) -> None:
        clean_isins = [i.strip().upper() for i in isins if i and i.strip()]
        self.clients[ws] = set(clean_isins)
        for isin in clean_isins:
            if self.repo.get(isin) is None and xml_service.is_configured:
                await asyncio.to_thread(_resolve_bond_sync, isin, allow_remote=True)
            if isin in self.snapshots:
                await ws.send_json({"type": "analytics_update", "isin": isin, "fields": self.snapshots[isin]})
            else:
                # Immediately push cached EOD/52W summary if present so UI populates instantly!
                eod = self.cache.get_latest_summary(isin)
                st = self.repo.get_static(isin)
                if eod is not None and st is not None:
                    initial = self._compute_live_snapshot(
                        isin=isin,
                        bid=None,
                        ask=None,
                        last=None,
                        close_tick=eod["prev_close"],
                        bid_size="-",
                        ask_size="-",
                        mkt_status="EOD Cache",
                        source=eod.get("source") or "sqlite",
                        prices_changed=True,
                    )
                    await ws.send_json({"type": "analytics_update", "isin": isin, "fields": initial})
        await self._reconcile_tws_subscriptions()

    async def _broadcast_update(self, isin: str, fields: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        payload = {"type": "analytics_update", "isin": isin, "fields": fields}
        for ws, subs in list(self.clients.items()):
            if isin in subs:
                try:
                    await ws.send_json(payload)
                except Exception:
                    dead.append(ws)
        for ws in dead:
            await self.unregister(ws)

    async def _broadcast_status(self) -> None:
        dead: list[WebSocket] = []
        payload = {
            "type": "status",
            "feed_status": self.feed_status,
            "mode": self.mode,
            "tws_lines_used": len(self._tws_tickers),
            "tws_lines_cap": self.max_live_lines,
        }
        for ws in list(self.clients.keys()):
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            await self.unregister(ws)


# ---------------------------------------------------------------------------
# FastAPI App Initialization
# ---------------------------------------------------------------------------
FEED_MODE = os.getenv("FEED_MODE", "tws").strip().lower()
cache = MarketCache(DB_PATH, mappings_yaml=MAPPINGS_PATH)
repo = BondRepository(cache)
hub = StreamHub(repo, cache, mode=FEED_MODE)
xml_service = XmlServiceClient()
_REMOTE_FETCH_LOCKS: dict[str, threading.Lock] = {}
_REMOTE_FETCH_LOCKS_GUARD = threading.Lock()


def _get_remote_fetch_lock(isin_u: str) -> threading.Lock:
    with _REMOTE_FETCH_LOCKS_GUARD:
        lock = _REMOTE_FETCH_LOCKS.get(isin_u)
        if lock is None:
            lock = threading.Lock()
            _REMOTE_FETCH_LOCKS[isin_u] = lock
        return lock


def _evict_ephemeral_session_bonds() -> list[str]:
    """Evict all session-only remote bonds from repo RAM and live snapshot/price caches."""
    removed = repo.clear_ephemeral_bonds()
    for isin_u in removed:
        hub.snapshots.pop(isin_u, None)
    if removed:
        hub._price_memo.clear()
    return removed


def _resolve_bond_sync(isin: str, *, allow_remote: bool = True) -> tuple[ParsedBond | None, dict[str, Any] | None]:
    """Resolve ISIN from local disk/RAM first, then optionally fetch ephemerally from remote XML Service.

    Uses a per-ISIN lock so concurrent callers (e.g. WebSocket + YAS) never double-spend remote quota.
    """
    isin_u = isin.strip().upper()
    existing = repo.get(isin_u)
    if existing is not None:
        return existing, None
    if not allow_remote or not xml_service.is_configured:
        return None, None

    with _get_remote_fetch_lock(isin_u):
        # Double-check after acquiring lock in case a concurrent caller just registered it
        existing = repo.get(isin_u)
        if existing is not None:
            return existing, {"ok": True, "status": "ok", "ephemeral": isin_u in repo.ephemeral_isins}

        res = xml_service.fetch_bond_xml(isin_u)
        if not res.ok or not isinstance(res.data, dict):
            return None, res.to_dict()

        xml_str = res.data.get("xml")
        if not isinstance(xml_str, str) or not xml_str.strip():
            return None, {"ok": False, "status": "error", "error": "Remote XML Service returned empty XML payload."}

        filename = res.data.get("filename")
        try:
            with QL_LOCK:
                parsed = parse_ore_bond_xml(xml_str, filename=str(filename) if filename else None)
        except Exception as exc:
            return None, {"ok": False, "status": "error", "error": f"Remote XML failed validation: {exc}"}

        repo.register_ephemeral_bond(parsed)
        return parsed, {"ok": True, "status": "ok", "ephemeral": True, "quota": res.data.get("quota")}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    summary = await asyncio.to_thread(repo.reload, True)
    flt_count = sum(1 for b in repo.bonds.values() if b.leg_type == "Floating")
    cmt_count = sum(1 for b in repo.bonds.values() if b.is_cmt_reset)
    cpi_count = sum(1 for b in repo.bonds.values() if b.is_inflation_linked)
    cb_count = sum(1 for b in repo.bonds.values() if b.is_convertible)
    fx_count = sum(1 for b in repo.bonds.values() if b.is_fx_linked)
    pt_count = sum(1 for b in repo.bonds.values() if b.is_pass_through)
    print(
        f"[BondRepository] Loaded {summary['loaded']} bond(s) ({flt_count} floating, {cmt_count} CMT reset, {cpi_count} inflation-linked, {cb_count} convertible, {fx_count} FX-linked, {pt_count} ABS/MBS), {summary['errors']} error(s) "
        f"in {summary['elapsed_ms']} ms | conIds cached: {cache.conid_stats()} | EOD: {cache.eod_stats()}"
    )

    async def _bg_refresh_fixings() -> None:
        if (flt_count + cmt_count + cpi_count + fx_count) == 0 or hub.mode == "mock":
            return
        try:
            store = get_default_fixing_store()
            rep = await asyncio.to_thread(store.refresh_official_apis)
            ok_cnt = sum(1 for v in rep.values() if v.get("status") == "ok")
            if ok_cnt > 0:
                clear_sovereign_curve_cache()
                await asyncio.to_thread(repo.refresh_daily_static, True)
                hub._price_memo.clear()
            print(f"[FixingStore] Startup refresh complete ({ok_cnt}/{len(rep)} live): { {k: v.get('latest_rate_pct') or v.get('fallback_rate_pct') for k, v in rep.items()} }")
        except Exception as exc:
            print(f"[FixingStore] Startup refresh skipped: {exc}")

    asyncio.create_task(_bg_refresh_fixings())

    async def _bg_init_signals() -> None:
        try:
            sig = await asyncio.to_thread(_refresh_summary_signals, False)
            if sig.get("updated", 0) > 0:
                print(f"[Signals] Precomputed 12M Carry+Roll / YTM Z-Score / Sprd/Dur for {sig['updated']} bonds in {sig['elapsed_ms']} ms")
        except Exception as exc:
            print(f"[Signals] Startup signal pass skipped: {exc}")

    asyncio.create_task(_bg_init_signals())
    await hub.start()
    try:
        yield
    finally:
        repo.clear_ephemeral_bonds()
        xml_service.clear_session()
        await hub.stop()
        cache.close()
        get_default_fixing_store().close()


app = FastAPI(
    title="Open Bond Terminal — Fixed Income Analytics API",
    version="0.2.0",
    lifespan=lifespan,
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def serve_terminal() -> FileResponse:
    return FileResponse(STATIC_DIR / "terminal.html")


@app.get("/terminal")
async def serve_terminal_alias() -> FileResponse:
    return FileResponse(STATIC_DIR / "terminal.html")


@app.get("/guides")
async def serve_guides_hub() -> FileResponse:
    path = STATIC_DIR / "guides" / "index.html"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Guides hub not found")
    return FileResponse(path)


@app.get("/guides/{slug}")
async def serve_guide_page(slug: str) -> FileResponse:
    clean = slug.strip().lower()
    if not clean or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789-" for ch in clean):
        raise HTTPException(status_code=404, detail="Invalid guide slug")
    path = STATIC_DIR / "guides" / f"{clean}.html"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Guide '{clean}' not found")
    return FileResponse(path)


@app.get("/v1/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "loaded_bonds": len(repo.bonds),
        "local_bonds": len(repo.curated_isins) + len(repo.treasury_sync_isins),
        "ephemeral_bonds": len(repo.ephemeral_isins),
        "bond_errors": len(repo.errors),
        "xml_service_configured": xml_service.is_configured,
        "feed_mode": hub.mode,
        "feed_status": hub.feed_status,
        "tws_lines_used": len(hub._tws_tickers),
        "tws_lines_cap": hub.max_live_lines,
        "conid_cache": cache.conid_stats(),
        "eod_cache": cache.eod_stats(),
    }


@app.get("/v1/bonds")
async def list_bonds() -> dict[str, Any]:
    """Return cached daily static summaries + latest EOD/52W overlay (zero QuantLib calls)."""
    eod_map = cache.get_all_latest_summaries()
    items = []
    for isin, st in sorted(repo.static_by_isin.items()):
        entry = dict(st)
        eod = eod_map.get(isin)
        if eod:
            entry.update(
                {
                    "last_bar_date": eod["last_bar_date"],
                    "prev_close": eod["prev_close"],
                    "prev_close_ytm_street": eod["prev_close_ytm_street"],
                    "prev_close_ytm_icma": eod["prev_close_ytm_icma"],
                    "mod_dur": eod["mod_dur"],
                    "high_52w_px": eod["high_52w_px"],
                    "low_52w_px": eod["low_52w_px"],
                    "high_52w_ytm_icma": eod["high_52w_ytm_icma"],
                    "low_52w_ytm_icma": eod["low_52w_ytm_icma"],
                    "prev_close_g_spread": eod.get("prev_close_g_spread"),
                    "prev_close_z_spread": eod.get("prev_close_z_spread"),
                    "high_52w_g_spread": eod.get("high_52w_g_spread"),
                    "low_52w_g_spread": eod.get("low_52w_g_spread"),
                    "spread_zscore_1y": eod.get("spread_zscore_1y"),
                    "ytm_zscore_1y": eod.get("ytm_zscore_1y"),
                    "spread_per_dur": eod.get("spread_per_dur"),
                    "carry_rolldown_12m": eod.get("carry_rolldown_12m"),
                    "bar_count": eod["bar_count"],
                }
            )
        items.append(entry)
    return {"bonds": items, "errors": repo.errors}


@app.get("/v1/bonds/us-treasuries")
async def get_us_treasuries_manifest() -> dict[str, Any]:
    """Return active On-the-Run U.S. Treasuries & synced manifest (with curated offline fallback)."""
    manifest = load_treasury_manifest(repo.treasuries_dir, repo.bonds)
    return manifest


@app.post("/v1/bonds/sync/us-treasuries")
async def sync_us_treasuries_endpoint(req: TreasurySyncRequest | None = None) -> dict[str, Any]:
    """Sync active U.S. Treasuries from Fiscal Data API, prune matured synced bills & hot-reload catalog."""
    cfg = req or TreasurySyncRequest()
    try:
        manifest = await asyncio.to_thread(
            sync_us_treasuries,
            repo.treasuries_dir,
            curated_isins=repo.curated_isins,
            prune_after_days=cfg.prune_after_days,
            include_bills=cfg.include_bills,
            include_notes_bonds=cfg.include_notes_bonds,
            include_frns=cfg.include_frns,
            include_tips=cfg.include_tips,
            otr_only_notes_bonds=cfg.otr_only_notes_bonds,
            ql_lock=QL_LOCK,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"U.S. Treasury Fiscal Data sync failed: {exc}")

    pruned_eod_rows = 0
    if cfg.prune_eod and manifest.get("pruned_isins"):
        pruned_eod_rows = cache.purge_eod_for_isins(manifest["pruned_isins"])

    # Drop in-memory snapshots for pruned bills so WS clients don't get stale rows
    for p_isin in manifest.get("pruned_isins") or []:
        hub.snapshots.pop(p_isin, None)

    reload_summary = await asyncio.to_thread(repo.reload, False)
    hub._price_memo.clear()
    manifest["reload"] = reload_summary
    manifest["pruned_eod_rows"] = pruned_eod_rows
    return manifest


@app.get("/v1/bonds/{isin}")
async def get_bond_detail(
    isin: str,
    pik_election: Literal["contractual", "cash", "pik"] = Query("contractual"),
) -> dict[str, Any]:
    parsed, remote_info = await asyncio.to_thread(_resolve_bond_sync, isin, allow_remote=True)
    if parsed is None:
        extra = f" (remote XML service: {remote_info['status']} — {remote_info.get('error')})" if remote_info else ""
        raise HTTPException(status_code=404, detail=f"Bond ISIN '{isin}' not found in bond-data/bonds/{extra}.")

    def _extract_cashflows() -> list[dict[str, Any]]:
        today_iso = date.today().isoformat()
        by_date: dict[str, dict[str, Any]] = {}
        with QL_LOCK:
            settle_iso = resolve_settlement_date(parsed)
            if parsed.leg_type in {"Floating", "FixedToFloating"}:
                _prepare_floating_bond(parsed, to_ql_date(settle_iso))
            eff = _build_pik_election_bond(parsed, parse_iso_date(settle_iso), pik_election)
            for cf in eff.bond.cashflows():
                d_iso = cf.date().ISO()
                row = by_date.setdefault(
                    d_iso,
                    {"date": d_iso, "notional": None, "rate_pct": None, "coupon": 0.0, "principal": 0.0},
                )
                c = ORE.as_coupon(cf)
                if c is not None:
                    row["coupon"] += float(c.amount())
                    row["rate_pct"] = round(float(c.rate()) * 100.0, 4)
                    row["notional"] = round(float(c.nominal()), 6)
                else:
                    row["principal"] += float(cf.amount())

        cashflows = []
        for d_iso in sorted(by_date):
            r = by_date[d_iso]
            cpn = round(r["coupon"], 6)
            raw_prin = 0.0 if parsed.is_perpetual else round(r["principal"], 6)
            pik_cap = round(-raw_prin, 6) if raw_prin < -1e-9 else 0.0
            prin = round(max(0.0, raw_prin), 6)
            cash_cpn = round(max(0.0, cpn - pik_cap), 6)
            cashflows.append(
                {
                    "date": d_iso,
                    "notional": r["notional"] if r["notional"] is not None else (parsed.initial_notional if parsed.is_zero_coupon else None),
                    "rate_pct": r["rate_pct"] if r["rate_pct"] is not None else (0.0 if parsed.is_zero_coupon else None),
                    "coupon": cpn,
                    "cash_coupon": cash_cpn,
                    "pik_capitalized": pik_cap,
                    "principal": prin,
                    "total": round(cash_cpn + prin, 6),
                    "is_past": d_iso < today_iso,
                }
            )
        if parsed.is_perpetual:
            past_cfs = [c for c in cashflows if c["is_past"]][-4:]
            fut_cfs = [c for c in cashflows if not c["is_past"]][:40]
            cashflows = past_cfs + fut_cfs
        return cashflows

    cashflows = await asyncio.to_thread(_extract_cashflows)
    summary = dict(repo.get_static(parsed.isin) or {})
    eod = cache.get_latest_summary(parsed.isin)
    if eod:
        summary.update(
            {
                "last_bar_date": eod["last_bar_date"],
                "prev_close": eod["prev_close"],
                "prev_close_ytm_street": eod["prev_close_ytm_street"],
                "prev_close_ytm_icma": eod["prev_close_ytm_icma"],
                "high_52w_px": eod["high_52w_px"],
                "low_52w_px": eod["low_52w_px"],
                "high_52w_ytm_icma": eod["high_52w_ytm_icma"],
                "low_52w_ytm_icma": eod["low_52w_ytm_icma"],
                "prev_close_g_spread": eod.get("prev_close_g_spread"),
                "prev_close_z_spread": eod.get("prev_close_z_spread"),
                "high_52w_g_spread": eod.get("high_52w_g_spread"),
                "low_52w_g_spread": eod.get("low_52w_g_spread"),
                "spread_zscore_1y": eod.get("spread_zscore_1y"),
                "ytm_zscore_1y": eod.get("ytm_zscore_1y"),
                "spread_per_dur": eod.get("spread_per_dur"),
                "carry_rolldown_12m": eod.get("carry_rolldown_12m"),
                "bar_count": eod["bar_count"],
            }
        )
    today_iso = date.today().isoformat()
    summary["call_schedule"] = [
        {
            "date": ev.exercise_date.isoformat(),
            "price_pct": round(ev.price_pct, 4),
            "price_type": ev.price_type,
            "style": ev.style,
            "include_accrual": ev.include_accrual,
            "is_past": ev.exercise_date.isoformat() < today_iso,
        }
        for ev in parsed.call_schedule
    ]
    summary["put_schedule"] = [
        {
            "date": ev.exercise_date.isoformat(),
            "price_pct": round(ev.price_pct, 4),
            "price_type": ev.price_type,
            "style": ev.style,
            "include_accrual": ev.include_accrual,
            "is_past": ev.exercise_date.isoformat() < today_iso,
        }
        for ev in parsed.put_schedule
    ]
    summary["cashflows"] = cashflows
    return summary


@app.get("/v1/bonds/{isin}/history")
async def get_bond_history(
    isin: str,
    days: int = Query(365, ge=7, le=3650),
    refresh: bool = Query(False, description="Fetch fresh 1Y daily bars from TWS (or mock) and persist"),
    duration: str = Query("1 Y", description="Duration when refresh=true (e.g. '1 Y', '6 M')"),
) -> dict[str, Any]:
    parsed, _ = await asyncio.to_thread(_resolve_bond_sync, isin, allow_remote=True)
    if parsed is None:
        raise HTTPException(status_code=404, detail=f"Bond ISIN '{isin}' not found in bond-data/bonds/.")

    if refresh:
        try:
            bars = await hub.fetch_and_cache_history(parsed.isin, duration=duration, pace_seconds=1.0)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    else:
        bars = cache.get_history(parsed.isin, days=days)

    summary = cache.get_latest_summary(parsed.isin)
    return {
        "isin": parsed.isin,
        "description": format_bond_description(parsed),
        "count": len(bars),
        "summary": summary,
        "bars": bars,
    }


@app.post("/v1/bonds/history/snapshot")
async def get_bonds_history_snapshot(req: HistorySnapshotRequest) -> dict[str, Any]:
    """Batch-fetch the nearest cached daily bar for each ISIN around target_date (for scatter curve comparisons)."""
    t0 = time.perf_counter()
    try:
        snap = cache.get_history_snapshot(
            req.isins,
            target_date=req.target_date,
            tolerance_days=req.tolerance_days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # Enrich matched bars with exact historical WAL (handles amortizing bonds cleanly)
    with QL_LOCK:
        for isin_u, info in snap.items():
            bar = info.get("bar")
            if not bar:
                continue
            parsed = repo.get(isin_u)
            if parsed is None:
                continue
            ref_iso = bar.get("settle_date") or bar.get("bar_date")
            if not ref_iso:
                continue
            try:
                ql_ref = to_ql_date(ref_iso)
                dc = parsed.day_counter
                wal_num = 0.0
                wal_den = 0.0
                for cf in parsed.bond.redemptions():
                    if cf.date() > ql_ref:
                        t_yrs = dc.yearFraction(ql_ref, cf.date())
                        amt = float(cf.amount())
                        wal_num += t_yrs * amt
                        wal_den += amt
                bar["wal_years"] = round(wal_num / wal_den, 4) if wal_den > 0 else 0.0
            except Exception:
                pass

    matched = sum(1 for v in snap.values() if v.get("bar") is not None)
    return {
        "target_date": req.target_date,
        "tolerance_days": req.tolerance_days,
        "requested": len(snap),
        "matched": matched,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "snapshots": snap,
    }


@app.post("/v1/bonds/reload")
async def reload_bonds(force: bool = False) -> dict[str, Any]:
    return await asyncio.to_thread(repo.reload, force)


@app.post("/v1/bonds/screen")
async def screen_bonds(req: ScreenRequest) -> dict[str, Any]:
    """Sub-millisecond SQL screener across the entire cached bond universe (with live overlay)."""
    t0 = time.perf_counter()
    rows = cache.screen_bonds(
        min_ytm=req.min_ytm,
        max_ytm=req.max_ytm,
        ytm_basis=req.ytm_basis,
        min_mod_dur=req.min_mod_dur,
        max_mod_dur=req.max_mod_dur,
        min_wal=req.min_wal,
        max_wal=req.max_wal,
        min_coupon=req.min_coupon,
        max_coupon=req.max_coupon,
        min_price=req.min_price,
        max_price=req.max_price,
        min_g_spread=req.min_g_spread,
        max_g_spread=req.max_g_spread,
        min_z_spread=req.min_z_spread,
        max_z_spread=req.max_z_spread,
        min_spread_zscore=req.min_spread_zscore,
        max_spread_zscore=req.max_spread_zscore,
        min_ytm_zscore=req.min_ytm_zscore,
        max_ytm_zscore=req.max_ytm_zscore,
        min_spread_per_dur=req.min_spread_per_dur,
        max_spread_per_dur=req.max_spread_per_dur,
        min_carry_rolldown=req.min_carry_rolldown,
        max_carry_rolldown=req.max_carry_rolldown,
        currencies=req.currencies,
        sub_types=req.sub_types,
        query=req.query,
        active_only=req.active_only,
        only_with_price=req.only_with_price,
        sort_by=req.sort_by,
        sort_dir=req.sort_dir,
        limit=req.limit,
    )
    # Overlay live BID/ASK/LAST & Spreads for any bond currently streaming in active watchlist
    for r in rows:
        live = hub.snapshots.get(r["isin"])
        if live:
            r["live_bid"] = live.get("bid")
            r["live_ask"] = live.get("ask")
            r["live_last"] = live.get("last")
            r["live_bid_ytm_icma"] = live.get("bid_ytm_icma")
            r["live_ask_ytm_icma"] = live.get("ask_ytm_icma")
            r["live_last_ytm_icma"] = live.get("last_ytm_icma")
            r["live_bid_g_spread"] = live.get("bid_g_spread")
            r["live_ask_g_spread"] = live.get("ask_g_spread")
            r["live_bid_z_spread"] = live.get("bid_z_spread")
            r["live_ask_z_spread"] = live.get("ask_z_spread")
            r["live_t_spread_bps"] = live.get("t_spread_bps")
            r["live_t_benchmark"] = live.get("t_benchmark")
            r["live_spread_per_dur"] = live.get("spread_per_dur")
            r["is_streaming"] = r["isin"] in hub.active_isins
        else:
            r["is_streaming"] = False

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {
        "count": len(rows),
        "elapsed_ms": elapsed_ms,
        "eod_stats": cache.eod_stats(),
        "bonds": rows,
    }


@app.get("/v1/equities/quotes")
async def list_equity_quotes_endpoint() -> dict[str, Any]:
    """Return latest cached/live underlying equity spot prices, vols & credit spreads for convertibles."""
    return {"equities": get_default_fixing_store().list_equity_quotes()}


@app.get("/v1/fx/fixings")
async def list_fx_fixings_endpoint() -> dict[str, Any]:
    """Return latest official FX settlement fixings (BCB PTAX, ECB Daily FX Reference XML)."""
    return {"fx_fixings": get_default_fixing_store().list_fx_fixings()}


@app.get("/v1/pools/factors")
async def list_pool_factors_endpoint() -> dict[str, Any]:
    """Return latest stored trustee pool factors and prepayment speeds for Pass-Through ABS/MBS."""
    return {"pool_factors": get_default_fixing_store().list_pool_factors()}


@app.post("/v1/pools/factor")
async def upsert_pool_factor_endpoint(req: PoolFactorRequest) -> dict[str, Any]:
    """Update a trustee pool factor / CPR / PSA / WAC / WAM record and refresh static cache."""
    saved = get_default_fixing_store().upsert_pool_factor(
        isin=req.isin,
        factor=req.factor,
        as_of_date=req.as_of_date,
        cpr_pct=req.cpr_pct,
        psa_speed=req.psa_speed,
        wac_pct=req.wac_pct,
        wam_months=req.wam_months,
        source="manual_api",
    )
    await asyncio.to_thread(repo.refresh_daily_static, True)
    isin_u = req.isin.strip().upper()
    for k in [mk for mk in list(hub._price_memo.keys()) if mk[0] == isin_u]:
        hub._price_memo.pop(k, None)
    return {"pool_factor": saved}


@app.post("/v1/equities/quote")
async def upsert_equity_quote_endpoint(req: EquityQuoteRequest) -> dict[str, Any]:
    """Update an underlying equity quote/vol/spread and refresh active convertible bond snapshots."""
    store = get_default_fixing_store()
    saved = store.upsert_equity_quote(
        symbol=req.symbol,
        price=req.price,
        exchange=req.exchange,
        currency=req.currency,
        div_yield=req.div_yield,
        hist_vol=req.hist_vol,
        credit_spread_bps=req.credit_spread_bps,
        source="manual_api",
    )
    await asyncio.to_thread(repo.refresh_daily_static, True)
    hub._refresh_convertibles_for_symbol(saved["symbol"])
    return {"equity": saved}


@app.post("/v1/eod/sweep")
async def trigger_eod_sweep(req: EodSweepRequest = EodSweepRequest()) -> dict[str, Any]:
    try:
        return hub.start_eod_sweep(req)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/v1/eod/backfill")
async def trigger_history_backfill(req: BackfillRequest = BackfillRequest()) -> dict[str, Any]:
    try:
        return hub.start_history_backfill(req)
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/v1/eod/cancel")
async def cancel_eod_job() -> dict[str, Any]:
    return hub.cancel_eod_job()


@app.get("/v1/eod/status")
async def get_eod_status() -> dict[str, Any]:
    return {
        "job": hub.eod_job,
        "eod_cache": cache.eod_stats(),
        "conid_cache": cache.conid_stats(),
        "tws_lines_used": len(hub._tws_tickers),
        "tws_lines_cap": hub.max_live_lines,
    }


@app.get("/v1/rates/fixings")
async def get_benchmark_fixings() -> dict[str, Any]:
    """Return latest benchmark fixings, cache counts, and forward-curve status for all FRN indices."""
    store = get_default_fixing_store()
    summary = store.summary()
    curves = {idx: store.get_forward_curve(idx) for idx in summary}
    return {"indices": summary, "forward_curves": curves}


@app.post("/v1/rates/fixings/refresh")
async def refresh_benchmark_fixings(req: FixingsRefreshRequest = FixingsRefreshRequest()) -> dict[str, Any]:
    """Refresh official daily fixings from NY Fed / ECB / US Treasury APIs and re-sync FRN static cache."""
    store = get_default_fixing_store()
    report = await asyncio.to_thread(store.refresh_official_apis, req.indices)
    clear_sovereign_curve_cache()
    await asyncio.to_thread(repo.refresh_daily_static, True)
    hub._price_memo.clear()
    return {"status": "ok", "report": report, "indices": store.summary()}


def _resolve_compare_date(base_iso: str | None, compare: str) -> tuple[str, str]:
    """Translate a relative lookback ('1W', '1M', '3M', '6M', 'YTD', '1Y') or ISO date to (label, YYYY-MM-DD)."""
    raw = compare.strip().upper()
    base_d = parse_iso_date(base_iso) if base_iso else date.today()
    rel_days = {"1W": 7, "1M": 30, "3M": 91, "6M": 182, "1Y": 365}
    if raw in rel_days:
        return raw, (base_d - timedelta(days=rel_days[raw])).isoformat()
    if raw == "YTD":
        return "YTD", date(base_d.year - 1, 12, 31).isoformat()
    try:
        parsed_d = parse_iso_date(raw[:10])
        return parsed_d.isoformat(), parsed_d.isoformat()
    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid compare value '{compare}'. Use 1W, 1M, 3M, 6M, YTD, 1Y, or YYYY-MM-DD.",
        ) from exc


def _backfill_cached_bar_spreads(force: bool = False, isins: list[str] | None = None) -> dict[str, Any]:
    """Compute G-Spread & Z-Spread for cached SQLite EOD bars using stored sovereign curves (0 IBKR calls)."""
    t0 = time.perf_counter()
    missing = cache.list_bars_missing_spreads(isins=isins, force=force)
    if not missing:
        return {"scanned_bars": 0, "updated_bars": 0, "updated_isins": 0, "elapsed_ms": 0.0}

    store = get_default_fixing_store()
    updates: list[dict[str, Any]] = []
    with QL_LOCK:
        for row in missing:
            isin_u = row["isin"]
            parsed = repo.get(isin_u)
            if parsed is None:
                continue
            bar_d = str(row["bar_date"])[:10]
            close_px = float(row["close"])
            settle_iso = row.get("settle_date") or resolve_settlement_date(parsed, trade_date_iso=bar_d)
            ytm_st_pct = row.get("close_ytm_street")
            try:
                ql_settle = to_ql_date(settle_iso)
                ORE.Settings.instance().evaluationDate = ql_settle
                if ytm_st_pct is None:
                    solved = solve_price_fast(parsed, settle_iso, close_px, compute_risk=False)
                    updates.append(
                        {
                            "isin": isin_u,
                            "bar_date": bar_d,
                            "g_spread_bps": solved.get("g_spread_bps"),
                            "z_spread_bps": solved.get("z_spread_bps"),
                            "gov_bench_ytm": solved.get("gov_bench_ytm_pct"),
                        }
                    )
                    continue

                bond = parsed.bond
                factor = float(bond.notional(ql_settle)) / parsed.initial_notional
                if factor <= 0.0:
                    continue
                accr_curr = float(bond.accruedAmount(ql_settle))
                dirty_orig = (close_px + accr_curr) * factor
                sprd = compute_credit_spreads(
                    parsed,
                    ql_settle=ql_settle,
                    clean_curr=close_px,
                    dirty_orig=dirty_orig,
                    ytm_street_dec=float(ytm_st_pct) / 100.0,
                    wal_years=None,
                    fixing_store=store,
                    as_of=bar_d,
                    compute_z_spread=True,
                )
                if sprd.get("g_spread_bps") is not None or sprd.get("z_spread_bps") is not None:
                    updates.append(
                        {
                            "isin": isin_u,
                            "bar_date": bar_d,
                            "g_spread_bps": sprd.get("g_spread_bps"),
                            "z_spread_bps": sprd.get("z_spread_bps"),
                            "gov_bench_ytm": sprd.get("gov_bench_ytm_pct"),
                        }
                    )
            except Exception:
                continue

    res = cache.update_bar_spreads_bulk(updates)
    res["scanned_bars"] = len(missing)
    res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    return res


def _refresh_summary_signals(force: bool = False) -> dict[str, Any]:
    """Compute Phase 6.5 quantitative screener signals (12M Carry+RollDown, 1Y YTM Z-Score, Spread/Dur)."""
    t0 = time.perf_counter()
    rows = cache.list_summaries_missing_signals(force=force)
    if not rows:
        return {"scanned": 0, "updated": 0, "elapsed_ms": 0.0}

    store = get_default_fixing_store()
    carry_map: dict[str, float | None] = {}
    recompute_list: list[str] = []
    with QL_LOCK:
        for r in rows:
            isin_u = r["isin"]
            recompute_list.append(isin_u)
            parsed = repo.get(isin_u)
            if parsed is None or r.get("prev_close") is None or r.get("prev_close_ytm_street") is None:
                continue
            settle_iso = resolve_settlement_date(parsed)
            c_val = compute_fast_carry_rolldown_12m(
                parsed,
                settle_date=settle_iso,
                clean_curr=float(r["prev_close"]),
                ytm_street_dec=float(r["prev_close_ytm_street"]) / 100.0,
                fixing_store=store,
            )
            carry_map[isin_u] = c_val

    updated = cache.update_summary_signals_bulk(carry_map, recompute_isins=recompute_list)
    return {
        "scanned": len(rows),
        "updated": updated,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
    }


@app.get("/v1/curves/sovereign")
async def get_sovereign_curve_endpoint(
    currency: str = Query("USD", description="Sovereign curve currency ('USD' or 'EUR')"),
    as_of: str | None = Query(None, description="Optional historical curve date YYYY-MM-DD"),
    compare: str | None = Query(None, description="Optional comparison lookback ('1W','1M','3M','6M','YTD','1Y') or YYYY-MM-DD"),
) -> dict[str, Any]:
    """Return sovereign Par & bootstrapped Zero yield curves, key slopes, and optional historical comparison."""
    ccy = (currency or "USD").strip().upper()
    if ccy not in ("USD", "EUR"):
        raise HTTPException(status_code=422, detail=f"Unsupported sovereign curve currency '{ccy}'. Use 'USD' or 'EUR'.")

    store = get_default_fixing_store()

    def _build_payload(ref_as_of: str | None) -> dict[str, Any]:
        par_info = store.get_sovereign_par_curve(ccy, as_of=ref_as_of)
        ref_iso = ref_as_of or par_info.get("curve_date") or date.today().isoformat()
        with QL_LOCK:
            ql_ref = to_ql_date(ref_iso)
            ORE.Settings.instance().evaluationDate = ql_ref
            _, zc_meta = build_sovereign_zero_curve(ccy, ql_ref, fixing_store=store, as_of=ref_as_of)
        return {
            "currency": ccy,
            "requested_as_of": ref_as_of,
            "curve_date": par_info.get("curve_date") or zc_meta.get("curve_date"),
            "source": par_info.get("source"),
            "zero_source": zc_meta.get("source"),
            "pillars": par_info.get("pillars") or [],
            "zero_pillars": zc_meta.get("zero_pillars") or [],
            "slopes": par_info.get("slopes") or {},
        }

    main_curve = await asyncio.to_thread(_build_payload, as_of)
    main_curve["live_otr_active"] = bool(store.get_live_otr_overrides()) if (as_of is None and ccy == "USD") else False

    if compare and compare.strip().upper() != "OFF":
        cmp_label, cmp_date = _resolve_compare_date(as_of or main_curve.get("curve_date"), compare)
        cmp_curve = await asyncio.to_thread(_build_payload, cmp_date)
        cmp_par_by_tenor = {p["tenor"]: p["rate"] for p in cmp_curve["pillars"]}
        cmp_zero_by_tenor = {p["tenor"]: p["zero_cont_pct"] for p in cmp_curve["zero_pillars"]}
        deltas_par_bps: dict[str, float] = {}
        for p in main_curve["pillars"]:
            t_lbl = p["tenor"]
            if t_lbl in cmp_par_by_tenor:
                deltas_par_bps[t_lbl] = round((p["rate"] - cmp_par_by_tenor[t_lbl]) * 10000.0, 2)
        deltas_zero_bps: dict[str, float] = {}
        for zp in main_curve["zero_pillars"]:
            t_lbl = zp["tenor"]
            if t_lbl in cmp_zero_by_tenor:
                deltas_zero_bps[t_lbl] = round((zp["zero_cont_pct"] - cmp_zero_by_tenor[t_lbl]) * 100.0, 2)
        cmp_curve["label"] = cmp_label
        cmp_curve["target_date"] = cmp_date
        cmp_curve["deltas_par_bps"] = deltas_par_bps
        cmp_curve["deltas_zero_bps"] = deltas_zero_bps
        main_curve["compare"] = cmp_curve
    else:
        main_curve["compare"] = None

    return main_curve


@app.post("/v1/curves/sovereign/refresh")
async def refresh_sovereign_curves_endpoint(
    req: SovereignCurveRefreshRequest = SovereignCurveRefreshRequest(),
) -> dict[str, Any]:
    """Refresh 2Y USD CMT (1M–30Y) & EUR ECB AAA (3M–30Y) curves from official free APIs and backfill cached EOD bar spreads."""
    store = get_default_fixing_store()
    report = await asyncio.to_thread(store.refresh_sovereign_curves, req.currencies)
    clear_sovereign_curve_cache()
    hub._price_memo.clear()
    await asyncio.to_thread(repo.refresh_daily_static, True)

    backfill_report: dict[str, Any] | None = None
    if req.backfill_spreads:
        backfill_report = await asyncio.to_thread(_backfill_cached_bar_spreads, req.force_recompute)
    signals_report = await asyncio.to_thread(_refresh_summary_signals, req.force_recompute)

    return {
        "status": "ok",
        "curves": report,
        "backfill": backfill_report,
        "signals": signals_report,
        "usd": store.get_sovereign_par_curve("USD"),
        "eur": store.get_sovereign_par_curve("EUR"),
    }


@app.post("/v1/rates/forward-curves/refresh")
async def refresh_forward_curves(req: ForwardCurveRefreshRequest = ForwardCurveRefreshRequest()) -> dict[str, Any]:
    """Snapshot front quarterly rate futures strips from TWS (SR3 SOFR / FEU-ER EURIBOR) for Z-DM curves."""
    return await hub.refresh_ibkr_forward_curves(req.indices, req.max_quarters)


@app.post("/v1/analytics/calculate")
async def calculate_one_off(req: CalculateRequest) -> dict[str, Any]:
    parsed, remote_info = await asyncio.to_thread(_resolve_bond_sync, req.isin, allow_remote=True)
    if parsed is None:
        extra = f" (remote XML service: {remote_info['status']} — {remote_info.get('error')})" if remote_info else ""
        raise HTTPException(status_code=404, detail=f"Bond ISIN '{req.isin}' not found in bond-data/bonds/{extra}.")

    settle = resolve_settlement_date(parsed, req.date)

    def _calc() -> dict[str, Any]:
        with QL_LOCK:
            if req.quote_type == "discount_margin":
                out = add_metric_aliases(
                    price_from_discount_margin(
                        parsed,
                        settle,
                        req.quote / 10000.0,
                        index_rate=req.index_rate,
                        fixing_overrides=req.fixing_overrides,
                        use_forward_curve=req.use_forward_curve,
                    )
                )
                return {"isin": parsed.isin, "settle_date": settle, "mode": "price_from_discount_margin", "metrics": out}

            if req.quote_type == "discount_rate":
                out = add_metric_aliases(price_from_discount_rate(parsed, settle, req.quote / 100.0))
                return {"isin": parsed.isin, "settle_date": settle, "mode": "price_from_discount_rate", "metrics": out}

            if req.quote_type == "bey":
                out = add_metric_aliases(price_from_bey(parsed, settle, req.quote / 100.0))
                return {"isin": parsed.isin, "settle_date": settle, "mode": "price_from_bey", "metrics": out}

            if req.quote_type in ("yield", "yield_icma"):
                out = add_metric_aliases(
                    price_from_yield(
                        parsed,
                        settle,
                        req.quote / 100.0,
                        index_rate=req.index_rate,
                        fixing_overrides=req.fixing_overrides,
                        use_forward_curve=req.use_forward_curve,
                        pik_election=req.pik_election,
                        yield_convention="icma" if req.quote_type == "yield_icma" else "street",
                    )
                )
                return {"isin": parsed.isin, "settle_date": settle, "mode": "price_from_yield", "metrics": out}

            p_type: Literal["Clean", "Dirty"] = "Dirty" if req.quote_type == "dirty_price" else "Clean"
            out = add_metric_aliases(
                analyze_from_price(
                    parsed,
                    settle_date=settle,
                    quote_price=req.quote,
                    price_type=p_type,
                    face_basis=req.face_basis,
                    guess=req.initial_guess,
                    index_rate=req.index_rate,
                    fixing_overrides=req.fixing_overrides,
                    use_forward_curve=req.use_forward_curve,
                    pik_election=req.pik_election,
                    cmt_rate=req.cmt_rate,
                    index_ratio_override=req.index_ratio,
                    nominal_yield_override=req.nominal_yield,
                    stock_price=req.stock_price,
                    equity_vol=req.equity_vol,
                    credit_spread_bps=req.credit_spread_bps,
                    div_yield=req.div_yield,
                    fx_spot=req.fx_spot,
                    fx_depreciation_pct=req.fx_depreciation_pct,
                    psa_speed=req.psa_speed,
                    cpr_pct=req.cpr_pct,
                    pool_factor=req.pool_factor,
                    include_krd=req.include_krd,
                )
            )
            mode = (
                "discount_margin_from_price"
                if (parsed.leg_type == "Floating" or out.get("in_floating_period"))
                else "yield_from_price"
            )
            return {"isin": parsed.isin, "settle_date": settle, "mode": mode, "metrics": out}

    try:
        return await asyncio.to_thread(_calc)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"QuantLib calculation failed: {exc}") from exc


@app.post("/v1/analytics/historical")
async def calculate_historical(req: HistoricalRequest) -> dict[str, Any]:
    parsed, _ = await asyncio.to_thread(_resolve_bond_sync, req.isin, allow_remote=True)
    if parsed is None:
        raise HTTPException(status_code=404, detail=f"Bond ISIN '{req.isin}' not found in bond-data/bonds/.")

    try:
        bar = await hub.fetch_historical_price(parsed.isin, req.date, req.what_to_show)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    settle = (
        req.date
        if req.date_type == "settlement"
        else resolve_settlement_date(parsed, trade_date_iso=bar["bar_date"])
    )

    def _calc_hist() -> dict[str, Any]:
        with QL_LOCK:
            return add_metric_aliases(
                analyze_from_price(
                    parsed,
                    settle_date=settle,
                    quote_price=float(bar["close"]),
                    price_type="Clean",
                    face_basis=req.face_basis,
                    guess=req.initial_guess,
                )
            )

    try:
        metrics = await asyncio.to_thread(_calc_hist)
        metrics.update(
            {
                "bar_date": bar["bar_date"],
                "open": bar["open"],
                "high": bar["high"],
                "low": bar["low"],
                "close": bar["close"],
                "price": bar["close"],
                "what_to_show": bar["what_to_show"],
            }
        )
        return {
            "isin": parsed.isin,
            "requested_date": req.date,
            "bar": bar,
            "settle_date": settle,
            "metrics": metrics,
        }
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"QuantLib historical calculation failed: {exc}") from exc


def _resolve_pair_leg_price(
    isin_u: str,
    side: Literal["sell", "buy"],
    quote_mode: Literal["executable", "mid", "eod"],
    manual_price: float | None,
) -> tuple[float | None, str]:
    """Resolve clean price & source tag for a pair-switch leg (Sell A or Buy B)."""
    if manual_price is not None and manual_price > 0:
        return float(manual_price), "MANUAL"

    live = hub.snapshots.get(isin_u) or {}
    eod = cache.get_latest_summary(isin_u) or {}
    bid = live.get("bid")
    ask = live.get("ask")
    last = live.get("last")
    prev = live.get("prev_close") if live.get("prev_close") is not None else eod.get("prev_close")

    if quote_mode == "eod":
        if prev is not None:
            return float(prev), "EOD PREV"
        if last is not None:
            return float(last), "LIVE LAST"
        if bid is not None and ask is not None:
            return (float(bid) + float(ask)) / 2.0, "LIVE MID"
        if bid is not None:
            return float(bid), "LIVE BID"
        if ask is not None:
            return float(ask), "LIVE ASK"
        return None, "UNPRICED"

    if quote_mode == "mid":
        if bid is not None and ask is not None:
            return (float(bid) + float(ask)) / 2.0, "LIVE MID"
        if last is not None:
            return float(last), "LIVE LAST"
        if bid is not None:
            return float(bid), "LIVE BID"
        if ask is not None:
            return float(ask), "LIVE ASK"
        if prev is not None:
            return float(prev), "EOD PREV"
        return None, "UNPRICED"

    # Executable mode: Sell hits Bid; Buy lifts Ask
    if side == "sell":
        if bid is not None:
            return float(bid), "LIVE BID"
        if last is not None:
            return float(last), "LIVE LAST"
        if ask is not None:
            return float(ask), "LIVE ASK (1-SIDED)"
        if prev is not None:
            return float(prev), "EOD PREV"
        return None, "UNPRICED"

    if ask is not None:
        return float(ask), "LIVE ASK"
    if last is not None:
        return float(last), "LIVE LAST"
    if bid is not None:
        return float(bid), "LIVE BID (1-SIDED)"
    if prev is not None:
        return float(prev), "EOD PREV"
    return None, "UNPRICED"


@app.post("/v1/analytics/pair")
async def analyze_pair_switch(req: PairSwitchRequest) -> dict[str, Any]:
    """Phase 6.2 Relative-Value Pair / Switch Analyzer (Sell Bond A -> Buy Bond B + aligned 1Y spread history)."""
    sell_u = req.sell_isin.strip().upper()
    buy_u = req.buy_isin.strip().upper()
    parsed_a, _ = await asyncio.to_thread(_resolve_bond_sync, sell_u, allow_remote=True)
    if parsed_a is None:
        raise HTTPException(status_code=404, detail=f"Sell bond ISIN '{sell_u}' not found in bond repository.")
    parsed_b, _ = await asyncio.to_thread(_resolve_bond_sync, buy_u, allow_remote=True)
    if parsed_b is None:
        raise HTTPException(status_code=404, detail=f"Buy bond ISIN '{buy_u}' not found in bond repository.")

    px_a, src_a = _resolve_pair_leg_price(sell_u, "sell", req.quote_mode, req.sell_price)
    px_b, src_b = _resolve_pair_leg_price(buy_u, "buy", req.quote_mode, req.buy_price)
    if px_a is None:
        raise HTTPException(
            status_code=422,
            detail=f"No live or cached EOD price available for Sell leg {sell_u}. Enter a manual Sell Price or run an EOD sweep.",
        )
    if px_b is None:
        raise HTTPException(
            status_code=422,
            detail=f"No live or cached EOD price available for Buy leg {buy_u}. Enter a manual Buy Price or run an EOD sweep.",
        )

    settle_a = resolve_settlement_date(parsed_a, req.settle_date)
    settle_b = resolve_settlement_date(parsed_b, req.settle_date)

    def _run_pair() -> dict[str, Any]:
        with QL_LOCK:
            switch = compute_pair_switch(
                parsed_sell=parsed_a,
                parsed_buy=parsed_b,
                sell_price=px_a,
                buy_price=px_b,
                settle_sell=settle_a,
                settle_buy=settle_b,
                face_a=req.face_a,
                sizing_mode=req.sizing_mode,
            )
        switch["sell"]["description"] = format_bond_description(parsed_a)
        switch["sell"]["price_source"] = src_a
        switch["buy"]["description"] = format_bond_description(parsed_b)
        switch["buy"]["price_source"] = src_b

        pickup_key_map = {
            "ytm_icma": "ytm_icma_bps",
            "ytm_street": "ytm_street_bps",
            "g_spread": "g_spread_bps",
            "z_spread": "z_spread_bps",
            "price": "clean_price_diff",
        }
        cur_diff = switch["pickup"].get(pickup_key_map[req.metric])
        bars_a = cache.get_history(sell_u, days=req.days)
        bars_b = cache.get_history(buy_u, days=req.days)
        history = compute_pair_history(
            bars_a,
            bars_b,
            metric=req.metric,
            current_diff=cur_diff,
            max_align_gap_days=req.max_align_gap_days,
        )
        switch["quote_mode"] = req.quote_mode
        switch["history"] = history
        return switch

    try:
        return await asyncio.to_thread(_run_pair)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Pair switch calculation failed: {exc}") from exc


@app.post("/v1/analytics/horizon")
async def analyze_horizon_return(req: HorizonRequest) -> dict[str, Any]:
    """Phase 6.3 Horizon & Scenario Total-Return Analysis (TRA) with exact 4-way Original-Face P&L attribution."""
    isin_u = req.isin.strip().upper()
    parsed, _ = await asyncio.to_thread(_resolve_bond_sync, isin_u, allow_remote=True)
    if parsed is None:
        raise HTTPException(status_code=404, detail=f"Bond ISIN '{isin_u}' not found in bond repository.")

    px, px_src = _resolve_pair_leg_price(isin_u, "buy", "mid", req.quote)
    if px is None:
        raise HTTPException(
            status_code=422,
            detail=f"No live or cached EOD price available for {isin_u}. Enter a Starting Clean Price.",
        )

    settle = resolve_settlement_date(parsed, req.settle_date)
    reinv_dec = (req.reinv_rate_pct / 100.0) if req.reinv_rate_pct is not None else None

    def _run_horizon() -> dict[str, Any]:
        with QL_LOCK:
            res = compute_horizon_total_return(
                parsed=parsed,
                settle_date=settle,
                quote_price=px,
                horizon_months=req.horizon_months,
                horizon_date=req.horizon_date,
                reinv_rate_dec=reinv_dec,
                include_rolldown=req.include_rolldown,
                shocks_bps=req.shocks_bps,
                pik_election=req.pik_election,
            )
        res["description"] = format_bond_description(parsed)
        res["price_source"] = px_src
        return res

    try:
        return await asyncio.to_thread(_run_horizon)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Horizon total-return calculation failed: {exc}") from exc


@app.post("/v1/portfolio/analyze")
async def analyze_portfolio(req: PortfolioAnalyzeRequest) -> dict[str, Any]:
    """Phase 6.4 Stateless Local Portfolio Risk & Cashflow Ladder (PORT).

    Holdings are supplied solely by the client (e.g. browser localStorage) — never read from IBKR TWS.
    """
    side_pick: Literal["sell", "buy"] = "sell" if req.quote_mode == "bid" else "buy"
    q_mode: Literal["executable", "mid", "eod"] = "executable" if req.quote_mode == "bid" else req.quote_mode

    prepared: list[dict[str, Any]] = []
    early_skipped: list[dict[str, str]] = []
    for pos in req.positions:
        isin_u = pos.isin.strip().upper()
        parsed, _ = await asyncio.to_thread(_resolve_bond_sync, isin_u, allow_remote=True)
        if parsed is None:
            early_skipped.append({"isin": isin_u, "reason": "XML not found in repository"})
            continue
        px, px_src = _resolve_pair_leg_price(isin_u, side_pick, q_mode, pos.quote)
        if px is None:
            early_skipped.append({"isin": isin_u, "reason": "No live or cached EOD price available"})
            continue
        prepared.append(
            {
                "parsed": parsed,
                "description": format_bond_description(parsed),
                "face_amount": float(pos.face_amount),
                "quote_price": float(px),
                "price_source": px_src,
                "avg_cost": pos.avg_cost,
                "settle_date": resolve_settlement_date(parsed, pos.settle_date),
            }
        )

    def _run_port() -> dict[str, Any]:
        with QL_LOCK:
            res = compute_portfolio_analytics(
                prepared,
                base_currency=req.base_currency,
                include_krd=req.include_krd,
            )
        if early_skipped:
            res["skipped"] = early_skipped + (res.get("skipped") or [])
        return res

    try:
        return await asyncio.to_thread(_run_port)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Portfolio analytics failed: {exc}") from exc


@app.post("/v1/portfolio/trades/analyze")
async def analyze_trade_ledger(req: TradeLedgerAnalyzeRequest) -> dict[str, Any]:
    """Stateless IBKR Flex XML/CSV Fixed-Income FIFO Trade Ledger & P&L Engine.

    Parses uploaded XML/CSV trade files strictly in memory (zero disk persistence,
    zero IBKR TWS account access), filters to BOND/BILL, consolidates TradeCancel
    rebook triplets, infers coupons/amortizations/maturities from ORE XML / QuantLib
    terminal data, and returns Account, Security, and Trade/FIFO-Lot P&L rollups.
    """
    side_pick: Literal["sell", "buy"] = "sell" if req.quote_mode == "bid" else "buy"
    q_mode: Literal["executable", "mid", "eod"] = "executable" if req.quote_mode == "bid" else req.quote_mode

    as_of_dt: date | None = None
    if req.as_of_date:
        try:
            as_of_dt = parse_iso_date(req.as_of_date)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Invalid as_of_date '{req.as_of_date}': {exc}") from exc

    from_dt: date | None = None
    if req.from_date:
        try:
            from_dt = parse_iso_date(req.from_date)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Invalid from_date '{req.from_date}': {exc}") from exc
    if from_dt is not None and as_of_dt is not None and from_dt > as_of_dt:
        raise HTTPException(status_code=422, detail="from_date must be on or before as_of_date")

    file_payloads = [{"filename": f.filename, "content": f.content} for f in req.files]
    is_historical_as_of = as_of_dt is not None and as_of_dt < date.today()

    def _quote_resolver(isin_u: str) -> tuple[float | None, str]:
        if is_historical_as_of and as_of_dt is not None:
            snap = cache.get_history_snapshot([isin_u], as_of_dt.isoformat(), tolerance_days=14)
            bar = snap.get(isin_u)
            if bar and bar.get("close") is not None and float(bar["close"]) > 0:
                return float(bar["close"]), f"HIST EOD ({bar.get('bar_date', as_of_dt.isoformat())})"
        return _resolve_pair_leg_price(isin_u, side_pick, q_mode, None)

    def _run_ledger() -> dict[str, Any]:
        with QL_LOCK:
            return analyze_trade_files(
                files=file_payloads,
                repo_getter=repo.get,
                quote_resolver=_quote_resolver,
                as_of_date=as_of_dt,
                from_date=from_dt,
                base_currency=req.base_currency,
                rf_mode=req.rf_mode,
            )

    try:
        return await asyncio.to_thread(_run_ledger)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Trade ledger P&L analysis failed: {exc}") from exc


@app.post("/v1/portfolio/trades/evolution")
async def analyze_trade_evolution(req: TradeEvolutionRequest) -> dict[str, Any]:
    """Daily P&L and (for a single security) Clean Price evolution with trade/coupon/maturity markers."""
    side_pick: Literal["sell", "buy"] = "sell" if req.quote_mode == "bid" else "buy"
    q_mode: Literal["executable", "mid", "eod"] = "executable" if req.quote_mode == "bid" else req.quote_mode

    as_of_dt: date | None = None
    if req.as_of_date:
        try:
            as_of_dt = parse_iso_date(req.as_of_date)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Invalid as_of_date '{req.as_of_date}': {exc}") from exc

    from_dt: date | None = None
    if req.from_date:
        try:
            from_dt = parse_iso_date(req.from_date)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"Invalid from_date '{req.from_date}': {exc}") from exc

    file_payloads = [{"filename": f.filename, "content": f.content} for f in req.files]
    is_historical_as_of = as_of_dt is not None and as_of_dt < date.today()

    def _quote_resolver(isin_u: str) -> tuple[float | None, str]:
        if is_historical_as_of and as_of_dt is not None:
            snap = cache.get_history_snapshot([isin_u], as_of_dt.isoformat(), tolerance_days=14)
            bar = snap.get(isin_u)
            if bar and bar.get("close") is not None and float(bar["close"]) > 0:
                return float(bar["close"]), f"HIST EOD ({bar.get('bar_date', as_of_dt.isoformat())})"
        return _resolve_pair_leg_price(isin_u, side_pick, q_mode, None)

    def _history_getter(isin_u: str) -> list[dict[str, Any]]:
        return cache.get_history(isin_u, days=1825)

    def _run_evo() -> dict[str, Any]:
        with QL_LOCK:
            return compute_trade_evolution(
                files=file_payloads,
                repo_getter=repo.get,
                history_getter=_history_getter,
                quote_resolver=_quote_resolver,
                account_id=req.account_id,
                isin=req.isin,
                asset_class=req.asset_class,
                from_date=from_dt,
                as_of_date=as_of_dt,
                base_currency=req.base_currency,
                rf_mode=req.rf_mode,
            )

    try:
        return await asyncio.to_thread(_run_evo)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Trade evolution calculation failed: {exc}") from exc


# ---------------------------------------------------------------------------
# External Dealer CSV EOD Price Import
# ---------------------------------------------------------------------------
@app.post("/v1/eod/import-csv")
async def import_eod_csv_endpoint(req: EodCsvImportRequest) -> dict[str, Any]:
    """Import external dealer-run EOD CSV quotes, solve QuantLib YTM/ModDur/Spreads, and persist to SQLite."""
    try:
        parsed_rows = parse_eod_csv(req.csv_text, default_isin=req.default_isin, default_source=req.source)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    by_isin: dict[str, list[dict[str, Any]]] = {}
    for row in parsed_rows:
        by_isin.setdefault(row["isin"], []).append(row)

    def _solve_and_store() -> dict[str, Any]:
        imported_bars = 0
        imported_isins: list[str] = []
        skipped_isins: list[dict[str, str]] = []
        resolved_map: dict[str, ParsedBond | None] = {
            isin_u: _resolve_bond_sync(isin_u)[0] for isin_u in sorted(by_isin.keys())
        }
        with QL_LOCK:
            for isin_u, rows in sorted(by_isin.items()):
                parsed = resolved_map.get(isin_u)
                if parsed is None:
                    skipped_isins.append({"isin": isin_u, "reason": "Bond XML not found in local catalog or active XML service"})
                    continue
                rows_sorted = sorted(rows, key=lambda r: r["bar_date"])
                guess = 0.10
                solved_bars: list[dict[str, Any]] = []
                for r in rows_sorted:
                    b = compute_eod_bar_analytics(
                        parsed,
                        bar_date=r["bar_date"],
                        close_px=float(r["close"]),
                        open_px=r.get("open"),
                        high_px=r.get("high"),
                        low_px=r.get("low"),
                        what_to_show="CSV_IMPORT",
                        source=r.get("source") or req.source,
                        guess=guess,
                    )
                    if "_ytm_dec" in b:
                        guess = float(b.pop("_ytm_dec"))
                    solved_bars.append(b)
                if solved_bars:
                    cache.upsert_eod_bars(isin_u, solved_bars)
                    imported_bars += len(solved_bars)
                    imported_isins.append(isin_u)
        sig = _refresh_summary_signals(force=False)
        return {
            "status": "ok",
            "imported_bars": imported_bars,
            "imported_isins": imported_isins,
            "skipped": skipped_isins,
            "signals": sig,
        }

    result = await asyncio.to_thread(_solve_and_store)
    for isin_u in result["imported_isins"]:
        await hub._push_eod_refresh(isin_u)
    return result


# ---------------------------------------------------------------------------
# Stateless ORE XML Validation Oracle & Ephemeral Paid XML Service Bridge
# ---------------------------------------------------------------------------
class BondValidateRequest(BaseModel):
    xml: str = Field(..., description="Raw ORE <ReferenceData> XML content (any of the 11 supported structures)")
    filename: str | None = Field(None, description="Optional canonical filename to check -{ISIN}.xml suffix")
    preview_price: float | None = Field(None, description="Optional clean price per 100 for live QuantLib preview")
    preview_settle_date: str | None = Field(None, description="Optional ISO YYYY-MM-DD settlement date for preview")


class XmlServiceSessionRequest(BaseModel):
    base_url: str = Field(..., description="External Bond XML Service URL (e.g. http://127.0.0.1:8100)")
    api_key: str = Field("", description="Optional session API key (stored strictly in process RAM, never on disk)")


class XmlServiceMissingBondRequest(BaseModel):
    isin: str = Field(..., description="12-character Bond ISIN to request from the external XML Service")
    note: str | None = Field(None, description="Optional context (issuer, maturity, coupon)")


@app.post("/v1/bonds/validate")
async def validate_raw_ore_xml_endpoint(req: BondValidateRequest) -> dict[str, Any]:
    """Statelessly validate any raw ORE bond XML in RAM (Layer-1 XSD + Layer-2 QuantLib, zero disk writes)."""
    def _validate_sync() -> dict[str, Any]:
        with QL_LOCK:
            parsed = parse_ore_bond_xml(req.xml, filename=req.filename)
            settle_iso = resolve_settlement_date(parsed, req.preview_settle_date)
            redemptions = sum(float(cf.amount()) for cf in parsed.bond.redemptions())
            cf_count = len(list(parsed.bond.cashflows()))
            st = compute_daily_static(parsed, settle_iso)
            preview = None
            if req.preview_price is not None:
                preview = add_metric_aliases(
                    analyze_from_price(parsed, settle_date=settle_iso, quote_price=float(req.preview_price))
                )
            return {
                "isin": parsed.isin,
                "issuer_id": parsed.issuer_id,
                "sub_type": parsed.sub_type,
                "currency": parsed.currency,
                "issue_date": parsed.issue_date.isoformat(),
                "maturity_date": "PERP" if parsed.is_perpetual or parsed.maturity_date is None else parsed.maturity_date.isoformat(),
                "leg_type": parsed.leg_type,
                "day_counter": parsed.day_counter_name,
                "settlement_days": parsed.settlement_days,
                "description": format_bond_description(parsed),
                "cashflow_count": cf_count,
                "redemptions_sum": round(redemptions, 6),
                "validation": {
                    "status": parsed.validation.status,
                    "errors": parsed.validation.errors,
                    "warnings": parsed.validation.warnings,
                },
                "daily_static": st,
                "preview": preview,
                "already_in_local_repo": parsed.isin.upper() in repo.curated_isins or parsed.isin.upper() in repo.treasury_sync_isins,
            }

    try:
        return await asyncio.to_thread(_validate_sync)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/v1/xml-service/status")
async def get_xml_service_status(probe: bool = Query(False, description="Optionally ping /v1/health on remote XML service")) -> dict[str, Any]:
    """Return optional remote XML Service status without crashing when unconfigured or offline."""
    snap = xml_service.status_snapshot()
    snap["ephemeral_bonds_loaded"] = len(repo.ephemeral_isins)
    snap["ephemeral_isins"] = sorted(repo.ephemeral_isins)
    if probe and xml_service.is_configured:
        res = await asyncio.to_thread(xml_service.probe_health)
        snap["reachable"] = res.ok
        snap["status"] = "connected" if res.ok else res.status
        snap["remote_health"] = res.data if res.ok else None
        snap["error"] = res.error
    return snap


@app.post("/v1/xml-service/session")
async def configure_xml_service_session(req: XmlServiceSessionRequest) -> dict[str, Any]:
    """Configure remote XML Service URL & API key strictly in RAM for the current session.

    Always evicts previously loaded ephemeral bonds so switching accounts/keys/tiers
    never retains prior session entitlements in RAM.
    """
    try:
        snap = xml_service.configure_session(req.base_url, req.api_key)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    cleared = _evict_ephemeral_session_bonds()
    probe = await asyncio.to_thread(xml_service.probe_health)
    snap["reachable"] = probe.ok
    snap["status"] = "connected" if probe.ok else probe.status
    snap["error"] = probe.error
    snap["cleared_ephemeral_count"] = len(cleared)
    snap["ephemeral_bonds_loaded"] = len(repo.ephemeral_isins)
    return snap


@app.delete("/v1/xml-service/session")
async def clear_xml_service_session() -> dict[str, Any]:
    """End remote XML Service session: wipe credentials & evict all ephemeral remote bonds from RAM."""
    removed = _evict_ephemeral_session_bonds()
    xml_service.clear_session()
    return {
        "status": "cleared",
        "cleared_ephemeral_count": len(removed),
        "cleared_ephemeral_isins": removed,
        "xml_service_configured": xml_service.is_configured,
    }


@app.get("/v1/xml-service/catalog")
async def search_remote_xml_catalog(
    q: str = Query("", description="Optional ISIN / issuer / description filter"),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    """Search remote XML Service catalog; degrades gracefully when unconfigured, offline, or unauthorized."""
    if not xml_service.is_configured:
        return {
            "available": False,
            "status": "unconfigured",
            "items": [],
            "error": "XML Service is not configured. Running in local-only mode.",
        }
    res = await asyncio.to_thread(xml_service.search_catalog, q, limit)
    if not res.ok:
        return {
            "available": False,
            "status": res.status,
            "http_code": res.http_code,
            "items": [],
            "error": res.error,
        }
    raw_items = (res.data or {}).get("items") or (res.data or {}).get("bonds") or []
    enriched = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        isin_u = str(item.get("isin") or "").strip().upper()
        enriched.append(
            {
                **item,
                "loaded_locally": isin_u in repo.curated_isins or isin_u in repo.treasury_sync_isins,
                "loaded_in_session": isin_u in repo.ephemeral_isins,
            }
        )
    return {
        "available": True,
        "status": "ok",
        "count": len(enriched),
        "items": enriched,
    }


@app.post("/v1/xml-service/fetch/{isin}")
async def fetch_ephemeral_remote_bond(isin: str) -> dict[str, Any]:
    """Fetch a bond's ORE XML from the remote XML Service strictly into RAM (never saved to disk)."""
    isin_u = isin.strip().upper()
    if isin_u in repo.curated_isins or isin_u in repo.treasury_sync_isins:
        return {
            "status": "already_local",
            "ephemeral": False,
            "isin": isin_u,
            "bond": repo.get_static(isin_u),
        }
    if not xml_service.is_configured:
        raise HTTPException(
            status_code=503,
            detail="XML Service is not configured. Running in local-only mode.",
        )

    def _locked_fetch() -> dict[str, Any]:
        with _get_remote_fetch_lock(isin_u):
            if isin_u in repo.ephemeral_isins and repo.get(isin_u) is not None:
                return {
                    "status": "already_in_session",
                    "ephemeral": True,
                    "isin": isin_u,
                    "bond": repo.get_static(isin_u),
                    "quota": None,
                }
            res = xml_service.fetch_bond_xml(isin_u)
            if not res.ok:
                code_map = {
                    "unauthorized": 401,
                    "forbidden": 403,
                    "not_found": 404,
                    "quota_exceeded": 429,
                    "unreachable": 503,
                    "unconfigured": 503,
                }
                raise HTTPException(
                    status_code=code_map.get(res.status, 502),
                    detail=res.error or f"Remote XML Service returned {res.status}",
                )
            payload = res.data or {}
            xml_str = payload.get("xml")
            if not isinstance(xml_str, str) or not xml_str.strip():
                raise HTTPException(status_code=502, detail="Remote XML Service returned empty XML content.")
            try:
                with QL_LOCK:
                    parsed = parse_ore_bond_xml(xml_str, filename=payload.get("filename"))
                static_entry = repo.register_ephemeral_bond(parsed)
            except Exception as exc:
                raise HTTPException(status_code=422, detail=f"Remote XML validation failed: {exc}") from exc
            return {
                "status": "loaded_ephemeral",
                "ephemeral": True,
                "isin": static_entry["isin"],
                "bond": static_entry,
                "quota": payload.get("quota"),
            }

    return await asyncio.to_thread(_locked_fetch)


@app.post("/v1/xml-service/request", status_code=202)
async def request_missing_bond_from_xml_service(req: XmlServiceMissingBondRequest) -> dict[str, Any]:
    """Ask the external XML Service to research/generate a missing ISIN (non-blocking async request)."""
    if not xml_service.is_configured:
        raise HTTPException(
            status_code=503,
            detail="XML Service is not configured. Running in local-only mode.",
        )
    res = await asyncio.to_thread(xml_service.request_missing_bond, req.isin, note=req.note)
    if not res.ok:
        code_map = {
            "unauthorized": 401,
            "forbidden": 403,
            "quota_exceeded": 429,
            "unreachable": 503,
        }
        raise HTTPException(
            status_code=code_map.get(res.status, 502),
            detail=res.error or f"Remote XML Service returned {res.status}",
        )
    return res.data or {"status": "queued", "isin": req.isin.strip().upper()}


@app.get("/v1/xml-service/request/{request_id}")
async def get_missing_bond_request_status(request_id: str) -> dict[str, Any]:
    """Check status of a missing-ISIN request submitted to the external XML Service."""
    if not xml_service.is_configured:
        raise HTTPException(status_code=503, detail="XML Service is not configured.")
    res = await asyncio.to_thread(xml_service.get_request_status, request_id)
    if not res.ok:
        code_map = {"unauthorized": 401, "forbidden": 403, "not_found": 404, "unreachable": 503}
        raise HTTPException(status_code=code_map.get(res.status, 502), detail=res.error or res.status)
    return res.data or {}


@app.websocket("/v1/stream/analytics")
async def stream_analytics(ws: WebSocket) -> None:
    await hub.register(ws)
    try:
        while True:
            msg = await ws.receive_json()
            action = msg.get("action")
            if action == "subscribe":
                await hub.subscribe(ws, msg.get("isins") or [])
    except WebSocketDisconnect:
        await hub.unregister(ws)
    except Exception:
        await hub.unregister(ws)


def main() -> None:
    import argparse
    import uvicorn

    parser = argparse.ArgumentParser(description="Run Open Bond Terminal API + Live Dashboard.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    parser.add_argument("--mock", action="store_true", help="Use offline mock price feed instead of TWS")
    args = parser.parse_args()

    if args.mock:
        hub.mode = "mock"

    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()

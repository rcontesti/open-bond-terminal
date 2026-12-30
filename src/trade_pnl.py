"""IBKR Flex Query Fixed-Income Trade Parser & FIFO P&L Engine.

Parses IBKR Flex Query XML (<FlexQueryResponse> / <Trade>) and CSV/TSV trade
exports, filters strictly to Fixed Income (AssetClass in {'BOND', 'BILL'}),
consolidates IBKR TradeCancel + Rebook triplets without losing commissions,
infers contractual coupons, principal amortizations, and maturity redemptions
directly from the terminal's ORE XML / QuantLib catalog (with transparent
fallback inference for matured T-Bills and uncataloged bonds), and computes
exact FIFO lot-level Realized, Unrealized, and Total Economic P&L rolled up by:
  1. Account (ClientAccountID / AccountAlias + All Accounts Combined)
  2. Security (ISIN)
  3. Trade & FIFO Matched/Open Lot Ledger

All processing is strictly stateless and local — no trade or account data is
persisted to disk or sent to IBKR TWS.
"""

from __future__ import annotations

import csv
import io
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Literal

import ORE
from lxml import etree

from bond_parser import (
    ParsedBond,
    _fx_rate_to_base,
    _prepare_floating_bond,
    _restore_fixing_overrides,
    analyze_from_price,
    parse_iso_date,
    to_ql_date,
)
from fixing_store import FixingStore, get_default_fixing_store

FI_ASSET_CLASSES = {"BOND", "BILL"}
VALID_TX_TYPES = {"EXCHTRADE", "TRADECANCEL", "BOOKTRADE"}

# XML attribute -> canonical field mapping (also handles CSV header variants)
_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "account_id": ("accountId", "ClientAccountID", "AccountID", "Account"),
    "account_alias": ("acctAlias", "AccountAlias", "Alias"),
    "symbol": ("symbol", "Symbol"),
    "description": ("description", "Description"),
    "quantity": ("quantity", "Quantity"),
    "trade_price": ("tradePrice", "TradePrice", "Price"),
    "trade_money": ("tradeMoney", "TradeMoney"),
    "proceeds": ("proceeds", "Proceeds"),
    "taxes": ("taxes", "Taxes"),
    "commission": ("ibCommission", "IBCommission", "Commission"),
    "commission_ccy": ("ibCommissionCurrency", "IBCommissionCurrency"),
    "currency": ("currency", "CurrencyPrimary", "Currency"),
    "net_cash": ("netCash", "NetCash"),
    "close_price": ("closePrice", "ClosePrice"),
    "open_close": ("openCloseIndicator", "Open/CloseIndicator"),
    "notes": ("notes", "Notes/Codes", "Notes"),
    "cost_basis": ("cost", "CostBasis"),
    "fifo_pnl_realized": ("fifoPnlRealized", "FifoPnlRealized"),
    "mtm_pnl": ("mtmPnl", "MtmPnl"),
    "order_type": ("orderType", "OrderType"),
    "security_id": ("securityID", "SecurityID"),
    "cusip": ("cusip", "CUSIP"),
    "isin": ("isin", "ISIN"),
    "date_time": ("dateTime", "DateTime"),
    "accrued_interest": ("accruedInt", "AccruedInterest"),
    "trade_date": ("tradeDate", "TradeDate"),
    "settle_date": ("settleDateTarget", "SettleDateTarget", "settleDate", "SettleDate"),
    "principal_factor": ("principalAdjustFactor", "PrincipalAdjustFactor"),
    "transaction_type": ("transactionType", "TransactionType"),
    "asset_class": ("assetCategory", "AssetClass"),
    "sub_category": ("subCategory", "SubCategory"),
    "level_of_detail": ("levelOfDetail", "LevelOfDetail"),
    "trade_id": ("tradeID", "TradeID", "ibExecID", "IBExecID"),
    "conid": ("conid", "Conid", "ConID"),
    "report_date": ("reportDate", "ReportDate"),
    "action_description": ("actionDescription", "ActionDescription"),
    "ca_type": ("type", "Type", "ActionType"),
    "transaction_id": ("transactionID", "TransactionID"),
    "action_id": ("actionID", "ActionID"),
    "amount": ("amount", "Amount"),
    "value": ("value", "Value"),
    "code": ("code", "Code"),
    "dividend_type": ("dividendType", "DividendType"),
}

VALID_CA_TYPES = {"TM", "BM", "TO", "BC", "TC", "IC", "DI", "ED", "RI", "FS", "RS", "SO"}

_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_DATE_MDY_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{2,4})\b")
_COUPON_FRAC_RE = re.compile(
    r"(?:^|\s)(\d{1,2})(?:\s+(\d{1,2})/(\d{1,2})|\.(\d{1,4}))?\s+\d{1,2}/\d{1,2}/\d{2,4}\b"
)


@dataclass
class RawTradeRow:
    account_id: str
    account_alias: str
    symbol: str
    description: str
    isin: str
    cusip: str
    asset_class: Literal["BOND", "BILL"]
    sub_category: str
    transaction_type: str
    notes: str
    trade_date: date
    date_time: str
    settle_date_override: date | None
    quantity: float
    trade_price: float
    trade_money: float
    proceeds: float
    taxes: float
    commission: float
    currency: str
    net_cash: float
    close_price: float | None
    accrued_interest: float
    principal_factor: float
    trade_id: str = ""
    was_rebooked: bool = False
    raw_count: int = 1

    def dedup_key(self) -> tuple[Any, ...]:
        if self.trade_id:
            return (self.account_id, self.isin, self.trade_id, self.transaction_type)
        return (
            self.account_id,
            self.isin,
            self.date_time or self.trade_date.isoformat(),
            self.transaction_type.upper(),
            round(self.quantity, 4),
            round(self.proceeds, 6),
            round(self.commission, 6),
            round(self.accrued_interest, 6),
        )


@dataclass
class RawCorporateAction:
    account_id: str
    account_alias: str
    symbol: str
    description: str
    action_description: str
    isin: str
    cusip: str
    conid: str
    asset_class: Literal["BOND", "BILL"]
    sub_category: str
    currency: str
    ca_type: str  # TM, BM, TO, BC, TC, IC, DI, etc.
    report_date: date
    date_time: str
    quantity: float
    proceeds: float
    amount: float
    value: float
    principal_factor: float
    transaction_id: str = ""
    action_id: str = ""
    code: str = ""

    def dedup_key(self) -> tuple[Any, ...]:
        if self.transaction_id:
            return (self.account_id, self.isin, self.transaction_id, self.ca_type)
        return (
            self.account_id,
            self.isin,
            self.action_id,
            self.report_date.isoformat(),
            self.ca_type,
            round(self.quantity, 4),
            round(self.proceeds, 6),
        )


@dataclass
class ResolvedCorporateAction:
    account_id: str
    account_alias: str
    isin: str  # Original bond ISIN (after collapsing TO -> contra ISIN -> BM)
    symbol: str
    description: str
    action_description: str
    asset_class: Literal["BOND", "BILL"]
    currency: str
    ca_kind: Literal["MATURITY", "CALL", "TENDER", "DEFAULT"]
    raw_ca_type: str
    report_date: date
    date_time: str
    face_closed: float  # positive face amount closed
    proceeds: float  # positive cash principal + premium received
    effective_price: float  # clean price per 100 current face
    principal_factor: float
    action_id: str = ""
    contra_isin: str | None = None
    tender_transfer_date: date | None = None


@dataclass
class RawCashTransaction:
    account_id: str
    account_alias: str
    symbol: str
    description: str
    isin: str
    cusip: str
    conid: str
    asset_class: Literal["BOND", "BILL"]
    sub_category: str
    currency: str
    cash_type: str
    dividend_type: str
    cash_kind: Literal["COUPON", "AMORT", "TAX", "FEE"]
    settle_date: date
    report_date: date
    date_time: str
    amount: float
    principal_factor: float | None = None
    transaction_id: str = ""
    action_id: str = ""
    trade_id: str = ""

    def dedup_key(self) -> tuple[Any, ...]:
        if self.transaction_id:
            return (self.account_id, self.isin, self.transaction_id, self.cash_kind)
        return (
            self.account_id,
            self.isin,
            self.settle_date.isoformat(),
            self.cash_kind,
            round(self.amount, 6),
            self.action_id,
        )


@dataclass
class ResolvedCashEvent:
    account_id: str
    account_alias: str
    isin: str  # Original bond ISIN (after re-homing any contra '- TENDER' ISIN)
    symbol: str
    description: str
    asset_class: Literal["BOND", "BILL"]
    currency: str
    settle_date: date
    coupon_cash: float = 0.0
    amort_cash: float = 0.0
    tax_fee_cash: float = 0.0  # signed (typically negative)
    post_factor: float | None = None
    contra_isin: str | None = None
    row_count: int = 1


@dataclass
class ScheduledCashflow:
    cf_date: date
    coupon_per_100: float = 0.0
    principal_per_100: float = 0.0


@dataclass
class SecurityTerminalInfo:
    isin: str
    symbol: str
    description: str
    asset_class: Literal["BOND", "BILL"]
    currency: str
    schedule_source: Literal["ORE", "TBILL_PARSED", "EST_DESC", "NONE"]
    has_ore_xml: bool
    maturity_date: date | None
    is_perpetual: bool
    settlement_days: int
    cashflows: list[ScheduledCashflow] = field(default_factory=list)
    current_clean_price: float | None = None
    price_source: str = "UNPRICED"
    current_factor: float = 1.0
    current_accrued_orig: float = 0.0
    as_of_settle_date: date | None = None
    inferred_coupon_pct: float | None = None
    note: str | None = None


@dataclass
class OpenLot:
    lot_id: str
    account_id: str
    account_alias: str
    isin: str
    open_trade_date: date
    open_settle_date: date
    open_date_time: str
    orig_face_open: float
    orig_face_remaining: float
    buy_price: float
    buy_factor: float
    current_factor: float
    remaining_buy_proceeds: float  # negative cash
    remaining_buy_accrued: float  # negative cash
    remaining_buy_fees: float  # negative cash (commission + taxes)
    accumulated_coupons: float = 0.0  # positive cash earned while held
    accumulated_amort_pnl: float = 0.0  # realized clean gain/loss on partial amortizations
    coupon_events: list[dict[str, Any]] = field(default_factory=list)
    cash_events: list[tuple[date, float]] = field(default_factory=list)  # (payment_date, cash_returned)


def _to_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    s = str(val).strip().replace(",", "")
    if not s or s in {"-", "—", "N/A", "nan", "NaN"}:
        return default
    try:
        v = float(s)
        return v if math.isfinite(v) else default
    except ValueError:
        return default


def _to_opt_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", "")
    if not s or s in {"-", "—", "N/A", "nan", "NaN"}:
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _parse_ibkr_date(raw: Any) -> date | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s.upper() == "MULTI":
        return None
    if ";" in s:
        s = s.split(";", 1)[0].strip()
    if len(s) == 8 and s.isdigit():
        try:
            return date(int(s[0:4]), int(s[4:6]), int(s[6:8]))
        except ValueError:
            return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    m = _DATE_MDY_RE.search(s)
    if m:
        mm, dd, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if yy < 100:
            yy += 2000 if yy < 80 else 1900
        try:
            return date(yy, mm, dd)
        except ValueError:
            return None
    return None


def _get_field(row: dict[str, Any], canonical: str) -> str:
    for alias in _FIELD_ALIASES[canonical]:
        if alias in row and row[alias] is not None:
            v = str(row[alias]).strip()
            if v != "":
                return v
    # Case-insensitive fallback
    lower_map = {str(k).strip().lower(): v for k, v in row.items() if k is not None}
    for alias in _FIELD_ALIASES[canonical]:
        v = lower_map.get(alias.lower())
        if v is not None:
            sv = str(v).strip()
            if sv != "":
                return sv
    return ""


def _resolve_isin(row: dict[str, Any]) -> str:
    isin = _get_field(row, "isin").upper()
    if _ISIN_RE.match(isin):
        return isin
    sec_id = _get_field(row, "security_id").upper()
    if _ISIN_RE.match(sec_id):
        return sec_id
    if isin:
        return isin
    cusip = _get_field(row, "cusip").upper()
    if cusip:
        return cusip
    return _get_field(row, "symbol").upper()


def _normalize_row(row: dict[str, Any], stats: dict[str, int]) -> RawTradeRow | None:
    lod = _get_field(row, "level_of_detail").upper()
    if lod and lod not in {"EXECUTION", "TRADE"}:
        stats["summary_rows_skipped"] += 1
        return None

    tx_type = _get_field(row, "transaction_type")
    if not tx_type:
        stats["summary_rows_skipped"] += 1
        return None

    tx_upper = tx_type.upper()
    if tx_upper not in VALID_TX_TYPES:
        stats["other_tx_skipped"] += 1
        return None

    asset = _get_field(row, "asset_class").upper()
    if asset not in FI_ASSET_CLASSES:
        stats["non_fi_rows_skipped"] += 1
        return None

    td = _parse_ibkr_date(_get_field(row, "trade_date")) or _parse_ibkr_date(_get_field(row, "date_time"))
    if td is None:
        stats["invalid_rows_skipped"] += 1
        return None

    qty = _to_float(_get_field(row, "quantity"), 0.0)
    if abs(qty) <= 1e-9:
        stats["invalid_rows_skipped"] += 1
        return None

    isin = _resolve_isin(row)
    if not isin:
        stats["invalid_rows_skipped"] += 1
        return None

    account_id = _get_field(row, "account_id") or "DEFAULT"
    account_alias = _get_field(row, "account_alias")
    symbol = _get_field(row, "symbol") or isin
    desc = _get_field(row, "description") or symbol
    cusip = _get_field(row, "cusip").upper()
    sub_cat = _get_field(row, "sub_category")
    notes = _get_field(row, "notes")
    dt_str = _get_field(row, "date_time") or td.strftime("%Y%m%d")
    settle_ov = _parse_ibkr_date(_get_field(row, "settle_date"))

    trade_price = _to_float(_get_field(row, "trade_price"), 0.0)
    factor_raw = _to_opt_float(_get_field(row, "principal_factor"))
    factor = factor_raw if (factor_raw is not None and factor_raw > 0) else 1.0

    trade_money = _to_float(_get_field(row, "trade_money"), qty * (trade_price / 100.0) * factor)
    proceeds_raw = _to_opt_float(_get_field(row, "proceeds"))
    proceeds = proceeds_raw if proceeds_raw is not None else -trade_money
    taxes = _to_float(_get_field(row, "taxes"), 0.0)
    commission = _to_float(_get_field(row, "commission"), 0.0)
    net_cash_raw = _to_opt_float(_get_field(row, "net_cash"))
    net_cash = net_cash_raw if net_cash_raw is not None else (proceeds + commission + taxes)
    close_price = _to_opt_float(_get_field(row, "close_price"))
    accrued = _to_float(_get_field(row, "accrued_interest"), 0.0)
    ccy = (_get_field(row, "currency") or _get_field(row, "commission_ccy") or "USD").upper()
    trade_id = _get_field(row, "trade_id")

    return RawTradeRow(
        account_id=account_id,
        account_alias=account_alias,
        symbol=symbol,
        description=desc,
        isin=isin,
        cusip=cusip,
        asset_class="BILL" if asset == "BILL" else "BOND",
        sub_category=sub_cat,
        transaction_type=tx_type,
        notes=notes,
        trade_date=td,
        date_time=dt_str,
        settle_date_override=settle_ov,
        quantity=qty,
        trade_price=trade_price,
        trade_money=trade_money,
        proceeds=proceeds,
        taxes=taxes,
        commission=commission,
        currency=ccy,
        net_cash=net_cash,
        close_price=close_price,
        accrued_interest=accrued,
        principal_factor=factor,
        trade_id=trade_id,
    )


def _normalize_ca_row(row: dict[str, Any], stats: dict[str, Any]) -> RawCorporateAction | None:
    lod = _get_field(row, "level_of_detail").upper()
    if lod and lod not in {"DETAIL", "EXECUTION"}:
        stats["summary_rows_skipped"] += 1
        return None

    asset = _get_field(row, "asset_class").upper()
    if asset not in FI_ASSET_CLASSES:
        stats["non_fi_ca_skipped"] = stats.get("non_fi_ca_skipped", 0) + 1
        return None

    ca_type = _get_field(row, "ca_type").upper()
    if not ca_type:
        return None

    rep_d = _parse_ibkr_date(_get_field(row, "report_date")) or _parse_ibkr_date(_get_field(row, "date_time"))
    if rep_d is None:
        return None

    qty = _to_float(_get_field(row, "quantity"), 0.0)
    proceeds = _to_float(_get_field(row, "proceeds"), 0.0)
    amount = _to_float(_get_field(row, "amount"), 0.0)
    value = _to_float(_get_field(row, "value"), 0.0)
    if abs(qty) <= 1e-9 and abs(proceeds) <= 1e-9:
        return None

    isin = _resolve_isin(row)
    if not isin:
        return None

    factor_raw = _to_opt_float(_get_field(row, "principal_factor"))
    factor = factor_raw if (factor_raw is not None and factor_raw > 0) else 1.0
    desc = _get_field(row, "description") or _get_field(row, "action_description") or isin
    act_desc = _get_field(row, "action_description") or desc

    return RawCorporateAction(
        account_id=_get_field(row, "account_id") or "DEFAULT",
        account_alias=_get_field(row, "account_alias"),
        symbol=_get_field(row, "symbol") or isin,
        description=desc,
        action_description=act_desc,
        isin=isin,
        cusip=_get_field(row, "cusip").upper(),
        conid=_get_field(row, "conid"),
        asset_class="BILL" if asset == "BILL" else "BOND",
        sub_category=_get_field(row, "sub_category"),
        currency=(_get_field(row, "currency") or "USD").upper(),
        ca_type=ca_type,
        report_date=rep_d,
        date_time=_get_field(row, "date_time") or rep_d.strftime("%Y%m%d"),
        quantity=qty,
        proceeds=proceeds,
        amount=amount,
        value=value,
        principal_factor=factor,
        transaction_id=_get_field(row, "transaction_id"),
        action_id=_get_field(row, "action_id"),
        code=_get_field(row, "code"),
    )


def _normalize_cash_row(row: dict[str, Any], stats: dict[str, Any]) -> RawCashTransaction | None:
    lod = _get_field(row, "level_of_detail").upper()
    if lod and lod not in {"DETAIL", "EXECUTION"}:
        stats["summary_rows_skipped"] += 1
        return None

    asset = _get_field(row, "asset_class").upper()
    if asset not in FI_ASSET_CLASSES:
        stats["non_fi_cash_skipped"] = stats.get("non_fi_cash_skipped", 0) + 1
        return None

    desc = _get_field(row, "description")
    desc_u = desc.upper()
    trade_id = _get_field(row, "trade_id")
    # CRITICAL: Trade-linked accrued interest rows are already booked inside <Trade accruedInt>
    if trade_id or "PURCHASE ACCRUED INT" in desc_u or "SOLD ACCRUED INT" in desc_u:
        stats["trade_accrued_cash_skipped"] = stats.get("trade_accrued_cash_skipped", 0) + 1
        return None

    cash_type = _get_field(row, "ca_type")
    ct_l = cash_type.strip().lower()
    div_type = _get_field(row, "dividend_type")
    dt_l = div_type.strip().lower()

    cash_kind: Literal["COUPON", "AMORT", "TAX", "FEE"] | None = None
    if ct_l in {"bond interest received", "bond interest paid"}:
        cash_kind = "COUPON"
    elif ct_l == "dividends" and ("partial principal" in dt_l or "partial principal" in desc_u.lower() or "principal payment" in dt_l):
        cash_kind = "AMORT"
    elif ct_l == "withholding tax":
        cash_kind = "TAX"
    elif ct_l == "other fees" or ("fee" in ct_l and "advisor" not in ct_l):
        cash_kind = "FEE"
    else:
        stats["other_cash_skipped"] = stats.get("other_cash_skipped", 0) + 1
        return None

    settle_d = (
        _parse_ibkr_date(_get_field(row, "settle_date"))
        or _parse_ibkr_date(_get_field(row, "report_date"))
        or _parse_ibkr_date(_get_field(row, "date_time"))
    )
    rep_d = _parse_ibkr_date(_get_field(row, "report_date")) or settle_d
    if settle_d is None or rep_d is None:
        return None

    amt = _to_float(_get_field(row, "amount"), 0.0)
    if abs(amt) <= 1e-9:
        return None

    isin = _resolve_isin(row)
    if not isin:
        return None

    fac_raw = _to_opt_float(_get_field(row, "principal_factor"))
    fac = fac_raw if (fac_raw is not None and fac_raw > 0) else None

    return RawCashTransaction(
        account_id=_get_field(row, "account_id") or "DEFAULT",
        account_alias=_get_field(row, "account_alias"),
        symbol=_get_field(row, "symbol") or isin,
        description=desc or isin,
        isin=isin,
        cusip=_get_field(row, "cusip").upper(),
        conid=_get_field(row, "conid"),
        asset_class="BILL" if asset == "BILL" else "BOND",
        sub_category=_get_field(row, "sub_category"),
        currency=(_get_field(row, "currency") or "USD").upper(),
        cash_type=cash_type,
        dividend_type=div_type,
        cash_kind=cash_kind,
        settle_date=settle_d,
        report_date=rep_d,
        date_time=_get_field(row, "date_time") or settle_d.strftime("%Y%m%d"),
        amount=amt,
        principal_factor=fac,
        transaction_id=_get_field(row, "transaction_id"),
        action_id=_get_field(row, "action_id"),
        trade_id=trade_id,
    )


def parse_ibkr_flex_bundle(
    content: str,
    filename: str | None = None,
) -> tuple[
    list[RawTradeRow],
    list[RawCorporateAction],
    dict[str, list[tuple[date, date]]],
    list[RawCashTransaction],
    dict[str, list[tuple[date, date]]],
    dict[str, Any],
]:
    """Parse an IBKR Flex XML or CSV/TSV into FI trades, CorporateActions, CashTransactions & windows."""
    text = (content or "").lstrip("\ufeff").strip()
    stats: dict[str, Any] = {
        "filename": filename or "upload",
        "format": "unknown",
        "total_rows_seen": 0,
        "fi_rows_parsed": 0,
        "fi_ca_parsed": 0,
        "non_fi_ca_skipped": 0,
        "fi_cash_parsed": 0,
        "non_fi_cash_skipped": 0,
        "trade_accrued_cash_skipped": 0,
        "other_cash_skipped": 0,
        "summary_rows_skipped": 0,
        "non_fi_rows_skipped": 0,
        "other_tx_skipped": 0,
        "invalid_rows_skipped": 0,
    }
    ca_windows: dict[str, list[tuple[date, date]]] = defaultdict(list)
    cash_windows: dict[str, list[tuple[date, date]]] = defaultdict(list)
    if not text:
        return [], [], {}, [], {}, stats

    is_xml = (
        text.startswith("<")
        or "<FlexQueryResponse" in text[:400]
        or "<Trade " in text[:400]
        or "<CorporateAction " in text[:400]
        or "<CorporateActions" in text[:400]
        or "<CashTransaction " in text[:400]
        or "<CashTransactions" in text[:400]
    )
    rows: list[RawTradeRow] = []
    ca_rows: list[RawCorporateAction] = []
    cash_rows: list[RawCashTransaction] = []

    if is_xml:
        stats["format"] = "xml"
        parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
        try:
            root = etree.fromstring(text.encode("utf-8"), parser=parser)
        except Exception:
            root = None
        if root is None or (root.tag in {"Trade", "Order", "SymbolSummary", "AssetSummary", "CorporateAction", "CashTransaction"}):
            wrapped = f"<Root>{text}</Root>"
            root = etree.fromstring(wrapped.encode("utf-8"), parser=parser)

        # Record per-account [fromDate, toDate] CorporateActions & CashTransactions coverage windows
        for stmt in root.iter():
            stag = stmt.tag.split("}")[-1] if isinstance(stmt.tag, str) else ""
            if stag != "FlexStatement":
                continue
            aid = str(stmt.attrib.get("accountId") or "").strip()
            fd = _parse_ibkr_date(stmt.attrib.get("fromDate"))
            td = _parse_ibkr_date(stmt.attrib.get("toDate"))
            if not (aid and fd is not None and td is not None):
                continue
            child_tags = {ch.tag.split("}")[-1] for ch in stmt if isinstance(ch.tag, str)}
            if "CorporateActions" in child_tags:
                ca_windows[aid].append((fd, td))
            if "CashTransactions" in child_tags:
                cash_windows[aid].append((fd, td))

        summary_tags = {"AssetSummary", "SymbolSummary", "Order", "Lot", "ClosedLot"}
        for el in root.iter():
            tag = el.tag.split("}")[-1] if isinstance(el.tag, str) else ""
            if tag in summary_tags:
                stats["total_rows_seen"] += 1
                stats["summary_rows_skipped"] += 1
                continue
            if tag == "Trade":
                stats["total_rows_seen"] += 1
                parsed_row = _normalize_row(dict(el.attrib), stats)
                if parsed_row is not None:
                    rows.append(parsed_row)
            elif tag == "CorporateAction":
                stats["total_rows_seen"] += 1
                parsed_ca = _normalize_ca_row(dict(el.attrib), stats)
                if parsed_ca is not None:
                    ca_rows.append(parsed_ca)
            elif tag == "CashTransaction":
                stats["total_rows_seen"] += 1
                parsed_cash = _normalize_cash_row(dict(el.attrib), stats)
                if parsed_cash is not None:
                    cash_rows.append(parsed_cash)
    else:
        stats["format"] = "csv"
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if not lines:
            return [], [], {}, [], {}, stats

        header_line = lines[0]
        if header_line.count("\t") >= 3:
            delim = "\t"
        elif header_line.count(",") >= 3:
            delim = ","
        elif header_line.count(";") >= 3:
            delim = ";"
        else:
            try:
                dialect = csv.Sniffer().sniff("\n".join(lines[:5]), delimiters=",\t;")
                delim = dialect.delimiter
            except csv.Error:
                delim = ","

        reader = csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delim)
        for raw_dict in reader:
            if not raw_dict:
                continue
            first_acct = _get_field(raw_dict, "account_id")
            if first_acct.lower() in {"clientaccountid", "accountid"}:
                continue
            stats["total_rows_seen"] += 1
            ca_t = _get_field(raw_dict, "ca_type")
            tx_t = _get_field(raw_dict, "transaction_type")
            if not tx_t and ca_t.strip().lower() in {"bond interest received", "bond interest paid", "dividends", "withholding tax", "other fees"}:
                parsed_cash = _normalize_cash_row(raw_dict, stats)
                if parsed_cash is not None:
                    cash_rows.append(parsed_cash)
                continue
            if _get_field(raw_dict, "action_id") or (ca_t.upper() in VALID_CA_TYPES and not tx_t):
                parsed_ca = _normalize_ca_row(raw_dict, stats)
                if parsed_ca is not None:
                    ca_rows.append(parsed_ca)
                continue
            parsed_row = _normalize_row(raw_dict, stats)
            if parsed_row is not None:
                rows.append(parsed_row)

    stats["fi_rows_parsed"] = len(rows)
    stats["fi_ca_parsed"] = len(ca_rows)
    stats["fi_cash_parsed"] = len(cash_rows)
    return rows, ca_rows, dict(ca_windows), cash_rows, dict(cash_windows), stats


def parse_ibkr_flex_content(content: str, filename: str | None = None) -> tuple[list[RawTradeRow], dict[str, Any]]:
    """Parse a single IBKR Flex XML or CSV/TSV string into raw Fixed-Income trade rows."""
    rows, _cas, _ca_wins, _cash, _cash_wins, stats = parse_ibkr_flex_bundle(content, filename=filename)
    return rows, stats


def merge_multi_file_cash_transactions(
    file_cash_lists: list[list[RawCashTransaction]],
) -> tuple[list[RawCashTransaction], int]:
    """Deduplicate CashTransaction rows across multiple uploaded files via Counter max-multiplicity."""
    if len(file_cash_lists) <= 1:
        return (file_cash_lists[0] if file_cash_lists else []), 0

    max_counts: Counter[tuple[Any, ...]] = Counter()
    total_before = 0
    for c_list in file_cash_lists:
        total_before += len(c_list)
        c = Counter(x.dedup_key() for x in c_list)
        for k, cnt in c.items():
            if cnt > max_counts[k]:
                max_counts[k] = cnt

    emitted: Counter[tuple[Any, ...]] = Counter()
    merged: list[RawCashTransaction] = []
    for c_list in file_cash_lists:
        for x in c_list:
            k = x.dedup_key()
            if emitted[k] < max_counts[k]:
                emitted[k] += 1
                merged.append(x)
    return merged, total_before - len(merged)


def resolve_cash_transactions(
    raw_cash: list[RawCashTransaction],
    contra_to_orig: dict[tuple[str, str], tuple[str, str, str, date]] | None = None,
) -> tuple[list[ResolvedCashEvent], dict[str, int]]:
    """Re-home contra '- TENDER' cash interest onto original ISINs and aggregate same-day split payments."""
    stats = {
        "cash_coupons_resolved": 0,
        "cash_amorts_resolved": 0,
        "cash_tax_fees_resolved": 0,
        "cash_contra_rehomed": 0,
    }
    if not raw_cash:
        return [], stats

    c_map = contra_to_orig or {}
    grouped: dict[tuple[str, str, date], ResolvedCashEvent] = {}

    for ct in raw_cash:
        orig_info = c_map.get((ct.account_id, ct.isin))
        target_isin = ct.isin
        target_sym = ct.symbol
        target_desc = ct.description
        contra_isin: str | None = None
        if orig_info is not None:
            target_isin, target_sym, target_desc, _ = orig_info
            contra_isin = ct.isin
            stats["cash_contra_rehomed"] += 1

        key = (ct.account_id, target_isin, ct.settle_date)
        ev = grouped.get(key)
        if ev is None:
            ev = ResolvedCashEvent(
                account_id=ct.account_id,
                account_alias=ct.account_alias,
                isin=target_isin,
                symbol=target_sym,
                description=target_desc,
                asset_class=ct.asset_class,
                currency=ct.currency,
                settle_date=ct.settle_date,
                contra_isin=contra_isin,
                row_count=0,
            )
            grouped[key] = ev

        ev.row_count += 1
        if contra_isin and not ev.contra_isin:
            ev.contra_isin = contra_isin
        if ct.cash_kind == "COUPON":
            ev.coupon_cash += ct.amount
        elif ct.cash_kind == "AMORT":
            ev.amort_cash += ct.amount
            if ct.principal_factor is not None:
                ev.post_factor = ct.principal_factor
        elif ct.cash_kind in {"TAX", "FEE"}:
            ev.tax_fee_cash += ct.amount

    events = sorted(grouped.values(), key=lambda e: (e.settle_date, e.account_id, e.isin))
    for ev in events:
        if abs(ev.coupon_cash) > 1e-6:
            stats["cash_coupons_resolved"] += 1
        if abs(ev.amort_cash) > 1e-6:
            stats["cash_amorts_resolved"] += 1
        if abs(ev.tax_fee_cash) > 1e-6:
            stats["cash_tax_fees_resolved"] += 1
    return events, stats


def merge_multi_file_corporate_actions(
    file_ca_lists: list[list[RawCorporateAction]],
) -> tuple[list[RawCorporateAction], int]:
    """Deduplicate CorporateAction rows across multiple uploaded files via Counter max-multiplicity."""
    if len(file_ca_lists) <= 1:
        return (file_ca_lists[0] if file_ca_lists else []), 0

    max_counts: Counter[tuple[Any, ...]] = Counter()
    total_before = 0
    for cas in file_ca_lists:
        total_before += len(cas)
        c = Counter(ca.dedup_key() for ca in cas)
        for k, cnt in c.items():
            if cnt > max_counts[k]:
                max_counts[k] = cnt

    emitted: Counter[tuple[Any, ...]] = Counter()
    merged: list[RawCorporateAction] = []
    for cas in file_ca_lists:
        for ca in cas:
            k = ca.dedup_key()
            if emitted[k] < max_counts[k]:
                emitted[k] += 1
                merged.append(ca)
    return merged, total_before - len(merged)


def resolve_corporate_actions(
    raw_cas: list[RawCorporateAction],
    maturity_by_isin: dict[str, date | None] | None = None,
) -> tuple[list[ResolvedCorporateAction], dict[str, int], dict[tuple[str, str], tuple[str, str, str, date]]]:
    """Collapse IBKR 2-step TO -> contra ISIN -> BM tenders and classify BM/TM/CALL/DEFAULT actions.

    Handles both row orders in IBKR Tender Offer pairs sharing (account_id, action_id):
      - [-Q on original ISIN, +Q on contra '- TENDER' ISIN]
      - [+Q on contra '- TENDER' ISIN, -Q on original ISIN]
    Any subsequent BM settling the contra ISIN at proceeds (e.g. 101.00 / 101.75) is re-homed
    onto the original ISIN as a TENDER closing event so all P&L stays unified under the real bond.
    Returns (resolved_actions, stats, contra_to_orig_map).
    """
    stats = {
        "ca_tenders_resolved": 0,
        "ca_early_calls": 0,
        "ca_maturities": 0,
        "ca_defaults": 0,
    }
    if not raw_cas:
        return [], stats, {}

    mat_map = maturity_by_isin or {}

    # Pass 1: Identify TO (tender/exchange) pairs sharing (account_id, action_id)
    to_groups: dict[tuple[str, str], list[RawCorporateAction]] = defaultdict(list)
    for ca in raw_cas:
        if ca.ca_type in {"TO", "TC", "IC"} and ca.action_id:
            to_groups[(ca.account_id, ca.action_id)].append(ca)

    # Map (account_id, contra_isin) -> (original_isin, original_symbol, original_desc, transfer_date)
    contra_to_orig: dict[tuple[str, str], tuple[str, str, str, date]] = {}
    consumed_ids: set[int] = set()

    for (acct_id, _aid), grp in to_groups.items():
        outs = [g for g in grp if g.quantity < -1e-9]
        ins = [g for g in grp if g.quantity > 1e-9]
        if len(outs) == 1 and len(ins) == 1 and abs(outs[0].proceeds) <= 1e-6 and abs(ins[0].proceeds) <= 1e-6:
            src, dst = outs[0], ins[0]
            if src.isin != dst.isin:
                contra_to_orig[(acct_id, dst.isin)] = (src.isin, src.symbol, src.description, src.report_date)
                consumed_ids.add(id(src))
                consumed_ids.add(id(dst))

    resolved: list[ResolvedCorporateAction] = []
    for ca in raw_cas:
        if id(ca) in consumed_ids:
            continue
        # Only closing/redemption actions (negative quantity or cash payout)
        if ca.quantity >= -1e-9:
            continue

        face_closed = abs(ca.quantity)
        proceeds = abs(ca.proceeds) if abs(ca.proceeds) > 1e-9 else (abs(ca.amount) if ca.ca_type in {"BM", "TM"} and abs(ca.amount) > 1e-9 else 0.0)
        factor = ca.principal_factor if ca.principal_factor > 0 else 1.0
        eff_px = (proceeds / (face_closed * factor / 100.0)) if (face_closed > 1e-9 and factor > 1e-9) else 0.0

        # Check if this BM settles a tendered contra ISIN
        orig_info = contra_to_orig.get((ca.account_id, ca.isin))
        target_isin = ca.isin
        target_sym = ca.symbol
        target_desc = ca.description
        contra_isin: str | None = None
        transfer_dt: date | None = None

        if orig_info is not None:
            target_isin, target_sym, target_desc, transfer_dt = orig_info
            contra_isin = ca.isin
            ca_kind: Literal["MATURITY", "CALL", "TENDER", "DEFAULT"] = "TENDER"
            stats["ca_tenders_resolved"] += 1
        elif ca.ca_type == "TM":
            ca_kind = "MATURITY"
            stats["ca_maturities"] += 1
        elif ca.ca_type in {"DI", "ED"} or (ca.ca_type in {"BM", "TO"} and proceeds <= 1e-6 and "WORTHLESS" in ca.action_description.upper()):
            ca_kind = "DEFAULT"
            stats["ca_defaults"] += 1
        elif ca.ca_type in {"BM", "TO", "TC"}:
            desc_u = ca.action_description.upper()
            sched_mat = mat_map.get(target_isin)
            if "TENDER" in desc_u or ca.ca_type == "TO":
                ca_kind = "TENDER"
                stats["ca_tenders_resolved"] += 1
            elif (
                "CALL" in desc_u
                or "EARLY REDEMPTION" in desc_u
                or (sched_mat is not None and ca.report_date < sched_mat - timedelta(days=5))
            ):
                ca_kind = "CALL"
                stats["ca_early_calls"] += 1
            else:
                ca_kind = "MATURITY"
                stats["ca_maturities"] += 1
        else:
            continue

        resolved.append(
            ResolvedCorporateAction(
                account_id=ca.account_id,
                account_alias=ca.account_alias,
                isin=target_isin,
                symbol=target_sym,
                description=target_desc,
                action_description=ca.action_description,
                asset_class=ca.asset_class,
                currency=ca.currency,
                ca_kind=ca_kind,
                raw_ca_type=ca.ca_type,
                report_date=ca.report_date,
                date_time=ca.date_time,
                face_closed=face_closed,
                proceeds=proceeds,
                effective_price=eff_px,
                principal_factor=factor,
                action_id=ca.action_id,
                contra_isin=contra_isin,
                tender_transfer_date=transfer_dt,
            )
        )

    resolved.sort(key=lambda c: (c.report_date, c.date_time, c.account_id, c.isin))
    return resolved, stats, contra_to_orig


def _date_in_windows(d: date, windows: list[tuple[date, date]]) -> bool:
    return any(fd <= d <= td for fd, td in windows)


def _compute_ca_exit_accrued_per_100(
    report_date: date,
    ca_kind: Literal["MATURITY", "CALL", "TENDER", "DEFAULT"],
    info: SecurityTerminalInfo,
    parsed: ParsedBond | None,
    store: FixingStore,
) -> float:
    """Compute clean stub accrued interest per 100 original face paid on an early CALL or TENDER.

    IBKR's CorporateAction `proceeds` contains clean principal + call/tender premium only (no accrued).
    On regular MATURITY, the final coupon is already paid at Priority 0 on maturity date (so return 0.0).
    On DEFAULT, return 0.0. On early CALL or TENDER for a coupon-bearing BOND, compute exact stub
    accrued up to report_date (QuantLib returns 0.0 if report_date lands exactly on a coupon date).
    """
    if ca_kind not in {"CALL", "TENDER"} or info.asset_class == "BILL":
        return 0.0

    if parsed is not None:
        ql_dt = to_ql_date(report_date)
        restored: dict[date, float] = {}
        try:
            if parsed.leg_type in {"Floating", "FixedToFloating"} and parsed.floating is not None:
                _, _, restored = _prepare_floating_bond(parsed, ql_dt, store)
            scale = 100.0 / float(parsed.initial_notional or 100.0)
            accr = float(ORE.CashFlows.accruedAmount(parsed.bond.cashflows(), False, ql_dt)) * scale
            return max(0.0, accr) if math.isfinite(accr) else 0.0
        except Exception:
            pass
        finally:
            if restored:
                _restore_fixing_overrides(parsed, restored)

    # Fallback using scheduled cashflows (30/360) pinned directly to report_date as settlement date
    cpn_cfs = [cf for cf in info.cashflows if cf.coupon_per_100 > 1e-9]
    if not cpn_cfs:
        return 0.0
    # If report_date is an exact coupon payment date, stub accrued is 0 (full coupon paid at Priority 0)
    if any(cf.cf_date == report_date for cf in cpn_cfs):
        return 0.0
    prev_dt: date | None = None
    next_cf: ScheduledCashflow | None = None
    for cf in cpn_cfs:
        if cf.cf_date < report_date:
            prev_dt = cf.cf_date
        else:
            next_cf = cf
            break
    if next_cf is None:
        return 0.0
    if prev_dt is None:
        if len(cpn_cfs) >= 2:
            gap_days = (cpn_cfs[1].cf_date - cpn_cfs[0].cf_date).days
            prev_dt = _subtract_months(next_cf.cf_date, 3 if gap_days < 120 else (12 if gap_days > 300 else 6))
        else:
            prev_dt = _subtract_months(next_cf.cf_date, 6)
    if report_date <= prev_dt:
        return 0.0
    denom = max(1, _days_30_360(prev_dt, next_cf.cf_date))
    numer = max(0, _days_30_360(prev_dt, report_date))
    return next_cf.coupon_per_100 * min(1.0, numer / denom)


def merge_multi_file_rows(file_row_lists: list[list[RawTradeRow]]) -> tuple[list[RawTradeRow], int]:
    """Merge rows from multiple uploaded files using Counter union (max multiplicity per key).

    Preserves legitimate duplicate fills within the same file while preventing
    double-counting when overlapping date ranges or identical files are uploaded.
    """
    if len(file_row_lists) <= 1:
        return (file_row_lists[0] if file_row_lists else []), 0

    max_counts: Counter[tuple[Any, ...]] = Counter()
    total_before = 0
    for rows in file_row_lists:
        total_before += len(rows)
        c = Counter(r.dedup_key() for r in rows)
        for k, cnt in c.items():
            if cnt > max_counts[k]:
                max_counts[k] = cnt

    emitted: Counter[tuple[Any, ...]] = Counter()
    merged: list[RawTradeRow] = []
    for rows in file_row_lists:
        for r in rows:
            k = r.dedup_key()
            if emitted[k] < max_counts[k]:
                emitted[k] += 1
                merged.append(r)

    deduped = total_before - len(merged)
    return merged, deduped


def consolidate_trade_cancels(raw_rows: list[RawTradeRow]) -> tuple[list[RawTradeRow], dict[str, int]]:
    """Consolidate IBKR TradeCancel + Rebook triplets without losing commissions.

    IBKR commonly emits sub-cent adjustment triplets sharing the exact same
    (account_id, isin, date_time):
      1. ExchTrade   +Q, proceeds = -P1, ibCommission = -C
      2. TradeCancel -Q, proceeds = +P1, ibCommission =  0  (notes='Ca')
      3. ExchTrade   +Q, proceeds = -P2, ibCommission =  0
    Summing the group preserves exact quantity (+Q), final proceeds (-P2), and
    the commission (-C) attached to the original fill. True full busts (+Q and -Q
    with no rebook) sum to qty = 0 and are neutralized cleanly.
    """
    stats = {
        "rebooked_triplets_consolidated": 0,
        "full_busts_neutralized": 0,
        "orphan_cancels_remaining": 0,
    }

    groups: dict[tuple[str, str, str], list[RawTradeRow]] = defaultdict(list)
    order_keys: list[tuple[str, str, str]] = []
    for r in raw_rows:
        key = (r.account_id, r.isin, r.date_time)
        if key not in groups:
            order_keys.append(key)
        groups[key].append(r)

    consolidated: list[RawTradeRow] = []
    orphan_cancels: list[RawTradeRow] = []

    for key in order_keys:
        grp = groups[key]
        has_cancel = any(r.transaction_type.upper() == "TRADECANCEL" for r in grp)
        if not has_cancel:
            consolidated.extend(grp)
            continue

        if len(grp) == 1 and grp[0].transaction_type.upper() == "TRADECANCEL":
            orphan_cancels.append(grp[0])
            continue

        net_qty = sum(r.quantity for r in grp)
        net_proceeds = sum(r.proceeds for r in grp)
        net_trade_money = sum(r.trade_money for r in grp)
        net_taxes = sum(r.taxes for r in grp)
        net_comm = sum(r.commission for r in grp)
        net_accrued = sum(r.accrued_interest for r in grp)
        net_cash = sum(r.net_cash for r in grp)

        if abs(net_qty) <= 1e-6:
            stats["full_busts_neutralized"] += 1
            continue

        # Pick representative non-cancel execution (prefer the last rebooked ExchTrade)
        non_cancels = [r for r in grp if r.transaction_type.upper() != "TRADECANCEL"]
        rep = non_cancels[-1] if non_cancels else grp[-1]
        factor = rep.principal_factor if rep.principal_factor > 0 else 1.0
        eff_price = (
            abs(net_proceeds) / (abs(net_qty) * factor / 100.0)
            if abs(net_qty) > 1e-9 and abs(net_proceeds) > 1e-9
            else rep.trade_price
        )
        # Keep reported trade_price if it matches within 0.001 (avoids float noise)
        if rep.trade_price > 0 and abs(eff_price - rep.trade_price) < 0.002:
            eff_price = rep.trade_price

        consolidated.append(
            RawTradeRow(
                account_id=rep.account_id,
                account_alias=rep.account_alias,
                symbol=rep.symbol,
                description=rep.description,
                isin=rep.isin,
                cusip=rep.cusip,
                asset_class=rep.asset_class,
                sub_category=rep.sub_category,
                transaction_type="ExchTrade",
                notes="Rebooked (TradeCancel netted)",
                trade_date=rep.trade_date,
                date_time=rep.date_time,
                settle_date_override=rep.settle_date_override,
                quantity=net_qty,
                trade_price=eff_price,
                trade_money=net_trade_money,
                proceeds=net_proceeds,
                taxes=net_taxes,
                commission=net_comm,
                currency=rep.currency,
                net_cash=net_cash,
                close_price=rep.close_price,
                accrued_interest=net_accrued,
                principal_factor=factor,
                trade_id=rep.trade_id,
                was_rebooked=True,
                raw_count=len(grp),
            )
        )
        stats["rebooked_triplets_consolidated"] += 1

    # Second pass: match any orphan TradeCancel whose timestamp differed from its original fill
    if orphan_cancels:
        for oc in orphan_cancels:
            matched_idx = None
            for idx, existing in enumerate(consolidated):
                if (
                    existing.account_id == oc.account_id
                    and existing.isin == oc.isin
                    and abs(existing.quantity + oc.quantity) <= 1e-6
                    and abs(existing.trade_price - oc.trade_price) < 1e-3
                    and existing.trade_date <= oc.trade_date
                ):
                    matched_idx = idx
                    break
            if matched_idx is not None:
                consolidated.pop(matched_idx)
                stats["full_busts_neutralized"] += 1
            else:
                stats["orphan_cancels_remaining"] += 1

    # Chronological order: trade_date, date_time, Buys before Sells on identical timestamp
    consolidated.sort(key=lambda r: (r.trade_date, r.date_time, 0 if r.quantity > 0 else 1))
    return consolidated, stats


def _add_business_days_simple(d: date, days: int) -> date:
    cur = d
    added = 0
    while added < days:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            added += 1
    return cur


def _subtract_months(d: date, months: int) -> date:
    y = d.year
    m = d.month - months
    while m <= 0:
        m += 12
        y -= 1
    # Clamp day to end of target month
    if m == 12:
        last_day = 31
    else:
        last_day = (date(y, m + 1, 1) - timedelta(days=1)).day
    return date(y, m, min(d.day, last_day))


def _days_30_360(d1: date, d2: date) -> int:
    day1 = min(d1.day, 30)
    day2 = 30 if (d2.day == 31 and day1 == 30) else d2.day
    return 360 * (d2.year - d1.year) + 30 * (d2.month - d1.month) + (day2 - day1)


def _parse_desc_maturity_and_coupon(description: str) -> tuple[date | None, float | None]:
    """Parse maturity date (MM/DD/YY) and optional coupon rate (%) from IBKR description.

    Examples:
      'B 04/16/26'                -> (2026-04-16, None)
      'AGRO 6 09/21/27'           -> (2027-09-21, 6.0)
      'BANBOG 6 1/4 05/12/26'     -> (2026-05-12, 6.25)
      'AGRO 7 1/2 07/29/32'       -> (2032-07-29, 7.5)
      'CGCSA 11 7/8 11/28/30'     -> (2030-11-28, 11.875)
      'YPFDAR 8.5 06/27/29'       -> (2029-06-27, 8.5)
    """
    desc = (description or "").strip()
    if not desc:
        return None, None

    mat_date: date | None = None
    m_date = _DATE_MDY_RE.search(desc)
    if m_date:
        mm, dd, yy = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
        if yy < 100:
            yy += 2000 if yy < 80 else 1900
        try:
            mat_date = date(yy, mm, dd)
        except ValueError:
            mat_date = None

    cpn_pct: float | None = None
    m_cpn = _COUPON_FRAC_RE.search(desc)
    if m_cpn:
        whole = float(m_cpn.group(1))
        if m_cpn.group(2) and m_cpn.group(3):
            denom = float(m_cpn.group(3))
            if denom > 0:
                cpn_pct = whole + float(m_cpn.group(2)) / denom
        elif m_cpn.group(4):
            cpn_pct = float(f"{m_cpn.group(1)}.{m_cpn.group(4)}")
        else:
            cpn_pct = whole
        if cpn_pct is not None and not (0.0 <= cpn_pct <= 40.0):
            cpn_pct = None

    return mat_date, cpn_pct


def _resolve_trade_settle_date(
    trade_date: date,
    parsed: ParsedBond | None,
    settlement_days: int,
    override: date | None = None,
) -> date:
    if override is not None and override >= trade_date:
        return override
    if parsed is not None:
        ql_td = to_ql_date(trade_date)
        ql_st = parsed.calendar.advance(ql_td, ORE.Period(parsed.settlement_days, ORE.Days))
        return parse_iso_date(ql_st.ISO())
    return _add_business_days_simple(trade_date, settlement_days)


def build_security_terminal_info(
    isin: str,
    sample_trades: list[RawTradeRow],
    parsed: ParsedBond | None,
    as_of_date: date,
    quote_resolver: Callable[[str], tuple[float | None, str]] | None = None,
    fixing_store: FixingStore | None = None,
) -> SecurityTerminalInfo:
    """Infer contractual cashflows, maturity, factor, accrued, and MtM price from terminal data."""
    store = fixing_store or get_default_fixing_store()
    last_tr = sample_trades[-1]
    asset_class = last_tr.asset_class
    symbol = last_tr.symbol
    desc = last_tr.description
    ccy = (parsed.currency if parsed is not None else last_tr.currency or "USD").upper()

    # Fallback clean price from the last Flex trade's close_price / trade_price
    flex_px: float | None = None
    flex_px_src = "UNPRICED"
    for tr in reversed(sample_trades):
        if tr.close_price is not None and tr.close_price > 0:
            flex_px = tr.close_price
            flex_px_src = "FLEX CLOSE"
            break
    if flex_px is None and last_tr.trade_price > 0:
        flex_px = last_tr.trade_price
        flex_px_src = "LAST TRADE"

    if parsed is not None:
        ql_as_of = to_ql_date(as_of_date)
        ql_settle = parsed.calendar.advance(ql_as_of, ORE.Period(parsed.settlement_days, ORE.Days))
        as_of_settle = parse_iso_date(ql_settle.ISO())

        # Ensure floating leg has historical fixings populated before inspecting cashflows
        restored: dict[date, float] = {}
        try:
            if parsed.leg_type in {"Floating", "FixedToFloating"} and parsed.floating is not None:
                _, _, restored = _prepare_floating_bond(parsed, ql_settle, store)

            scale = 100.0 / float(parsed.initial_notional or 100.0)
            by_date: dict[date, dict[str, float]] = {}
            for cf in parsed.bond.cashflows():
                d_py = parse_iso_date(cf.date().ISO())
                if parsed.is_perpetual and d_py > date(as_of_date.year + 2, 12, 31):
                    continue
                b = by_date.setdefault(d_py, {"cpn": 0.0, "prin": 0.0})
                if ORE.as_coupon(cf) is not None:
                    b["cpn"] += float(cf.amount())
                else:
                    b["prin"] += float(cf.amount())

            cfs: list[ScheduledCashflow] = []
            for d_py in sorted(by_date.keys()):
                b = by_date[d_py]
                raw_prin = 0.0 if parsed.is_perpetual else b["prin"]
                pik_cap = max(0.0, -raw_prin)
                cash_cpn = max(0.0, b["cpn"] - pik_cap) * scale
                cash_prin = max(0.0, raw_prin) * scale
                if (cash_cpn + cash_prin) > 1e-9:
                    cfs.append(
                        ScheduledCashflow(
                            cf_date=d_py,
                            coupon_per_100=cash_cpn,
                            principal_per_100=cash_prin,
                        )
                    )

            # Current MtM valuation if still alive
            is_matured = (parsed.maturity_date is not None) and (parsed.maturity_date <= as_of_date)
            cur_px: float | None = None
            cur_px_src = "MATURED" if is_matured else flex_px_src
            cur_factor = 1.0
            cur_accrued_orig = 0.0

            if not is_matured:
                if quote_resolver is not None:
                    q_px, q_src = quote_resolver(isin)
                    if q_px is not None and q_px > 0:
                        cur_px = float(q_px)
                        cur_px_src = q_src
                if cur_px is None and flex_px is not None:
                    cur_px = flex_px
                    cur_px_src = flex_px_src

                # Compute exact QuantLib factor & accrued_orig on as_of_settle
                try:
                    notional_now = float(parsed.bond.notional(ql_settle))
                    cur_factor = notional_now / float(parsed.initial_notional or 100.0)
                except Exception:
                    cur_factor = 1.0

                if cur_px is not None and cur_px > 0:
                    try:
                        an = analyze_from_price(
                            parsed,
                            settle_date=as_of_settle,
                            quote_price=cur_px,
                            price_type="Clean",
                            face_basis="CurrentFace",
                            fixing_store=store,
                            include_krd=False,
                        )
                        cur_factor = float(an.get("principal_factor") or cur_factor)
                        cur_accrued_orig = float(
                            an.get("accrued_orig")
                            if an.get("accrued_orig") is not None
                            else float(an.get("accrued_curr") or 0.0) * cur_factor
                        )
                    except Exception:
                        try:
                            cur_accrued_orig = float(ORE.CashFlows.accruedAmount(parsed.bond.cashflows(), False, ql_settle)) * scale
                        except Exception:
                            cur_accrued_orig = 0.0
                else:
                    try:
                        cur_accrued_orig = float(ORE.CashFlows.accruedAmount(parsed.bond.cashflows(), False, ql_settle)) * scale
                    except Exception:
                        cur_accrued_orig = 0.0
        finally:
            if restored:
                _restore_fixing_overrides(parsed, restored)

        return SecurityTerminalInfo(
            isin=isin,
            symbol=symbol,
            description=desc,
            asset_class=asset_class,
            currency=ccy,
            schedule_source="ORE",
            has_ore_xml=True,
            maturity_date=parsed.maturity_date,
            is_perpetual=bool(parsed.is_perpetual),
            settlement_days=int(parsed.settlement_days),
            cashflows=cfs,
            current_clean_price=cur_px,
            price_source=cur_px_src,
            current_factor=cur_factor,
            current_accrued_orig=cur_accrued_orig,
            as_of_settle_date=as_of_settle,
        )

    # Fallback when ISIN is not in ORE XML catalog (e.g. pruned matured T-Bill or uncataloged Corp bond)
    settle_days = 2 if isin.startswith("XS") else 1
    as_of_settle = _add_business_days_simple(as_of_date, settle_days)
    mat_date, cpn_pct = _parse_desc_maturity_and_coupon(desc)
    is_matured = (mat_date is not None) and (mat_date <= as_of_date)

    # Resolve quote from live/EOD cache first, else Flex close price
    cur_px = None
    cur_px_src = "MATURED" if is_matured else flex_px_src
    if not is_matured:
        if quote_resolver is not None:
            q_px, q_src = quote_resolver(isin)
            if q_px is not None and q_px > 0:
                cur_px = float(q_px)
                cur_px_src = q_src
        if cur_px is None and flex_px is not None:
            cur_px = flex_px
            cur_px_src = flex_px_src

    if asset_class == "BILL":
        cfs = [ScheduledCashflow(cf_date=mat_date, coupon_per_100=0.0, principal_per_100=100.0)] if mat_date else []
        return SecurityTerminalInfo(
            isin=isin,
            symbol=symbol,
            description=desc,
            asset_class="BILL",
            currency=ccy,
            schedule_source="TBILL_PARSED" if mat_date else "NONE",
            has_ore_xml=False,
            maturity_date=mat_date,
            is_perpetual=False,
            settlement_days=1,
            cashflows=cfs,
            current_clean_price=cur_px,
            price_source=cur_px_src,
            current_factor=1.0,
            current_accrued_orig=0.0,
            as_of_settle_date=as_of_settle,
            note="Matured T-Bill schedule inferred from description (zero coupon, par 100 at maturity)" if mat_date else None,
        )

    # Uncataloged coupon bond: infer semi-annual 30/360 schedule from IBKR description
    cfs = []
    cur_accrued_orig = 0.0
    if mat_date is not None and cpn_pct is not None and cpn_pct >= 0:
        earliest_trade = min(t.trade_date for t in sample_trades)
        cutoff_start = date(earliest_trade.year - 1, 1, 1)
        dates_rev: list[date] = []
        d_cur = mat_date
        guard = 0
        while d_cur >= cutoff_start and guard < 120:
            dates_rev.append(d_cur)
            d_cur = _subtract_months(d_cur, 6)
            guard += 1
        dates_rev.reverse()

        semi_cpn = cpn_pct / 2.0
        for d_cf in dates_rev:
            cfs.append(
                ScheduledCashflow(
                    cf_date=d_cf,
                    coupon_per_100=semi_cpn,
                    principal_per_100=100.0 if d_cf == mat_date else 0.0,
                )
            )

        if not is_matured and cpn_pct > 0:
            # Find previous coupon date strictly <= as_of_settle
            prev_cpn = None
            for d_cf in dates_rev:
                if d_cf <= as_of_settle:
                    prev_cpn = d_cf
            if prev_cpn is None and dates_rev:
                prev_cpn = _subtract_months(dates_rev[0], 6)
            if prev_cpn is not None:
                accr_days = max(0, _days_30_360(prev_cpn, as_of_settle))
                cur_accrued_orig = cpn_pct * (accr_days / 360.0)

        return SecurityTerminalInfo(
            isin=isin,
            symbol=symbol,
            description=desc,
            asset_class="BOND",
            currency=ccy,
            schedule_source="EST_DESC",
            has_ore_xml=False,
            maturity_date=mat_date,
            is_perpetual=False,
            settlement_days=settle_days,
            cashflows=cfs,
            current_clean_price=cur_px,
            price_source=cur_px_src,
            current_factor=last_tr.principal_factor,
            current_accrued_orig=cur_accrued_orig,
            as_of_settle_date=as_of_settle,
            inferred_coupon_pct=cpn_pct,
            note="No ORE XML in catalog — coupons/accrued estimated as semi-annual 30/360 from IBKR description. Add via +BOND for exact schedule.",
        )

    return SecurityTerminalInfo(
        isin=isin,
        symbol=symbol,
        description=desc,
        asset_class="BOND",
        currency=ccy,
        schedule_source="NONE",
        has_ore_xml=False,
        maturity_date=mat_date,
        is_perpetual=False,
        settlement_days=settle_days,
        cashflows=[ScheduledCashflow(cf_date=mat_date, principal_per_100=100.0)] if mat_date else [],
        current_clean_price=cur_px,
        price_source=cur_px_src,
        current_factor=last_tr.principal_factor,
        current_accrued_orig=0.0,
        as_of_settle_date=as_of_settle,
        note="No ORE XML in catalog and coupon could not be parsed — interim coupons not modeled. Add via +BOND.",
    )


RFMode = Literal["tbill_3m", "matched_tbill", "overnight"]


class _RiskFreeEngine:
    """Currency-matched historical risk-free benchmark engine backed by FixingStore.

    Supports three institutional conventions:
      - 'tbill_3m' (default): Rolling 3M T-Bill daily total-return index (USD-CMT-3M / EUR-AAA-SPOT-3M / GBP-SONIA),
        matching ICE BofA 3-Month Treasury Bill Index (G0O1) / GIPS cash benchmark methodology.
      - 'matched_tbill': Entry-date locked, holding-period-matched T-Bill rate (1M / 3M / 6M / 1Y CMT or EUR AAA Spot)
        locked on open_settle_date — directly measuring the T-Bill you could have bought on trade entry.
      - 'overnight': Daily compounded official overnight cash rate (USD-SOFR / EUR-ESTR / GBP-SONIA).
    """

    def __init__(self, store: FixingStore, rf_mode: RFMode = "tbill_3m") -> None:
        self.store = store
        self.rf_mode: RFMode = rf_mode if rf_mode in {"tbill_3m", "matched_tbill", "overnight"} else "tbill_3m"
        self._series_cache: dict[str, tuple[list[date], list[float]]] = {}
        self._cum_log_cache: dict[str, tuple[date, list[float], str]] = {}
        self._label_cache: dict[str, str] = {}

    def _load_index(self, index_name: str) -> tuple[list[date], list[float]]:
        idx = index_name.strip().upper()
        if idx not in self._series_cache:
            raw = self.store.get_fixings(idx)
            if raw:
                dates = sorted(raw.keys())
                rates = [float(raw[d]) for d in dates]
            else:
                latest = self.store.get_latest(idx)
                r = float(latest.get("rate") or 0.0)
                dates = [date(2000, 1, 1)]
                rates = [r]
            self._series_cache[idx] = (dates, rates)
        return self._series_cache[idx]

    def _rate_on_or_before(self, index_name: str, target: date) -> float:
        dates, rates = self._load_index(index_name)
        if not dates:
            return 0.0
        lo, hi = 0, len(dates) - 1
        pos = -1
        while lo <= hi:
            mid = (lo + hi) // 2
            if dates[mid] <= target:
                pos = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return rates[pos] if pos >= 0 else rates[0]

    def _pick_rolling_index(self, currency: str) -> tuple[str, str]:
        c = (currency or "USD").strip().upper()
        if self.rf_mode == "overnight":
            candidates = {
                "USD": [("USD-SOFR", "USD SOFR (O/N)"), ("USD-CMT-1M", "USD 1M T-Bill")],
                "EUR": [("EUR-ESTR", "EUR €STR (O/N)"), ("EUR-AAA-SPOT-3M", "EUR 3M AAA Bill")],
                "GBP": [("GBP-SONIA", "GBP SONIA (O/N)")],
            }.get(c, [("USD-SOFR", f"USD SOFR (fallback for {c})")])
        else:
            candidates = {
                "USD": [("USD-CMT-3M", "USD 3M T-Bill (CMT-3M)"), ("USD-TBILL-13W", "USD 13W T-Bill"), ("USD-SOFR", "USD SOFR")],
                "EUR": [("EUR-AAA-SPOT-3M", "EUR 3M AAA Bill"), ("EUR-ESTR", "EUR €STR")],
                "GBP": [("GBP-SONIA", "GBP SONIA")],
            }.get(c, [("USD-CMT-3M", f"USD 3M T-Bill (fallback for {c})")])

        for idx, lbl in candidates:
            dates, _ = self._load_index(idx)
            if len(dates) > 1 or (dates and dates[0] > date(2000, 1, 1)):
                return idx, lbl
        return candidates[0]

    def _pick_matched_index(self, currency: str, holding_days: int) -> tuple[str, str]:
        c = (currency or "USD").strip().upper()
        if c == "USD":
            if holding_days <= 45:
                return "USD-CMT-1M", "USD Matched T-Bill (1M–1Y CMT)"
            if holding_days <= 135:
                return "USD-CMT-3M", "USD Matched T-Bill (1M–1Y CMT)"
            if holding_days <= 270:
                return "USD-CMT-6M", "USD Matched T-Bill (1M–1Y CMT)"
            return "USD-CMT-1Y", "USD Matched T-Bill (1M–1Y CMT)"
        if c == "EUR":
            if holding_days <= 135:
                return "EUR-AAA-SPOT-3M", "EUR Matched AAA Bill (3M–1Y)"
            if holding_days <= 270:
                return "EUR-AAA-SPOT-6M", "EUR Matched AAA Bill (3M–1Y)"
            return "EUR-AAA-SPOT-1Y", "EUR Matched AAA Bill (3M–1Y)"
        if c == "GBP":
            return "GBP-SONIA", "GBP SONIA"
        return "USD-CMT-3M", f"USD Matched T-Bill (fallback for {c})"

    def benchmark_label(self, currency: str) -> str:
        c = (currency or "USD").strip().upper()
        if c not in self._label_cache:
            if self.rf_mode == "matched_tbill":
                _, lbl = self._pick_matched_index(c, 90)
            else:
                _, lbl = self._pick_rolling_index(c)
            self._label_cache[c] = lbl
        return self._label_cache[c]

    def _ensure_rolling_index(self, currency: str, start_d: date, end_d: date) -> tuple[date, list[float], str]:
        c = (currency or "USD").strip().upper()
        cached = self._cum_log_cache.get(c)
        if cached is not None:
            c_start, c_logs, c_lbl = cached
            c_end = c_start + timedelta(days=len(c_logs) - 1)
            if start_d >= c_start and end_d <= c_end:
                return cached
            start_d = min(start_d, c_start)
            end_d = max(end_d, c_end)

        idx, lbl = self._pick_rolling_index(c)
        self._label_cache[c] = lbl
        pad_start = start_d - timedelta(days=7)
        pad_end = end_d + timedelta(days=7)
        span = max(1, (pad_end - pad_start).days)
        logs = [0.0] * (span + 1)
        cur_log = 0.0
        for i in range(span):
            d_i = pad_start + timedelta(days=i)
            r = self._rate_on_or_before(idx, d_i)
            cur_log += math.log(max(1e-6, 1.0 + r / 365.0))
            logs[i + 1] = cur_log
        entry = (pad_start, logs, lbl)
        self._cum_log_cache[c] = entry
        return entry

    def growth_factor(self, currency: str, d_start: date, d_end: date, entry_rate_override: float | None = None) -> float:
        if d_end <= d_start:
            return 1.0
        if entry_rate_override is not None:
            yrs = (d_end - d_start).days / 365.0
            return (1.0 + entry_rate_override) ** yrs
        c_start, logs, _ = self._ensure_rolling_index(currency, d_start, d_end)
        i0 = max(0, min(len(logs) - 1, (d_start - c_start).days))
        i1 = max(0, min(len(logs) - 1, (d_end - c_start).days))
        return math.exp(logs[i1] - logs[i0])

    def evaluate_lot(
        self,
        currency: str,
        capital_deployed: float,
        open_settle: date,
        end_settle: date,
        cash_events: list[tuple[date, float]],
    ) -> tuple[float, float]:
        """Return (effective_dollar_years, rf_pme_profit) in lot's native currency.

        Effective Dollar-Years (Modified Dietz capital-time):
            Y = C * (d_eff / 365) - sum(CF_m * (t_end - t_m) / 365)
        Kaplan-Schoar / Direct Alpha PME Risk-Free Profit:
            RF_PnL = C * (G(t_open, t_end) - 1) - sum(CF_m * (G(t_m, t_end) - 1))
        """
        if capital_deployed <= 1e-9:
            return 0.0, 0.0

        raw_days = max(0, (end_settle - open_settle).days)
        d_eff = max(1, raw_days)
        base_dy = capital_deployed * (d_eff / 365.0)

        active_cfs = [(t_m, cf_m) for t_m, cf_m in cash_events if open_settle < t_m <= end_settle and cf_m > 1e-9]
        cf_dy_adj = sum(cf_m * (max(0, (end_settle - t_m).days) / 365.0) for t_m, cf_m in active_cfs)
        dollar_years = max(base_dy - cf_dy_adj, 0.15 * base_dy)

        if raw_days == 0:
            return dollar_years, 0.0

        entry_ov: float | None = None
        if self.rf_mode == "matched_tbill":
            idx, lbl = self._pick_matched_index(currency, raw_days)
            self._label_cache[(currency or "USD").strip().upper()] = lbl
            entry_ov = self._rate_on_or_before(idx, open_settle)

        g0 = self.growth_factor(currency, open_settle, end_settle, entry_rate_override=entry_ov)
        rf_pnl = capital_deployed * (g0 - 1.0)
        for t_m, cf_m in active_cfs:
            gm = self.growth_factor(currency, t_m, end_settle, entry_rate_override=entry_ov)
            rf_pnl -= cf_m * (gm - 1.0)

        return dollar_years, rf_pnl


def _solve_xirr_pct(dated_cashflows: list[tuple[date, float]]) -> float | None:
    """Solve exact money-weighted annual XIRR (%) via Brent root-finding on dated cashflows.

    Only returns a value when span >= 30 days and both negative and positive cashflows exist
    (following GIPS practice against projecting compounded IRR on ultra-short windows).
    """
    if len(dated_cashflows) < 2:
        return None
    by_day: dict[date, float] = defaultdict(float)
    for d, cf in dated_cashflows:
        if math.isfinite(cf) and abs(cf) > 1e-9:
            by_day[d] += cf
    pts = sorted(by_day.items())
    if len(pts) < 2:
        return None
    d0 = pts[0][0]
    span_days = (pts[-1][0] - d0).days
    if span_days < 30:
        return None
    has_neg = any(v < -1e-6 for _, v in pts)
    has_pos = any(v > 1e-6 for _, v in pts)
    if not (has_neg and has_pos):
        return None

    t_yrs = [((d - d0).days / 365.0, v) for d, v in pts]

    def npv(r: float) -> float:
        base = 1.0 + r
        if base <= 1e-9:
            return float("inf")
        total = 0.0
        for t, v in t_yrs:
            total += v * (base ** (-t))
        return total

    # Bracket root cleanly across realistic institutional annual returns [-95%, +500%]
    grid = [-0.90, -0.50, -0.25, -0.10, -0.02, 0.0, 0.02, 0.05, 0.10, 0.20, 0.40, 0.80, 1.50, 3.00, 5.00]
    prev_r = grid[0]
    prev_f = npv(prev_r)
    bracket: tuple[float, float] | None = None
    for r in grid[1:]:
        f = npv(r)
        if abs(f) < 1e-9:
            return round(r * 100.0, 2)
        if math.isfinite(prev_f) and math.isfinite(f) and prev_f * f < 0:
            bracket = (prev_r, r)
            break
        prev_r, prev_f = r, f

    if bracket is None:
        return None

    a, b = bracket
    fa, fb = npv(a), npv(b)
    for _ in range(80):
        m = 0.5 * (a + b)
        fm = npv(m)
        if not math.isfinite(fm):
            return None
        if abs(fm) < 1e-7 or abs(b - a) < 1e-8:
            return round(m * 100.0, 2)
        if fa * fm <= 0:
            b, fb = m, fm
        else:
            a, fa = m, fm
    return round(0.5 * (a + b) * 100.0, 2)


def analyze_trade_files(
    files: list[dict[str, str]],
    repo_getter: Callable[[str], ParsedBond | None],
    quote_resolver: Callable[[str], tuple[float | None, str]] | None = None,
    as_of_date: date | None = None,
    from_date: date | None = None,
    base_currency: str = "USD",
    rf_mode: RFMode = "tbill_3m",
    fixing_store: FixingStore | None = None,
) -> dict[str, Any]:
    """End-to-end IBKR Flex XML/CSV fixed-income FIFO P&L engine.

    Args:
        files: list of {'filename': str, 'content': str}
        repo_getter: callable returning ParsedBond | None for an ISIN
        quote_resolver: callable returning (clean_price, source_tag) for an ISIN
        as_of_date: valuation / end date (defaults to date.today()); trades after this date are excluded
        from_date: optional timeframe start date; full FIFO history up to as_of_date is simulated so
            lot cost basis is never corrupted, while realized P&L, trades, and coupons are windowed to >= from_date
        base_currency: reporting currency for multi-currency rollups ('USD' or 'EUR')
        rf_mode: currency-matched risk-free benchmark ('tbill_3m', 'matched_tbill', or 'overnight')
        fixing_store: optional FixingStore for FRN fixings, FX conversions & historical RF benchmarks
    """
    as_of = as_of_date or date.today()
    base_ccy = (base_currency or "USD").strip().upper()
    store = fixing_store or get_default_fixing_store()
    rf_engine = _RiskFreeEngine(store, rf_mode=rf_mode)

    file_reports: list[dict[str, Any]] = []
    file_row_lists: list[list[RawTradeRow]] = []
    file_ca_lists: list[list[RawCorporateAction]] = []
    file_cash_lists: list[list[RawCashTransaction]] = []
    acct_ca_windows: dict[str, list[tuple[date, date]]] = defaultdict(list)
    acct_cash_windows: dict[str, list[tuple[date, date]]] = defaultdict(list)
    for f in files:
        rows_f, cas_f, ca_wins_f, cash_f, cash_wins_f, st = parse_ibkr_flex_bundle(f.get("content", ""), filename=f.get("filename"))
        file_reports.append(st)
        file_row_lists.append(rows_f)
        file_ca_lists.append(cas_f)
        file_cash_lists.append(cash_f)
        for aid_w, wlist in ca_wins_f.items():
            acct_ca_windows[aid_w].extend(wlist)
        for aid_w, wlist in cash_wins_f.items():
            acct_cash_windows[aid_w].extend(wlist)

    merged_rows, multi_file_deduped = merge_multi_file_rows(file_row_lists)
    merged_cas, ca_deduped = merge_multi_file_corporate_actions(file_ca_lists)
    merged_cash, cash_deduped = merge_multi_file_cash_transactions(file_cash_lists)
    trades_all, cancel_stats = consolidate_trade_cancels(merged_rows)
    trades = [t for t in trades_all if t.trade_date <= as_of]
    after_as_of_skipped = len(trades_all) - len(trades)

    if not trades:
        return {
            "as_of_date": as_of.isoformat(),
            "from_date": from_date.isoformat() if from_date else None,
            "base_currency": base_ccy,
            "rf_mode": rf_engine.rf_mode,
            "rf_benchmarks": {base_ccy: rf_engine.benchmark_label(base_ccy)},
            "lot_method": "FIFO",
            "parse_summary": {
                "files": file_reports,
                "multi_file_deduped": multi_file_deduped,
                **cancel_stats,
                "after_as_of_skipped": after_as_of_skipped,
                "consolidated_fi_trades": 0,
                "corporate_actions_parsed": len(merged_cas),
                "ca_deduped": ca_deduped,
                "ca_tenders_resolved": 0,
                "ca_early_calls": 0,
                "ca_maturities": 0,
                "ca_defaults": 0,
                "ca_accounts_covered": len(acct_ca_windows),
                "cash_transactions_parsed": len(merged_cash),
                "cash_deduped": cash_deduped,
                "cash_coupons_resolved": 0,
                "cash_amorts_resolved": 0,
                "cash_tax_fees_resolved": 0,
                "cash_contra_rehomed": 0,
                "cash_accounts_covered": len(acct_cash_windows),
            },
            "grand_total": _empty_rollup(base_ccy),
            "accounts": [],
            "securities": [],
            "securities_combined": [],
            "trades": [],
            "closed_lots": [],
            "open_lots": [],
            "coupon_payments": [],
            "corporate_actions": [],
            "corporate_action_warnings": [],
            "unmatched_sells": [],
            "missing_xml_isins": [],
        }

    # Group trades by ISIN to build terminal schedules once per unique security
    trades_by_isin: dict[str, list[RawTradeRow]] = defaultdict(list)
    for tr in trades:
        trades_by_isin[tr.isin].append(tr)

    sec_info_map: dict[str, SecurityTerminalInfo] = {}
    missing_xml_isins: list[dict[str, Any]] = []
    for isin, isin_trades in trades_by_isin.items():
        parsed = repo_getter(isin)
        info = build_security_terminal_info(
            isin=isin,
            sample_trades=isin_trades,
            parsed=parsed,
            as_of_date=as_of,
            quote_resolver=quote_resolver,
            fixing_store=store,
        )
        sec_info_map[isin] = info
        if not info.has_ore_xml and info.asset_class == "BOND":
            missing_xml_isins.append(
                {
                    "isin": isin,
                    "symbol": info.symbol,
                    "description": info.description,
                    "schedule_source": info.schedule_source,
                    "maturity_date": info.maturity_date.isoformat() if info.maturity_date else None,
                    "inferred_coupon_pct": info.inferred_coupon_pct,
                    "note": info.note,
                }
            )

    # Precompute FX rates to base_ccy per currency
    fx_cache: dict[str, tuple[float, str]] = {}

    def get_fx(ccy: str) -> tuple[float, str]:
        c = (ccy or "USD").upper()
        if c not in fx_cache:
            fx_cache[c] = _fx_rate_to_base(c, base_ccy, store)
        return fx_cache[c]

    # Resolve IBKR CorporateActions & CashTransactions (with contra '- TENDER' ISIN re-homing)
    maturity_by_isin = {k: v.maturity_date for k, v in sec_info_map.items()}
    resolved_cas_all, ca_resolve_stats, contra_to_orig = resolve_corporate_actions(
        merged_cas, maturity_by_isin=maturity_by_isin
    )
    resolved_cas = [ca for ca in resolved_cas_all if ca.report_date <= as_of]
    cas_by_acct_isin: dict[tuple[str, str], list[ResolvedCorporateAction]] = defaultdict(list)
    for ca in resolved_cas:
        cas_by_acct_isin[(ca.account_id, ca.isin)].append(ca)

    resolved_cash_all, cash_resolve_stats = resolve_cash_transactions(merged_cash, contra_to_orig=contra_to_orig)
    resolved_cash = [ce for ce in resolved_cash_all if ce.settle_date <= as_of]
    cash_by_acct_isin: dict[tuple[str, str], list[ResolvedCashEvent]] = defaultdict(list)
    for ce in resolved_cash:
        cash_by_acct_isin[(ce.account_id, ce.isin)].append(ce)

    # Run event-driven FIFO simulation per (account_id, isin)
    by_acct_isin: dict[tuple[str, str], list[RawTradeRow]] = defaultdict(list)
    account_aliases: dict[str, str] = {}
    for tr in trades:
        by_acct_isin[(tr.account_id, tr.isin)].append(tr)
        if tr.account_alias and tr.account_id not in account_aliases:
            account_aliases[tr.account_id] = tr.account_alias

    all_trade_records: list[dict[str, Any]] = []
    all_closed_lots: list[dict[str, Any]] = []
    all_open_lots: list[dict[str, Any]] = []
    all_coupon_payments: list[dict[str, Any]] = []
    all_corporate_actions: list[dict[str, Any]] = []
    corporate_action_warnings: list[dict[str, Any]] = []
    all_unmatched_sells: list[dict[str, Any]] = []
    security_rollups: list[dict[str, Any]] = []
    acct_xirr_cfs: dict[str, list[tuple[date, float]]] = defaultdict(list)
    grand_xirr_cfs: list[tuple[date, float]] = []
    rf_benchmarks_used: dict[str, str] = {}

    lot_counter = 0

    for (acct_id, isin), grp_trades in sorted(by_acct_isin.items()):
        info = sec_info_map[isin]
        parsed = repo_getter(isin)
        alias = account_aliases.get(acct_id, "")
        fx_to_base, fx_note = get_fx(info.currency)
        rf_bench_lbl = rf_engine.benchmark_label(info.currency)
        rf_benchmarks_used[info.currency] = rf_bench_lbl
        as_of_settle = info.as_of_settle_date or _add_business_days_simple(as_of, info.settlement_days)
        grp_cas = cas_by_acct_isin.get((acct_id, isin), [])
        grp_cash = cash_by_acct_isin.get((acct_id, isin), [])
        acct_windows = acct_ca_windows.get(acct_id, [])
        acct_cash_wins = acct_cash_windows.get(acct_id, [])

        # Build unified chronological event list:
        # Priority on identical settle_date: 0 = COUPON/AMORT/IBKR_CASH, 1 = BUY, 2 = SELL / CA_CLOSE, 3 = INFERRED_MATURITY
        events: list[tuple[date, int, str, Any]] = []

        first_trade_date = min(t.trade_date for t in grp_trades)
        cf_cutoff = as_of_settle
        if info.maturity_date is not None and info.maturity_date <= as_of:
            cf_cutoff = max(cf_cutoff, info.maturity_date)

        for cf in info.cashflows:
            if cf.cf_date < first_trade_date or cf.cf_date > cf_cutoff:
                continue
            # Actual IBKR <CashTransactions> override inferred ORE coupons/amorts inside their coverage window
            if _date_in_windows(cf.cf_date, acct_cash_wins):
                continue
            # Also avoid double-counting if an explicit IBKR cash event exists within ±2 days (standalone fragment)
            if any(abs((ce.settle_date - cf.cf_date).days) <= 2 for ce in grp_cash):
                continue
            is_mat_cf = (info.maturity_date is not None) and (cf.cf_date == info.maturity_date)
            # Coupons & interim amortizations run at Priority 0
            if cf.coupon_per_100 > 1e-9 or (cf.principal_per_100 > 1e-9 and not is_mat_cf):
                events.append((cf.cf_date, 0, "CASHFLOW", cf))

        for idx_ce, ce in enumerate(grp_cash):
            events.append((ce.settle_date, 0, f"IBKR_CASH_{idx_ce:06d}", ce))

        for idx_t, tr in enumerate(grp_trades):
            st_date = _resolve_trade_settle_date(tr.trade_date, parsed, info.settlement_days, tr.settle_date_override)
            prio = 1 if tr.quantity > 0 else 2
            events.append((st_date, prio, f"TRADE_{idx_t:06d}", (tr, st_date)))

        for idx_ca, ca in enumerate(grp_cas):
            events.append((ca.report_date, 2, f"CA_{idx_ca:06d}", ca))

        # Suppress automatic par-100 inferred maturity when CorporateActions cover maturity_date (or already redeemed it)
        mat_covered_by_ca_window = (
            info.maturity_date is not None and _date_in_windows(info.maturity_date, acct_windows)
        )
        has_terminal_ca = any(ca.ca_kind in {"MATURITY", "CALL", "DEFAULT"} for ca in grp_cas)
        if (
            info.maturity_date is not None
            and info.maturity_date <= as_of
            and not mat_covered_by_ca_window
            and not has_terminal_ca
        ):
            events.append((info.maturity_date, 3, "MATURITY", info.maturity_date))

        events.sort(key=lambda e: (e[0], e[1], e[2]))

        open_lots: list[OpenLot] = []

        # Per-(account, security) accumulators (native currency)
        sec_realized_price = 0.0
        sec_realized_carry = 0.0
        sec_realized_fees = 0.0
        sec_realized_coupons = 0.0
        sec_realized_total = 0.0
        sec_total_bought_face = 0.0
        sec_total_sold_face = 0.0
        sec_matured_face = 0.0
        sec_called_face = 0.0
        sec_tendered_face = 0.0
        sec_unmatched_face = 0.0
        sec_capital_closed = 0.0
        sec_dy_closed = 0.0
        sec_rf_closed = 0.0
        sec_weighted_days_num = 0.0
        sec_weighted_days_den = 0.0

        for ev_date, _prio, ev_tag, payload in events:
            if ev_tag.startswith("IBKR_CASH_"):
                cev: ResolvedCashEvent = payload
                entitled_lots = [lot for lot in open_lots if lot.open_settle_date < cev.settle_date]
                if not entitled_lots and open_lots:
                    entitled_lots = [lot for lot in open_lots if lot.open_settle_date <= cev.settle_date]
                entitled_face = sum(lot.orig_face_remaining for lot in entitled_lots)

                if entitled_face > 1e-6:
                    for lot in entitled_lots:
                        share = lot.orig_face_remaining / entitled_face
                        if abs(cev.coupon_cash) > 1e-9:
                            cpn_slice = cev.coupon_cash * share
                            lot.accumulated_coupons += cpn_slice
                            lot.cash_events.append((cev.settle_date, cpn_slice))
                            lot.coupon_events.append(
                                {
                                    "date": cev.settle_date.isoformat(),
                                    "amount": round(cpn_slice, 2),
                                    "face": round(lot.orig_face_remaining, 2),
                                    "source": "IBKR_CASH",
                                }
                            )
                        if cev.amort_cash > 1e-9 and lot.current_factor > 1e-9:
                            amort_slice = cev.amort_cash * share
                            if cev.post_factor is not None and 0.0 <= cev.post_factor < lot.current_factor - 1e-9:
                                delta_fac = lot.current_factor - cev.post_factor
                                amort_share = min(1.0, delta_fac / lot.current_factor)
                                new_fac = cev.post_factor
                            else:
                                curr_notional = lot.orig_face_remaining * lot.current_factor
                                amort_share = min(1.0, amort_slice / curr_notional) if curr_notional > 1e-9 else 0.0
                                new_fac = max(0.0, lot.current_factor * (1.0 - amort_share))
                            cost_slice = lot.remaining_buy_proceeds * amort_share  # negative
                            amort_gain = amort_slice + cost_slice
                            lot.remaining_buy_proceeds -= cost_slice
                            lot.current_factor = new_fac
                            lot.accumulated_amort_pnl += amort_gain
                            lot.cash_events.append((cev.settle_date, amort_slice))
                        if abs(cev.tax_fee_cash) > 1e-9:
                            tax_slice = cev.tax_fee_cash * share  # signed (negative)
                            lot.remaining_buy_fees += tax_slice

                    net_cash_base = (cev.coupon_cash + cev.amort_cash + cev.tax_fee_cash) * fx_to_base
                    acct_xirr_cfs[acct_id].append((cev.settle_date, net_cash_base))
                    grand_xirr_cfs.append((cev.settle_date, net_cash_base))

                if from_date is None or cev.settle_date >= from_date:
                    all_coupon_payments.append(
                        {
                            "account_id": acct_id,
                            "account_alias": alias,
                            "isin": isin,
                            "contra_isin": cev.contra_isin,
                            "symbol": info.symbol,
                            "description": info.description,
                            "payment_date": cev.settle_date.isoformat(),
                            "entitled_face": round(entitled_face, 2),
                            "coupon_cash": round(cev.coupon_cash, 2),
                            "amort_principal_cash": round(cev.amort_cash, 2),
                            "tax_fee_cash": round(cev.tax_fee_cash, 2),
                            "currency": info.currency,
                            "coupon_cash_base": round(cev.coupon_cash * fx_to_base, 2),
                            "schedule_source": "IBKR_CASH",
                            "prior_period_lot": entitled_face <= 1e-6,
                        }
                    )
                continue

            if ev_tag == "CASHFLOW":
                cf: ScheduledCashflow = payload
                if not open_lots:
                    continue
                is_mat_cf = (info.maturity_date is not None) and (cf.cf_date == info.maturity_date)
                total_cpn_acct = 0.0
                total_amort_acct = 0.0
                entitled_face = 0.0

                for lot in open_lots:
                    # Strictly settled before coupon date to be entitled
                    if lot.open_settle_date >= cf.cf_date:
                        continue
                    entitled_face += lot.orig_face_remaining
                    if cf.coupon_per_100 > 1e-9:
                        cpn_cash = lot.orig_face_remaining * (cf.coupon_per_100 / 100.0)
                        lot.accumulated_coupons += cpn_cash
                        lot.cash_events.append((cf.cf_date, cpn_cash))
                        lot.coupon_events.append(
                            {
                                "date": cf.cf_date.isoformat(),
                                "amount": round(cpn_cash, 2),
                                "face": round(lot.orig_face_remaining, 2),
                            }
                        )
                        total_cpn_acct += cpn_cash

                    # Interim scheduled principal amortization (before maturity)
                    if (not is_mat_cf) and cf.principal_per_100 > 1e-9 and lot.current_factor > 1e-9:
                        amort_cash = lot.orig_face_remaining * (cf.principal_per_100 / 100.0)
                        amort_share = min(1.0, (cf.principal_per_100 / 100.0) / lot.current_factor)
                        cost_slice = lot.remaining_buy_proceeds * amort_share  # negative
                        amort_gain = amort_cash + cost_slice
                        lot.remaining_buy_proceeds -= cost_slice
                        lot.current_factor = max(0.0, lot.current_factor - (cf.principal_per_100 / 100.0))
                        lot.accumulated_amort_pnl += amort_gain
                        lot.cash_events.append((cf.cf_date, amort_cash))
                        total_amort_acct += amort_cash

                if total_cpn_acct > 1e-6 or total_amort_acct > 1e-6:
                    cf_base = (total_cpn_acct + total_amort_acct) * fx_to_base
                    acct_xirr_cfs[acct_id].append((cf.cf_date, cf_base))
                    grand_xirr_cfs.append((cf.cf_date, cf_base))
                    if from_date is None or cf.cf_date >= from_date:
                        all_coupon_payments.append(
                            {
                                "account_id": acct_id,
                                "account_alias": alias,
                                "isin": isin,
                                "symbol": info.symbol,
                                "description": info.description,
                                "payment_date": cf.cf_date.isoformat(),
                                "entitled_face": round(entitled_face, 2),
                                "coupon_cash": round(total_cpn_acct, 2),
                                "amort_principal_cash": round(total_amort_acct, 2),
                                "currency": info.currency,
                                "coupon_cash_base": round(total_cpn_acct * fx_to_base, 2),
                                "schedule_source": info.schedule_source,
                            }
                        )
                continue

            if ev_tag.startswith("TRADE_"):
                tr, st_date = payload
                fees = tr.commission + tr.taxes

                if tr.quantity > 0:
                    # BUY -> open new FIFO lot
                    lot_counter += 1
                    lot_id = f"L{lot_counter:04d}"
                    sec_total_bought_face += tr.quantity
                    buy_fac = tr.principal_factor
                    if parsed is not None and abs(buy_fac - 1.0) < 1e-6:
                        try:
                            ql_f = float(parsed.bond.notional(to_ql_date(st_date))) / float(parsed.initial_notional or 100.0)
                            if 0.0 < ql_f <= 10.0 and abs(ql_f - 1.0) > 1e-4:
                                buy_fac = ql_f
                        except Exception:
                            pass
                    open_lots.append(
                        OpenLot(
                            lot_id=lot_id,
                            account_id=acct_id,
                            account_alias=alias,
                            isin=isin,
                            open_trade_date=tr.trade_date,
                            open_settle_date=st_date,
                            open_date_time=tr.date_time,
                            orig_face_open=tr.quantity,
                            orig_face_remaining=tr.quantity,
                            buy_price=tr.trade_price,
                            buy_factor=buy_fac,
                            current_factor=buy_fac,
                            remaining_buy_proceeds=tr.proceeds,
                            remaining_buy_accrued=tr.accrued_interest,
                            remaining_buy_fees=fees,
                        )
                    )
                    dirty_cash = tr.proceeds + tr.accrued_interest + fees
                    acct_xirr_cfs[acct_id].append((st_date, dirty_cash * fx_to_base))
                    grand_xirr_cfs.append((st_date, dirty_cash * fx_to_base))
                    if from_date is None or tr.trade_date >= from_date:
                        all_trade_records.append(
                            {
                                "account_id": acct_id,
                                "account_alias": alias,
                                "isin": isin,
                                "symbol": info.symbol,
                                "description": info.description,
                                "asset_class": info.asset_class,
                                "currency": info.currency,
                                "side": "BUY",
                                "event_type": "TRADE",
                                "trade_date": tr.trade_date.isoformat(),
                                "settle_date": st_date.isoformat(),
                                "date_time": tr.date_time,
                                "quantity": round(tr.quantity, 2),
                                "trade_price": round(tr.trade_price, 6),
                                "principal_factor": round(tr.principal_factor, 6),
                                "proceeds": round(tr.proceeds, 2),
                                "accrued_interest": round(tr.accrued_interest, 2),
                                "commission": round(tr.commission, 2),
                                "taxes": round(tr.taxes, 2),
                                "dirty_cash": round(dirty_cash, 2),
                                "realized_price_pnl": None,
                                "realized_carry_pnl": None,
                                "realized_fees_pnl": None,
                                "realized_total_pnl": None,
                                "realized_total_pnl_base": None,
                                "matched_lots": [lot_id],
                                "was_rebooked": tr.was_rebooked,
                                "notes": tr.notes,
                                "schedule_source": info.schedule_source,
                            }
                        )
                else:
                    # SELL -> FIFO match against open_lots
                    sell_face = abs(tr.quantity)
                    sec_total_sold_face += sell_face
                    sell_rem = sell_face

                    tr_price_pnl = 0.0
                    tr_carry_pnl = 0.0
                    tr_fees_pnl = 0.0
                    tr_total_pnl = 0.0
                    matched_lot_ids: list[str] = []

                    while sell_rem > 1e-6 and open_lots:
                        lot = open_lots[0]
                        matched = min(sell_rem, lot.orig_face_remaining)
                        lot_frac = matched / lot.orig_face_remaining
                        sell_frac = matched / sell_face

                        buy_proc_s = lot.remaining_buy_proceeds * lot_frac
                        buy_accr_s = lot.remaining_buy_accrued * lot_frac
                        buy_fees_s = lot.remaining_buy_fees * lot_frac
                        cpns_s = lot.accumulated_coupons * lot_frac
                        amort_pnl_s = lot.accumulated_amort_pnl * lot_frac

                        sell_proc_s = tr.proceeds * sell_frac
                        sell_accr_s = tr.accrued_interest * sell_frac
                        sell_fees_s = fees * sell_frac

                        price_pnl = sell_proc_s + buy_proc_s + amort_pnl_s
                        carry_pnl = buy_accr_s + cpns_s + sell_accr_s
                        fees_pnl = buy_fees_s + sell_fees_s
                        total_pnl = price_pnl + carry_pnl + fees_pnl

                        cap_deployed = abs(buy_proc_s + buy_accr_s + buy_fees_s)
                        hold_days = max(0, (st_date - lot.open_settle_date).days)
                        ret_pct = (total_pnl / cap_deployed * 100.0) if cap_deployed > 1e-6 else None

                        lot_cf_slice = [(d_cf, amt * lot_frac) for d_cf, amt in lot.cash_events]
                        lot_dy, lot_rf_pnl = rf_engine.evaluate_lot(
                            info.currency, cap_deployed, lot.open_settle_date, st_date, lot_cf_slice
                        )
                        lot_excess_pnl = total_pnl - lot_rf_pnl
                        lot_ann_pct = (total_pnl / lot_dy * 100.0) if lot_dy > 1e-9 else None
                        lot_rf_ann_pct = (lot_rf_pnl / lot_dy * 100.0) if lot_dy > 1e-9 else None
                        lot_excess_ann_pct = (lot_excess_pnl / lot_dy * 100.0) if lot_dy > 1e-9 else None

                        # Matched sell dirty inflow for XIRR (excludes unmatched prior-period portion)
                        sell_dirty_slice_base = (sell_proc_s + sell_accr_s + sell_fees_s) * fx_to_base
                        acct_xirr_cfs[acct_id].append((st_date, sell_dirty_slice_base))
                        grand_xirr_cfs.append((st_date, sell_dirty_slice_base))

                        in_window = from_date is None or tr.trade_date >= from_date
                        matched_lot_ids.append(lot.lot_id)
                        tr_price_pnl += price_pnl
                        tr_carry_pnl += carry_pnl
                        tr_fees_pnl += fees_pnl
                        tr_total_pnl += total_pnl

                        if in_window:
                            sec_realized_price += price_pnl
                            sec_realized_carry += carry_pnl
                            sec_realized_fees += fees_pnl
                            sec_realized_coupons += cpns_s
                            sec_realized_total += total_pnl
                            sec_capital_closed += cap_deployed
                            sec_dy_closed += lot_dy
                            sec_rf_closed += lot_rf_pnl
                            sec_weighted_days_num += cap_deployed * max(1, hold_days)
                            sec_weighted_days_den += cap_deployed

                            all_closed_lots.append(
                                {
                                    "lot_id": lot.lot_id,
                                    "account_id": acct_id,
                                    "account_alias": alias,
                                    "isin": isin,
                                    "symbol": info.symbol,
                                    "description": info.description,
                                    "asset_class": info.asset_class,
                                    "currency": info.currency,
                                    "close_type": "SELL",
                                    "open_date": lot.open_trade_date.isoformat(),
                                    "open_settle_date": lot.open_settle_date.isoformat(),
                                    "close_date": tr.trade_date.isoformat(),
                                    "close_settle_date": st_date.isoformat(),
                                    "holding_days": hold_days,
                                    "face_matched": round(matched, 2),
                                    "buy_price": round(lot.buy_price, 6),
                                    "sell_price": round(tr.trade_price, 6),
                                    "buy_proceeds": round(buy_proc_s, 2),
                                    "sell_proceeds": round(sell_proc_s, 2),
                                    "buy_accrued": round(buy_accr_s, 2),
                                    "coupons_received": round(cpns_s, 2),
                                    "sell_accrued": round(sell_accr_s, 2),
                                    "price_pnl": round(price_pnl, 2),
                                    "carry_pnl": round(carry_pnl, 2),
                                    "fees_pnl": round(fees_pnl, 2),
                                    "total_pnl": round(total_pnl, 2),
                                    "total_pnl_base": round(total_pnl * fx_to_base, 2),
                                    "capital_deployed": round(cap_deployed, 2),
                                    "dollar_years": round(lot_dy, 4),
                                    "dollar_years_base": round(lot_dy * fx_to_base, 4),
                                    "return_pct": round(ret_pct, 3) if ret_pct is not None else None,
                                    "annualized_return_pct": round(lot_ann_pct, 2) if lot_ann_pct is not None else None,
                                    "rf_pnl": round(lot_rf_pnl, 2),
                                    "rf_pnl_base": round(lot_rf_pnl * fx_to_base, 2),
                                    "rf_ann_return_pct": round(lot_rf_ann_pct, 2) if lot_rf_ann_pct is not None else None,
                                    "excess_pnl": round(lot_excess_pnl, 2),
                                    "excess_pnl_base": round(lot_excess_pnl * fx_to_base, 2),
                                    "excess_ann_pct": round(lot_excess_ann_pct, 2) if lot_excess_ann_pct is not None else None,
                                    "rf_benchmark": rf_bench_lbl,
                                    "schedule_source": info.schedule_source,
                                }
                            )

                        # Reduce lot
                        rem_frac = 1.0 - lot_frac
                        lot.orig_face_remaining -= matched
                        lot.remaining_buy_proceeds *= rem_frac
                        lot.remaining_buy_accrued *= rem_frac
                        lot.remaining_buy_fees *= rem_frac
                        lot.accumulated_coupons *= rem_frac
                        lot.accumulated_amort_pnl *= rem_frac
                        lot.cash_events = [(d_cf, amt * rem_frac) for d_cf, amt in lot.cash_events]
                        if lot.orig_face_remaining <= 1e-6:
                            open_lots.pop(0)
                        sell_rem -= matched

                    unmatched_note = tr.notes
                    in_window_tr = from_date is None or tr.trade_date >= from_date
                    if sell_rem > 1e-6:
                        if in_window_tr:
                            sec_unmatched_face += sell_rem
                            u_frac = sell_rem / sell_face
                            all_unmatched_sells.append(
                                {
                                    "account_id": acct_id,
                                    "account_alias": alias,
                                    "isin": isin,
                                    "symbol": info.symbol,
                                    "description": info.description,
                                    "asset_class": info.asset_class,
                                    "currency": info.currency,
                                    "trade_date": tr.trade_date.isoformat(),
                                    "unmatched_face": round(sell_rem, 2),
                                    "sell_price": round(tr.trade_price, 6),
                                    "proceeds": round(tr.proceeds * u_frac, 2),
                                    "accrued_interest": round(tr.accrued_interest * u_frac, 2),
                                    "fees": round(fees * u_frac, 2),
                                    "reason": "Prior-period opening lot missing (upload earlier year file to match)",
                                }
                            )
                        unmatched_note = (
                            f"{tr.notes}; Unmatched prior-period sell ({sell_rem:,.0f} face)"
                            if tr.notes
                            else f"Unmatched prior-period sell ({sell_rem:,.0f} face)"
                        )

                    matched_any = len(matched_lot_ids) > 0
                    dirty_cash = tr.proceeds + tr.accrued_interest + fees
                    if in_window_tr:
                        all_trade_records.append(
                            {
                                "account_id": acct_id,
                                "account_alias": alias,
                                "isin": isin,
                                "symbol": info.symbol,
                                "description": info.description,
                                "asset_class": info.asset_class,
                                "currency": info.currency,
                                "side": "SELL",
                                "event_type": "TRADE",
                                "trade_date": tr.trade_date.isoformat(),
                                "settle_date": st_date.isoformat(),
                                "date_time": tr.date_time,
                                "quantity": round(tr.quantity, 2),
                                "trade_price": round(tr.trade_price, 6),
                                "principal_factor": round(tr.principal_factor, 6),
                                "proceeds": round(tr.proceeds, 2),
                                "accrued_interest": round(tr.accrued_interest, 2),
                                "commission": round(tr.commission, 2),
                                "taxes": round(tr.taxes, 2),
                                "dirty_cash": round(dirty_cash, 2),
                                "realized_price_pnl": round(tr_price_pnl, 2) if matched_any else None,
                                "realized_carry_pnl": round(tr_carry_pnl, 2) if matched_any else None,
                                "realized_fees_pnl": round(tr_fees_pnl, 2) if matched_any else None,
                                "realized_total_pnl": round(tr_total_pnl, 2) if matched_any else None,
                                "realized_total_pnl_base": round(tr_total_pnl * fx_to_base, 2) if matched_any else None,
                                "matched_lots": matched_lot_ids,
                                "unmatched_face": round(sell_rem, 2) if sell_rem > 1e-6 else 0.0,
                                "was_rebooked": tr.was_rebooked,
                                "notes": unmatched_note,
                                "schedule_source": info.schedule_source,
                            }
                        )
                continue

            if ev_tag.startswith("CA_"):
                ca: ResolvedCorporateAction = payload
                ca_face = ca.face_closed
                ca_rem = ca_face
                ca_dt = ca.report_date
                # Suppress inferred stub accrued when actual IBKR <CashTransactions> cover this date or paid a coupon within ±2 days
                cash_covers_ca_accr = _date_in_windows(ca_dt, acct_cash_wins) or any(
                    abs(ce.coupon_cash) > 1e-6 and abs((ce.settle_date - ca_dt).days) <= 2 for ce in grp_cash
                )
                stub_accr_per_100 = 0.0 if cash_covers_ca_accr else _compute_ca_exit_accrued_per_100(ca_dt, ca.ca_kind, info, parsed, store)

                ca_price_pnl = 0.0
                ca_carry_pnl = 0.0
                ca_fees_pnl = 0.0
                ca_total_pnl = 0.0
                ca_matched_face_tot = 0.0
                ca_matched_proc_tot = 0.0
                ca_matched_accr_tot = 0.0
                ca_lot_ids: list[str] = []

                while ca_rem > 1e-6 and open_lots:
                    lot = open_lots[0]
                    matched = min(ca_rem, lot.orig_face_remaining)
                    lot_frac = matched / lot.orig_face_remaining
                    ca_frac = matched / ca_face

                    buy_proc_s = lot.remaining_buy_proceeds * lot_frac
                    buy_accr_s = lot.remaining_buy_accrued * lot_frac
                    buy_fees_s = lot.remaining_buy_fees * lot_frac
                    cpns_s = lot.accumulated_coupons * lot_frac
                    amort_pnl_s = lot.accumulated_amort_pnl * lot_frac

                    exit_proc_s = ca.proceeds * ca_frac
                    exit_accr_s = matched * (stub_accr_per_100 / 100.0)

                    price_pnl = exit_proc_s + buy_proc_s + amort_pnl_s
                    carry_pnl = buy_accr_s + cpns_s + exit_accr_s
                    fees_pnl = buy_fees_s
                    total_pnl = price_pnl + carry_pnl + fees_pnl

                    cap_deployed = abs(buy_proc_s + buy_accr_s + buy_fees_s)
                    hold_days = max(0, (ca_dt - lot.open_settle_date).days)
                    ret_pct = (total_pnl / cap_deployed * 100.0) if cap_deployed > 1e-6 else None

                    lot_cf_slice = [(d_cf, amt * lot_frac) for d_cf, amt in lot.cash_events]
                    lot_dy, lot_rf_pnl = rf_engine.evaluate_lot(
                        info.currency, cap_deployed, lot.open_settle_date, ca_dt, lot_cf_slice
                    )
                    lot_excess_pnl = total_pnl - lot_rf_pnl
                    lot_ann_pct = (total_pnl / lot_dy * 100.0) if lot_dy > 1e-9 else None
                    lot_rf_ann_pct = (lot_rf_pnl / lot_dy * 100.0) if lot_dy > 1e-9 else None
                    lot_excess_ann_pct = (lot_excess_pnl / lot_dy * 100.0) if lot_dy > 1e-9 else None

                    acct_xirr_cfs[acct_id].append((ca_dt, (exit_proc_s + exit_accr_s) * fx_to_base))
                    grand_xirr_cfs.append((ca_dt, (exit_proc_s + exit_accr_s) * fx_to_base))

                    in_window_ca = from_date is None or ca_dt >= from_date
                    ca_lot_ids.append(lot.lot_id)
                    ca_matched_face_tot += matched
                    ca_matched_proc_tot += exit_proc_s
                    ca_matched_accr_tot += exit_accr_s
                    ca_price_pnl += price_pnl
                    ca_carry_pnl += carry_pnl
                    ca_fees_pnl += fees_pnl
                    ca_total_pnl += total_pnl

                    if in_window_ca:
                        if ca.ca_kind == "CALL":
                            sec_called_face += matched
                        elif ca.ca_kind == "TENDER":
                            sec_tendered_face += matched
                        else:
                            sec_matured_face += matched
                        sec_realized_price += price_pnl
                        sec_realized_carry += carry_pnl
                        sec_realized_fees += fees_pnl
                        sec_realized_coupons += cpns_s
                        sec_realized_total += total_pnl
                        sec_capital_closed += cap_deployed
                        sec_dy_closed += lot_dy
                        sec_rf_closed += lot_rf_pnl
                        sec_weighted_days_num += cap_deployed * max(1, hold_days)
                        sec_weighted_days_den += cap_deployed

                        all_closed_lots.append(
                            {
                                "lot_id": lot.lot_id,
                                "account_id": acct_id,
                                "account_alias": alias,
                                "isin": isin,
                                "symbol": info.symbol,
                                "description": info.description,
                                "asset_class": info.asset_class,
                                "currency": info.currency,
                                "close_type": ca.ca_kind,
                                "open_date": lot.open_trade_date.isoformat(),
                                "open_settle_date": lot.open_settle_date.isoformat(),
                                "close_date": ca_dt.isoformat(),
                                "close_settle_date": ca_dt.isoformat(),
                                "holding_days": hold_days,
                                "face_matched": round(matched, 2),
                                "buy_price": round(lot.buy_price, 6),
                                "sell_price": round(ca.effective_price, 6),
                                "buy_proceeds": round(buy_proc_s, 2),
                                "sell_proceeds": round(exit_proc_s, 2),
                                "buy_accrued": round(buy_accr_s, 2),
                                "coupons_received": round(cpns_s, 2),
                                "sell_accrued": round(exit_accr_s, 2),
                                "price_pnl": round(price_pnl, 2),
                                "carry_pnl": round(carry_pnl, 2),
                                "fees_pnl": round(fees_pnl, 2),
                                "total_pnl": round(total_pnl, 2),
                                "total_pnl_base": round(total_pnl * fx_to_base, 2),
                                "capital_deployed": round(cap_deployed, 2),
                                "dollar_years": round(lot_dy, 4),
                                "dollar_years_base": round(lot_dy * fx_to_base, 4),
                                "return_pct": round(ret_pct, 3) if ret_pct is not None else None,
                                "annualized_return_pct": round(lot_ann_pct, 2) if lot_ann_pct is not None else None,
                                "rf_pnl": round(lot_rf_pnl, 2),
                                "rf_pnl_base": round(lot_rf_pnl * fx_to_base, 2),
                                "rf_ann_return_pct": round(lot_rf_ann_pct, 2) if lot_rf_ann_pct is not None else None,
                                "excess_pnl": round(lot_excess_pnl, 2),
                                "excess_pnl_base": round(lot_excess_pnl * fx_to_base, 2),
                                "excess_ann_pct": round(lot_excess_ann_pct, 2) if lot_excess_ann_pct is not None else None,
                                "rf_benchmark": rf_bench_lbl,
                                "schedule_source": f"CA_{ca.ca_kind}",
                            }
                        )

                    rem_frac = 1.0 - lot_frac
                    lot.orig_face_remaining -= matched
                    lot.remaining_buy_proceeds *= rem_frac
                    lot.remaining_buy_accrued *= rem_frac
                    lot.remaining_buy_fees *= rem_frac
                    lot.accumulated_coupons *= rem_frac
                    lot.accumulated_amort_pnl *= rem_frac
                    lot.cash_events = [(d_cf, amt * rem_frac) for d_cf, amt in lot.cash_events]
                    if lot.orig_face_remaining <= 1e-6:
                        open_lots.pop(0)
                    ca_rem -= matched

                in_window_ca_rec = from_date is None or ca_dt >= from_date
                if ca_rem > 1e-6 and in_window_ca_rec:
                    sec_unmatched_face += ca_rem
                    u_frac = ca_rem / ca_face
                    all_unmatched_sells.append(
                        {
                            "account_id": acct_id,
                            "account_alias": alias,
                            "isin": isin,
                            "symbol": info.symbol,
                            "description": info.description,
                            "asset_class": info.asset_class,
                            "currency": info.currency,
                            "trade_date": ca_dt.isoformat(),
                            "unmatched_face": round(ca_rem, 2),
                            "sell_price": round(ca.effective_price, 6),
                            "proceeds": round(ca.proceeds * u_frac, 2),
                            "accrued_interest": round(ca_rem * (stub_accr_per_100 / 100.0), 2),
                            "fees": 0.0,
                            "reason": f"Prior-period opening lot missing for IBKR CorporateAction ({ca.ca_kind})",
                        }
                    )

                if in_window_ca_rec:
                    matched_any = len(ca_lot_ids) > 0
                    ca_note_parts = [f"IBKR CA {ca.raw_ca_type} ({ca.ca_kind})"]
                    if ca.contra_isin:
                        ca_note_parts.append(f"via contra {ca.contra_isin}")
                    if stub_accr_per_100 > 1e-6:
                        ca_note_parts.append(f"stub accr {stub_accr_per_100:.4f}/100")
                    ca_note = " · ".join(ca_note_parts)
                    all_corporate_actions.append(
                        {
                            "account_id": acct_id,
                            "account_alias": alias,
                            "isin": isin,
                            "contra_isin": ca.contra_isin,
                            "symbol": info.symbol,
                            "description": info.description,
                            "action_description": ca.action_description,
                            "asset_class": info.asset_class,
                            "currency": info.currency,
                            "ca_kind": ca.ca_kind,
                            "raw_ca_type": ca.raw_ca_type,
                            "report_date": ca_dt.isoformat(),
                            "tender_transfer_date": ca.tender_transfer_date.isoformat() if ca.tender_transfer_date else None,
                            "face_closed": round(ca_face, 2),
                            "face_matched": round(ca_matched_face_tot, 2),
                            "effective_price": round(ca.effective_price, 4),
                            "proceeds": round(ca.proceeds, 2),
                            "inferred_exit_accrued": round(ca_matched_accr_tot, 2),
                            "realized_total_pnl": round(ca_total_pnl, 2) if matched_any else None,
                            "action_id": ca.action_id,
                        }
                    )
                    all_trade_records.append(
                        {
                            "account_id": acct_id,
                            "account_alias": alias,
                            "isin": isin,
                            "symbol": info.symbol,
                            "description": info.description,
                            "asset_class": info.asset_class,
                            "currency": info.currency,
                            "side": ca.ca_kind,
                            "event_type": f"CA_{ca.ca_kind}",
                            "trade_date": ca_dt.isoformat(),
                            "settle_date": ca_dt.isoformat(),
                            "date_time": ca.date_time,
                            "quantity": round(-ca_face, 2),
                            "trade_price": round(ca.effective_price, 6),
                            "principal_factor": round(ca.principal_factor, 6),
                            "proceeds": round(ca.proceeds, 2),
                            "accrued_interest": round(ca_matched_accr_tot, 2),
                            "commission": 0.0,
                            "taxes": 0.0,
                            "dirty_cash": round(ca.proceeds + ca_matched_accr_tot, 2),
                            "realized_price_pnl": round(ca_price_pnl, 2) if matched_any else None,
                            "realized_carry_pnl": round(ca_carry_pnl, 2) if matched_any else None,
                            "realized_fees_pnl": round(ca_fees_pnl, 2) if matched_any else None,
                            "realized_total_pnl": round(ca_total_pnl, 2) if matched_any else None,
                            "realized_total_pnl_base": round(ca_total_pnl * fx_to_base, 2) if matched_any else None,
                            "matched_lots": ca_lot_ids,
                            "unmatched_face": round(ca_rem, 2) if ca_rem > 1e-6 else 0.0,
                            "was_rebooked": False,
                            "notes": ca_note,
                            "schedule_source": f"CA_{ca.ca_kind}",
                        }
                    )
                continue

            if ev_tag == "MATURITY":
                mat_dt: date = payload
                if not open_lots:
                    continue

                mat_face_total = 0.0
                mat_proc_total = 0.0
                mat_price_pnl_total = 0.0
                mat_carry_pnl_total = 0.0
                mat_fees_pnl_total = 0.0
                mat_total_pnl_total = 0.0
                mat_lot_ids: list[str] = []

                while open_lots:
                    lot = open_lots.pop(0)
                    matched = lot.orig_face_remaining
                    redemption_proceeds = matched * lot.current_factor  # par 100 on remaining current face

                    price_pnl = redemption_proceeds + lot.remaining_buy_proceeds + lot.accumulated_amort_pnl
                    carry_pnl = lot.remaining_buy_accrued + lot.accumulated_coupons
                    fees_pnl = lot.remaining_buy_fees
                    total_pnl = price_pnl + carry_pnl + fees_pnl

                    cap_deployed = abs(lot.remaining_buy_proceeds + lot.remaining_buy_accrued + lot.remaining_buy_fees)
                    hold_days = max(0, (mat_dt - lot.open_settle_date).days)
                    ret_pct = (total_pnl / cap_deployed * 100.0) if cap_deployed > 1e-6 else None

                    lot_dy, lot_rf_pnl = rf_engine.evaluate_lot(
                        info.currency, cap_deployed, lot.open_settle_date, mat_dt, lot.cash_events
                    )
                    lot_excess_pnl = total_pnl - lot_rf_pnl
                    lot_ann_pct = (total_pnl / lot_dy * 100.0) if lot_dy > 1e-9 else None
                    lot_rf_ann_pct = (lot_rf_pnl / lot_dy * 100.0) if lot_dy > 1e-9 else None
                    lot_excess_ann_pct = (lot_excess_pnl / lot_dy * 100.0) if lot_dy > 1e-9 else None

                    acct_xirr_cfs[acct_id].append((mat_dt, redemption_proceeds * fx_to_base))
                    grand_xirr_cfs.append((mat_dt, redemption_proceeds * fx_to_base))

                    in_window_mat = from_date is None or mat_dt >= from_date
                    mat_face_total += matched
                    mat_proc_total += redemption_proceeds
                    mat_price_pnl_total += price_pnl
                    mat_carry_pnl_total += carry_pnl
                    mat_fees_pnl_total += fees_pnl
                    mat_total_pnl_total += total_pnl
                    mat_lot_ids.append(lot.lot_id)

                    if in_window_mat:
                        sec_matured_face += matched
                        sec_realized_price += price_pnl
                        sec_realized_carry += carry_pnl
                        sec_realized_fees += fees_pnl
                        sec_realized_coupons += lot.accumulated_coupons
                        sec_realized_total += total_pnl
                        sec_capital_closed += cap_deployed
                        sec_dy_closed += lot_dy
                        sec_rf_closed += lot_rf_pnl
                        sec_weighted_days_num += cap_deployed * max(1, hold_days)
                        sec_weighted_days_den += cap_deployed

                        all_closed_lots.append(
                            {
                                "lot_id": lot.lot_id,
                                "account_id": acct_id,
                                "account_alias": alias,
                                "isin": isin,
                                "symbol": info.symbol,
                                "description": info.description,
                                "asset_class": info.asset_class,
                                "currency": info.currency,
                                "close_type": "MATURITY",
                                "open_date": lot.open_trade_date.isoformat(),
                                "open_settle_date": lot.open_settle_date.isoformat(),
                                "close_date": mat_dt.isoformat(),
                                "close_settle_date": mat_dt.isoformat(),
                                "holding_days": hold_days,
                                "face_matched": round(matched, 2),
                                "buy_price": round(lot.buy_price, 6),
                                "sell_price": 100.0,
                                "buy_proceeds": round(lot.remaining_buy_proceeds, 2),
                                "sell_proceeds": round(redemption_proceeds, 2),
                                "buy_accrued": round(lot.remaining_buy_accrued, 2),
                                "coupons_received": round(lot.accumulated_coupons, 2),
                                "sell_accrued": 0.0,
                                "price_pnl": round(price_pnl, 2),
                                "carry_pnl": round(carry_pnl, 2),
                                "fees_pnl": round(fees_pnl, 2),
                                "total_pnl": round(total_pnl, 2),
                                "total_pnl_base": round(total_pnl * fx_to_base, 2),
                                "capital_deployed": round(cap_deployed, 2),
                                "dollar_years": round(lot_dy, 4),
                                "dollar_years_base": round(lot_dy * fx_to_base, 4),
                                "return_pct": round(ret_pct, 3) if ret_pct is not None else None,
                                "annualized_return_pct": round(lot_ann_pct, 2) if lot_ann_pct is not None else None,
                                "rf_pnl": round(lot_rf_pnl, 2),
                                "rf_pnl_base": round(lot_rf_pnl * fx_to_base, 2),
                                "rf_ann_return_pct": round(lot_rf_ann_pct, 2) if lot_rf_ann_pct is not None else None,
                                "excess_pnl": round(lot_excess_pnl, 2),
                                "excess_pnl_base": round(lot_excess_pnl * fx_to_base, 2),
                                "excess_ann_pct": round(lot_excess_ann_pct, 2) if lot_excess_ann_pct is not None else None,
                                "rf_benchmark": rf_bench_lbl,
                                "schedule_source": info.schedule_source,
                            }
                        )

                if from_date is None or mat_dt >= from_date:
                    all_trade_records.append(
                        {
                            "account_id": acct_id,
                            "account_alias": alias,
                            "isin": isin,
                            "symbol": info.symbol,
                            "description": info.description,
                            "asset_class": info.asset_class,
                            "currency": info.currency,
                            "side": "MATURITY",
                            "event_type": "INFERRED_MATURITY",
                            "trade_date": mat_dt.isoformat(),
                            "settle_date": mat_dt.isoformat(),
                            "date_time": f"{mat_dt.strftime('%Y%m%d')};170000",
                            "quantity": round(-mat_face_total, 2),
                            "trade_price": 100.0,
                            "principal_factor": round(info.current_factor, 6),
                            "proceeds": round(mat_proc_total, 2),
                            "accrued_interest": 0.0,
                            "commission": 0.0,
                            "taxes": 0.0,
                            "dirty_cash": round(mat_proc_total, 2),
                            "realized_price_pnl": round(mat_price_pnl_total, 2),
                            "realized_carry_pnl": round(mat_carry_pnl_total, 2),
                            "realized_fees_pnl": round(mat_fees_pnl_total, 2),
                            "realized_total_pnl": round(mat_total_pnl_total, 2),
                            "realized_total_pnl_base": round(mat_total_pnl_total * fx_to_base, 2),
                            "matched_lots": mat_lot_ids,
                            "was_rebooked": False,
                            "notes": f"Inferred par redemption ({info.schedule_source})",
                            "schedule_source": info.schedule_source,
                        }
                    )

        # Mark-to-market any remaining open lots as of `as_of`
        sec_open_face = 0.0
        sec_open_clean_cost = 0.0
        sec_open_clean_mv = 0.0
        sec_open_dirty_mv = 0.0
        sec_open_accrued_now = 0.0
        sec_unreal_price = 0.0
        sec_unreal_carry = 0.0
        sec_unreal_fees = 0.0
        sec_unreal_coupons = 0.0
        sec_unreal_total = 0.0
        sec_capital_open = 0.0
        sec_dy_open = 0.0
        sec_rf_open = 0.0
        has_open_price = info.current_clean_price is not None and info.current_clean_price > 0

        for lot in open_lots:
            face_rem = lot.orig_face_remaining
            sec_open_face += face_rem
            clean_cost = abs(lot.remaining_buy_proceeds)
            sec_open_clean_cost += clean_cost
            cap_open = abs(lot.remaining_buy_proceeds + lot.remaining_buy_accrued + lot.remaining_buy_fees)
            sec_capital_open += cap_open

            cur_accr = face_rem * (info.current_accrued_orig / 100.0)
            sec_open_accrued_now += cur_accr
            carry_open = lot.remaining_buy_accrued + lot.accumulated_coupons + cur_accr
            fees_open = lot.remaining_buy_fees

            if has_open_price:
                cur_clean_mv = face_rem * lot.current_factor * (float(info.current_clean_price) / 100.0)
                cur_dirty_mv = cur_clean_mv + cur_accr
                price_open = cur_clean_mv + lot.remaining_buy_proceeds + lot.accumulated_amort_pnl
                total_open = price_open + carry_open + fees_open
                sec_open_clean_mv += cur_clean_mv
                sec_open_dirty_mv += cur_dirty_mv
                sec_unreal_price += price_open
                sec_unreal_total += total_open
                acct_xirr_cfs[acct_id].append((as_of_settle, cur_dirty_mv * fx_to_base))
                grand_xirr_cfs.append((as_of_settle, cur_dirty_mv * fx_to_base))
            else:
                cur_clean_mv = None
                cur_dirty_mv = None
                price_open = None
                total_open = None

            sec_unreal_carry += carry_open
            sec_unreal_fees += fees_open
            sec_unreal_coupons += lot.accumulated_coupons

            hold_days = max(0, (as_of_settle - lot.open_settle_date).days)
            ret_pct = (total_open / cap_open * 100.0) if (total_open is not None and cap_open > 1e-6) else None

            lot_dy, lot_rf_pnl = rf_engine.evaluate_lot(
                info.currency, cap_open, lot.open_settle_date, as_of_settle, lot.cash_events
            )
            sec_dy_open += lot_dy
            sec_rf_open += lot_rf_pnl
            sec_weighted_days_num += cap_open * max(1, hold_days)
            sec_weighted_days_den += cap_open

            eff_open_pnl = total_open if total_open is not None else (carry_open + fees_open)
            lot_excess_pnl = eff_open_pnl - lot_rf_pnl
            lot_ann_pct = (eff_open_pnl / lot_dy * 100.0) if (total_open is not None and lot_dy > 1e-9) else None
            lot_rf_ann_pct = (lot_rf_pnl / lot_dy * 100.0) if lot_dy > 1e-9 else None
            lot_excess_ann_pct = (lot_excess_pnl / lot_dy * 100.0) if (total_open is not None and lot_dy > 1e-9) else None

            all_open_lots.append(
                {
                    "lot_id": lot.lot_id,
                    "account_id": acct_id,
                    "account_alias": alias,
                    "isin": isin,
                    "symbol": info.symbol,
                    "description": info.description,
                    "asset_class": info.asset_class,
                    "currency": info.currency,
                    "open_date": lot.open_trade_date.isoformat(),
                    "open_settle_date": lot.open_settle_date.isoformat(),
                    "holding_days": hold_days,
                    "orig_face_open": round(lot.orig_face_open, 2),
                    "face_remaining": round(face_rem, 2),
                    "buy_price": round(lot.buy_price, 6),
                    "current_price": round(float(info.current_clean_price), 4) if has_open_price else None,
                    "price_source": info.price_source,
                    "current_factor": round(lot.current_factor, 6),
                    "clean_cost": round(clean_cost, 2),
                    "clean_mv": round(cur_clean_mv, 2) if cur_clean_mv is not None else None,
                    "dirty_mv": round(cur_dirty_mv, 2) if cur_dirty_mv is not None else None,
                    "buy_accrued": round(lot.remaining_buy_accrued, 2),
                    "coupons_received": round(lot.accumulated_coupons, 2),
                    "current_accrued": round(cur_accr, 2),
                    "unrealized_price_pnl": round(price_open, 2) if price_open is not None else None,
                    "carry_pnl": round(carry_open, 2),
                    "fees_pnl": round(fees_open, 2),
                    "total_pnl": round(total_open, 2) if total_open is not None else None,
                    "total_pnl_base": round(total_open * fx_to_base, 2) if total_open is not None else None,
                    "capital_deployed": round(cap_open, 2),
                    "dollar_years": round(lot_dy, 4),
                    "dollar_years_base": round(lot_dy * fx_to_base, 4),
                    "return_pct": round(ret_pct, 3) if ret_pct is not None else None,
                    "annualized_return_pct": round(lot_ann_pct, 2) if lot_ann_pct is not None else None,
                    "rf_pnl": round(lot_rf_pnl, 2),
                    "rf_pnl_base": round(lot_rf_pnl * fx_to_base, 2),
                    "rf_ann_return_pct": round(lot_rf_ann_pct, 2) if lot_rf_ann_pct is not None else None,
                    "excess_pnl": round(lot_excess_pnl, 2) if total_open is not None else None,
                    "excess_pnl_base": round(lot_excess_pnl * fx_to_base, 2) if total_open is not None else None,
                    "excess_ann_pct": round(lot_excess_ann_pct, 2) if lot_excess_ann_pct is not None else None,
                    "rf_benchmark": rf_bench_lbl,
                    "schedule_source": info.schedule_source,
                    "has_ore_xml": info.has_ore_xml,
                }
            )

        # Flag potential default / unpaid maturity when open lots remain past maturity inside a CA window
        past_maturity_unpaid = (
            sec_open_face > 1e-6
            and info.maturity_date is not None
            and info.maturity_date <= as_of
            and mat_covered_by_ca_window
        )
        if past_maturity_unpaid:
            corporate_action_warnings.append(
                {
                    "account_id": acct_id,
                    "account_alias": alias,
                    "isin": isin,
                    "description": info.description,
                    "maturity_date": info.maturity_date.isoformat(),
                    "open_face": round(sec_open_face, 2),
                    "reason": (
                        f"Maturity {info.maturity_date.isoformat()} fell inside uploaded CorporateActions window "
                        "with no BM/TM redemption event — possible default or missing corporate action."
                    ),
                }
            )

        # Average clean cost per 100 current face for remaining open position
        open_curr_face = sum(lot.orig_face_remaining * lot.current_factor for lot in open_lots)
        open_avg_cost = (
            (sec_open_clean_cost / (open_curr_face / 100.0))
            if open_curr_face > 1e-6
            else None
        )
        ca_exit_face = sec_matured_face + sec_called_face + sec_tendered_face
        if past_maturity_unpaid:
            status = "PAST_MATURITY"
        elif sec_open_face > 1e-6:
            status = "OPEN"
        elif sec_tendered_face > 1e-6 and sec_total_sold_face <= 1e-6 and sec_matured_face <= 1e-6 and sec_called_face <= 1e-6:
            status = "TENDERED"
        elif sec_called_face > 1e-6 and sec_total_sold_face <= 1e-6 and sec_matured_face <= 1e-6 and sec_tendered_face <= 1e-6:
            status = "CALLED"
        elif ca_exit_face > 1e-6 and sec_total_sold_face <= 1e-6:
            status = "MATURED"
        elif ca_exit_face > 1e-6:
            status = "PARTIAL_MATURED"
        elif sec_unmatched_face > 1e-6 and sec_total_bought_face <= 1e-6:
            status = "UNMATCHED"
        else:
            status = "CLOSED"

        comb_price = sec_realized_price + (sec_unreal_price if has_open_price else 0.0)
        comb_carry = sec_realized_carry + sec_unreal_carry
        comb_fees = sec_realized_fees + sec_unreal_fees
        comb_coupons = sec_realized_coupons + sec_unreal_coupons
        comb_total = sec_realized_total + (sec_unreal_total if has_open_price else (sec_unreal_carry + sec_unreal_fees if sec_open_face > 0 else 0.0))
        cap_total = sec_capital_closed + sec_capital_open
        comb_ret = (comb_total / cap_total * 100.0) if cap_total > 1e-6 else None

        sec_dy_total = sec_dy_closed + sec_dy_open
        sec_rf_total = sec_rf_closed + sec_rf_open
        sec_excess_total = comb_total - sec_rf_total
        sec_ann_ret = (comb_total / sec_dy_total * 100.0) if sec_dy_total > 1e-9 else None
        sec_rf_ann = (sec_rf_total / sec_dy_total * 100.0) if sec_dy_total > 1e-9 else None
        sec_excess_ann = (sec_excess_total / sec_dy_total * 100.0) if sec_dy_total > 1e-9 else None
        sec_w_days = (sec_weighted_days_num / sec_weighted_days_den) if sec_weighted_days_den > 1e-6 else None

        security_rollups.append(
            {
                "account_id": acct_id,
                "account_alias": alias,
                "isin": isin,
                "symbol": info.symbol,
                "description": info.description,
                "asset_class": info.asset_class,
                "currency": info.currency,
                "fx_to_base": round(fx_to_base, 6),
                "fx_note": fx_note,
                "status": status,
                "maturity_date": info.maturity_date.isoformat() if info.maturity_date else ("PERP" if info.is_perpetual else None),
                "schedule_source": info.schedule_source,
                "has_ore_xml": info.has_ore_xml,
                "note": info.note,
                "bought_face": round(sec_total_bought_face, 2),
                "sold_face": round(sec_total_sold_face, 2),
                "matured_face": round(ca_exit_face, 2),
                "called_face": round(sec_called_face, 2),
                "tendered_face": round(sec_tendered_face, 2),
                "unmatched_face": round(sec_unmatched_face, 2),
                "open_face": round(sec_open_face, 2),
                "open_avg_cost": round(open_avg_cost, 4) if open_avg_cost is not None else None,
                "current_price": round(float(info.current_clean_price), 4) if has_open_price else None,
                "price_source": info.price_source,
                "open_dirty_mv": round(sec_open_dirty_mv, 2) if (sec_open_face > 0 and has_open_price) else 0.0,
                "open_dirty_mv_base": round(sec_open_dirty_mv * fx_to_base, 2) if (sec_open_face > 0 and has_open_price) else 0.0,
                "open_accrued_now": round(sec_open_accrued_now, 2),
                # Realized
                "realized_price_pnl": round(sec_realized_price, 2),
                "realized_carry_pnl": round(sec_realized_carry, 2),
                "realized_fees_pnl": round(sec_realized_fees, 2),
                "realized_total_pnl": round(sec_realized_total, 2),
                "realized_total_pnl_base": round(sec_realized_total * fx_to_base, 2),
                # Unrealized (Open)
                "unrealized_price_pnl": round(sec_unreal_price, 2) if (sec_open_face > 0 and has_open_price) else 0.0,
                "unrealized_carry_pnl": round(sec_unreal_carry, 2),
                "unrealized_fees_pnl": round(sec_unreal_fees, 2),
                "unrealized_total_pnl": round(sec_unreal_total, 2) if (sec_open_face > 0 and has_open_price) else 0.0,
                "unrealized_total_pnl_base": round(sec_unreal_total * fx_to_base, 2) if (sec_open_face > 0 and has_open_price) else 0.0,
                # Combined Total Economic P&L
                "coupons_received": round(comb_coupons, 2),
                "coupons_received_base": round(comb_coupons * fx_to_base, 2),
                "total_price_pnl": round(comb_price, 2),
                "total_carry_pnl": round(comb_carry, 2),
                "total_fees_pnl": round(comb_fees, 2),
                "total_pnl": round(comb_total, 2),
                "total_price_pnl_base": round(comb_price * fx_to_base, 2),
                "total_carry_pnl_base": round(comb_carry * fx_to_base, 2),
                "total_fees_pnl_base": round(comb_fees * fx_to_base, 2),
                "total_pnl_base": round(comb_total * fx_to_base, 2),
                "capital_deployed": round(cap_total, 2),
                "capital_deployed_base": round(cap_total * fx_to_base, 2),
                "dollar_years": round(sec_dy_total, 4),
                "dollar_years_base": round(sec_dy_total * fx_to_base, 4),
                "weighted_holding_days": round(sec_w_days, 1) if sec_w_days is not None else None,
                "return_pct": round(comb_ret, 2) if comb_ret is not None else None,
                "ann_return_pct": round(sec_ann_ret, 2) if sec_ann_ret is not None else None,
                "rf_pnl": round(sec_rf_total, 2),
                "rf_pnl_base": round(sec_rf_total * fx_to_base, 2),
                "rf_ann_return_pct": round(sec_rf_ann, 2) if sec_rf_ann is not None else None,
                "excess_pnl": round(sec_excess_total, 2),
                "excess_pnl_base": round(sec_excess_total * fx_to_base, 2),
                "excess_ann_pct": round(sec_excess_ann, 2) if sec_excess_ann is not None else None,
                "rf_benchmark": rf_bench_lbl,
            }
        )

    # Skip securities that had zero activity in [from_date, as_of] and zero open position at as_of
    if from_date is not None:
        active_acct_isins = (
            {(t["account_id"], t["isin"]) for t in all_trade_records}
            | {(c["account_id"], c["isin"]) for c in all_coupon_payments}
            | {(l["account_id"], l["isin"]) for l in all_closed_lots}
            | {(l["account_id"], l["isin"]) for l in all_open_lots}
            | {(u["account_id"], u["isin"]) for u in all_unmatched_sells}
        )
        security_rollups = [sr for sr in security_rollups if (sr["account_id"], sr["isin"]) in active_acct_isins]

    # Account rollups (in base_currency)
    acct_buckets: dict[str, dict[str, Any]] = {}
    for sr in security_rollups:
        aid = sr["account_id"]
        b = acct_buckets.setdefault(
            aid,
            {
                "account_id": aid,
                "account_alias": sr["account_alias"],
                "base_currency": base_ccy,
                "security_count": 0,
                "open_position_count": 0,
                "trade_count": 0,
                "unmatched_count": 0,
                "open_dirty_mv_base": 0.0,
                "realized_price_pnl_base": 0.0,
                "realized_carry_pnl_base": 0.0,
                "realized_fees_pnl_base": 0.0,
                "realized_total_pnl_base": 0.0,
                "unrealized_price_pnl_base": 0.0,
                "unrealized_carry_pnl_base": 0.0,
                "unrealized_fees_pnl_base": 0.0,
                "unrealized_total_pnl_base": 0.0,
                "coupons_received_base": 0.0,
                "total_price_pnl_base": 0.0,
                "total_carry_pnl_base": 0.0,
                "total_fees_pnl_base": 0.0,
                "total_pnl_base": 0.0,
                "capital_deployed_base": 0.0,
                "dollar_years_base": 0.0,
                "rf_pnl_base": 0.0,
                "excess_pnl_base": 0.0,
                "open_holdings_for_port": [],
            },
        )
        fx = sr["fx_to_base"]
        b["security_count"] += 1
        if sr["open_face"] > 1e-6:
            b["open_position_count"] += 1
            b["open_holdings_for_port"].append(
                {
                    "isin": sr["isin"],
                    "face": sr["open_face"],
                    "avg_cost": sr["open_avg_cost"],
                    "has_ore_xml": sr["has_ore_xml"],
                    "description": sr["description"],
                }
            )
        b["open_dirty_mv_base"] += sr["open_dirty_mv_base"]
        b["realized_price_pnl_base"] += sr["realized_price_pnl"] * fx
        b["realized_carry_pnl_base"] += sr["realized_carry_pnl"] * fx
        b["realized_fees_pnl_base"] += sr["realized_fees_pnl"] * fx
        b["realized_total_pnl_base"] += sr["realized_total_pnl_base"]
        b["unrealized_price_pnl_base"] += sr["unrealized_price_pnl"] * fx
        b["unrealized_carry_pnl_base"] += sr["unrealized_carry_pnl"] * fx
        b["unrealized_fees_pnl_base"] += sr["unrealized_fees_pnl"] * fx
        b["unrealized_total_pnl_base"] += sr["unrealized_total_pnl_base"]
        b["coupons_received_base"] += sr["coupons_received_base"]
        b["total_price_pnl_base"] += sr["total_price_pnl_base"]
        b["total_carry_pnl_base"] += sr["total_carry_pnl_base"]
        b["total_fees_pnl_base"] += sr["total_fees_pnl_base"]
        b["total_pnl_base"] += sr["total_pnl_base"]
        b["capital_deployed_base"] += sr["capital_deployed_base"]
        b["dollar_years_base"] += sr["dollar_years_base"]
        b["rf_pnl_base"] += sr["rf_pnl_base"]
        b["excess_pnl_base"] += sr["excess_pnl_base"]

    for tr in all_trade_records:
        if tr["event_type"] == "TRADE" and tr["account_id"] in acct_buckets:
            acct_buckets[tr["account_id"]]["trade_count"] += 1
    for u in all_unmatched_sells:
        if u["account_id"] in acct_buckets:
            acct_buckets[u["account_id"]]["unmatched_count"] += 1

    accounts_list: list[dict[str, Any]] = []
    grand = _empty_rollup(base_ccy)
    for aid in sorted(acct_buckets.keys()):
        b = acct_buckets[aid]
        cap = b["capital_deployed_base"]
        dy = b["dollar_years_base"]
        b["return_pct"] = round((b["total_pnl_base"] / cap) * 100.0, 2) if cap > 1e-6 else None
        b["ann_return_pct"] = round((b["total_pnl_base"] / dy) * 100.0, 2) if dy > 1e-9 else None
        b["rf_ann_return_pct"] = round((b["rf_pnl_base"] / dy) * 100.0, 2) if dy > 1e-9 else None
        b["excess_ann_pct"] = round((b["excess_pnl_base"] / dy) * 100.0, 2) if dy > 1e-9 else None
        b["xirr_pct"] = _solve_xirr_pct(acct_xirr_cfs[aid]) if from_date is None else None
        for k in (
            "open_dirty_mv_base",
            "realized_price_pnl_base",
            "realized_carry_pnl_base",
            "realized_fees_pnl_base",
            "realized_total_pnl_base",
            "unrealized_price_pnl_base",
            "unrealized_carry_pnl_base",
            "unrealized_fees_pnl_base",
            "unrealized_total_pnl_base",
            "coupons_received_base",
            "total_price_pnl_base",
            "total_carry_pnl_base",
            "total_fees_pnl_base",
            "total_pnl_base",
            "capital_deployed_base",
            "rf_pnl_base",
            "excess_pnl_base",
        ):
            b[k] = round(b[k], 2)
            grand[k] += b[k]
        b["dollar_years_base"] = round(dy, 4)
        grand["dollar_years_base"] += dy
        grand["account_count"] += 1
        grand["security_count"] += b["security_count"]
        grand["open_position_count"] += b["open_position_count"]
        grand["trade_count"] += b["trade_count"]
        grand["unmatched_count"] += b["unmatched_count"]
        accounts_list.append(b)

    for k in (
        "open_dirty_mv_base",
        "realized_price_pnl_base",
        "realized_carry_pnl_base",
        "realized_fees_pnl_base",
        "realized_total_pnl_base",
        "unrealized_price_pnl_base",
        "unrealized_carry_pnl_base",
        "unrealized_fees_pnl_base",
        "unrealized_total_pnl_base",
        "coupons_received_base",
        "total_price_pnl_base",
        "total_carry_pnl_base",
        "total_fees_pnl_base",
        "total_pnl_base",
        "capital_deployed_base",
        "rf_pnl_base",
        "excess_pnl_base",
    ):
        grand[k] = round(grand[k], 2)
    g_dy = grand["dollar_years_base"]
    grand["dollar_years_base"] = round(g_dy, 4)
    grand["return_pct"] = (
        round((grand["total_pnl_base"] / grand["capital_deployed_base"]) * 100.0, 2)
        if grand["capital_deployed_base"] > 1e-6
        else None
    )
    grand["ann_return_pct"] = round((grand["total_pnl_base"] / g_dy) * 100.0, 2) if g_dy > 1e-9 else None
    grand["rf_ann_return_pct"] = round((grand["rf_pnl_base"] / g_dy) * 100.0, 2) if g_dy > 1e-9 else None
    grand["excess_ann_pct"] = round((grand["excess_pnl_base"] / g_dy) * 100.0, 2) if g_dy > 1e-9 else None
    grand["xirr_pct"] = _solve_xirr_pct(grand_xirr_cfs) if from_date is None else None

    # Annotate exact additive contribution to portfolio Annualized Return & Excess Ann Return
    for sr in security_rollups:
        sr["contrib_ann_pct"] = round((sr["total_pnl_base"] / g_dy) * 100.0, 2) if g_dy > 1e-9 else None
        sr["excess_contrib_ann_pct"] = round((sr["excess_pnl_base"] / g_dy) * 100.0, 2) if g_dy > 1e-9 else None

    # Cross-account consolidated rollup by Security (ISIN)
    securities_combined = _combine_securities_across_accounts(security_rollups, portfolio_dy_base=g_dy)

    # Surface any CorporateActions whose ISIN had NO trades in the uploaded file(s)
    seen_acct_isins = set(by_acct_isin.keys())
    for (ca_aid, ca_isin), ca_list in sorted(cas_by_acct_isin.items()):
        if (ca_aid, ca_isin) in seen_acct_isins:
            continue
        for ca in ca_list:
            if from_date is not None and ca.report_date < from_date:
                continue
            all_corporate_actions.append(
                {
                    "account_id": ca.account_id,
                    "account_alias": ca.account_alias or account_aliases.get(ca.account_id, ""),
                    "isin": ca.isin,
                    "contra_isin": ca.contra_isin,
                    "symbol": ca.symbol,
                    "description": ca.description,
                    "action_description": ca.action_description,
                    "asset_class": ca.asset_class,
                    "currency": ca.currency,
                    "ca_kind": ca.ca_kind,
                    "raw_ca_type": ca.raw_ca_type,
                    "report_date": ca.report_date.isoformat(),
                    "tender_transfer_date": ca.tender_transfer_date.isoformat() if ca.tender_transfer_date else None,
                    "face_closed": round(ca.face_closed, 2),
                    "face_matched": 0.0,
                    "effective_price": round(ca.effective_price, 4),
                    "proceeds": round(ca.proceeds, 2),
                    "inferred_exit_accrued": 0.0,
                    "realized_total_pnl": None,
                    "action_id": ca.action_id,
                }
            )
            all_unmatched_sells.append(
                {
                    "account_id": ca.account_id,
                    "account_alias": ca.account_alias or account_aliases.get(ca.account_id, ""),
                    "isin": ca.isin,
                    "symbol": ca.symbol,
                    "description": ca.description,
                    "asset_class": ca.asset_class,
                    "currency": ca.currency,
                    "trade_date": ca.report_date.isoformat(),
                    "unmatched_face": round(ca.face_closed, 2),
                    "sell_price": round(ca.effective_price, 6),
                    "proceeds": round(ca.proceeds, 2),
                    "accrued_interest": 0.0,
                    "fees": 0.0,
                    "reason": f"Prior-period opening lot missing for IBKR CorporateAction ({ca.ca_kind})",
                }
            )

    # Surface any IBKR CashTransactions whose ISIN had NO trades in the uploaded file(s) (prior-period holdings)
    for (ce_aid, ce_isin), ce_list in sorted(cash_by_acct_isin.items()):
        if (ce_aid, ce_isin) in seen_acct_isins:
            continue
        for cev in ce_list:
            if from_date is not None and cev.settle_date < from_date:
                continue
            fx_ce, _ = get_fx(cev.currency)
            all_coupon_payments.append(
                {
                    "account_id": cev.account_id,
                    "account_alias": cev.account_alias or account_aliases.get(cev.account_id, ""),
                    "isin": cev.isin,
                    "contra_isin": cev.contra_isin,
                    "symbol": cev.symbol,
                    "description": cev.description,
                    "payment_date": cev.settle_date.isoformat(),
                    "entitled_face": 0.0,
                    "coupon_cash": round(cev.coupon_cash, 2),
                    "amort_principal_cash": round(cev.amort_cash, 2),
                    "tax_fee_cash": round(cev.tax_fee_cash, 2),
                    "currency": cev.currency,
                    "coupon_cash_base": round(cev.coupon_cash * fx_ce, 2),
                    "schedule_source": "IBKR_CASH",
                    "prior_period_lot": True,
                }
            )

    # Sort outputs cleanly
    all_trade_records.sort(key=lambda r: (r["trade_date"], r["date_time"], r["account_id"], r["isin"]), reverse=True)
    all_closed_lots.sort(key=lambda r: (r["close_date"], r["account_id"], r["isin"]), reverse=True)
    all_open_lots.sort(key=lambda r: (r["account_id"], r["isin"], r["open_date"]))
    all_coupon_payments.sort(key=lambda r: (r["payment_date"], r["account_id"], r["isin"]), reverse=True)
    all_corporate_actions.sort(key=lambda r: (r["report_date"], r["account_id"], r["isin"]), reverse=True)

    return {
        "as_of_date": as_of.isoformat(),
        "from_date": from_date.isoformat() if from_date else None,
        "base_currency": base_ccy,
        "rf_mode": rf_engine.rf_mode,
        "rf_benchmarks": rf_benchmarks_used,
        "lot_method": "FIFO",
        "parse_summary": {
            "files": file_reports,
            "multi_file_deduped": multi_file_deduped,
            **cancel_stats,
            "after_as_of_skipped": after_as_of_skipped,
            "consolidated_fi_trades": len(trades),
            "corporate_actions_parsed": len(merged_cas),
            "ca_deduped": ca_deduped,
            **ca_resolve_stats,
            "ca_accounts_covered": len(acct_ca_windows),
            "cash_transactions_parsed": len(merged_cash),
            "cash_deduped": cash_deduped,
            **cash_resolve_stats,
            "cash_accounts_covered": len(acct_cash_windows),
        },
        "grand_total": grand,
        "accounts": accounts_list,
        "securities": security_rollups,
        "securities_combined": securities_combined,
        "trades": all_trade_records,
        "closed_lots": all_closed_lots,
        "open_lots": all_open_lots,
        "coupon_payments": all_coupon_payments,
        "corporate_actions": all_corporate_actions,
        "corporate_action_warnings": corporate_action_warnings,
        "unmatched_sells": all_unmatched_sells,
        "missing_xml_isins": missing_xml_isins,
    }


def _combine_securities_across_accounts(
    security_rollups: list[dict[str, Any]],
    portfolio_dy_base: float = 0.0,
) -> list[dict[str, Any]]:
    """Aggregate per-(account, ISIN) security rollups into one combined row per ISIN."""
    by_isin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sr in security_rollups:
        by_isin[sr["isin"]].append(sr)

    combined: list[dict[str, Any]] = []
    for isin in sorted(by_isin.keys()):
        rows = by_isin[isin]
        first = rows[0]
        acct_labels = [
            f"{r['account_id']} ({r['account_alias']})" if r.get("account_alias") else r["account_id"]
            for r in rows
        ]
        open_face = sum(float(r["open_face"]) for r in rows)
        bought_face = sum(float(r["bought_face"]) for r in rows)
        sold_face = sum(float(r["sold_face"]) for r in rows)
        matured_face = sum(float(r["matured_face"]) for r in rows)
        called_face = sum(float(r.get("called_face") or 0.0) for r in rows)
        tendered_face = sum(float(r.get("tendered_face") or 0.0) for r in rows)
        unmatched_face = sum(float(r["unmatched_face"]) for r in rows)

        cost_num = sum(
            float(r["open_face"]) * float(r["open_avg_cost"])
            for r in rows
            if r["open_face"] > 1e-6 and r.get("open_avg_cost") is not None
        )
        open_avg_cost = (cost_num / open_face) if (open_face > 1e-6 and cost_num > 0) else None

        if any(r.get("status") == "PAST_MATURITY" for r in rows):
            status = "PAST_MATURITY"
        elif open_face > 1e-6:
            status = "OPEN"
        elif tendered_face > 1e-6 and sold_face <= 1e-6 and called_face <= 1e-6 and (matured_face - tendered_face) <= 1e-6:
            status = "TENDERED"
        elif called_face > 1e-6 and sold_face <= 1e-6 and tendered_face <= 1e-6 and (matured_face - called_face) <= 1e-6:
            status = "CALLED"
        elif matured_face > 1e-6 and sold_face <= 1e-6:
            status = "MATURED"
        elif matured_face > 1e-6:
            status = "PARTIAL_MATURED"
        elif unmatched_face > 1e-6 and bought_face <= 1e-6:
            status = "UNMATCHED"
        else:
            status = "CLOSED"

        cap = sum(float(r["capital_deployed"]) for r in rows)
        tot_pnl = sum(float(r["total_pnl"]) for r in rows)
        tot_pnl_base = sum(float(r["total_pnl_base"]) for r in rows)
        dy = sum(float(r.get("dollar_years") or 0.0) for r in rows)
        dy_base = sum(float(r.get("dollar_years_base") or 0.0) for r in rows)
        rf_pnl = sum(float(r.get("rf_pnl") or 0.0) for r in rows)
        rf_pnl_base = sum(float(r.get("rf_pnl_base") or 0.0) for r in rows)
        excess_pnl = tot_pnl - rf_pnl
        excess_pnl_base = tot_pnl_base - rf_pnl_base
        ret_pct = (tot_pnl / cap * 100.0) if cap > 1e-6 else None
        ann_ret = (tot_pnl / dy * 100.0) if dy > 1e-9 else None
        rf_ann = (rf_pnl / dy * 100.0) if dy > 1e-9 else None
        excess_ann = (excess_pnl / dy * 100.0) if dy > 1e-9 else None
        w_days_num = sum(
            float(r["capital_deployed"]) * float(r["weighted_holding_days"])
            for r in rows
            if r.get("weighted_holding_days") is not None
        )
        w_days = (w_days_num / cap) if (cap > 1e-6 and w_days_num > 0) else None

        combined.append(
            {
                "isin": isin,
                "symbol": first["symbol"],
                "description": first["description"],
                "asset_class": first["asset_class"],
                "currency": first["currency"],
                "fx_to_base": first["fx_to_base"],
                "fx_note": first["fx_note"],
                "account_count": len(rows),
                "accounts_list": acct_labels,
                "status": status,
                "maturity_date": first["maturity_date"],
                "schedule_source": first["schedule_source"],
                "has_ore_xml": first["has_ore_xml"],
                "note": first["note"],
                "bought_face": round(bought_face, 2),
                "sold_face": round(sold_face, 2),
                "matured_face": round(matured_face, 2),
                "unmatched_face": round(unmatched_face, 2),
                "open_face": round(open_face, 2),
                "open_avg_cost": round(open_avg_cost, 4) if open_avg_cost is not None else None,
                "current_price": first["current_price"],
                "price_source": first["price_source"],
                "open_dirty_mv": round(sum(float(r["open_dirty_mv"]) for r in rows), 2),
                "open_dirty_mv_base": round(sum(float(r["open_dirty_mv_base"]) for r in rows), 2),
                "open_accrued_now": round(sum(float(r["open_accrued_now"]) for r in rows), 2),
                "realized_price_pnl": round(sum(float(r["realized_price_pnl"]) for r in rows), 2),
                "realized_carry_pnl": round(sum(float(r["realized_carry_pnl"]) for r in rows), 2),
                "realized_fees_pnl": round(sum(float(r["realized_fees_pnl"]) for r in rows), 2),
                "realized_total_pnl": round(sum(float(r["realized_total_pnl"]) for r in rows), 2),
                "realized_total_pnl_base": round(sum(float(r["realized_total_pnl_base"]) for r in rows), 2),
                "unrealized_price_pnl": round(sum(float(r["unrealized_price_pnl"]) for r in rows), 2),
                "unrealized_carry_pnl": round(sum(float(r["unrealized_carry_pnl"]) for r in rows), 2),
                "unrealized_fees_pnl": round(sum(float(r["unrealized_fees_pnl"]) for r in rows), 2),
                "unrealized_total_pnl": round(sum(float(r["unrealized_total_pnl"]) for r in rows), 2),
                "unrealized_total_pnl_base": round(sum(float(r["unrealized_total_pnl_base"]) for r in rows), 2),
                "coupons_received": round(sum(float(r["coupons_received"]) for r in rows), 2),
                "coupons_received_base": round(sum(float(r["coupons_received_base"]) for r in rows), 2),
                "total_price_pnl": round(sum(float(r["total_price_pnl"]) for r in rows), 2),
                "total_carry_pnl": round(sum(float(r["total_carry_pnl"]) for r in rows), 2),
                "total_fees_pnl": round(sum(float(r["total_fees_pnl"]) for r in rows), 2),
                "total_pnl": round(tot_pnl, 2),
                "total_price_pnl_base": round(sum(float(r["total_price_pnl_base"]) for r in rows), 2),
                "total_carry_pnl_base": round(sum(float(r["total_carry_pnl_base"]) for r in rows), 2),
                "total_fees_pnl_base": round(sum(float(r["total_fees_pnl_base"]) for r in rows), 2),
                "total_pnl_base": round(tot_pnl_base, 2),
                "capital_deployed": round(cap, 2),
                "capital_deployed_base": round(sum(float(r["capital_deployed_base"]) for r in rows), 2),
                "dollar_years": round(dy, 4),
                "dollar_years_base": round(dy_base, 4),
                "weighted_holding_days": round(w_days, 1) if w_days is not None else None,
                "return_pct": round(ret_pct, 2) if ret_pct is not None else None,
                "ann_return_pct": round(ann_ret, 2) if ann_ret is not None else None,
                "rf_pnl": round(rf_pnl, 2),
                "rf_pnl_base": round(rf_pnl_base, 2),
                "rf_ann_return_pct": round(rf_ann, 2) if rf_ann is not None else None,
                "excess_pnl": round(excess_pnl, 2),
                "excess_pnl_base": round(excess_pnl_base, 2),
                "excess_ann_pct": round(excess_ann, 2) if excess_ann is not None else None,
                "contrib_ann_pct": round((tot_pnl_base / portfolio_dy_base) * 100.0, 2) if portfolio_dy_base > 1e-9 else None,
                "excess_contrib_ann_pct": round((excess_pnl_base / portfolio_dy_base) * 100.0, 2) if portfolio_dy_base > 1e-9 else None,
                "rf_benchmark": first.get("rf_benchmark"),
            }
        )
    return combined


def _estimate_accrued_on_date(
    d: date,
    as_of: date,
    info: SecurityTerminalInfo,
) -> float:
    """Fast daily accrued interest per 100 original face, pinned exactly to QuantLib on as_of."""
    if d == as_of:
        return float(info.current_accrued_orig)
    if info.asset_class == "BILL" or not info.cashflows:
        return 0.0
    if info.maturity_date is not None and d >= info.maturity_date:
        return 0.0

    settle_d = _add_business_days_simple(d, info.settlement_days)
    cpn_cfs = [cf for cf in info.cashflows if cf.coupon_per_100 > 1e-9]
    if not cpn_cfs:
        return 0.0

    prev_dt: date | None = None
    next_cf: ScheduledCashflow | None = None
    for cf in cpn_cfs:
        if cf.cf_date <= settle_d:
            prev_dt = cf.cf_date
        else:
            next_cf = cf
            break

    if next_cf is None:
        return 0.0
    if prev_dt is None:
        # Infer previous period start using gap to following coupon or default 6 months
        if len(cpn_cfs) >= 2:
            gap_days = (cpn_cfs[1].cf_date - cpn_cfs[0].cf_date).days
            prev_dt = _subtract_months(next_cf.cf_date, 3 if gap_days < 120 else (12 if gap_days > 300 else 6))
        else:
            prev_dt = _subtract_months(next_cf.cf_date, 6)

    if settle_d <= prev_dt:
        return 0.0
    denom = max(1, _days_30_360(prev_dt, next_cf.cf_date))
    numer = max(0, _days_30_360(prev_dt, settle_d))
    frac = min(1.0, numer / denom)
    return next_cf.coupon_per_100 * frac


def _build_daily_price_fn(
    info: SecurityTerminalInfo,
    eod_bars: list[dict[str, Any]],
    sec_trades: list[RawTradeRow],
    as_of: date,
) -> tuple[Callable[[date], float | None], int]:
    """Return a fast daily clean price lookup fn(d) and count of cached EOD bars used."""
    bar_pts: dict[date, float] = {}
    eod_count = 0
    for b in eod_bars or []:
        bd = _parse_ibkr_date(b.get("bar_date"))
        px = _to_opt_float(b.get("close"))
        if bd is not None and px is not None and px > 0 and bd <= as_of:
            bar_pts[bd] = px
            eod_count += 1

    # Merge trade-date close/trade prices only where no cached EOD bar exists
    known_pts: dict[date, float] = dict(bar_pts)
    for tr in sec_trades:
        if tr.trade_date > as_of:
            continue
        px = tr.close_price if (tr.close_price is not None and tr.close_price > 0) else (tr.trade_price if tr.trade_price > 0 else None)
        if px is not None and tr.trade_date not in known_pts:
            known_pts[tr.trade_date] = px

    if info.maturity_date is not None and info.maturity_date <= as_of:
        known_pts[info.maturity_date] = 100.0
    elif info.current_clean_price is not None and info.current_clean_price > 0:
        known_pts[as_of] = float(info.current_clean_price)

    sorted_dates = sorted(known_pts.keys())
    sorted_vals = [known_pts[d] for d in sorted_dates]
    is_bill = info.asset_class == "BILL"

    def _lookup(d: date) -> float | None:
        if d == as_of and info.current_clean_price is not None and (info.maturity_date is None or info.maturity_date > as_of):
            return float(info.current_clean_price)
        if info.maturity_date is not None and d >= info.maturity_date:
            return 100.0
        if not sorted_dates:
            return info.current_clean_price
        if d in known_pts:
            return known_pts[d]

        # Binary search for rightmost known date <= d
        lo, hi = 0, len(sorted_dates) - 1
        pos = -1
        while lo <= hi:
            mid = (lo + hi) // 2
            if sorted_dates[mid] <= d:
                pos = mid
                lo = mid + 1
            else:
                hi = mid - 1

        if pos < 0:
            return sorted_vals[0]

        p0 = sorted_vals[pos]
        d0 = sorted_dates[pos]
        # For T-Bills without daily EOD bars, smoothly interpolate constant-discount accretion toward next known point / maturity par 100
        if is_bill and eod_count < 3:
            if pos + 1 < len(sorted_dates):
                d1, p1 = sorted_dates[pos + 1], sorted_vals[pos + 1]
            elif info.maturity_date is not None and info.maturity_date > d0:
                d1, p1 = info.maturity_date, 100.0
            else:
                return p0
            span = (d1 - d0).days
            if span > 0:
                t = max(0.0, min(1.0, (d - d0).days / span))
                return p0 + (p1 - p0) * t
        return p0

    return _lookup, eod_count


def compute_trade_evolution(
    files: list[dict[str, str]],
    repo_getter: Callable[[str], ParsedBond | None],
    history_getter: Callable[[str], list[dict[str, Any]]] | None = None,
    quote_resolver: Callable[[str], tuple[float | None, str]] | None = None,
    account_id: str | None = None,
    isin: str | None = None,
    asset_class: str | None = None,
    from_date: date | None = None,
    as_of_date: date | None = None,
    base_currency: str = "USD",
    rf_mode: RFMode = "tbill_3m",
    fixing_store: FixingStore | None = None,
) -> dict[str, Any]:
    """Compute daily P&L, Risk-Free Benchmark, Excess (Alpha) and Clean Price evolution."""
    as_of = as_of_date or date.today()
    base_ccy = (base_currency or "USD").strip().upper()
    store = fixing_store or get_default_fixing_store()
    rf_engine = _RiskFreeEngine(store, rf_mode=rf_mode)

    acct_f = account_id.strip() if (account_id and account_id.strip().upper() != "ALL") else None
    isin_f = isin.strip().upper() if (isin and isin.strip().upper() != "ALL") else None
    asset_f = asset_class.strip().upper() if (asset_class and asset_class.strip().upper() != "ALL") else None

    file_row_lists: list[list[RawTradeRow]] = []
    file_ca_lists: list[list[RawCorporateAction]] = []
    file_cash_lists: list[list[RawCashTransaction]] = []
    acct_ca_windows: dict[str, list[tuple[date, date]]] = defaultdict(list)
    acct_cash_windows: dict[str, list[tuple[date, date]]] = defaultdict(list)
    for f in files:
        r_f, c_f, ca_w_f, cash_f, cash_w_f, _ = parse_ibkr_flex_bundle(f.get("content", ""), filename=f.get("filename"))
        file_row_lists.append(r_f)
        file_ca_lists.append(c_f)
        file_cash_lists.append(cash_f)
        for aid_w, wl in ca_w_f.items():
            acct_ca_windows[aid_w].extend(wl)
        for aid_w, wl in cash_w_f.items():
            acct_cash_windows[aid_w].extend(wl)
    merged_rows, _ = merge_multi_file_rows(file_row_lists)
    merged_cas, _ = merge_multi_file_corporate_actions(file_ca_lists)
    merged_cash, _ = merge_multi_file_cash_transactions(file_cash_lists)
    trades_all, _ = consolidate_trade_cancels(merged_rows)
    trades = [
        t
        for t in trades_all
        if t.trade_date <= as_of
        and (acct_f is None or t.account_id == acct_f)
        and (isin_f is None or t.isin == isin_f)
        and (asset_f is None or t.asset_class == asset_f)
    ]

    if not trades:
        return {
            "as_of_date": as_of.isoformat(),
            "from_date": from_date.isoformat() if from_date else None,
            "base_currency": base_ccy,
            "is_single_security": bool(isin_f),
            "security_isin": isin_f,
            "security_description": None,
            "eod_bars_used": 0,
            "series": [],
            "events": [],
        }

    unique_isins = sorted({t.isin for t in trades})
    is_single_sec = len(unique_isins) == 1
    single_isin = unique_isins[0] if is_single_sec else None

    trades_by_isin: dict[str, list[RawTradeRow]] = defaultdict(list)
    for t in trades:
        trades_by_isin[t.isin].append(t)

    sec_info_map: dict[str, SecurityTerminalInfo] = {}
    price_fn_map: dict[str, Callable[[date], float | None]] = {}
    total_eod_bars = 0
    for s_isin, s_trades in trades_by_isin.items():
        parsed = repo_getter(s_isin)
        info = build_security_terminal_info(
            isin=s_isin,
            sample_trades=s_trades,
            parsed=parsed,
            as_of_date=as_of,
            quote_resolver=quote_resolver,
            fixing_store=store,
        )
        sec_info_map[s_isin] = info
        eod_bars = history_getter(s_isin) if history_getter is not None else []
        p_fn, bar_cnt = _build_daily_price_fn(info, eod_bars, s_trades, as_of)
        price_fn_map[s_isin] = p_fn
        total_eod_bars += bar_cnt

    evo_mat_map = {k: v.maturity_date for k, v in sec_info_map.items()}
    evo_resolved_cas_all, _, evo_contra_to_orig = resolve_corporate_actions(merged_cas, maturity_by_isin=evo_mat_map)
    evo_cas_by_acct_isin: dict[tuple[str, str], list[ResolvedCorporateAction]] = defaultdict(list)
    for ca in evo_resolved_cas_all:
        if (
            ca.report_date <= as_of
            and (acct_f is None or ca.account_id == acct_f)
            and (isin_f is None or ca.isin == isin_f)
            and (asset_f is None or ca.asset_class == asset_f)
        ):
            evo_cas_by_acct_isin[(ca.account_id, ca.isin)].append(ca)

    evo_resolved_cash_all, _ = resolve_cash_transactions(merged_cash, contra_to_orig=evo_contra_to_orig)
    evo_cash_by_acct_isin: dict[tuple[str, str], list[ResolvedCashEvent]] = defaultdict(list)
    for ce in evo_resolved_cash_all:
        if (
            ce.settle_date <= as_of
            and (acct_f is None or ce.account_id == acct_f)
            and (isin_f is None or ce.isin == isin_f)
            and (asset_f is None or ce.asset_class == asset_f)
        ):
            evo_cash_by_acct_isin[(ce.account_id, ce.isin)].append(ce)

    # Build chronological grid of valuation dates (all business days + trade/coupon/maturity/CA dates)
    earliest = min(t.trade_date for t in trades)
    grid_set: set[date] = {earliest, as_of}
    cur = earliest
    while cur <= as_of:
        if cur.weekday() < 5:
            grid_set.add(cur)
        cur += timedelta(days=1)
    for t in trades:
        grid_set.add(t.trade_date)
    for ca_l in evo_cas_by_acct_isin.values():
        for ca in ca_l:
            if earliest <= ca.report_date <= as_of:
                grid_set.add(ca.report_date)
    for ce_l in evo_cash_by_acct_isin.values():
        for ce in ce_l:
            if earliest <= ce.settle_date <= as_of:
                grid_set.add(ce.settle_date)
    for s_isin, info in sec_info_map.items():
        if info.maturity_date is not None and earliest <= info.maturity_date <= as_of:
            grid_set.add(info.maturity_date)
        for cf in info.cashflows:
            if earliest <= cf.cf_date <= as_of:
                grid_set.add(cf.cf_date)
    grid_dates = sorted(grid_set)

    # Precompute FX rates
    fx_cache: dict[str, float] = {}

    def get_fx_val(ccy: str) -> float:
        c = (ccy or "USD").upper()
        if c not in fx_cache:
            fx_cache[c] = _fx_rate_to_base(c, base_ccy, store)[0]
        return fx_cache[c]

    # Daily aggregate accumulators in base_ccy
    daily_agg: dict[date, dict[str, float]] = {
        d: {
            "realized_price": 0.0,
            "realized_carry": 0.0,
            "realized_fees": 0.0,
            "realized_rf": 0.0,
            "unreal_price": 0.0,
            "unreal_carry": 0.0,
            "unreal_fees": 0.0,
            "unreal_rf": 0.0,
            "open_mv": 0.0,
            "open_face": 0.0,
            "open_cost_num": 0.0,
            "open_curr_face": 0.0,
        }
        for d in grid_dates
    }
    chart_events: list[dict[str, Any]] = []

    by_acct_isin: dict[tuple[str, str], list[RawTradeRow]] = defaultdict(list)
    for t in trades:
        by_acct_isin[(t.account_id, t.isin)].append(t)

    for (aid, s_isin), grp_trades in sorted(by_acct_isin.items()):
        info = sec_info_map[s_isin]
        parsed = repo_getter(s_isin)
        fx = get_fx_val(info.currency)
        p_fn = price_fn_map[s_isin]
        alias = grp_trades[0].account_alias
        as_of_settle = info.as_of_settle_date or _add_business_days_simple(as_of, info.settlement_days)

        # Map events to their effective calendar date for day-by-day stepping
        # (Trades appear on trade_date so trade markers align with chart prices;
        #  coupons/maturities appear on cf_date/maturity_date.)
        ev_by_day: dict[date, list[tuple[int, str, Any]]] = defaultdict(list)
        first_td = min(t.trade_date for t in grp_trades)
        evo_grp_cash = evo_cash_by_acct_isin.get((aid, s_isin), [])
        evo_cash_wins = acct_cash_windows.get(aid, [])
        for cf in info.cashflows:
            if cf.cf_date < first_td or cf.cf_date > as_of:
                continue
            if _date_in_windows(cf.cf_date, evo_cash_wins):
                continue
            if any(abs((ce.settle_date - cf.cf_date).days) <= 2 for ce in evo_grp_cash):
                continue
            is_mat_cf = (info.maturity_date is not None) and (cf.cf_date == info.maturity_date)
            if cf.coupon_per_100 > 1e-9 or (cf.principal_per_100 > 1e-9 and not is_mat_cf):
                ev_by_day[cf.cf_date].append((0, "CASHFLOW", cf))

        for idx_ce, ce in enumerate(evo_grp_cash):
            if first_td <= ce.settle_date <= as_of:
                ev_by_day[ce.settle_date].append((0, f"IBKR_CASH_{idx_ce:06d}", ce))

        for idx_t, tr in enumerate(grp_trades):
            st_date = _resolve_trade_settle_date(tr.trade_date, parsed, info.settlement_days, tr.settle_date_override)
            prio = 1 if tr.quantity > 0 else 2
            ev_by_day[tr.trade_date].append((prio, f"T_{idx_t:06d}", (tr, st_date)))

        evo_grp_cas = evo_cas_by_acct_isin.get((aid, s_isin), [])
        for idx_ca, ca in enumerate(evo_grp_cas):
            if first_td <= ca.report_date <= as_of:
                ev_by_day[ca.report_date].append((2, f"CA_{idx_ca:06d}", ca))

        evo_mat_in_ca = info.maturity_date is not None and _date_in_windows(info.maturity_date, acct_ca_windows.get(aid, []))
        evo_has_term_ca = any(ca.ca_kind in {"MATURITY", "CALL", "DEFAULT"} for ca in evo_grp_cas)
        if (
            info.maturity_date is not None
            and first_td <= info.maturity_date <= as_of
            and not evo_mat_in_ca
            and not evo_has_term_ca
        ):
            ev_by_day[info.maturity_date].append((3, "MATURITY", info.maturity_date))

        open_lots: list[OpenLot] = []
        cum_r_price = 0.0
        cum_r_carry = 0.0
        cum_r_fees = 0.0
        cum_r_rf = 0.0
        lot_seq = 0

        for d in grid_dates:
            if d in ev_by_day:
                for _prio, ev_tag, payload in sorted(ev_by_day[d], key=lambda x: (x[0], x[1])):
                    if ev_tag.startswith("IBKR_CASH_"):
                        cev: ResolvedCashEvent = payload
                        entitled_lots = [lot for lot in open_lots if lot.open_settle_date < cev.settle_date]
                        if not entitled_lots and open_lots:
                            entitled_lots = [lot for lot in open_lots if lot.open_settle_date <= cev.settle_date]
                        entitled_face = sum(lot.orig_face_remaining for lot in entitled_lots)
                        if entitled_face > 1e-6:
                            for lot in entitled_lots:
                                share = lot.orig_face_remaining / entitled_face
                                if abs(cev.coupon_cash) > 1e-9:
                                    c_amt = cev.coupon_cash * share
                                    lot.accumulated_coupons += c_amt
                                    lot.cash_events.append((cev.settle_date, c_amt))
                                if cev.amort_cash > 1e-9 and lot.current_factor > 1e-9:
                                    a_cash = cev.amort_cash * share
                                    if cev.post_factor is not None and 0.0 <= cev.post_factor < lot.current_factor - 1e-9:
                                        a_share = min(1.0, (lot.current_factor - cev.post_factor) / lot.current_factor)
                                        new_fac = cev.post_factor
                                    else:
                                        curr_not = lot.orig_face_remaining * lot.current_factor
                                        a_share = min(1.0, a_cash / curr_not) if curr_not > 1e-9 else 0.0
                                        new_fac = max(0.0, lot.current_factor * (1.0 - a_share))
                                    cost_s = lot.remaining_buy_proceeds * a_share
                                    lot.remaining_buy_proceeds -= cost_s
                                    lot.current_factor = new_fac
                                    lot.accumulated_amort_pnl += a_cash + cost_s
                                    lot.cash_events.append((cev.settle_date, a_cash))
                                if abs(cev.tax_fee_cash) > 1e-9:
                                    lot.remaining_buy_fees += cev.tax_fee_cash * share
                            if (abs(cev.coupon_cash) + cev.amort_cash) > 1e-6:
                                chart_events.append(
                                    {
                                        "date": d.isoformat(),
                                        "type": "COUPON",
                                        "account_id": aid,
                                        "account_alias": alias,
                                        "isin": s_isin,
                                        "description": info.description,
                                        "face": round(entitled_face, 2),
                                        "price": None,
                                        "cash_base": round((cev.coupon_cash + cev.amort_cash + cev.tax_fee_cash) * fx, 2),
                                        "label": f"IBKR Cpn +${cev.coupon_cash:,.0f}" + (f" / Amort +${cev.amort_cash:,.0f}" if cev.amort_cash > 0 else ""),
                                    }
                                )
                    elif ev_tag == "CASHFLOW":
                        cf: ScheduledCashflow = payload
                        if not open_lots:
                            continue
                        is_mat_cf = (info.maturity_date is not None) and (cf.cf_date == info.maturity_date)
                        cpn_tot = 0.0
                        amort_tot = 0.0
                        for lot in open_lots:
                            if lot.open_settle_date >= cf.cf_date:
                                continue
                            if cf.coupon_per_100 > 1e-9:
                                c_amt = lot.orig_face_remaining * (cf.coupon_per_100 / 100.0)
                                lot.accumulated_coupons += c_amt
                                lot.cash_events.append((cf.cf_date, c_amt))
                                cpn_tot += c_amt
                            if (not is_mat_cf) and cf.principal_per_100 > 1e-9 and lot.current_factor > 1e-9:
                                a_cash = lot.orig_face_remaining * (cf.principal_per_100 / 100.0)
                                a_share = min(1.0, (cf.principal_per_100 / 100.0) / lot.current_factor)
                                cost_s = lot.remaining_buy_proceeds * a_share
                                lot.remaining_buy_proceeds -= cost_s
                                lot.current_factor = max(0.0, lot.current_factor - (cf.principal_per_100 / 100.0))
                                lot.accumulated_amort_pnl += a_cash + cost_s
                                lot.cash_events.append((cf.cf_date, a_cash))
                                amort_tot += a_cash
                        if (cpn_tot + amort_tot) > 1e-6:
                            chart_events.append(
                                {
                                    "date": d.isoformat(),
                                    "type": "COUPON",
                                    "account_id": aid,
                                    "account_alias": alias,
                                    "isin": s_isin,
                                    "description": info.description,
                                    "face": round(sum(l.orig_face_remaining for l in open_lots), 2),
                                    "price": None,
                                    "cash_base": round((cpn_tot + amort_tot) * fx, 2),
                                    "label": f"Cpn +${cpn_tot:,.0f}" + (f" / Amort +${amort_tot:,.0f}" if amort_tot > 0 else ""),
                                }
                            )
                    elif ev_tag.startswith("T_"):
                        tr, st_date = payload
                        fees = tr.commission + tr.taxes
                        if tr.quantity > 0:
                            lot_seq += 1
                            buy_fac = tr.principal_factor
                            if parsed is not None and abs(buy_fac - 1.0) < 1e-6:
                                try:
                                    ql_f = float(parsed.bond.notional(to_ql_date(st_date))) / float(parsed.initial_notional or 100.0)
                                    if 0.0 < ql_f <= 10.0 and abs(ql_f - 1.0) > 1e-4:
                                        buy_fac = ql_f
                                except Exception:
                                    pass
                            open_lots.append(
                                OpenLot(
                                    lot_id=f"E{lot_seq}",
                                    account_id=aid,
                                    account_alias=alias,
                                    isin=s_isin,
                                    open_trade_date=tr.trade_date,
                                    open_settle_date=st_date,
                                    open_date_time=tr.date_time,
                                    orig_face_open=tr.quantity,
                                    orig_face_remaining=tr.quantity,
                                    buy_price=tr.trade_price,
                                    buy_factor=buy_fac,
                                    current_factor=buy_fac,
                                    remaining_buy_proceeds=tr.proceeds,
                                    remaining_buy_accrued=tr.accrued_interest,
                                    remaining_buy_fees=fees,
                                )
                            )
                            chart_events.append(
                                {
                                    "date": d.isoformat(),
                                    "type": "BUY",
                                    "account_id": aid,
                                    "account_alias": alias,
                                    "isin": s_isin,
                                    "description": info.description,
                                    "face": round(tr.quantity, 2),
                                    "price": round(tr.trade_price, 4),
                                    "cash_base": round((tr.proceeds + tr.accrued_interest + fees) * fx, 2),
                                    "label": f"BUY {tr.quantity:,.0f} @ {tr.trade_price:.3f}",
                                }
                            )
                        else:
                            sell_face = abs(tr.quantity)
                            sell_rem = sell_face
                            while sell_rem > 1e-6 and open_lots:
                                lot = open_lots[0]
                                matched = min(sell_rem, lot.orig_face_remaining)
                                lf = matched / lot.orig_face_remaining
                                sf = matched / sell_face
                                bp_s = lot.remaining_buy_proceeds * lf
                                ba_s = lot.remaining_buy_accrued * lf
                                bf_s = lot.remaining_buy_fees * lf
                                cap_s = abs(bp_s + ba_s + bf_s)
                                cf_slice = [(d_cf, amt * lf) for d_cf, amt in lot.cash_events]
                                _, rf_s = rf_engine.evaluate_lot(info.currency, cap_s, lot.open_settle_date, st_date, cf_slice)
                                cum_r_price += tr.proceeds * sf + bp_s + lot.accumulated_amort_pnl * lf
                                cum_r_carry += ba_s + lot.accumulated_coupons * lf + tr.accrued_interest * sf
                                cum_r_fees += bf_s + fees * sf
                                cum_r_rf += rf_s
                                rem_f = 1.0 - lf
                                lot.orig_face_remaining -= matched
                                lot.remaining_buy_proceeds *= rem_f
                                lot.remaining_buy_accrued *= rem_f
                                lot.remaining_buy_fees *= rem_f
                                lot.accumulated_coupons *= rem_f
                                lot.accumulated_amort_pnl *= rem_f
                                lot.cash_events = [(d_cf, amt * rem_f) for d_cf, amt in lot.cash_events]
                                if lot.orig_face_remaining <= 1e-6:
                                    open_lots.pop(0)
                                sell_rem -= matched
                            chart_events.append(
                                {
                                    "date": d.isoformat(),
                                    "type": "SELL",
                                    "account_id": aid,
                                    "account_alias": alias,
                                    "isin": s_isin,
                                    "description": info.description,
                                    "face": round(sell_face, 2),
                                    "price": round(tr.trade_price, 4),
                                    "cash_base": round((tr.proceeds + tr.accrued_interest + fees) * fx, 2),
                                    "label": f"SELL {sell_face:,.0f} @ {tr.trade_price:.3f}",
                                }
                            )
                    elif ev_tag.startswith("CA_"):
                        ca: ResolvedCorporateAction = payload
                        if not open_lots:
                            continue
                        ca_face = ca.face_closed
                        ca_rem = ca_face
                        evo_cash_covers = _date_in_windows(d, evo_cash_wins) or any(
                            abs(ce.coupon_cash) > 1e-6 and abs((ce.settle_date - d).days) <= 2 for ce in evo_grp_cash
                        )
                        stub_accr_per_100 = 0.0 if evo_cash_covers else _compute_ca_exit_accrued_per_100(d, ca.ca_kind, info, parsed, store)
                        ca_matched_tot = 0.0
                        ca_cash_tot = 0.0
                        while ca_rem > 1e-6 and open_lots:
                            lot = open_lots[0]
                            matched = min(ca_rem, lot.orig_face_remaining)
                            lf = matched / lot.orig_face_remaining
                            cf_f = matched / ca_face
                            bp_s = lot.remaining_buy_proceeds * lf
                            ba_s = lot.remaining_buy_accrued * lf
                            bf_s = lot.remaining_buy_fees * lf
                            exit_proc_s = ca.proceeds * cf_f
                            exit_accr_s = matched * (stub_accr_per_100 / 100.0)
                            cap_s = abs(bp_s + ba_s + bf_s)
                            cf_slice = [(d_cf, amt * lf) for d_cf, amt in lot.cash_events]
                            _, rf_s = rf_engine.evaluate_lot(info.currency, cap_s, lot.open_settle_date, d, cf_slice)
                            cum_r_price += exit_proc_s + bp_s + lot.accumulated_amort_pnl * lf
                            cum_r_carry += ba_s + lot.accumulated_coupons * lf + exit_accr_s
                            cum_r_fees += bf_s
                            cum_r_rf += rf_s
                            ca_matched_tot += matched
                            ca_cash_tot += exit_proc_s + exit_accr_s
                            rem_f = 1.0 - lf
                            lot.orig_face_remaining -= matched
                            lot.remaining_buy_proceeds *= rem_f
                            lot.remaining_buy_accrued *= rem_f
                            lot.remaining_buy_fees *= rem_f
                            lot.accumulated_coupons *= rem_f
                            lot.accumulated_amort_pnl *= rem_f
                            lot.cash_events = [(d_cf, amt * rem_f) for d_cf, amt in lot.cash_events]
                            if lot.orig_face_remaining <= 1e-6:
                                open_lots.pop(0)
                            ca_rem -= matched
                        if ca_matched_tot > 1e-6:
                            chart_events.append(
                                {
                                    "date": d.isoformat(),
                                    "type": ca.ca_kind,
                                    "account_id": aid,
                                    "account_alias": alias,
                                    "isin": s_isin,
                                    "description": info.description,
                                    "face": round(ca_matched_tot, 2),
                                    "price": round(ca.effective_price, 4),
                                    "cash_base": round(ca_cash_tot * fx, 2),
                                    "label": f"{ca.ca_kind} {ca_matched_tot:,.0f} @ {ca.effective_price:.2f}",
                                }
                            )
                    elif ev_tag == "MATURITY":
                        if not open_lots:
                            continue
                        mat_face = 0.0
                        mat_cash = 0.0
                        while open_lots:
                            lot = open_lots.pop(0)
                            red = lot.orig_face_remaining * lot.current_factor
                            cap_s = abs(lot.remaining_buy_proceeds + lot.remaining_buy_accrued + lot.remaining_buy_fees)
                            _, rf_s = rf_engine.evaluate_lot(info.currency, cap_s, lot.open_settle_date, d, lot.cash_events)
                            cum_r_price += red + lot.remaining_buy_proceeds + lot.accumulated_amort_pnl
                            cum_r_carry += lot.remaining_buy_accrued + lot.accumulated_coupons
                            cum_r_fees += lot.remaining_buy_fees
                            cum_r_rf += rf_s
                            mat_face += lot.orig_face_remaining
                            mat_cash += red
                        chart_events.append(
                            {
                                "date": d.isoformat(),
                                "type": "MATURITY",
                                "account_id": aid,
                                "account_alias": alias,
                                "isin": s_isin,
                                "description": info.description,
                                "face": round(mat_face, 2),
                                "price": 100.0,
                                "cash_base": round(mat_cash * fx, 2),
                                "label": f"MATURED {mat_face:,.0f} @ 100.00",
                            }
                        )

            # Snapshot open lots on date d
            agg = daily_agg[d]
            agg["realized_price"] += cum_r_price * fx
            agg["realized_carry"] += cum_r_carry * fx
            agg["realized_fees"] += cum_r_fees * fx
            agg["realized_rf"] += cum_r_rf * fx

            if open_lots:
                px_d = p_fn(d)
                accr_d = _estimate_accrued_on_date(d, as_of, info)
                d_settle = as_of_settle if d == as_of else _add_business_days_simple(d, info.settlement_days)
                for lot in open_lots:
                    f_rem = lot.orig_face_remaining
                    cur_accr = f_rem * (accr_d / 100.0)
                    carry_o = lot.remaining_buy_accrued + lot.accumulated_coupons + cur_accr
                    fees_o = lot.remaining_buy_fees
                    cap_o = abs(lot.remaining_buy_proceeds + lot.remaining_buy_accrued + lot.remaining_buy_fees)
                    _, rf_o = rf_engine.evaluate_lot(info.currency, cap_o, lot.open_settle_date, d_settle, lot.cash_events)
                    agg["unreal_carry"] += carry_o * fx
                    agg["unreal_fees"] += fees_o * fx
                    agg["unreal_rf"] += rf_o * fx
                    agg["open_face"] += f_rem
                    agg["open_cost_num"] += abs(lot.remaining_buy_proceeds)
                    agg["open_curr_face"] += f_rem * lot.current_factor
                    if px_d is not None and px_d > 0:
                        clean_mv = f_rem * lot.current_factor * (px_d / 100.0)
                        agg["open_mv"] += (clean_mv + cur_accr) * fx
                        agg["unreal_price"] += (clean_mv + lot.remaining_buy_proceeds + lot.accumulated_amort_pnl) * fx

    # Build final daily series (filtered to from_date if provided)
    series: list[dict[str, Any]] = []
    single_p_fn = price_fn_map.get(single_isin) if single_isin else None
    single_info = sec_info_map.get(single_isin) if single_isin else None

    for d in grid_dates:
        if from_date is not None and d < from_date:
            continue
        agg = daily_agg[d]
        r_tot = agg["realized_price"] + agg["realized_carry"] + agg["realized_fees"]
        u_tot = agg["unreal_price"] + agg["unreal_carry"] + agg["unreal_fees"]
        tot = r_tot + u_tot
        rf_tot = agg["realized_rf"] + agg["unreal_rf"]
        excess_tot = tot - rf_tot
        avg_cost_d = (
            (agg["open_cost_num"] / (agg["open_curr_face"] / 100.0))
            if agg["open_curr_face"] > 1e-6
            else None
        )
        pt: dict[str, Any] = {
            "date": d.isoformat(),
            "total_pnl_base": round(tot, 2),
            "realized_pnl_base": round(r_tot, 2),
            "unrealized_pnl_base": round(u_tot, 2),
            "price_pnl_base": round(agg["realized_price"] + agg["unreal_price"], 2),
            "carry_pnl_base": round(agg["realized_carry"] + agg["unreal_carry"], 2),
            "fees_pnl_base": round(agg["realized_fees"] + agg["unreal_fees"], 2),
            "rf_pnl_base": round(rf_tot, 2),
            "excess_pnl_base": round(excess_tot, 2),
            "open_mv_base": round(agg["open_mv"], 2),
            "open_face": round(agg["open_face"], 2),
        }
        if is_single_sec and single_p_fn is not None:
            px_val = single_p_fn(d)
            pt["clean_price"] = round(float(px_val), 4) if px_val is not None else None
            pt["avg_cost"] = round(avg_cost_d, 4) if avg_cost_d is not None else None
        series.append(pt)

    if from_date is not None:
        from_iso = from_date.isoformat()
        chart_events = [ev for ev in chart_events if ev["date"] >= from_iso]
    chart_events.sort(key=lambda e: (e["date"], e["type"]))

    return {
        "as_of_date": as_of.isoformat(),
        "from_date": from_date.isoformat() if from_date else None,
        "base_currency": base_ccy,
        "rf_mode": rf_engine.rf_mode,
        "rf_benchmark": rf_engine.benchmark_label(single_info.currency if single_info else base_ccy),
        "is_single_security": is_single_sec,
        "security_isin": single_isin,
        "security_description": single_info.description if single_info else None,
        "security_currency": single_info.currency if single_info else base_ccy,
        "eod_bars_used": total_eod_bars,
        "series": series,
        "events": chart_events,
    }


def _empty_rollup(base_ccy: str) -> dict[str, Any]:
    return {
        "base_currency": base_ccy,
        "account_count": 0,
        "security_count": 0,
        "open_position_count": 0,
        "trade_count": 0,
        "unmatched_count": 0,
        "open_dirty_mv_base": 0.0,
        "realized_price_pnl_base": 0.0,
        "realized_carry_pnl_base": 0.0,
        "realized_fees_pnl_base": 0.0,
        "realized_total_pnl_base": 0.0,
        "unrealized_price_pnl_base": 0.0,
        "unrealized_carry_pnl_base": 0.0,
        "unrealized_fees_pnl_base": 0.0,
        "unrealized_total_pnl_base": 0.0,
        "coupons_received_base": 0.0,
        "total_price_pnl_base": 0.0,
        "total_carry_pnl_base": 0.0,
        "total_fees_pnl_base": 0.0,
        "total_pnl_base": 0.0,
        "capital_deployed_base": 0.0,
        "dollar_years_base": 0.0,
        "return_pct": None,
        "ann_return_pct": None,
        "rf_pnl_base": 0.0,
        "rf_ann_return_pct": None,
        "excess_pnl_base": 0.0,
        "excess_ann_pct": None,
        "xirr_pct": None,
    }

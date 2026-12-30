#!/usr/bin/env python3
"""Interactive Brokers TWS Socket API — Live Bond Price & QuantLib YTM Streamer.

Connects locally to Trader Workstation (TWS) / IB Gateway in strictly READ-ONLY
mode (without fetching account balances, positions, or orders), resolves bonds
directly by ISIN (or cached conId in `config/provider_mappings.yaml`), streams
live/delayed top-of-book prices, and recalculates QuantLib YTM (Street & ICMA
Annual) on every tick using our ORE XML bond files.

Security rules enforced:
- Loopback-only guard (`127.0.0.1` / `localhost` / `::1`).
- `readonly=True` + `fetchFields=StartupFetchNONE` (never touches orders or account data).
- All connection settings loaded from `.env` / environment variables.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

import ib_async
import ORE
import yaml
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR / "src"))

from bond_parser import ParsedBond, analyze_from_price, parse_ore_bond_file, to_ql_date

BONDS_DIR = ROOT_DIR / "bond-data" / "bonds"
MAPPINGS_PATH = ROOT_DIR / "config" / "provider_mappings.yaml"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

MKT_DATA_LABELS = {
    1: "Live",
    2: "Frozen",
    3: "Delayed",
    4: "Delayed-Frozen",
}


def load_tws_config() -> tuple[str, int, int, int]:
    load_dotenv(ROOT_DIR / ".env")
    host = os.getenv("IBKR_TWS_HOST", "127.0.0.1").strip()
    if host.lower() not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Refusing to connect TWS API to non-localhost host {host!r}. "
            "Keep TWS API bound to 127.0.0.1 / localhost."
        )
    port = int(os.getenv("IBKR_TWS_PORT", "7497"))
    client_id = int(os.getenv("IBKR_TWS_CLIENT_ID", "101"))
    mkt_data_type = int(os.getenv("IBKR_MKT_DATA_TYPE", "4"))
    return host, port, client_id, mkt_data_type


def clean_num(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f) or f <= 0:
        return None
    return f


def clean_size(val: Any) -> str:
    f = clean_num(val)
    if f is None:
        return "-"
    return f"{int(f)}" if f.is_integer() else f"{f:.2f}"


def load_cached_conid(isin: str) -> int | None:
    if not MAPPINGS_PATH.exists():
        return None
    data = yaml.safe_load(MAPPINGS_PATH.read_text(encoding="utf-8")) or {}
    entry = (data.get("bonds") or {}).get(isin.upper())
    if entry and entry.get("ibkr_conid"):
        return int(entry["ibkr_conid"])
    return None


def save_conid_mapping(isin: str, conid: int, description: str = "") -> None:
    data: dict[str, Any] = {}
    if MAPPINGS_PATH.exists():
        data = yaml.safe_load(MAPPINGS_PATH.read_text(encoding="utf-8")) or {}
    bonds = data.setdefault("bonds", {})
    existing = bonds.get(isin.upper()) or {}
    existing["ibkr_conid"] = int(conid)
    if description and not existing.get("description"):
        existing["description"] = description
    bonds[isin.upper()] = existing
    MAPPINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    MAPPINGS_PATH.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    print(f"Saved public mapping {isin.upper()} -> conid {conid} to {MAPPINGS_PATH.relative_to(ROOT_DIR)}")


def load_bond_xml_for_isin(isin: str) -> ParsedBond | None:
    matches = sorted(BONDS_DIR.glob(f"*-{isin.upper()}.xml"))
    if not matches:
        return None
    return parse_ore_bond_file(matches[0])


def resolve_settlement_date(parsed: ParsedBond, explicit_settle: str | None) -> str:
    if explicit_settle:
        return explicit_settle
    # Default Eurobond (XS*) calendar US,TARGET if XML uses NullCalendar; else use XML calendar
    cal_name = parsed.calendar.name()
    cal = ORE.parseCalendar("US,TARGET") if (cal_name == "Null" and parsed.isin.startswith("XS")) else parsed.calendar
    ql_today = to_ql_date(date.today())
    settle_days = parsed.settlement_days if parsed.settlement_days > 0 else 2
    return cal.advance(ql_today, settle_days, ORE.Days).ISO()


def compute_side_ytm(
    parsed: ParsedBond | None,
    settle_date: str | None,
    price: float | None,
    face_basis: Literal["CurrentFace", "OriginalFace"],
    guess: float,
) -> tuple[float | None, float | None, float | None]:
    """Return (ytm_street_pct, ytm_icma_annual_pct, mod_dur) for a price, or Nones."""
    if parsed is None or settle_date is None or price is None:
        return None, None, None
    try:
        res = analyze_from_price(
            parsed,
            settle_date=settle_date,
            quote_price=price,
            face_basis=face_basis,
            guess=guess,
        )
        return (
            float(res["ytm_street_bond_functions_pct"]),
            float(res["ytm_annual_icma_pct"]),
            float(res["modified_duration"]),
        )
    except Exception:
        return None, None, None


def format_tick_line(
    label: str,
    bid: float | None,
    ask: float | None,
    last: float | None,
    bid_sz: str,
    ask_sz: str,
    mkt_type: int,
    parsed: ParsedBond | None,
    settle_date: str | None,
    face_basis: Literal["CurrentFace", "OriginalFace"],
    guess: float,
) -> str:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3] + "Z"
    mid = (bid + ask) / 2.0 if (bid is not None and ask is not None) else None
    fmt_p = lambda v: f"{v:7.3f}" if v is not None else "    n/a"
    fmt_y = lambda v: f"{v:6.2f}%" if v is not None else "    n/a"
    mode = MKT_DATA_LABELS.get(mkt_type, str(mkt_type))

    line = (
        f"[{ts}] {label} | "
        f"bid={fmt_p(bid)} mid={fmt_p(mid)} ask={fmt_p(ask)} sz={bid_sz}x{ask_sz} ({mode})"
    )

    if parsed is not None and settle_date is not None:
        b_st, b_an, _ = compute_side_ytm(parsed, settle_date, bid, face_basis, guess)
        m_st, m_an, m_md = compute_side_ytm(parsed, settle_date, mid, face_basis, guess)
        a_st, a_an, _ = compute_side_ytm(parsed, settle_date, ask, face_basis, guess)
        ref_dur = f"{m_md:.2f}" if m_md is not None else "n/a"
        line += (
            f"\n          -> settle={settle_date} | "
            f"Street YTM (b/m/a): {fmt_y(b_st)} / {fmt_y(m_st)} / {fmt_y(a_st)} | "
            f"ICMA Ann: {fmt_y(b_an)} / {fmt_y(m_an)} / {fmt_y(a_an)} | ModDur={ref_dur}"
        )
    return line


async def resolve_bond_contract(ib: ib_async.IB, isin: str, save_mapping: bool) -> tuple[ib_async.Contract, str]:
    isin_u = isin.upper()
    cached_conid = load_cached_conid(isin_u)
    if cached_conid is not None:
        contract = ib_async.Bond(conId=cached_conid, exchange="SMART")
        print(f"Loaded {isin_u} -> conId={cached_conid} from config/provider_mappings.yaml")
        return contract, f"{isin_u} ({cached_conid})"

    # TWS expects Bond(secIdType='ISIN', secId=...) without exchange/currency on lookup probe
    probe = ib_async.Bond(secIdType="ISIN", secId=isin_u)
    details = await ib.reqContractDetailsAsync(probe)
    if not details:
        raise RuntimeError(f"TWS returned no bond contract for ISIN {isin_u}.")

    smart = [d for d in details if d.contract.exchange == "SMART"]
    chosen = smart[0] if smart else details[0]
    c = chosen.contract
    if not c.exchange:
        c.exchange = "SMART"
    desc = chosen.descAppend or chosen.longName or ""
    print(f"Resolved {isin_u} -> conId={c.conId} | desc={desc!r} | exch={c.exchange}")
    if save_mapping:
        save_conid_mapping(isin_u, c.conId, desc)
    return c, f"{isin_u} ({c.conId})"


async def stream_tws_live(
    isins: list[str],
    save_mapping: bool,
    with_ytm: bool,
    explicit_settle: str | None,
    face_basis: Literal["CurrentFace", "OriginalFace"],
    guess: float,
    timeout_sec: float | None,
) -> None:
    # Pre-load ORE XML bond definitions before connecting to TWS
    bond_models: dict[str, tuple[ParsedBond | None, str | None]] = {}
    for isin in isins:
        isin_u = isin.upper()
        if with_ytm:
            parsed = load_bond_xml_for_isin(isin_u)
            if parsed is not None:
                settle = resolve_settlement_date(parsed, explicit_settle)
                print(
                    f"Loaded XML for {isin_u}: {parsed.source_path.name} "
                    f"(status={parsed.validation.status}, settle={settle}, dc={parsed.day_counter_name})"
                )
                bond_models[isin_u] = (parsed, settle)
            else:
                print(f"No XML file found for {isin_u} in bond-data/bonds/ — streaming raw prices only.")
                bond_models[isin_u] = (None, None)
        else:
            bond_models[isin_u] = (None, None)

    host, port, client_id, mkt_data_type = load_tws_config()
    ib = ib_async.IB()

    print(f"Connecting read-only to TWS at {host}:{port} (clientId={client_id})...")
    await ib.connectAsync(
        host=host,
        port=port,
        clientId=client_id,
        timeout=10.0,
        readonly=True,
        fetchFields=ib_async.StartupFetchNONE,
    )
    print(f"Connected! Server version: {ib.client.serverVersion()} | MarketDataType={mkt_data_type} ({MKT_DATA_LABELS.get(mkt_data_type, mkt_data_type)})")

    ib.reqMarketDataType(mkt_data_type)
    tickers: list[tuple[str, ib_async.Ticker]] = []
    last_printed: dict[str, tuple[Any, ...]] = {}

    try:
        for isin in isins:
            isin_u = isin.upper()
            contract, label = await resolve_bond_contract(ib, isin_u, save_mapping)
            parsed, settle = bond_models[isin_u]
            ticker = ib.reqMktData(contract, genericTickList="", snapshot=False)
            tickers.append((label, ticker))

            def _make_handler(lbl: str, p_bond: ParsedBond | None, s_date: str | None):
                def _on_update(t: ib_async.Ticker) -> None:
                    bid = clean_num(t.bid)
                    ask = clean_num(t.ask)
                    last = clean_num(t.last)
                    bid_sz = clean_size(t.bidSize)
                    ask_sz = clean_size(t.askSize)
                    mt = t.marketDataType or mkt_data_type
                    sig = (bid, ask, last, bid_sz, ask_sz, mt)
                    if any(v is not None for v in (bid, ask, last)) and last_printed.get(lbl) != sig:
                        last_printed[lbl] = sig
                        print(
                            format_tick_line(lbl, bid, ask, last, bid_sz, ask_sz, mt, p_bond, s_date, face_basis, guess),
                            flush=True,
                        )
                return _on_update

            ticker.updateEvent += _make_handler(label, parsed, settle)

        print("Listening for bond price ticks (Ctrl+C to stop)...", flush=True)
        if timeout_sec is not None:
            await asyncio.sleep(timeout_sec)
        else:
            while ib.isConnected():
                await asyncio.sleep(0.5)
    finally:
        for _, ticker in tickers:
            try:
                ib.cancelMktData(ticker.contract)
            except Exception:
                pass
        if ib.isConnected():
            ib.disconnect()
            print("Disconnected cleanly from TWS.")


async def run_mock_stream(
    isins: list[str],
    with_ytm: bool,
    explicit_settle: str | None,
    face_basis: Literal["CurrentFace", "OriginalFace"],
    guess: float,
) -> None:
    print("Running MOCK TWS + live QuantLib YTM stream (using your real IBKR Paper quotes)...")
    samples = {
        "XS2385150334": (64.375, 69.390, None, "400", "5000", 3),
        "XS2385150847": (49.905, 59.875, None, "5000", "500", 3),
    }
    for isin in isins:
        isin_u = isin.upper()
        parsed = load_bond_xml_for_isin(isin_u) if with_ytm else None
        settle = resolve_settlement_date(parsed, explicit_settle) if parsed else None
        bid, ask, last, bsz, asz, mt = samples.get(isin_u, (67.25, 67.75, 67.50, "100", "150", 3))
        print(format_tick_line(f"{isin_u} (mock)", bid, ask, last, bsz, asz, mt, parsed, settle, face_basis, guess))


async def main() -> None:
    parser = argparse.ArgumentParser(description="IBKR TWS live bond price & QuantLib YTM streamer (read-only).")
    parser.add_argument("--isin", nargs="+", default=["XS2385150334", "XS2385150847"], help="One or more Bond ISINs")
    parser.add_argument("--save-mapping", action="store_true", help="Save resolved public ISIN -> conId to config/provider_mappings.yaml")
    parser.add_argument("--no-ytm", action="store_true", help="Stream raw prices only (skip QuantLib YTM calculation)")
    parser.add_argument("--settle-date", default=None, help="Explicit settlement date YYYY-MM-DD (default: today + T+N)")
    parser.add_argument("--face-basis", choices=["CurrentFace", "OriginalFace"], default="CurrentFace")
    parser.add_argument("--guess", type=float, default=0.10, help="Initial YTM guess (default: 0.10)")
    parser.add_argument("--timeout", type=float, default=None, help="Optional max seconds to listen before exiting")
    parser.add_argument("--mock", action="store_true", help="Run offline mock test with live QuantLib YTM")
    args = parser.parse_args()

    with_ytm = not args.no_ytm
    if args.mock:
        await run_mock_stream(args.isin, with_ytm, args.settle_date, args.face_basis, args.guess)
        return

    await stream_tws_live(args.isin, args.save_mapping, with_ytm, args.settle_date, args.face_basis, args.guess, args.timeout)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStream stopped cleanly.")

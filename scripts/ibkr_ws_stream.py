#!/usr/bin/env python3
"""Interactive Brokers Client Portal Web API — Terminal WebSocket Price Streamer.

Connects securely to a local IBKR Client Portal Gateway, resolves a bond ISIN
(via `config/provider_mappings.yaml` or IBKR secdef search), subscribes to live
bond market data (`smd+<conid>`) over WebSockets, and prints top-of-book ticks
(`bid`, `ask`, `mid`, `last`) in real time.

Security rules enforced:
- Settings come from `.env` / environment variables (never hardcoded secrets).
- `IBKR_VERIFY_SSL=false` is ONLY allowed for loopback (`localhost` / `127.0.0.1`).
- Never logs session cookies, auth tokens, or account IDs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import ssl
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import websockets
import yaml
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
MAPPINGS_PATH = ROOT_DIR / "config" / "provider_mappings.yaml"

# IBKR Client Portal Web API Market Data Field IDs:
#   31   = Last Price
#   84   = Bid Price
#   85   = Ask Size
#   86   = Ask Price
#   88   = Bid Size
#   6509 = Market Data Availability (R=Real-time, D=Delayed, Z=Frozen, etc.)
DEFAULT_FIELDS = ["31", "84", "86", "85", "88", "6509"]
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
PRICE_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")


def load_gateway_config() -> tuple[str, ssl.SSLContext | bool]:
    """Load IBKR gateway URL & TLS settings with strict loopback-only self-signed guard."""
    load_dotenv(ROOT_DIR / ".env")
    base_url = os.getenv("IBKR_GATEWAY_URL", "https://localhost:5000").rstrip("/")
    parsed = urlparse(base_url)

    if parsed.scheme != "https":
        raise ValueError(f"IBKR_GATEWAY_URL must use https:// (got: {base_url!r}).")

    host = (parsed.hostname or "").lower()
    verify_raw = os.getenv("IBKR_VERIFY_SSL", "true").strip().lower()
    ca_bundle = os.getenv("IBKR_CA_BUNDLE", "").strip()

    if verify_raw in {"false", "0", "no"}:
        if host not in LOOPBACK_HOSTS:
            raise ValueError(
                f"Refusing to disable TLS verification for non-localhost host {host!r}. "
                "IBKR_VERIFY_SSL=false is strictly limited to localhost / 127.0.0.1."
            )
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return base_url, ctx

    if ca_bundle:
        return base_url, ssl.create_default_context(cafile=ca_bundle)
    return base_url, ssl.create_default_context()


def build_ws_url(http_base_url: str) -> str:
    parsed = urlparse(http_base_url)
    return f"wss://{parsed.netloc}/v1/api/ws"


def parse_ibkr_price(raw: Any) -> float | None:
    """Parse IBKR price strings like '67.50', 'C67.50' (closing), or 'H67.50' (halted)."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    match = PRICE_NUM_RE.search(str(raw))
    return float(match.group(0)) if match else None


def load_conid_from_mappings(isin: str) -> int | None:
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


async def check_auth_status(client: httpx.AsyncClient, base_url: str) -> bool:
    resp = await client.get(f"{base_url}/v1/api/iserver/auth/status")
    resp.raise_for_status()
    payload = resp.json()
    authenticated = bool(payload.get("authenticated"))
    connected = bool(payload.get("connected"))
    competing = bool(payload.get("competing"))
    print(f"IBKR Gateway auth status: authenticated={authenticated}, connected={connected}, competing={competing}")
    if not authenticated:
        print(
            "\nNot authenticated with IBKR Client Portal Gateway.\n"
            f"1. Open {base_url} in your browser and sign in (2FA via IBKR Key).\n"
            "2. Re-run this script once you see 'Client login succeeds'."
        )
    return authenticated


async def search_bond(client: httpx.AsyncClient, base_url: str, query: str) -> list[dict[str, Any]]:
    """Search IBKR secdef for an ISIN or issuer string (note: IBKR bond search often needs issuer name)."""
    resp = await client.post(
        f"{base_url}/v1/api/iserver/secdef/search",
        json={"symbol": query, "secType": "BOND"},
    )
    resp.raise_for_status()
    results = resp.json()
    if isinstance(results, list) and results:
        return results

    # Fallback without secType filter
    resp = await client.post(
        f"{base_url}/v1/api/iserver/secdef/search",
        json={"symbol": query},
    )
    resp.raise_for_status()
    results = resp.json()
    return results if isinstance(results, list) else []


async def resolve_conid(
    client: httpx.AsyncClient,
    base_url: str,
    isin: str | None,
    conid: int | None,
    save_mapping: bool,
) -> tuple[int, str]:
    if conid is not None:
        label = f"{isin} (conid={conid})" if isin else f"conid={conid}"
        if isin and save_mapping:
            save_conid_mapping(isin, conid)
        return conid, label

    assert isin is not None
    cached = load_conid_from_mappings(isin)
    if cached is not None:
        print(f"Resolved {isin} -> conid={cached} from config/provider_mappings.yaml")
        return cached, f"{isin} (conid={cached})"

    print(f"Searching IBKR secdef for {isin}...")
    matches = await search_bond(client, base_url, isin)
    if not matches:
        raise RuntimeError(
            f"IBKR /iserver/secdef/search returned no direct matches for ISIN {isin}.\n"
            "Note: IBKR's Client Portal REST search often does not index bonds directly by ISIN.\n"
            "Try `--search \"BUENOS AIRES\"` (or look up the bond's numeric conid in Client Portal/TWS)\n"
            "and run with `--isin " + isin + " --conid <CONID> --save-mapping`."
        )

    print("IBKR search matches:")
    for idx, item in enumerate(matches[:10]):
        print(
            f"  [{idx}] conid={item.get('conid')} | symbol={item.get('symbol')} | "
            f"company={item.get('companyName')} | desc={item.get('description')}"
        )

    first_conid = matches[0].get("conid")
    if not first_conid or str(first_conid) == "-1":
        raise RuntimeError(
            "Match returned without a usable numeric conid (bond issuer entry). "
            "Pass `--conid <CONID>` once identified."
        )
    resolved = int(first_conid)
    if save_mapping:
        save_conid_mapping(isin, resolved, str(matches[0].get("description") or ""))
    return resolved, f"{isin} (conid={resolved})"


def format_tick_line(label: str, book: dict[str, Any]) -> str:
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3] + "Z"
    bid = book.get("bid")
    ask = book.get("ask")
    last = book.get("last")
    mid = (bid + ask) / 2.0 if (bid is not None and ask is not None) else None
    avail = book.get("availability") or "?"
    fmt = lambda v: f"{v:8.4f}" if v is not None else "     n/a"
    return (
        f"[{ts}] {label} | "
        f"bid={fmt(bid)} | mid={fmt(mid)} | ask={fmt(ask)} | last={fmt(last)} | "
        f"sz={book.get('bid_size', '-')}x{book.get('ask_size', '-')} | mkt={avail}"
    )


async def stream_ibkr_live(
    base_url: str,
    ssl_ctx: ssl.SSLContext | bool,
    isin: str | None,
    conid_arg: int | None,
    save_mapping: bool,
) -> None:
    async with httpx.AsyncClient(verify=ssl_ctx, timeout=15.0) as client:
        if not await check_auth_status(client, base_url):
            sys.exit(1)

        conid, label = await resolve_conid(client, base_url, isin, conid_arg, save_mapping)

        # Prime session & market data snapshot (IBKR Client Portal requirement)
        tickle_resp = await client.post(f"{base_url}/v1/api/tickle")
        tickle_resp.raise_for_status()
        session_id = tickle_resp.json().get("session")

        fields_csv = ",".join(DEFAULT_FIELDS)
        snap = await client.get(
            f"{base_url}/v1/api/iserver/marketdata/snapshot",
            params={"conids": str(conid), "fields": fields_csv},
        )
        snap.raise_for_status()

        ws_url = build_ws_url(base_url)
        extra_headers = {"User-Agent": "fixed-income-api-service/0.1"}
        if session_id:
            # Never log session_id; pass only in local loopback Cookie header if needed
            extra_headers["Cookie"] = f"api={session_id}"

        print(f"Connecting WebSocket to {ws_url} for {label} (Ctrl+C to stop)...")
        book: dict[str, Any] = {}

        async with websockets.connect(ws_url, ssl=ssl_ctx, additional_headers=extra_headers) as ws:
            sub_msg = f"smd+{conid}+{json.dumps({'fields': DEFAULT_FIELDS})}"
            await ws.send(sub_msg)
            print(f"Subscribed: {sub_msg}")

            async def keepalive_loop() -> None:
                while True:
                    await asyncio.sleep(50)
                    try:
                        await ws.send("tic")
                        await client.post(f"{base_url}/v1/api/tickle")
                    except Exception:
                        return

            ka_task = asyncio.create_task(keepalive_loop())
            try:
                async for raw_msg in ws:
                    text = raw_msg.decode("utf-8", errors="replace") if isinstance(raw_msg, bytes) else raw_msg
                    try:
                        msg = json.loads(text)
                    except json.JSONDecodeError:
                        continue

                    topic = str(msg.get("topic") or "")
                    if topic == f"smd+{conid}":
                        updated = False
                        if "84" in msg:
                            book["bid"] = parse_ibkr_price(msg["84"])
                            updated = True
                        if "86" in msg:
                            book["ask"] = parse_ibkr_price(msg["86"])
                            updated = True
                        if "31" in msg:
                            book["last"] = parse_ibkr_price(msg["31"])
                            updated = True
                        if "88" in msg:
                            book["bid_size"] = msg["88"]
                        if "85" in msg:
                            book["ask_size"] = msg["85"]
                        if "6509" in msg:
                            book["availability"] = msg["6509"]
                        if updated:
                            print(format_tick_line(label, book))
                    elif topic == "sts":
                        args = msg.get("args") or {}
                        print(f"[status] authenticated={args.get('authenticated')}")
            finally:
                ka_task.cancel()
                try:
                    await ws.send(f"umd+{conid}+{{}}")
                except Exception:
                    pass


async def run_mock_stream(label: str) -> None:
    """Offline simulator to verify tick parsing and terminal output without IBKR running."""
    print(f"Running MOCK stream for {label} (no network / no IBKR required)...")
    sample_msgs = [
        {"topic": "smd+999999", "84": "67.25", "88": "100K", "6509": "R"},
        {"topic": "smd+999999", "86": "67.75", "85": "150K", "31": "C67.50"},
        {"topic": "smd+999999", "84": "67.35", "86": "67.80"},
    ]
    book: dict[str, Any] = {}
    for msg in sample_msgs:
        if "84" in msg:
            book["bid"] = parse_ibkr_price(msg["84"])
        if "86" in msg:
            book["ask"] = parse_ibkr_price(msg["86"])
        if "31" in msg:
            book["last"] = parse_ibkr_price(msg["31"])
        if "88" in msg:
            book["bid_size"] = msg["88"]
        if "85" in msg:
            book["ask_size"] = msg["85"]
        if "6509" in msg:
            book["availability"] = msg["6509"]
        print(format_tick_line(label, book))
        await asyncio.sleep(0.25)


async def main() -> None:
    parser = argparse.ArgumentParser(description="IBKR Client Portal WebSocket bond price streamer.")
    parser.add_argument("--isin", help="Bond ISIN (e.g. XS2385150334)")
    parser.add_argument("--conid", type=int, help="IBKR numeric Contract ID (overrides search)")
    parser.add_argument("--search", help="Search IBKR secdef by issuer/text and print matches, then exit")
    parser.add_argument("--check-auth", action="store_true", help="Only check IBKR Gateway auth status and exit")
    parser.add_argument("--save-mapping", action="store_true", help="Save resolved ISIN -> conid in config/provider_mappings.yaml")
    parser.add_argument("--mock", action="store_true", help="Run offline mock stream to verify formatting")
    args = parser.parse_args()

    if args.mock:
        await run_mock_stream(args.isin or "XS2385150334 (mock)")
        return

    base_url, ssl_ctx = load_gateway_config()

    if args.check_auth or args.search:
        async with httpx.AsyncClient(verify=ssl_ctx, timeout=15.0) as client:
            ok = await check_auth_status(client, base_url)
            if args.search and ok:
                matches = await search_bond(client, base_url, args.search)
                print(f"Found {len(matches)} match(es) for {args.search!r}:")
                for idx, item in enumerate(matches[:15]):
                    print(
                        f"  [{idx}] conid={item.get('conid')} | symbol={item.get('symbol')} | "
                        f"company={item.get('companyName')} | desc={item.get('description')}"
                    )
        return

    if not args.isin and args.conid is None:
        parser.error("Provide --isin <ISIN>, --conid <CONID>, --search <TEXT>, --check-auth, or --mock.")

    await stream_ibkr_live(base_url, ssl_ctx, args.isin, args.conid, args.save_mapping)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStream stopped cleanly.")

"""Thin stdio MCP server exposing Open Bond Terminal validation & pricing tools.

Allows external services or AI agents (e.g., an external bond XML service) to
programmatically validate candidate ORE XMLs, check catalog membership, and run
QuantLib analytics against a running `open-bond-terminal` instance without
duplicating any financial math.

Usage:
    FIXED_INCOME_API_URL=http://127.0.0.1:8000 .venv/bin/python src/mcp_server.py
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import httpx

DEFAULT_API_URL = os.environ.get("FIXED_INCOME_API_URL", "http://127.0.0.1:8000").rstrip("/")
PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "validate_ore_xml",
        "description": "Validate a raw ORE bond XML string against Layer-1 XSD and Layer-2 QuantLib checks (stateless, zero disk writes) with optional price/YTM/accrued preview.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "xml": {"type": "string", "description": "Full ORE <ReferenceData> XML content"},
                "filename": {"type": "string", "description": "Optional canonical filename (e.g. BRAZIL_4p00_20300423_GOVT-XS3344411486.xml)"},
                "preview_price": {"type": "number", "description": "Optional clean price per 100 for live QuantLib YTM/accrued preview"},
                "preview_settle_date": {"type": "string", "description": "Optional ISO YYYY-MM-DD settlement date for preview"},
            },
            "required": ["xml"],
        },
    },
    {
        "name": "calculate_bond_analytics",
        "description": "Run QuantLib fixed-income analytics (YTM, ModDur, Accrued, Spreads) for a bond loaded in open-bond-terminal.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "isin": {"type": "string", "description": "12-character Bond ISIN"},
                "quote": {"type": "number", "description": "Market quote (clean price per 100, or yield %)"},
                "date": {"type": "string", "description": "Optional ISO settlement date YYYY-MM-DD"},
                "quote_type": {"type": "string", "enum": ["clean_price", "dirty_price", "yield", "discount_margin", "discount_rate", "bey"], "default": "clean_price"},
            },
            "required": ["isin", "quote"],
        },
    },
    {
        "name": "get_bond_detail",
        "description": "Fetch loaded bond summary, validation status, and full contractual cashflow schedule for an ISIN.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "isin": {"type": "string", "description": "12-character Bond ISIN"},
            },
            "required": ["isin"],
        },
    },
    {
        "name": "check_service_health",
        "description": "Check open-bond-terminal health, loaded bond counts, and feed status.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _call_api(method: str, path: str, *, json_body: dict[str, Any] | None = None, base_url: str = DEFAULT_API_URL) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    with httpx.Client(timeout=20.0) as client:
        resp = client.request(method, url, json=json_body)
    try:
        payload = resp.json()
    except Exception:
        payload = {"raw_text": resp.text[:2000]}
    return {"http_status": resp.status_code, "ok": 200 <= resp.status_code < 300, "body": payload}


def dispatch_tool(name: str, arguments: dict[str, Any], *, base_url: str = DEFAULT_API_URL) -> dict[str, Any]:
    """Execute one MCP tool call against the Fixed Income REST API."""
    if name == "validate_ore_xml":
        body = {
            "xml": arguments["xml"],
            "filename": arguments.get("filename"),
            "preview_price": arguments.get("preview_price"),
            "preview_settle_date": arguments.get("preview_settle_date"),
        }
        return _call_api("POST", "/v1/bonds/validate", json_body=body, base_url=base_url)

    if name == "calculate_bond_analytics":
        body = {
            "isin": arguments["isin"],
            "quote": arguments["quote"],
            "date": arguments.get("date"),
            "quote_type": arguments.get("quote_type", "clean_price"),
        }
        return _call_api("POST", "/v1/analytics/calculate", json_body=body, base_url=base_url)

    if name == "get_bond_detail":
        isin = str(arguments["isin"]).strip().upper()
        return _call_api("GET", f"/v1/bonds/{isin}", base_url=base_url)

    if name == "check_service_health":
        return _call_api("GET", "/v1/health", base_url=base_url)

    raise ValueError(f"Unknown MCP tool: {name}")


def handle_rpc_message(msg: dict[str, Any], *, base_url: str = DEFAULT_API_URL) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message and return the response object (or None for notifications)."""
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fixed-income-analytics-oracle", "version": "0.1.0"},
            },
        }

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        try:
            res = dispatch_tool(tool_name, arguments, base_url=base_url)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, indent=2)}],
                    "isError": not bool(res.get("ok")),
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError as exc:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_rpc_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

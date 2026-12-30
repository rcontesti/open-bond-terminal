"""Tests for RAM-only ORE parsing, stateless /v1/bonds/validate, MCP bridge, and ephemeral XML Service integration.

Covers every degraded/no-access case (unconfigured, unreachable, unauthorized, quota exceeded),
HTTPS URL enforcement, session-switch eviction, concurrent per-ISIN fetch deduplication,
auto-resolution across Phase 6 endpoints + WebSocket, and a self-contained live loopback
two-service integration test using an in-test FastAPI mock XML service.
"""

from __future__ import annotations

import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import api_server
import mcp_server
from bond_parser import analyze_from_price, parse_ore_bond_file, parse_ore_bond_xml
from market_cache import MarketCache
from xml_service_client import XmlServiceClient, XmlServiceResult, validate_xml_service_url

SAMPLE_LOCAL_XML = ROOT / "bond-data" / "bonds" / "BUEPRO_6p625_20370901_GOVT-XS2385150334.xml"
SAMPLE_REMOTE_ONLY_XML = ROOT / "bond-data" / "bonds" / "BRAZIL_4p00_20300423_GOVT-XS3344411486.xml"
SAMPLE_REMOTE_SECOND_XML = ROOT / "bond-data" / "bonds" / "FUEGO_8p95_20300121_GOVT-USP91528AA03.xml"


def _build_mock_xml_service_app(
    xml_files: dict[str, Path],
    api_keys: dict[str, dict[str, object]],
) -> FastAPI:
    """Minimal self-contained remote Bond XML Service stub for live loopback integration testing."""
    svc = FastAPI()
    usage: dict[str, set[str]] = {}
    requests_db: dict[str, dict[str, object]] = {}

    def _auth(key: str | None) -> tuple[str, dict[str, object]]:
        if not key or key not in api_keys:
            raise HTTPException(status_code=401, detail="Unauthorized API key")
        return key, api_keys[key]

    @svc.get("/v1/health")
    def _health():
        return {"status": "ok", "catalog_size": len(xml_files)}

    @svc.get("/v1/catalog")
    def _catalog(q: str = "", limit: int = 50, x_api_key: str | None = Header(default=None)):
        _auth(x_api_key)
        ql = q.strip().lower()
        items = []
        for isin, path in sorted(xml_files.items()):
            desc = path.stem
            if not ql or ql in isin.lower() or ql in desc.lower():
                items.append({"isin": isin, "filename": path.name, "description": desc})
        return {"items": items[:limit], "total": len(items)}

    @svc.get("/v1/bonds/{isin}/xml")
    def _fetch_xml(isin: str, x_api_key: str | None = Header(default=None)):
        key, cfg = _auth(x_api_key)
        isin_u = isin.strip().upper()
        path = xml_files.get(isin_u)
        if path is None:
            raise HTTPException(status_code=404, detail=f"ISIN {isin_u} not found")
        seen = usage.setdefault(key, set())
        quota = int(cfg.get("daily_isin_quota", 100))
        if isin_u not in seen and len(seen) >= quota:
            raise HTTPException(status_code=429, detail="Daily ISIN quota exceeded")
        seen.add(isin_u)
        return {
            "isin": isin_u,
            "filename": path.name,
            "xml": path.read_text(encoding="utf-8"),
            "ephemeral": True,
        }

    @svc.post("/v1/requests", status_code=202)
    async def _submit_request(request: Request, x_api_key: str | None = Header(default=None)):
        _auth(x_api_key)
        payload = await request.json()
        req_id = f"req_{len(requests_db) + 1:04d}"
        record = {
            "request_id": req_id,
            "isin": str(payload.get("isin", "")).upper(),
            "note": payload.get("note") or "",
            "status": "PENDING",
        }
        requests_db[req_id] = record
        return record

    @svc.get("/v1/requests/{request_id}")
    def _get_request(request_id: str, x_api_key: str | None = Header(default=None)):
        _auth(x_api_key)
        rec = requests_db.get(request_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Request not found")
        return rec

    return svc


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_in_memory_parser_matches_file_and_rejects_bad_xml() -> None:
    xml_text = SAMPLE_REMOTE_ONLY_XML.read_text(encoding="utf-8")
    p_file = parse_ore_bond_file(SAMPLE_REMOTE_ONLY_XML)
    p_mem = parse_ore_bond_xml(xml_text, filename=SAMPLE_REMOTE_ONLY_XML.name)

    assert p_mem.source_path is None
    assert p_mem.isin == p_file.isin == "XS3344411486"
    assert p_mem.validation.status == "VALID"

    m_file = analyze_from_price(p_file, settle_date="2026-12-30", quote_price=100.0)
    m_mem = analyze_from_price(p_mem, settle_date="2026-12-30", quote_price=100.0)
    assert abs(m_file["ytm_annual_icma_pct"] - m_mem["ytm_annual_icma_pct"]) < 1e-10
    assert abs(m_file["accrued_curr"] - m_mem["accrued_curr"]) < 1e-10

    # Bad XML rejected cleanly
    try:
        parse_ore_bond_xml("<ReferenceData><BadTag/></ReferenceData>")
        raise AssertionError("Expected ValueError for XSD-invalid XML")
    except ValueError as exc:
        assert "XSD validation failed" in str(exc) or "XML" in str(exc)
    print("[PASS] test_in_memory_parser_matches_file_and_rejects_bad_xml")


def _swap_isolated_env(tmp_dir: Path, *, local_files: list[Path]):
    bonds_dir = tmp_dir / "bonds"
    treas_dir = tmp_dir / "treasuries"
    bonds_dir.mkdir(parents=True, exist_ok=True)
    treas_dir.mkdir(parents=True, exist_ok=True)
    for f in local_files:
        shutil.copy2(f, bonds_dir / f.name)

    db_path = tmp_dir / "market_cache.db"
    tmp_cache = MarketCache(db_path)
    tmp_repo = api_server.BondRepository(tmp_cache, bonds_dir=bonds_dir, treasuries_dir=treas_dir)
    tmp_repo.reload(force_full=True)
    tmp_xml_svc = XmlServiceClient(base_url="", api_key="", timeout=2.0)

    originals = (api_server.cache, api_server.repo, api_server.xml_service)
    api_server.cache = tmp_cache
    api_server.repo = tmp_repo
    api_server.xml_service = tmp_xml_svc
    return bonds_dir, db_path, tmp_cache, tmp_repo, tmp_xml_svc, originals


def _restore_env(originals, tmp_cache) -> None:
    api_server.cache, api_server.repo, api_server.xml_service = originals
    tmp_cache.close()


def test_no_xml_service_access_and_unreachable_never_crash() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _, _, tmp_cache, _, _, originals = _swap_isolated_env(Path(tmp), local_files=[SAMPLE_LOCAL_XML])
        try:
            client = TestClient(api_server.app)

            # 1) Completely unconfigured (free local-only mode)
            r_h = client.get("/v1/health")
            assert r_h.status_code == 200
            assert r_h.json()["xml_service_configured"] is False
            assert r_h.json()["local_bonds"] == 1
            assert r_h.json()["ephemeral_bonds"] == 0

            r_st = client.get("/v1/xml-service/status?probe=true")
            assert r_st.status_code == 200
            assert r_st.json()["enabled"] is False
            assert r_st.json()["status"] == "unconfigured"

            r_cat = client.get("/v1/xml-service/catalog?q=BRAZIL")
            assert r_cat.status_code == 200
            assert r_cat.json()["available"] is False
            assert r_cat.json()["status"] == "unconfigured"
            assert r_cat.json()["items"] == []

            # Fetch / request gracefully return 503 (never 500 crash)
            assert client.post("/v1/xml-service/fetch/XS3344411486").status_code == 503
            assert client.post("/v1/xml-service/request", json={"isin": "XS2999552909"}).status_code == 503

            # Missing bond returns clean 404; local bond works 100% normally
            assert client.get("/v1/bonds/XS3344411486").status_code == 404
            r_calc = client.post(
                "/v1/analytics/calculate",
                json={"isin": "XS2385150334", "date": "2026-12-08", "quote": 67.5},
            )
            assert r_calc.status_code == 200
            assert r_calc.json()["metrics"]["ytm_annual_icma_pct"] > 10.0

            # 2) Point at a dead/unreachable port -> degrades gracefully, zero crashes
            dead_port = _free_port()
            r_cfg = client.post(
                "/v1/xml-service/session",
                json={"base_url": f"http://127.0.0.1:{dead_port}", "api_key": "any"},
            )
            assert r_cfg.status_code == 200
            assert r_cfg.json()["reachable"] is False
            assert r_cfg.json()["status"] == "unreachable"

            r_cat2 = client.get("/v1/xml-service/catalog")
            assert r_cat2.status_code == 200
            assert r_cat2.json()["available"] is False
            assert r_cat2.json()["status"] == "unreachable"

            assert client.post("/v1/xml-service/fetch/XS3344411486").status_code == 503
            # Local bond STILL works even when remote XML service is dead!
            assert client.get("/v1/bonds/XS2385150334").status_code == 200
        finally:
            _restore_env(originals, tmp_cache)
    print("[PASS] test_no_xml_service_access_and_unreachable_never_crash")


def test_validate_endpoint_and_mcp_protocol() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        bonds_dir, _, tmp_cache, _, _, originals = _swap_isolated_env(Path(tmp), local_files=[SAMPLE_LOCAL_XML])
        try:
            client = TestClient(api_server.app)
            xml_text = SAMPLE_REMOTE_ONLY_XML.read_text(encoding="utf-8")

            r_val = client.post(
                "/v1/bonds/validate",
                json={
                    "xml": xml_text,
                    "filename": SAMPLE_REMOTE_ONLY_XML.name,
                    "preview_price": 100.0,
                    "preview_settle_date": "2026-12-30",
                },
            )
            assert r_val.status_code == 200, r_val.text
            body = r_val.json()
            assert body["isin"] == "XS3344411486"
            assert body["validation"]["status"] == "VALID"
            assert abs(body["redemptions_sum"] - 100.0) < 1e-6
            assert body["preview"] is not None
            assert body["already_in_local_repo"] is False
            # Confirm zero disk writes!
            assert [p.name for p in bonds_dir.glob("*.xml")] == [SAMPLE_LOCAL_XML.name]

            # Invalid XML returns 422
            assert client.post("/v1/bonds/validate", json={"xml": "<bad/>"}).status_code == 422

            # MCP handshake & tool discovery
            init_resp = mcp_server.handle_rpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            assert init_resp and init_resp["result"]["serverInfo"]["name"] == "fixed-income-analytics-oracle"
            list_resp = mcp_server.handle_rpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tool_names = [t["name"] for t in list_resp["result"]["tools"]]
            assert "validate_ore_xml" in tool_names and "calculate_bond_analytics" in tool_names
        finally:
            _restore_env(originals, tmp_cache)
    print("[PASS] test_validate_endpoint_and_mcp_protocol")


def test_live_two_service_ephemeral_ram_only_and_session_expiry() -> None:
    xml_svc_app = _build_mock_xml_service_app(
        xml_files={
            "XS3344411486": SAMPLE_REMOTE_ONLY_XML,
            "USP91528AA03": SAMPLE_REMOTE_SECOND_XML,
        },
        api_keys={
            "starter_key": {"tier": "starter", "daily_isin_quota": 1},
            "pro_key": {"tier": "pro", "daily_isin_quota": 100},
        },
    )
    svc_client = TestClient(xml_svc_app)
    orig_httpx_client = httpx.Client

    def _inprocess_transport(request: httpx.Request) -> httpx.Response:
        path_q = request.url.path + (f"?{request.url.query.decode()}" if request.url.query else "")
        r = svc_client.request(
            request.method,
            path_q,
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(status_code=r.status_code, headers=r.headers, content=r.content)

    mock_transport = httpx.MockTransport(_inprocess_transport)

    def _patched_httpx_client(*args, **kwargs):
        kwargs["transport"] = mock_transport
        return orig_httpx_client(*args, **kwargs)

    with tempfile.TemporaryDirectory() as tmp:
        root_tmp = Path(tmp)
        bonds_dir, db_path, tmp_cache, tmp_repo, _, originals = _swap_isolated_env(
            root_tmp / "fi_env", local_files=[SAMPLE_LOCAL_XML]
        )
        httpx.Client = _patched_httpx_client  # type: ignore[assignment]
        try:
            client = TestClient(api_server.app)
            remote_url = "https://xml.example.test"

            # A) Invalid key -> graceful 401/unauthorized, zero crashes
            client.post("/v1/xml-service/session", json={"base_url": remote_url, "api_key": "bad_key"})
            r_unauth = client.get("/v1/xml-service/catalog")
            assert r_unauth.status_code == 200
            assert r_unauth.json()["available"] is False
            assert r_unauth.json()["status"] == "unauthorized"
            assert client.post("/v1/xml-service/fetch/XS3344411486").status_code == 401
            # Local bond still works!
            assert client.get("/v1/bonds/XS2385150334").status_code == 200

            # B) Valid pro_key -> discover, auto-fetch into RAM only, calculate, verify ZERO disk/SQLite leaks!
            r_ok = client.post("/v1/xml-service/session", json={"base_url": remote_url, "api_key": "pro_key"})
            assert r_ok.status_code == 200 and r_ok.json()["reachable"] is True

            r_cat = client.get("/v1/xml-service/catalog?q=BRAZIL")
            assert r_cat.status_code == 200 and r_cat.json()["available"] is True
            assert r_cat.json()["items"][0]["isin"] == "XS3344411486"
            assert r_cat.json()["items"][0]["loaded_locally"] is False
            assert r_cat.json()["items"][0]["loaded_in_session"] is False

            # Direct analytics call on remote-only ISIN seamlessly fetches into RAM!
            r_calc = client.post(
                "/v1/analytics/calculate",
                json={"isin": "XS3344411486", "date": "2026-12-30", "quote": 100.0},
            )
            assert r_calc.status_code == 200, r_calc.text
            assert abs(r_calc.json()["metrics"]["ytm_annual_icma_pct"] - 4.0) < 0.05

            # Verify ephemeral tagging in /v1/bonds and /v1/health
            assert "XS3344411486" in tmp_repo.ephemeral_isins
            r_list = client.get("/v1/bonds").json()["bonds"]
            rem_entry = next(b for b in r_list if b["isin"] == "XS3344411486")
            assert rem_entry["ephemeral"] is True
            assert rem_entry["source_dir"] == "remote_session"

            # Verify ZERO disk writes to bonds_dir AND ZERO persistence to SQLite bond_static_daily!
            tmp_repo.refresh_daily_static(force=True)
            assert [p.name for p in bonds_dir.glob("*.xml")] == [SAMPLE_LOCAL_XML.name]
            conn = sqlite3.connect(db_path)
            sqlite_isins = {r[0] for r in conn.execute("SELECT isin FROM bond_static_daily").fetchall()}
            conn.close()
            assert "XS2385150334" in sqlite_isins
            assert "XS3344411486" not in sqlite_isins

            # C) Missing-ISIN request forwarded cleanly to remote XML service (202 Accepted)
            r_req = client.post(
                "/v1/xml-service/request",
                json={"isin": "XS2999552909", "note": "Romania 2034 EUR"},
            )
            assert r_req.status_code == 202
            req_id = r_req.json()["request_id"]
            r_req_st = client.get(f"/v1/xml-service/request/{req_id}")
            assert r_req_st.status_code == 200 and r_req_st.json()["status"] == "PENDING"

            # D) End session -> remote bond DISAPPEARS completely from RAM!
            r_del = client.delete("/v1/xml-service/session")
            assert r_del.status_code == 200
            assert r_del.json()["cleared_ephemeral_isins"] == ["XS3344411486"]
            assert client.get("/v1/bonds/XS3344411486").status_code == 404
            assert client.post(
                "/v1/analytics/calculate",
                json={"isin": "XS3344411486", "date": "2026-12-30", "quote": 100.0},
            ).status_code == 404
            # Local bond still intact!
            assert client.get("/v1/bonds/XS2385150334").status_code == 200

            # E) Starter tier daily quota (1 ISIN/day) -> 1st succeeds, 2nd returns clean 429!
            client.post("/v1/xml-service/session", json={"base_url": remote_url, "api_key": "starter_key"})
            assert client.post("/v1/xml-service/fetch/XS3344411486").status_code == 200
            assert client.post("/v1/xml-service/fetch/USP91528AA03").status_code == 429
            client.delete("/v1/xml-service/session")
        finally:
            httpx.Client = orig_httpx_client  # type: ignore[assignment]
            _restore_env(originals, tmp_cache)
    print("[PASS] test_live_two_service_ephemeral_ram_only_and_session_expiry")


def test_https_enforcement_session_eviction_fetch_lock_and_phase6_autoresolve() -> None:
    """Verify HTTPS guard, session-switch eviction, per-ISIN fetch lock, and WS/Phase-6 auto-resolve."""
    # 1) URL transport validation: loopback http OK, remote https OK, remote plain http REJECTED
    assert validate_xml_service_url("http://127.0.0.1:8100") == "http://127.0.0.1:8100"
    assert validate_xml_service_url("http://localhost:8100/") == "http://localhost:8100"
    assert validate_xml_service_url("https://xml.example.com/") == "https://xml.example.com"
    try:
        validate_xml_service_url("http://xml.example.com")
        raise AssertionError("Expected ValueError for non-loopback http:// URL")
    except ValueError as exc:
        assert "https://" in str(exc)

    with tempfile.TemporaryDirectory() as tmp:
        _, _, tmp_cache, tmp_repo, tmp_xml_svc, originals = _swap_isolated_env(
            Path(tmp), local_files=[SAMPLE_LOCAL_XML]
        )
        orig_hub_repo = api_server.hub.repo
        orig_hub_cache = api_server.hub.cache
        orig_hub_mode = api_server.hub.mode
        api_server.hub.repo = tmp_repo
        api_server.hub.cache = tmp_cache
        api_server.hub.mode = "mock"
        try:
            client = TestClient(api_server.app)

            # Reject non-loopback http:// via REST session endpoint (HTTP 422)
            r_bad_url = client.post(
                "/v1/xml-service/session",
                json={"base_url": "http://api.example.com", "api_key": "secret"},
            )
            assert r_bad_url.status_code == 422

            # Mock a slow remote XML service to test concurrent per-ISIN fetch deduplication & auto-resolve
            xml_brazil = SAMPLE_REMOTE_ONLY_XML.read_text(encoding="utf-8")
            xml_fuego = SAMPLE_REMOTE_SECOND_XML.read_text(encoding="utf-8")
            fetch_calls: list[str] = []
            fetch_lock = threading.Lock()

            def fake_fetch(isin: str) -> XmlServiceResult:
                isin_u = isin.strip().upper()
                time.sleep(0.05)
                with fetch_lock:
                    fetch_calls.append(isin_u)
                if isin_u == "XS3344411486":
                    return XmlServiceResult(
                        ok=True,
                        status="ok",
                        http_code=200,
                        data={"isin": isin_u, "filename": SAMPLE_REMOTE_ONLY_XML.name, "xml": xml_brazil},
                    )
                if isin_u == "USP91528AA03":
                    return XmlServiceResult(
                        ok=True,
                        status="ok",
                        http_code=200,
                        data={"isin": isin_u, "filename": SAMPLE_REMOTE_SECOND_XML.name, "xml": xml_fuego},
                    )
                return XmlServiceResult(ok=False, status="not_found", http_code=404, error="Not found")

            tmp_xml_svc.configure_session("https://xml.example.com", "pro_key")
            tmp_xml_svc.fetch_bond_xml = fake_fetch  # type: ignore[method-assign]
            tmp_xml_svc.probe_health = lambda: XmlServiceResult(ok=True, status="ok", http_code=200, data={"status": "ok"})  # type: ignore[method-assign]

            # 2) Concurrent _resolve_bond_sync on same ISIN should call remote fetch EXACTLY ONCE
            barrier = threading.Barrier(4)
            results: list[str | None] = []
            res_guard = threading.Lock()

            def worker() -> None:
                barrier.wait()
                parsed, _ = api_server._resolve_bond_sync("XS3344411486", allow_remote=True)
                with res_guard:
                    results.append(parsed.isin if parsed else None)

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert results == ["XS3344411486"] * 4
            assert fetch_calls.count("XS3344411486") == 1, f"Expected 1 upstream fetch, got {fetch_calls}"

            # 3) Auto-resolve in Horizon, Pair, Portfolio, and History endpoints
            r_hor = client.post(
                "/v1/analytics/horizon",
                json={"isin": "USP91528AA03", "quote": 98.0, "horizon_months": 6, "settle_date": "2026-12-30"},
            )
            assert r_hor.status_code == 200, r_hor.text
            assert "USP91528AA03" in tmp_repo.ephemeral_isins

            r_pair = client.post(
                "/v1/analytics/pair",
                json={
                    "sell_isin": "XS3344411486",
                    "buy_isin": "USP91528AA03",
                    "sell_price": 100.0,
                    "buy_price": 98.0,
                    "settle_date": "2026-12-30",
                },
            )
            assert r_pair.status_code == 200, r_pair.text

            r_port = client.post(
                "/v1/portfolio/analyze",
                json={
                    "positions": [{"isin": "XS3344411486", "face_amount": 100000, "quote": 100.0, "settle_date": "2026-12-30"}],
                    "base_currency": "USD",
                    "include_krd": False,
                },
            )
            assert r_port.status_code == 200, r_port.text
            assert len(r_port.json()["positions"]) == 1

            r_hist = client.get("/v1/bonds/XS3344411486/history?days=30&refresh=false")
            assert r_hist.status_code == 200, r_hist.text

            # 4) Reconfiguring session (switching key/account) MUST evict prior ephemeral bonds!
            assert len(tmp_repo.ephemeral_isins) == 2
            r_switch = client.post(
                "/v1/xml-service/session",
                json={"base_url": "https://xml.example.com", "api_key": "different_key"},
            )
            assert r_switch.status_code == 200
            assert r_switch.json()["cleared_ephemeral_count"] == 2
            assert len(tmp_repo.ephemeral_isins) == 0
            assert tmp_repo.get("XS3344411486") is None

            # 5) WebSocket subscribe auto-resolves remote-only ISIN into RAM!
            with client.websocket_connect("/v1/stream/analytics") as ws:
                _ = ws.receive_json()  # initial status frame
                ws.send_json({"action": "subscribe", "isins": ["XS3344411486"]})
                time.sleep(0.15)
            assert "XS3344411486" in tmp_repo.ephemeral_isins
        finally:
            api_server.hub.repo = orig_hub_repo
            api_server.hub.cache = orig_hub_cache
            api_server.hub.mode = orig_hub_mode
            _restore_env(originals, tmp_cache)
    print("[PASS] test_https_enforcement_session_eviction_fetch_lock_and_phase6_autoresolve")


if __name__ == "__main__":
    test_in_memory_parser_matches_file_and_rejects_bad_xml()
    test_no_xml_service_access_and_unreachable_never_crash()
    test_validate_endpoint_and_mcp_protocol()
    test_https_enforcement_session_eviction_fetch_lock_and_phase6_autoresolve()
    test_live_two_service_ephemeral_ram_only_and_session_expiry()
    print("\nALL EPHEMERAL XML SERVICE & VALIDATION ORACLE TESTS PASSED!")

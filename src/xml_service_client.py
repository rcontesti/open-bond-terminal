"""Optional, crash-proof HTTP client for the external paid Bond XML Service.

Design invariants:
  1. Strictly optional: if XML_SERVICE_URL is unset or the remote service is
     down / unreachable / unauthorized, every method returns a structured
     degraded status and NEVER raises an unhandled exception or crashes the app.
  2. Ephemeral session-only credentials & payloads: session overrides live only
     in process RAM and are wiped on `clear_session()` or server shutdown.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def validate_xml_service_url(raw_url: str) -> str:
    """Validate XML Service base URL; allow http:// strictly on loopback, require https:// remotely."""
    clean = (raw_url or "").strip().rstrip("/")
    if not clean:
        return ""
    parsed = urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        raise ValueError("XML service base_url must be a valid http(s):// URL with a hostname.")
    if scheme == "http" and host not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Non-loopback XML service URL '{clean}' must use https:// to protect API keys in transit "
            "(plain http:// is allowed only for 127.0.0.1 / localhost)."
        )
    return clean

RemoteStatus = Literal[
    "ok",
    "unconfigured",
    "unreachable",
    "unauthorized",
    "forbidden",
    "quota_exceeded",
    "not_found",
    "error",
]


@dataclass
class XmlServiceResult:
    ok: bool
    status: RemoteStatus
    http_code: int | None = None
    data: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status": self.status,
            "http_code": self.http_code,
            "error": self.error,
            "data": self.data,
        }


class XmlServiceClient:
    """Thread-safe, strictly optional client for an external Bond XML Service."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        self._lock = threading.RLock()
        env_url = os.environ.get("XML_SERVICE_URL", "").strip()
        env_key = os.environ.get("XML_SERVICE_API_KEY", "").strip()
        raw_url = base_url if base_url is not None else env_url
        self._config_error: str | None = None
        try:
            self._base_url: str = validate_xml_service_url(raw_url)
        except ValueError as exc:
            # Never crash server startup on misconfigured env; degrade cleanly to unconfigured
            self._base_url = ""
            self._config_error = str(exc)
        self._api_key: str = (api_key if api_key is not None else env_key).strip()
        self._timeout = float(timeout)

    @property
    def base_url(self) -> str:
        with self._lock:
            return self._base_url

    @property
    def is_configured(self) -> bool:
        with self._lock:
            return bool(self._base_url)

    @property
    def has_api_key(self) -> bool:
        with self._lock:
            return bool(self._api_key)

    def configure_session(self, base_url: str, api_key: str = "") -> dict[str, Any]:
        """Configure remote XML service connection in process RAM for the current session only."""
        clean_url = validate_xml_service_url(base_url)
        with self._lock:
            self._base_url = clean_url
            self._api_key = (api_key or "").strip()
            self._config_error = None
        return self.status_snapshot()

    def clear_session(self) -> None:
        """Clear in-memory remote session credentials (never touches disk)."""
        with self._lock:
            self._base_url = ""
            self._api_key = ""
            self._config_error = None

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            snap: dict[str, Any] = {
                "enabled": bool(self._base_url),
                "base_url": self._base_url or None,
                "has_api_key": bool(self._api_key),
                "status": "configured" if self._base_url else "unconfigured",
            }
            if self._config_error:
                snap["config_error"] = self._config_error
            return snap

    def _headers(self) -> dict[str, str]:
        with self._lock:
            hdrs = {
                "Accept": "application/json",
                "User-Agent": "open-bond-terminal/0.2",
            }
            if self._api_key:
                hdrs["X-API-Key"] = self._api_key
                hdrs["Authorization"] = f"Bearer {self._api_key}"
            return hdrs

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> XmlServiceResult:
        with self._lock:
            base = self._base_url
            timeout = self._timeout
        if not base:
            return XmlServiceResult(
                ok=False,
                status="unconfigured",
                error="XML Service is not configured. Running in local-only mode.",
            )

        url = f"{base}{path}"
        try:
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                resp = client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=self._headers(),
                )
        except httpx.TimeoutException as exc:
            return XmlServiceResult(
                ok=False,
                status="unreachable",
                error=f"XML Service timed out: {exc}",
            )
        except (httpx.HTTPError, OSError) as exc:
            return XmlServiceResult(
                ok=False,
                status="unreachable",
                error=f"XML Service unreachable: {exc}",
            )

        code = resp.status_code
        payload: dict[str, Any] | None = None
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                payload = parsed
        except Exception:
            payload = None

        detail = (payload or {}).get("detail") if isinstance(payload, dict) else None
        err_msg = str(detail) if detail else f"HTTP {code}: {resp.reason_phrase}"

        if 200 <= code < 300:
            return XmlServiceResult(ok=True, status="ok", http_code=code, data=payload or {})
        if code == 401:
            return XmlServiceResult(ok=False, status="unauthorized", http_code=code, data=payload, error=err_msg)
        if code == 403:
            return XmlServiceResult(ok=False, status="forbidden", http_code=code, data=payload, error=err_msg)
        if code == 404:
            return XmlServiceResult(ok=False, status="not_found", http_code=code, data=payload, error=err_msg)
        if code == 429:
            return XmlServiceResult(ok=False, status="quota_exceeded", http_code=code, data=payload, error=err_msg)
        return XmlServiceResult(ok=False, status="error", http_code=code, data=payload, error=err_msg)

    def probe_health(self) -> XmlServiceResult:
        """Check connectivity & service health without raising."""
        return self._request("GET", "/v1/health")

    def search_catalog(self, query: str = "", limit: int = 50) -> XmlServiceResult:
        """Search available remote bonds (metadata only, no raw XML downloaded)."""
        params: dict[str, Any] = {"limit": limit}
        if query.strip():
            params["q"] = query.strip()
        return self._request("GET", "/v1/catalog", params=params)

    def fetch_bond_xml(self, isin: str) -> XmlServiceResult:
        """Fetch raw ORE XML for a single ISIN for ephemeral in-memory session parsing."""
        isin_u = isin.strip().upper()
        return self._request("GET", f"/v1/bonds/{isin_u}/xml")

    def request_missing_bond(self, isin: str, *, note: str | None = None) -> XmlServiceResult:
        """Submit an async request asking the external XML Service to onboard a missing ISIN."""
        body: dict[str, Any] = {"isin": isin.strip().upper()}
        if note:
            body["note"] = note.strip()
        return self._request("POST", "/v1/requests", json_body=body)

    def get_request_status(self, request_id: str) -> XmlServiceResult:
        """Check status of a previously submitted missing-ISIN request."""
        return self._request("GET", f"/v1/requests/{request_id.strip()}")

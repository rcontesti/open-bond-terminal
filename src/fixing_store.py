"""Local SQLite store & free official API fetchers for floating-rate benchmark fixings & forward curves.

Supported canonical ORE index names:
  - USD-SOFR        : NY Fed Markets Data API (daily)
  - EUR-EURIBOR-3M  : ECB / Bundesbank public REST API (daily)
  - EUR-EURIBOR-6M  : ECB / Bundesbank public REST API (daily)
  - EUR-ESTR        : ECB Data Portal REST API (daily)
  - USD-TBILL-13W   : U.S. Treasury Fiscal Data API (weekly 13-week T-Bill auction high discount rate)
  - GBP-SONIA       : Fallback / manual / API-supplied daily fixings

Also stores optional forward-curve points (e.g. derived from IBKR TWS CME SR3 SOFR futures
or Eurex/ICE EURIBOR futures) for curve-based Z-DM / forward-rate FRN pricing.
"""

from __future__ import annotations

import calendar
import csv
import io
import json
import sqlite3
import ssl
import threading
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_FIXINGS_DB = Path(__file__).resolve().parent.parent / "data" / "fixings.db"

# Fallback reference rates (decimal) used ONLY when neither live API nor cached SQLite
# fixings exist yet (e.g. fully offline / sandboxed test environments).
FALLBACK_INDEX_RATES: dict[str, float] = {
    "USD-SOFR": 0.0430,
    "EUR-EURIBOR-3M": 0.0250,
    "EUR-EURIBOR-6M": 0.0245,
    "EUR-ESTR": 0.0240,
    "USD-TBILL-13W": 0.0420,
    "GBP-SONIA": 0.0425,
    # Constant-Maturity Treasury (CMT) 1M–30Y Par Curve Benchmarks
    "USD-CMT-1M": 0.0435,
    "USD-CMT-3M": 0.0432,
    "USD-CMT-6M": 0.0425,
    "USD-CMT-1Y": 0.0410,
    "USD-CMT-2Y": 0.0390,
    "USD-CMT-3Y": 0.0395,
    "USD-CMT-5Y": 0.0410,
    "USD-CMT-7Y": 0.0425,
    "USD-CMT-10Y": 0.0440,
    "USD-CMT-20Y": 0.0470,
    "USD-CMT-30Y": 0.0475,
    # Legacy EUR CMS aliases (kept for CMT/CMS reset backward compatibility)
    "EUR-CMS-5Y": 0.0250,
    "EUR-CMS-10Y": 0.0270,
    # Euro Area AAA Sovereign Curve (ECB YC SV_C_YM: continuous spot SR_* & par PY_*)
    "EUR-AAA-SPOT-3M": 0.0255,
    "EUR-AAA-SPOT-6M": 0.0245,
    "EUR-AAA-SPOT-1Y": 0.0235,
    "EUR-AAA-SPOT-2Y": 0.0225,
    "EUR-AAA-SPOT-3Y": 0.0230,
    "EUR-AAA-SPOT-5Y": 0.0245,
    "EUR-AAA-SPOT-7Y": 0.0258,
    "EUR-AAA-SPOT-10Y": 0.0272,
    "EUR-AAA-SPOT-20Y": 0.0295,
    "EUR-AAA-SPOT-30Y": 0.0298,
    "EUR-AAA-PAR-1Y": 0.0238,
    "EUR-AAA-PAR-2Y": 0.0228,
    "EUR-AAA-PAR-3Y": 0.0233,
    "EUR-AAA-PAR-5Y": 0.0248,
    "EUR-AAA-PAR-7Y": 0.0261,
    "EUR-AAA-PAR-10Y": 0.0275,
    "EUR-AAA-PAR-20Y": 0.0296,
    "EUR-AAA-PAR-30Y": 0.0298,
}

USD_PAR_PILLARS: tuple[tuple[str, float, str], ...] = (
    ("1M", 1.0 / 12.0, "USD-CMT-1M"),
    ("3M", 3.0 / 12.0, "USD-CMT-3M"),
    ("6M", 6.0 / 12.0, "USD-CMT-6M"),
    ("1Y", 1.0, "USD-CMT-1Y"),
    ("2Y", 2.0, "USD-CMT-2Y"),
    ("3Y", 3.0, "USD-CMT-3Y"),
    ("5Y", 5.0, "USD-CMT-5Y"),
    ("7Y", 7.0, "USD-CMT-7Y"),
    ("10Y", 10.0, "USD-CMT-10Y"),
    ("20Y", 20.0, "USD-CMT-20Y"),
    ("30Y", 30.0, "USD-CMT-30Y"),
)

USD_OTR_PILLARS: tuple[tuple[str, float, str], ...] = (
    ("2Y", 2.0, "USD-CMT-2Y"),
    ("3Y", 3.0, "USD-CMT-3Y"),
    ("5Y", 5.0, "USD-CMT-5Y"),
    ("7Y", 7.0, "USD-CMT-7Y"),
    ("10Y", 10.0, "USD-CMT-10Y"),
    ("20Y", 20.0, "USD-CMT-20Y"),
    ("30Y", 30.0, "USD-CMT-30Y"),
)

EUR_SPOT_PILLARS: tuple[tuple[str, float, str], ...] = (
    ("3M", 3.0 / 12.0, "EUR-AAA-SPOT-3M"),
    ("6M", 6.0 / 12.0, "EUR-AAA-SPOT-6M"),
    ("1Y", 1.0, "EUR-AAA-SPOT-1Y"),
    ("2Y", 2.0, "EUR-AAA-SPOT-2Y"),
    ("3Y", 3.0, "EUR-AAA-SPOT-3Y"),
    ("5Y", 5.0, "EUR-AAA-SPOT-5Y"),
    ("7Y", 7.0, "EUR-AAA-SPOT-7Y"),
    ("10Y", 10.0, "EUR-AAA-SPOT-10Y"),
    ("20Y", 20.0, "EUR-AAA-SPOT-20Y"),
    ("30Y", 30.0, "EUR-AAA-SPOT-30Y"),
)

EUR_PAR_PILLARS: tuple[tuple[str, float, str], ...] = (
    ("1Y", 1.0, "EUR-AAA-PAR-1Y"),
    ("2Y", 2.0, "EUR-AAA-PAR-2Y"),
    ("3Y", 3.0, "EUR-AAA-PAR-3Y"),
    ("5Y", 5.0, "EUR-AAA-PAR-5Y"),
    ("7Y", 7.0, "EUR-AAA-PAR-7Y"),
    ("10Y", 10.0, "EUR-AAA-PAR-10Y"),
    ("20Y", 20.0, "EUR-AAA-PAR-20Y"),
    ("30Y", 30.0, "EUR-AAA-PAR-30Y"),
)

EUR_OTR_PILLARS: tuple[tuple[str, float, str], ...] = (
    ("2Y", 2.0, "EUR-AAA-PAR-2Y"),
    ("3Y", 3.0, "EUR-AAA-PAR-3Y"),
    ("5Y", 5.0, "EUR-AAA-PAR-5Y"),
    ("7Y", 7.0, "EUR-AAA-PAR-7Y"),
    ("10Y", 10.0, "EUR-AAA-PAR-10Y"),
    ("20Y", 20.0, "EUR-AAA-PAR-20Y"),
    ("30Y", 30.0, "EUR-AAA-PAR-30Y"),
)

SUPPORTED_INDICES: tuple[str, ...] = tuple(FALLBACK_INDEX_RATES.keys())

# Fallback monthly CPI index levels used ONLY when neither live API nor cached
# SQLite cpi_fixings exist yet (e.g. offline / sandboxed test environments).
# Values sourced from BLS CPI-U NSA (1982-1984=100) and Eurostat prc_hicp_minr (2025=100).
FALLBACK_CPI_SERIES: dict[str, dict[str, Any]] = {
    "USCPI": {
        "base_period": "1982-1984=100",
        "values": {
            "2025-11": 324.122,
            "2025-12": 324.054,
            "2026-01": 325.252,
            "2026-02": 326.785,
            "2026-03": 330.213,
            "2026-04": 333.020,
            "2026-05": 335.123,
            "2026-06": 333.952,
            "2026-07": 333.918,
            "2026-08": 334.980,
            "2026-09": 336.940,
            "2026-10": 337.511,
            "2026-11": 336.040,
        },
    },
    "EUHICPXT": {
        "base_period": "2025=100",
        "values": {
            "2026-04": 103.01,
            "2026-05": 103.09,
            "2026-06": 102.98,
            "2026-07": 103.21,
            "2026-08": 103.66,
            "2026-09": 104.30,
            "2026-10": 104.78,
            "2026-11": 104.09,
        },
    },
}

SUPPORTED_CPI_INDICES: tuple[str, ...] = tuple(FALLBACK_CPI_SERIES.keys())

# Baseline equity quotes & convertible valuation defaults used when live TWS equity ticks
# have not arrived yet (e.g. offline / mock / sandboxed environments).
FALLBACK_EQUITY_QUOTES: dict[str, dict[str, Any]] = {
    "BABA": {"exchange": "NYSE", "currency": "USD", "price": 112.00, "div_yield": 0.0110, "hist_vol": 0.42, "credit_spread_bps": 145.0},
    "COIN": {"exchange": "NASDAQ", "currency": "USD", "price": 265.00, "div_yield": 0.0000, "hist_vol": 0.68, "credit_spread_bps": 285.0},
    "MSTR": {"exchange": "NASDAQ", "currency": "USD", "price": 340.00, "div_yield": 0.0000, "hist_vol": 0.85, "credit_spread_bps": 450.0},
    "UBER": {"exchange": "NYSE", "currency": "USD", "price": 76.50, "div_yield": 0.0000, "hist_vol": 0.36, "credit_spread_bps": 120.0},
    "RIVN": {"exchange": "NASDAQ", "currency": "USD", "price": 14.50, "div_yield": 0.0000, "hist_vol": 0.62, "credit_spread_bps": 475.0},
}

# Fallback FX spot rates (local currency units per 1 USD, e.g. 5.6632 BRL/USD) used only
# when live BCB PTAX / ECB FX XML fixings have not been fetched yet.
FALLBACK_FX_RATES: dict[str, float] = {
    "USD-BRL": 5.6632,
    "USD-IDR": 16250.0,
    "USD-INR": 85.20,
    "USD-MXN": 20.15,
    "USD-ZAR": 18.25,
    "USD-EUR": 0.9550,
}

SUPPORTED_FX_PAIRS: tuple[str, ...] = tuple(FALLBACK_FX_RATES.keys())

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS benchmark_fixings (
    index_name   TEXT NOT NULL,
    fixing_date  TEXT NOT NULL,  -- ISO YYYY-MM-DD
    rate         REAL NOT NULL,  -- decimal (e.g. 0.0430 = 4.30%)
    source       TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (index_name, fixing_date)
);

CREATE INDEX IF NOT EXISTS idx_fixings_name_date
    ON benchmark_fixings (index_name, fixing_date DESC);

CREATE TABLE IF NOT EXISTS forward_curve_points (
    index_name   TEXT NOT NULL,
    pillar_date  TEXT NOT NULL,  -- ISO YYYY-MM-DD
    rate         REAL NOT NULL,  -- decimal implied forward rate (e.g. (100 - futures_px) / 100)
    contract_sym TEXT,           -- e.g. 'SR3H7'
    source       TEXT NOT NULL,  -- 'ibkr_tws_futures' | 'manual'
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (index_name, pillar_date)
);

CREATE TABLE IF NOT EXISTS cpi_fixings (
    index_name   TEXT NOT NULL,  -- 'USCPI', 'EUHICPXT'
    ref_month    TEXT NOT NULL,  -- 'YYYY-MM'
    value        REAL NOT NULL,  -- raw index level (e.g. 336.040 or 104.09)
    base_period  TEXT NOT NULL,  -- '1982-1984=100' or '2025=100'
    source       TEXT NOT NULL,  -- 'bls_api', 'eurostat_api', 'manual'
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (index_name, ref_month)
);

CREATE INDEX IF NOT EXISTS idx_cpi_name_month
    ON cpi_fixings (index_name, ref_month DESC);

CREATE TABLE IF NOT EXISTS equity_quotes (
    symbol            TEXT PRIMARY KEY,
    exchange          TEXT NOT NULL DEFAULT 'SMART',
    currency          TEXT NOT NULL DEFAULT 'USD',
    price             REAL NOT NULL,
    div_yield         REAL NOT NULL DEFAULT 0.0,
    hist_vol          REAL NOT NULL DEFAULT 0.45,
    credit_spread_bps REAL NOT NULL DEFAULT 250.0,
    source            TEXT NOT NULL DEFAULT 'manual',
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fx_fixings (
    pair         TEXT NOT NULL,  -- e.g. 'USD-BRL', 'USD-IDR', 'USD-INR' (local units per 1 settle ccy)
    fixing_date  TEXT NOT NULL,  -- ISO YYYY-MM-DD
    rate         REAL NOT NULL,
    source       TEXT NOT NULL,  -- 'bcb_ptax', 'ecb_fx_xml', 'manual'
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (pair, fixing_date)
);

CREATE INDEX IF NOT EXISTS idx_fx_pair_date
    ON fx_fixings (pair, fixing_date DESC);

CREATE TABLE IF NOT EXISTS pool_factors (
    isin         TEXT NOT NULL,
    as_of_date   TEXT NOT NULL,  -- ISO YYYY-MM-DD (remittance / factor date)
    factor       REAL NOT NULL,  -- remaining pool factor in (0, 1]
    cpr_pct      REAL,           -- optional realized/assumed CPR (%)
    psa_speed    REAL,           -- optional PSA speed (e.g. 150 = 150% PSA)
    wac_pct      REAL,           -- optional weighted average coupon (%)
    wam_months   INTEGER,        -- optional weighted average maturity (months)
    source       TEXT NOT NULL DEFAULT 'manual',
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (isin, as_of_date)
);

CREATE INDEX IF NOT EXISTS idx_pool_isin_date
    ON pool_factors (isin, as_of_date DESC);
"""


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _http_get_text(url: str, timeout: float = 12.0) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "fixed-income-api-service/0.2 (+local-analytics)",
            "Accept": "application/json, text/csv, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        return resp.read().decode("utf-8", errors="replace")


class FixingStore:
    """Thread-safe SQLite store for benchmark rate fixings and optional forward curves."""

    def __init__(self, db_path: str | Path = DEFAULT_FIXINGS_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Read / Write Fixings
    # ------------------------------------------------------------------
    def upsert_fixings(
        self,
        index_name: str,
        fixings: dict[str | date, float],
        source: str = "manual",
    ) -> int:
        idx = index_name.strip().upper()
        now = _now_utc_iso()
        rows = []
        for d, r in fixings.items():
            d_iso = d.isoformat() if isinstance(d, date) else str(d)[:10]
            rows.append((idx, d_iso, float(r), source, now))
        if not rows:
            return 0
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO benchmark_fixings (index_name, fixing_date, rate, source, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(index_name, fixing_date) DO UPDATE SET
                    rate = excluded.rate,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
            self._conn.commit()
        return len(rows)

    def get_latest(self, index_name: str, as_of: date | str | None = None) -> dict[str, Any]:
        """Return latest fixing on or before as_of, falling back to built-in baseline if empty."""
        idx = index_name.strip().upper()
        as_of_iso = (
            as_of.isoformat()
            if isinstance(as_of, date)
            else (str(as_of)[:10] if as_of else date.today().isoformat())
        )
        with self._lock:
            row = self._conn.execute(
                """
                SELECT fixing_date, rate, source, updated_at
                FROM benchmark_fixings
                WHERE index_name = ? AND fixing_date <= ?
                ORDER BY fixing_date DESC
                LIMIT 1
                """,
                (idx, as_of_iso),
            ).fetchone()
            if row is None:
                # Try any latest fixing even if after as_of
                row = self._conn.execute(
                    """
                    SELECT fixing_date, rate, source, updated_at
                    FROM benchmark_fixings
                    WHERE index_name = ?
                    ORDER BY fixing_date DESC
                    LIMIT 1
                    """,
                    (idx,),
                ).fetchone()

        if row is not None:
            return {
                "index_name": idx,
                "fixing_date": row["fixing_date"],
                "rate": float(row["rate"]),
                "rate_pct": round(float(row["rate"]) * 100.0, 5),
                "source": row["source"],
                "updated_at": row["updated_at"],
            }

        fallback = FALLBACK_INDEX_RATES.get(idx, 0.0400)
        return {
            "index_name": idx,
            "fixing_date": as_of_iso,
            "rate": fallback,
            "rate_pct": round(fallback * 100.0, 5),
            "source": "fallback_default",
            "updated_at": None,
        }

    def get_fixings(
        self,
        index_name: str,
        start_date: date | str | None = None,
        end_date: date | str | None = None,
    ) -> dict[date, float]:
        idx = index_name.strip().upper()
        clauses = ["index_name = ?"]
        params: list[Any] = [idx]
        if start_date is not None:
            clauses.append("fixing_date >= ?")
            params.append(start_date.isoformat() if isinstance(start_date, date) else str(start_date)[:10])
        if end_date is not None:
            clauses.append("fixing_date <= ?")
            params.append(end_date.isoformat() if isinstance(end_date, date) else str(end_date)[:10])

        sql = f"SELECT fixing_date, rate FROM benchmark_fixings WHERE {' AND '.join(clauses)} ORDER BY fixing_date ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        out: dict[date, float] = {}
        for r in rows:
            y, m, d = map(int, r["fixing_date"].split("-"))
            out[date(y, m, d)] = float(r["rate"])
        return out

    def summary(self) -> dict[str, Any]:
        """Return latest fixing, count, and forward-curve status for every known index."""
        out: dict[str, Any] = {}
        with self._lock:
            counts = {
                r["index_name"]: int(r["cnt"])
                for r in self._conn.execute(
                    "SELECT index_name, COUNT(*) AS cnt FROM benchmark_fixings GROUP BY index_name"
                ).fetchall()
            }
            fwd_counts = {
                r["index_name"]: int(r["cnt"])
                for r in self._conn.execute(
                    "SELECT index_name, COUNT(*) AS cnt FROM forward_curve_points GROUP BY index_name"
                ).fetchall()
            }
        all_names = sorted(set(SUPPORTED_INDICES) | set(counts.keys()) | set(fwd_counts.keys()))
        for idx in all_names:
            latest = self.get_latest(idx)
            latest["fixing_count"] = counts.get(idx, 0)
            latest["forward_points"] = fwd_counts.get(idx, 0)
            out[idx] = latest
        for cpi_idx in SUPPORTED_CPI_INDICES:
            latest_cpi = self.get_latest_cpi(cpi_idx)
            out[cpi_idx] = latest_cpi
        return out

    # ------------------------------------------------------------------
    # Underlying Equity Quotes (for Convertible Bonds: IBKR TWS / Manual)
    # ------------------------------------------------------------------
    def upsert_equity_quote(
        self,
        symbol: str,
        price: float,
        exchange: str | None = None,
        currency: str | None = None,
        div_yield: float | None = None,
        hist_vol: float | None = None,
        credit_spread_bps: float | None = None,
        source: str = "manual",
    ) -> dict[str, Any]:
        sym = symbol.strip().upper()
        fb = FALLBACK_EQUITY_QUOTES.get(sym, {})
        existing = self.get_equity_quote(sym)
        exch = (exchange or existing.get("exchange") or fb.get("exchange") or "SMART").strip().upper()
        ccy = (currency or existing.get("currency") or fb.get("currency") or "USD").strip().upper()
        dy = float(div_yield if div_yield is not None else existing.get("div_yield", fb.get("div_yield", 0.0)))
        vol = float(hist_vol if hist_vol is not None else existing.get("hist_vol", fb.get("hist_vol", 0.45)))
        cs = float(
            credit_spread_bps
            if credit_spread_bps is not None
            else existing.get("credit_spread_bps", fb.get("credit_spread_bps", 250.0))
        )
        now = _now_utc_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO equity_quotes (symbol, exchange, currency, price, div_yield, hist_vol, credit_spread_bps, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    exchange = excluded.exchange,
                    currency = excluded.currency,
                    price = excluded.price,
                    div_yield = excluded.div_yield,
                    hist_vol = excluded.hist_vol,
                    credit_spread_bps = excluded.credit_spread_bps,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (sym, exch, ccy, float(price), dy, vol, cs, source, now),
            )
            self._conn.commit()
        return self.get_equity_quote(sym)

    def get_equity_quote(self, symbol: str) -> dict[str, Any]:
        sym = symbol.strip().upper()
        with self._lock:
            row = self._conn.execute(
                "SELECT symbol, exchange, currency, price, div_yield, hist_vol, credit_spread_bps, source, updated_at FROM equity_quotes WHERE symbol = ?",
                (sym,),
            ).fetchone()
        if row is not None:
            return {
                "symbol": row["symbol"],
                "exchange": row["exchange"],
                "currency": row["currency"],
                "price": float(row["price"]),
                "div_yield": float(row["div_yield"]),
                "hist_vol": float(row["hist_vol"]),
                "credit_spread_bps": float(row["credit_spread_bps"]),
                "source": row["source"],
                "updated_at": row["updated_at"],
            }
        fb = FALLBACK_EQUITY_QUOTES.get(sym)
        if fb is not None:
            return {
                "symbol": sym,
                "exchange": fb["exchange"],
                "currency": fb["currency"],
                "price": float(fb["price"]),
                "div_yield": float(fb["div_yield"]),
                "hist_vol": float(fb["hist_vol"]),
                "credit_spread_bps": float(fb["credit_spread_bps"]),
                "source": "fallback_default",
                "updated_at": None,
            }
        return {
            "symbol": sym,
            "exchange": "SMART",
            "currency": "USD",
            "price": 100.0,
            "div_yield": 0.0,
            "hist_vol": 0.45,
            "credit_spread_bps": 250.0,
            "source": "fallback_default",
            "updated_at": None,
        }

    def list_equity_quotes(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            rows = self._conn.execute("SELECT symbol FROM equity_quotes ORDER BY symbol ASC").fetchall()
        syms = sorted(set(FALLBACK_EQUITY_QUOTES.keys()) | {r["symbol"] for r in rows})
        for sym in syms:
            out[sym] = self.get_equity_quote(sym)
        return out

    # ------------------------------------------------------------------
    # Official FX Fixings (BCB PTAX, ECB Daily FX Reference XML)
    # ------------------------------------------------------------------
    def upsert_fx_fixings(
        self,
        pair: str,
        fixings: dict[str | date, float],
        source: str = "manual",
    ) -> int:
        p = pair.strip().upper()
        now = _now_utc_iso()
        rows = []
        for d, r in fixings.items():
            d_iso = d.isoformat() if isinstance(d, date) else str(d)[:10]
            if float(r) > 0:
                rows.append((p, d_iso, float(r), source, now))
        if not rows:
            return 0
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO fx_fixings (pair, fixing_date, rate, source, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(pair, fixing_date) DO UPDATE SET
                    rate = excluded.rate,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
            self._conn.commit()
        return len(rows)

    def get_latest_fx(self, pair: str, as_of: date | str | None = None) -> dict[str, Any]:
        p = pair.strip().upper()
        as_of_iso = (
            as_of.isoformat()
            if isinstance(as_of, date)
            else (str(as_of)[:10] if as_of else date.today().isoformat())
        )
        with self._lock:
            row = self._conn.execute(
                """
                SELECT fixing_date, rate, source, updated_at
                FROM fx_fixings
                WHERE pair = ? AND fixing_date <= ?
                ORDER BY fixing_date DESC LIMIT 1
                """,
                (p, as_of_iso),
            ).fetchone()
            if row is None:
                row = self._conn.execute(
                    "SELECT fixing_date, rate, source, updated_at FROM fx_fixings WHERE pair = ? ORDER BY fixing_date DESC LIMIT 1",
                    (p,),
                ).fetchone()
        if row is not None:
            return {
                "pair": p,
                "fixing_date": row["fixing_date"],
                "rate": float(row["rate"]),
                "source": row["source"],
                "updated_at": row["updated_at"],
            }
        fb = FALLBACK_FX_RATES.get(p, 1.0)
        return {
            "pair": p,
            "fixing_date": as_of_iso,
            "rate": fb,
            "source": "fallback_default",
            "updated_at": None,
        }

    def list_fx_fixings(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT pair FROM fx_fixings ORDER BY pair ASC").fetchall()
        pairs = sorted(set(SUPPORTED_FX_PAIRS) | {r["pair"] for r in rows})
        return {p: self.get_latest_fx(p) for p in pairs}

    # ------------------------------------------------------------------
    # Dynamic Pool Factors & Prepayment Speeds (Pass-Through ABS / MBS)
    # ------------------------------------------------------------------
    def upsert_pool_factor(
        self,
        isin: str,
        factor: float,
        as_of_date: date | str | None = None,
        cpr_pct: float | None = None,
        psa_speed: float | None = None,
        wac_pct: float | None = None,
        wam_months: int | None = None,
        source: str = "manual",
    ) -> dict[str, Any]:
        u = isin.strip().upper()
        d_iso = (
            as_of_date.isoformat()
            if isinstance(as_of_date, date)
            else (str(as_of_date)[:10] if as_of_date else date.today().isoformat())
        )
        now = _now_utc_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO pool_factors (isin, as_of_date, factor, cpr_pct, psa_speed, wac_pct, wam_months, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(isin, as_of_date) DO UPDATE SET
                    factor = excluded.factor,
                    cpr_pct = COALESCE(excluded.cpr_pct, pool_factors.cpr_pct),
                    psa_speed = COALESCE(excluded.psa_speed, pool_factors.psa_speed),
                    wac_pct = COALESCE(excluded.wac_pct, pool_factors.wac_pct),
                    wam_months = COALESCE(excluded.wam_months, pool_factors.wam_months),
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (u, d_iso, float(factor), cpr_pct, psa_speed, wac_pct, wam_months, source, now),
            )
            self._conn.commit()
        return self.get_latest_pool_factor(u) or {}

    def get_latest_pool_factor(self, isin: str, as_of: date | str | None = None) -> dict[str, Any] | None:
        u = isin.strip().upper()
        as_of_iso = (
            as_of.isoformat()
            if isinstance(as_of, date)
            else (str(as_of)[:10] if as_of else date.today().isoformat())
        )
        with self._lock:
            row = self._conn.execute(
                """
                SELECT isin, as_of_date, factor, cpr_pct, psa_speed, wac_pct, wam_months, source, updated_at
                FROM pool_factors
                WHERE isin = ? AND as_of_date <= ?
                ORDER BY as_of_date DESC LIMIT 1
                """,
                (u, as_of_iso),
            ).fetchone()
            if row is None:
                row = self._conn.execute(
                    """
                    SELECT isin, as_of_date, factor, cpr_pct, psa_speed, wac_pct, wam_months, source, updated_at
                    FROM pool_factors
                    WHERE isin = ?
                    ORDER BY as_of_date DESC LIMIT 1
                    """,
                    (u,),
                ).fetchone()
        if row is None:
            return None
        return {
            "isin": row["isin"],
            "as_of_date": row["as_of_date"],
            "factor": float(row["factor"]),
            "cpr_pct": float(row["cpr_pct"]) if row["cpr_pct"] is not None else None,
            "psa_speed": float(row["psa_speed"]) if row["psa_speed"] is not None else None,
            "wac_pct": float(row["wac_pct"]) if row["wac_pct"] is not None else None,
            "wam_months": int(row["wam_months"]) if row["wam_months"] is not None else None,
            "source": row["source"],
            "updated_at": row["updated_at"],
        }

    def list_pool_factors(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT isin FROM pool_factors ORDER BY isin ASC").fetchall()
        return {r["isin"]: self.get_latest_pool_factor(r["isin"]) or {} for r in rows}

    def fetch_bcb_ptax(self, lookback_days: int = 30) -> int:
        """Fetch official Banco Central do Brasil PTAX USD/BRL daily closing fixings (zero auth)."""
        end_d = date.today()
        start_d = end_d - timedelta(days=max(7, int(lookback_days)))
        url = (
            "https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/"
            "CotacaoDolarPeriodo(dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)"
            f"?@dataInicial=%27{start_d.strftime('%m-%d-%Y')}%27"
            f"&@dataFinalCotacao=%27{end_d.strftime('%m-%d-%Y')}%27"
            "&$orderby=dataHoraCotacao%20desc&$format=json"
        )
        payload = json.loads(_http_get_text(url, timeout=10.0))
        fixings: dict[str, float] = {}
        for item in payload.get("value") or []:
            ts = str(item.get("dataHoraCotacao") or "")
            bid = item.get("cotacaoCompra")
            ask = item.get("cotacaoVenda")
            if len(ts) >= 10 and bid is not None and ask is not None:
                d_iso = ts[:10]
                if d_iso not in fixings:
                    fixings[d_iso] = round((float(bid) + float(ask)) / 2.0, 5)
        return self.upsert_fx_fixings("USD-BRL", fixings, source="bcb_ptax")

    def fetch_ecb_fx_daily(self) -> dict[str, int]:
        """Fetch official ECB daily FX reference XML and derive USD/<CCY> cross fixings."""
        import xml.etree.ElementTree as ET

        url = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
        text = _http_get_text(url, timeout=10.0)
        root = ET.fromstring(text)
        ref_date = date.today().isoformat()
        eur_rates: dict[str, float] = {}
        for elem in root.iter():
            if elem.tag.endswith("Cube"):
                if "time" in elem.attrib:
                    ref_date = elem.attrib["time"][:10]
                elif "currency" in elem.attrib and "rate" in elem.attrib:
                    try:
                        eur_rates[elem.attrib["currency"].upper()] = float(elem.attrib["rate"])
                    except ValueError:
                        pass
        eur_usd = eur_rates.get("USD")
        if not eur_usd or eur_usd <= 0:
            return {}
        counts: dict[str, int] = {}
        # Store USD-EUR directly
        counts["USD-EUR"] = self.upsert_fx_fixings("USD-EUR", {ref_date: round(1.0 / eur_usd, 6)}, source="ecb_fx_xml")
        for ccy in ("BRL", "IDR", "INR", "MXN", "ZAR"):
            r_eur = eur_rates.get(ccy)
            if r_eur and r_eur > 0:
                usd_ccy = r_eur / eur_usd
                counts[f"USD-{ccy}"] = self.upsert_fx_fixings(
                    f"USD-{ccy}", {ref_date: round(usd_ccy, 5)}, source="ecb_fx_xml"
                )
        return counts

    # ------------------------------------------------------------------
    # Monthly CPI Index Fixings & Canadian-Model Daily Reference CPI
    # ------------------------------------------------------------------
    def upsert_cpi_fixings(
        self,
        index_name: str,
        monthly_values: dict[str, float],
        base_period: str = "",
        source: str = "manual",
    ) -> int:
        idx = index_name.strip().upper()
        bp = base_period or FALLBACK_CPI_SERIES.get(idx, {}).get("base_period", "")
        now = _now_utc_iso()
        rows = []
        for ym, val in monthly_values.items():
            ym_clean = str(ym).strip()[:7]
            if len(ym_clean) == 7 and ym_clean[4] == "-":
                rows.append((idx, ym_clean, float(val), bp, source, now))
        if not rows:
            return 0
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO cpi_fixings (index_name, ref_month, value, base_period, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(index_name, ref_month) DO UPDATE SET
                    value = excluded.value,
                    base_period = excluded.base_period,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
            self._conn.commit()
        return len(rows)

    def get_cpi_series(self, index_name: str) -> tuple[dict[str, float], str]:
        """Return (ref_month -> index_level, source). Falls back to built-in baseline if empty."""
        idx = index_name.strip().upper()
        with self._lock:
            rows = self._conn.execute(
                "SELECT ref_month, value, source FROM cpi_fixings WHERE index_name = ? ORDER BY ref_month ASC",
                (idx,),
            ).fetchall()
        if rows:
            return ({r["ref_month"]: float(r["value"]) for r in rows}, str(rows[-1]["source"]))
        fb = FALLBACK_CPI_SERIES.get(idx)
        if fb:
            return (dict(fb["values"]), "fallback_default")
        return ({}, "missing")

    def get_latest_cpi(self, index_name: str) -> dict[str, Any]:
        idx = index_name.strip().upper()
        series, source = self.get_cpi_series(idx)
        bp = FALLBACK_CPI_SERIES.get(idx, {}).get("base_period", "")
        if not series:
            return {
                "index_name": idx,
                "kind": "cpi",
                "ref_month": None,
                "value": None,
                "base_period": bp,
                "source": source,
                "fixing_count": 0,
            }
        latest_m = max(series.keys())
        return {
            "index_name": idx,
            "kind": "cpi",
            "ref_month": latest_m,
            "value": round(series[latest_m], 5),
            "base_period": bp,
            "source": source,
            "fixing_count": len(series),
        }

    def compute_ref_cpi(
        self,
        index_name: str,
        target_date: date,
        lag_months: int = 3,
        interpolation: str = "Linear",
    ) -> dict[str, Any]:
        """Compute daily Reference CPI using 31 CFR § 356 App. B / Canadian-Model 3M-lag linear interpolation.

        For date (y, m, d) with N_m days in month m:
            RefCPI(d) = CPI(m - lag) + ((d - 1) / N_m) * (CPI(m - lag + 1) - CPI(m - lag))
        """
        idx = index_name.strip().upper()
        series, source = self.get_cpi_series(idx)
        if not series:
            raise ValueError(f"No CPI series available for index '{idx}'.")

        def _shift_ym(y: int, m: int, delta: int) -> str:
            total = y * 12 + (m - 1) + delta
            return f"{total // 12:04d}-{(total % 12) + 1:02d}"

        ym_lag = _shift_ym(target_date.year, target_date.month, -int(lag_months))
        ym_next = _shift_ym(target_date.year, target_date.month, -int(lag_months) + 1)

        sorted_months = sorted(series.keys())
        clamped = False

        def _lookup(ym: str) -> tuple[float, str]:
            nonlocal clamped
            if ym in series:
                return series[ym], ym
            clamped = True
            # Use nearest available month (latest if ym is in future, earliest if before series start)
            if ym > sorted_months[-1]:
                return series[sorted_months[-1]], sorted_months[-1]
            prior = [k for k in sorted_months if k <= ym]
            chosen = prior[-1] if prior else sorted_months[0]
            return series[chosen], chosen

        v_lag, used_lag = _lookup(ym_lag)
        v_next, used_next = _lookup(ym_next)

        interp_norm = (interpolation or "Linear").strip().lower()
        if interp_norm == "flat":
            ref_val = v_lag
        else:
            dim = calendar.monthrange(target_date.year, target_date.month)[1]
            ref_val = v_lag + ((target_date.day - 1) / float(dim)) * (v_next - v_lag)

        return {
            "index_name": idx,
            "target_date": target_date.isoformat(),
            "ref_cpi": round(ref_val, 5),
            "month_lag3": used_lag,
            "cpi_lag3": round(v_lag, 5),
            "month_lag2": used_next,
            "cpi_lag2": round(v_next, 5),
            "lag_months": int(lag_months),
            "interpolation": "Flat" if interp_norm == "flat" else "Linear",
            "clamped": clamped,
            "source": source,
        }

    def interpolate_nominal_yield(
        self,
        currency: str,
        years_to_maturity: float,
        as_of: date | str | None = None,
        live_overrides: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """Linearly interpolate a matched-maturity/WAL nominal sovereign par yield (decimal)
        from stored USD CMT (1M–30Y) or EUR AAA (1Y–30Y) par curve pillars."""
        ccy = (currency or "USD").strip().upper()
        curve = self.get_sovereign_par_curve(ccy, as_of=as_of, live_overrides=live_overrides)
        pts = curve.get("pillars") or []
        if not pts:
            return {"rate": None, "rate_pct": None, "source": "unsupported_ccy", "pillars_used": [], "curve_date": None}

        t = max(0.0, float(years_to_maturity))
        c_date = curve.get("curve_date")
        if t <= pts[0]["years"]:
            p0 = pts[0]
            return {
                "rate": p0["rate"],
                "rate_pct": round(p0["rate"] * 100.0, 5),
                "source": p0["source"],
                "pillars_used": [p0["index_name"]],
                "curve_date": c_date,
            }
        if t >= pts[-1]["years"]:
            pn = pts[-1]
            return {
                "rate": pn["rate"],
                "rate_pct": round(pn["rate"] * 100.0, 5),
                "source": pn["source"],
                "pillars_used": [pn["index_name"]],
                "curve_date": c_date,
            }

        for i in range(len(pts) - 1):
            p0 = pts[i]
            p1 = pts[i + 1]
            t0, r0 = p0["years"], p0["rate"]
            t1, r1 = p1["years"], p1["rate"]
            if t0 <= t <= t1:
                w = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
                r = r0 + w * (r1 - r0)
                s0, s1 = p0["source"], p1["source"]
                return {
                    "rate": r,
                    "rate_pct": round(r * 100.0, 5),
                    "source": s0 if s0 == s1 else f"{s0}/{s1}",
                    "pillars_used": [p0["index_name"], p1["index_name"]],
                    "curve_date": c_date,
                }
        return {"rate": None, "rate_pct": None, "source": "unavailable", "pillars_used": [], "curve_date": c_date}

    interpolate_par_yield = interpolate_nominal_yield

    def set_live_otr_override(self, index_name: str, rate_decimal: float | None) -> None:
        """Set or clear an in-memory live intraday OTR Treasury yield override (e.g. from TWS)."""
        if not hasattr(self, "_live_otr_overrides"):
            self._live_otr_overrides: dict[str, float] = {}
        key = index_name.strip().upper()
        with self._lock:
            if rate_decimal is None:
                self._live_otr_overrides.pop(key, None)
            else:
                self._live_otr_overrides[key] = float(rate_decimal)

    def get_live_otr_overrides(self) -> dict[str, float]:
        if not hasattr(self, "_live_otr_overrides"):
            self._live_otr_overrides = {}
        with self._lock:
            return dict(self._live_otr_overrides)

    def get_sovereign_par_curve(
        self,
        currency: str,
        as_of: date | str | None = None,
        live_overrides: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """Return sovereign par yield curve pillars (USD CMT 1M–30Y or EUR AAA 1Y–30Y) & slopes."""
        ccy = (currency or "USD").strip().upper()
        if ccy == "USD":
            spec = USD_PAR_PILLARS
        elif ccy == "EUR":
            spec = EUR_PAR_PILLARS
        else:
            return {"currency": ccy, "curve_date": None, "source": "unsupported_ccy", "pillars": [], "slopes": {}}

        ov = live_overrides if live_overrides is not None else (self.get_live_otr_overrides() if as_of is None else {})
        pillars: list[dict[str, Any]] = []
        dates_seen: list[str] = []
        sources_seen: set[str] = set()
        for tenor, yrs, idx_name in spec:
            if idx_name in ov and ov[idx_name] is not None:
                r = float(ov[idx_name])
                src = "tws_live_otr"
                fdate = date.today().isoformat()
            else:
                info = self.get_latest(idx_name, as_of=as_of)
                r = float(info["rate"])
                src = str(info["source"])
                fdate = str(info["fixing_date"])
            dates_seen.append(fdate)
            sources_seen.add(src)
            pillars.append(
                {
                    "tenor": tenor,
                    "years": round(yrs, 6),
                    "index_name": idx_name,
                    "rate": r,
                    "rate_pct": round(r * 100.0, 4),
                    "source": src,
                    "fixing_date": fdate,
                }
            )

        by_tenor = {p["tenor"]: p["rate"] for p in pillars}
        slopes: dict[str, float | None] = {
            "2s10s_bps": round((by_tenor["10Y"] - by_tenor["2Y"]) * 10000.0, 2) if ("10Y" in by_tenor and "2Y" in by_tenor) else None,
            "5s30s_bps": round((by_tenor["30Y"] - by_tenor["5Y"]) * 10000.0, 2) if ("30Y" in by_tenor and "5Y" in by_tenor) else None,
            "3m10y_bps": round((by_tenor["10Y"] - by_tenor["3M"]) * 10000.0, 2) if ("10Y" in by_tenor and "3M" in by_tenor) else None,
            "2s30s_bps": round((by_tenor["30Y"] - by_tenor["2Y"]) * 10000.0, 2) if ("30Y" in by_tenor and "2Y" in by_tenor) else None,
        }
        return {
            "currency": ccy,
            "curve_date": max(dates_seen) if dates_seen else None,
            "source": "/".join(sorted(sources_seen)),
            "pillars": pillars,
            "slopes": slopes,
        }

    def get_sovereign_spot_curve(
        self,
        currency: str,
        as_of: date | str | None = None,
    ) -> dict[str, Any]:
        """Return direct continuously compounded sovereign spot pillars (EUR ECB YC SV_C_YM)."""
        ccy = (currency or "EUR").strip().upper()
        if ccy != "EUR":
            return {"currency": ccy, "curve_date": None, "source": "derived_from_par", "pillars": []}
        pillars: list[dict[str, Any]] = []
        dates_seen: list[str] = []
        sources_seen: set[str] = set()
        for tenor, yrs, idx_name in EUR_SPOT_PILLARS:
            info = self.get_latest(idx_name, as_of=as_of)
            r = float(info["rate"])
            dates_seen.append(str(info["fixing_date"]))
            sources_seen.add(str(info["source"]))
            pillars.append(
                {
                    "tenor": tenor,
                    "years": round(yrs, 6),
                    "index_name": idx_name,
                    "rate": r,
                    "rate_pct": round(r * 100.0, 4),
                    "source": str(info["source"]),
                    "fixing_date": str(info["fixing_date"]),
                }
            )
        return {
            "currency": "EUR",
            "curve_date": max(dates_seen) if dates_seen else None,
            "source": "/".join(sorted(sources_seen)),
            "pillars": pillars,
        }

    def get_nearest_otr_benchmark(
        self,
        currency: str,
        wal_years: float,
        as_of: date | str | None = None,
        live_overrides: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """Return the single nearest On-the-Run benchmark pillar (2Y–30Y) for T-Spread."""
        ccy = (currency or "USD").strip().upper()
        if ccy == "USD":
            spec = USD_OTR_PILLARS
            prefix = "UST"
        elif ccy == "EUR":
            spec = EUR_OTR_PILLARS
            prefix = "EUR AAA"
        else:
            return {"label": None, "tenor": None, "years": None, "rate": None, "rate_pct": None, "source": "unsupported_ccy"}

        t = max(0.0, float(wal_years))
        best = min(spec, key=lambda item: abs(item[1] - t))
        tenor, yrs, idx_name = best
        ov = live_overrides if live_overrides is not None else (self.get_live_otr_overrides() if as_of is None else {})
        if idx_name in ov and ov[idx_name] is not None:
            r = float(ov[idx_name])
            src = "tws_live_otr"
            fdate = date.today().isoformat()
        else:
            info = self.get_latest(idx_name, as_of=as_of)
            r = float(info["rate"])
            src = str(info["source"])
            fdate = str(info["fixing_date"])
        return {
            "label": f"{prefix} {tenor}",
            "tenor": tenor,
            "years": yrs,
            "index_name": idx_name,
            "rate": r,
            "rate_pct": round(r * 100.0, 4),
            "source": src,
            "fixing_date": fdate,
        }

    # ------------------------------------------------------------------
    # Forward Curve Storage (IBKR TWS Futures or Manual Overrides)
    # ------------------------------------------------------------------
    def replace_forward_curve(
        self,
        index_name: str,
        points: list[dict[str, Any]],
        source: str = "ibkr_tws_futures",
    ) -> int:
        idx = index_name.strip().upper()
        now = _now_utc_iso()
        rows = [
            (
                idx,
                str(p["pillar_date"])[:10],
                float(p["rate"]),
                p.get("contract_sym"),
                source,
                now,
            )
            for p in points
        ]
        with self._lock:
            self._conn.execute("DELETE FROM forward_curve_points WHERE index_name = ?", (idx,))
            if rows:
                self._conn.executemany(
                    """
                    INSERT INTO forward_curve_points
                        (index_name, pillar_date, rate, contract_sym, source, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
            self._conn.commit()
        return len(rows)

    def get_forward_curve(self, index_name: str) -> list[dict[str, Any]]:
        idx = index_name.strip().upper()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT pillar_date, rate, contract_sym, source, updated_at
                FROM forward_curve_points
                WHERE index_name = ?
                ORDER BY pillar_date ASC
                """,
                (idx,),
            ).fetchall()
        return [
            {
                "pillar_date": r["pillar_date"],
                "rate": float(r["rate"]),
                "rate_pct": round(float(r["rate"]) * 100.0, 5),
                "contract_sym": r["contract_sym"],
                "source": r["source"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Free Official Central-Bank / Treasury API Fetchers
    # ------------------------------------------------------------------
    def fetch_nyfed_sofr(self, last_n: int = 260) -> int:
        url = f"https://markets.newyorkfed.org/api/rates/secured/sofr/last/{last_n}.json"
        payload = json.loads(_http_get_text(url))
        fixings: dict[str, float] = {}
        for item in payload.get("refRates", []):
            eff = item.get("effectiveDate")
            pct = item.get("percentRate")
            if eff and pct is not None:
                fixings[str(eff)[:10]] = float(pct) / 100.0
        return self.upsert_fixings("USD-SOFR", fixings, source="nyfed_api")

    def fetch_ecb_estr(self, last_n: int = 260) -> int:
        url = f"https://data-api.ecb.europa.eu/service/data/EST/B.EU000A2X2A25.WT?lastNObservations={last_n}&format=csvdata"
        text = _http_get_text(url)
        fixings: dict[str, float] = {}
        for row in csv.DictReader(io.StringIO(text)):
            d = row.get("TIME_PERIOD")
            v = row.get("OBS_VALUE")
            if d and v:
                try:
                    fixings[d[:10]] = float(v) / 100.0
                except ValueError:
                    pass
        return self.upsert_fixings("EUR-ESTR", fixings, source="ecb_api")

    def fetch_euribor(self, tenor: str = "3M") -> int:
        """Fetch EURIBOR 3M or 6M from Bundesbank daily CSV (primary) or ECB Data Portal (fallback)."""
        tenor_u = tenor.upper()
        index_name = f"EUR-EURIBOR-{tenor_u}"
        bbk_code = "SU0316" if tenor_u == "3M" else "SU0319"
        ecb_key = "EURIBOR3MD_" if tenor_u == "3M" else "EURIBOR6MD_"
        fixings: dict[str, float] = {}

        # 1. Deutsche Bundesbank daily Euribor CSV (official daily series, no API key)
        try:
            bbk_url = f"https://api.statistiken.bundesbank.de/rest/download/BBK01/{bbk_code}?format=csv&lang=en"
            text = _http_get_text(bbk_url)
            for line in text.splitlines():
                parts = [p.strip().strip('"') for p in line.split(";")]
                if len(parts) < 2:
                    parts = [p.strip().strip('"') for p in line.split(",")]
                if len(parts) >= 2 and len(parts[0]) == 10 and parts[0][4] == "-" and parts[0][7] == "-":
                    try:
                        val = float(parts[1].replace(",", "."))
                        fixings[parts[0]] = val / 100.0
                    except ValueError:
                        continue
            # Keep last 365 observations
            if len(fixings) > 365:
                latest_keys = sorted(fixings.keys())[-365:]
                fixings = {k: fixings[k] for k in latest_keys}
            if fixings:
                return self.upsert_fixings(index_name, fixings, source="bundesbank_api")
        except Exception:
            pass

        # 2. Fallback: ECB Data Portal
        try:
            ecb_url = f"https://data-api.ecb.europa.eu/service/data/FM/M.U2.EUR.RT.MM.{ecb_key}.HSTA?lastNObservations=36&format=csvdata"
            text = _http_get_text(ecb_url)
            for row in csv.DictReader(io.StringIO(text)):
                tp = (row.get("TIME_PERIOD") or "").strip()
                val = (row.get("OBS_VALUE") or "").strip()
                if not tp or not val:
                    continue
                try:
                    rate = float(val) / 100.0
                except ValueError:
                    continue
                d_iso = f"{tp}-01" if len(tp) == 7 else tp[:10]
                fixings[d_iso] = rate
            if fixings:
                return self.upsert_fixings(index_name, fixings, source="ecb_api")
        except Exception:
            pass
        return 0

    def fetch_ust_tbill_13w(self, limit: int = 52) -> int:
        """Fetch weekly 13-week US Treasury Bill auction high discount rates (UST FRN index)."""
        url = (
            "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/auctions_query"
            f"?filter=security_type:eq:Bill,security_term:eq:13-Week&sort=-issue_date&page[size]={limit}"
        )
        payload = json.loads(_http_get_text(url))
        fixings: dict[str, float] = {}
        for item in payload.get("data", []):
            d_raw = item.get("issue_date") or item.get("record_date")
            r_raw = item.get("high_discnt_rate")
            if d_raw and r_raw not in (None, "", "null"):
                try:
                    fixings[str(d_raw)[:10]] = float(r_raw) / 100.0
                except ValueError:
                    pass
        return self.upsert_fixings("USD-TBILL-13W", fixings, source="ust_fiscaldata_api")

    def fetch_ust_cmt(self, year: int | None = None, years_back: int = 1) -> dict[str, int]:
        """Fetch official U.S. Treasury Daily Par Yield Curve CSV (1M–30Y CMT) across rolling years."""
        col_map = {
            "1 Mo": "USD-CMT-1M",
            "3 Mo": "USD-CMT-3M",
            "6 Mo": "USD-CMT-6M",
            "1 Yr": "USD-CMT-1Y",
            "2 Yr": "USD-CMT-2Y",
            "3 Yr": "USD-CMT-3Y",
            "5 Yr": "USD-CMT-5Y",
            "7 Yr": "USD-CMT-7Y",
            "10 Yr": "USD-CMT-10Y",
            "20 Yr": "USD-CMT-20Y",
            "30 Yr": "USD-CMT-30Y",
        }
        target_year = year or date.today().year
        by_idx: dict[str, dict[str, float]] = {k: {} for k in col_map.values()}

        for yr in range(target_year, target_year - max(1, int(years_back)) - 1, -1):
            url = (
                f"https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
                f"daily-treasury-rates.csv/{yr}/all?type=daily_treasury_yield_curve"
                f"&field_tdr_date_value={yr}&page&_format=csv"
            )
            try:
                text = _http_get_text(url, timeout=8.0)
            except Exception:
                continue
            reader = csv.DictReader(io.StringIO(text))
            for row in reader:
                raw_d = (row.get("Date") or "").strip()
                if not raw_d:
                    continue
                try:
                    if "/" in raw_d:
                        mm, dd, yyyy = raw_d.split("/")
                        d_iso = f"{int(yyyy):04d}-{int(mm):02d}-{int(dd):02d}"
                    else:
                        d_iso = raw_d[:10]
                except Exception:
                    continue
                for col_name, idx_name in col_map.items():
                    v_raw = (row.get(col_name) or "").strip()
                    if v_raw:
                        try:
                            by_idx[idx_name][d_iso] = float(v_raw) / 100.0
                        except ValueError:
                            pass

        counts: dict[str, int] = {}
        for idx_name, fixings in by_idx.items():
            counts[idx_name] = self.upsert_fixings(idx_name, fixings, source="ust_par_yield_csv")
        return counts

    def fetch_ecb_yc_curve(self, last_n: int = 400) -> dict[str, int]:
        """Batch-fetch full Euro Area AAA Sovereign Yield Curve (SR_* continuous spot & PY_* par) from ECB YC API."""
        spot_tenors = [t for t, _, _ in EUR_SPOT_PILLARS]
        par_tenors = [t for t, _, _ in EUR_PAR_PILLARS]
        by_idx: dict[str, dict[str, float]] = {}

        def _fetch_group(prefix_code: str, tenors: list[str], store_prefix: str) -> None:
            key_expr = "+".join(f"{prefix_code}_{t}" for t in tenors)
            url = (
                f"https://data-api.ecb.europa.eu/service/data/YC/"
                f"B.U2.EUR.4F.G_N_A.SV_C_YM.{key_expr}?lastNObservations={int(last_n)}&format=csvdata"
            )
            text = _http_get_text(url, timeout=12.0)
            for row in csv.DictReader(io.StringIO(text)):
                series_type = (row.get("DATA_TYPE_FM") or "").strip().upper()
                if not series_type:
                    kcol = (row.get("KEY") or "").strip().upper()
                    series_type = kcol.rsplit(".", 1)[-1] if "." in kcol else ""
                d = (row.get("TIME_PERIOD") or "").strip()
                v = (row.get("OBS_VALUE") or "").strip()
                if not d or not v or not series_type.startswith(f"{prefix_code}_"):
                    continue
                tenor = series_type.split("_", 1)[1]
                if tenor not in tenors:
                    continue
                try:
                    rate = float(v) / 100.0
                except ValueError:
                    continue
                idx_name = f"{store_prefix}-{tenor}"
                by_idx.setdefault(idx_name, {})[d[:10]] = rate

        try:
            _fetch_group("SR", spot_tenors, "EUR-AAA-SPOT")
        except Exception:
            pass
        try:
            _fetch_group("PY", par_tenors, "EUR-AAA-PAR")
        except Exception:
            pass

        # Mirror 5Y/10Y into EUR-CMS-5Y/10Y for backward compatibility
        for t in ("5Y", "10Y"):
            src_map = by_idx.get(f"EUR-AAA-SPOT-{t}") or by_idx.get(f"EUR-AAA-PAR-{t}")
            if src_map:
                by_idx[f"EUR-CMS-{t}"] = dict(src_map)

        counts: dict[str, int] = {}
        for idx_name, fixings in by_idx.items():
            counts[idx_name] = self.upsert_fixings(idx_name, fixings, source="ecb_yc_api")
        return counts

    def refresh_sovereign_curves(self, currencies: list[str] | None = None) -> dict[str, Any]:
        """Refresh full USD (Treasury 1M–30Y) and EUR (ECB AAA 3M–30Y) daily sovereign curves."""
        targets = [c.strip().upper() for c in (currencies or ["USD", "EUR"])]
        out: dict[str, Any] = {}
        if "USD" in targets:
            try:
                cnts = self.fetch_ust_cmt()
                total = sum(cnts.values())
                out["USD"] = {"status": "ok" if total > 0 else "empty", "stored_rows": total, "pillars": cnts}
            except Exception as exc:
                out["USD"] = {"status": "offline_or_error", "error": str(exc), "stored_rows": 0}
        if "EUR" in targets:
            try:
                cnts = self.fetch_ecb_yc_curve()
                total = sum(cnts.values())
                out["EUR"] = {"status": "ok" if total > 0 else "empty", "stored_rows": total, "pillars": cnts}
            except Exception as exc:
                out["EUR"] = {"status": "offline_or_error", "error": str(exc), "stored_rows": 0}
        return out

    def fetch_ecb_yc_tenor(self, tenor: str = "5Y", last_n: int = 260) -> int:
        """Fetch Eurozone AAA par/spot yield benchmark (5Y or 10Y) from ECB Data Portal."""
        t_u = tenor.upper()
        idx_name = f"EUR-CMS-{t_u}"
        url = (
            f"https://data-api.ecb.europa.eu/service/data/YC/"
            f"B.U2.EUR.4F.G_N_A.SV_C_YM.SR_{t_u}?lastNObservations={last_n}&format=csvdata"
        )
        text = _http_get_text(url, timeout=6.0)
        fixings: dict[str, float] = {}
        for row in csv.DictReader(io.StringIO(text)):
            d = (row.get("TIME_PERIOD") or "").strip()
            v = (row.get("OBS_VALUE") or "").strip()
            if d and v:
                try:
                    fixings[d[:10]] = float(v) / 100.0
                except ValueError:
                    pass
        return self.upsert_fixings(idx_name, fixings, source="ecb_yc_api")

    def fetch_bls_cpi_u(self) -> int:
        """Fetch official U.S. BLS Non-Seasonally Adjusted CPI-U (CUUR0000SA0, 1982-1984=100)."""
        url = "https://api.bls.gov/publicAPI/v1/timeseries/data/CUUR0000SA0"
        payload = json.loads(_http_get_text(url, timeout=10.0))
        series_list = (payload.get("Results") or {}).get("series") or []
        if not series_list:
            return 0
        monthly: dict[str, float] = {}
        for row in series_list[0].get("data") or []:
            period = str(row.get("period") or "")
            year_s = str(row.get("year") or "")
            val_s = row.get("value")
            if period.startswith("M") and period != "M13" and len(year_s) == 4:
                try:
                    m_num = int(period[1:])
                    monthly[f"{int(year_s):04d}-{m_num:02d}"] = float(val_s)
                except (TypeError, ValueError):
                    continue
        return self.upsert_cpi_fixings("USCPI", monthly, base_period="1982-1984=100", source="bls_api")

    def fetch_eurostat_hicp_xt(self, last_n: int = 36) -> int:
        """Fetch official Eurostat Eurozone HICP ex-Tobacco (prc_hicp_minr, I25, 2025=100)."""
        url = (
            "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_minr"
            f"?format=JSON&geo=EA&coicop18=TOT_X_TBC&unit=I25&lastTimePeriod={int(last_n)}"
        )
        payload = json.loads(_http_get_text(url, timeout=12.0))
        times = ((payload.get("dimension") or {}).get("time") or {}).get("category", {}).get("index") or {}
        vals = payload.get("value") or {}
        monthly: dict[str, float] = {}
        for ym, idx_pos in times.items():
            raw = vals.get(str(idx_pos))
            if raw is not None:
                try:
                    monthly[str(ym)[:7]] = float(raw)
                except (TypeError, ValueError):
                    continue
        return self.upsert_cpi_fixings("EUHICPXT", monthly, base_period="2025=100", source="eurostat_api")

    def refresh_official_apis(self, indices: list[str] | None = None) -> dict[str, Any]:
        """Attempt live refresh from free central-bank / Treasury / BLS / Eurostat APIs; never raises."""
        targets = [
            i.upper()
            for i in (
                indices
                or [
                    "USD-SOFR",
                    "EUR-EURIBOR-3M",
                    "EUR-ESTR",
                    "USD-TBILL-13W",
                    "USD-CMT-1M",
                    "USD-CMT-3M",
                    "USD-CMT-6M",
                    "USD-CMT-1Y",
                    "USD-CMT-2Y",
                    "USD-CMT-3Y",
                    "USD-CMT-5Y",
                    "USD-CMT-7Y",
                    "USD-CMT-10Y",
                    "USD-CMT-20Y",
                    "USD-CMT-30Y",
                    "EUR-AAA-CURVE",
                    "USCPI",
                    "EUHICPXT",
                    "FX-USD-BRL",
                    "FX-ECB-DAILY",
                ]
            )
        ]
        report: dict[str, Any] = {}
        cmt_fetched: dict[str, int] | None = None
        eur_yc_fetched: dict[str, int] | None = None

        def _get_cmt(idx_name: str) -> int:
            nonlocal cmt_fetched
            if cmt_fetched is None:
                cmt_fetched = self.fetch_ust_cmt()
            return cmt_fetched.get(idx_name, 0)

        def _get_eur_yc() -> int:
            nonlocal eur_yc_fetched
            if eur_yc_fetched is None:
                eur_yc_fetched = self.fetch_ecb_yc_curve()
            return sum(eur_yc_fetched.values())

        fetchers = {
            "USD-SOFR": self.fetch_nyfed_sofr,
            "EUR-ESTR": self.fetch_ecb_estr,
            "EUR-EURIBOR-3M": lambda: self.fetch_euribor("3M"),
            "EUR-EURIBOR-6M": lambda: self.fetch_euribor("6M"),
            "USD-TBILL-13W": self.fetch_ust_tbill_13w,
            "USD-CMT-1M": lambda: _get_cmt("USD-CMT-1M"),
            "USD-CMT-3M": lambda: _get_cmt("USD-CMT-3M"),
            "USD-CMT-6M": lambda: _get_cmt("USD-CMT-6M"),
            "USD-CMT-1Y": lambda: _get_cmt("USD-CMT-1Y"),
            "USD-CMT-2Y": lambda: _get_cmt("USD-CMT-2Y"),
            "USD-CMT-3Y": lambda: _get_cmt("USD-CMT-3Y"),
            "USD-CMT-5Y": lambda: _get_cmt("USD-CMT-5Y"),
            "USD-CMT-7Y": lambda: _get_cmt("USD-CMT-7Y"),
            "USD-CMT-10Y": lambda: _get_cmt("USD-CMT-10Y"),
            "USD-CMT-20Y": lambda: _get_cmt("USD-CMT-20Y"),
            "USD-CMT-30Y": lambda: _get_cmt("USD-CMT-30Y"),
            "EUR-AAA-CURVE": _get_eur_yc,
            "EUR-CMS-5Y": lambda: self.fetch_ecb_yc_tenor("5Y"),
            "EUR-CMS-10Y": lambda: self.fetch_ecb_yc_tenor("10Y"),
            "USCPI": self.fetch_bls_cpi_u,
            "EUHICPXT": self.fetch_eurostat_hicp_xt,
            "FX-USD-BRL": self.fetch_bcb_ptax,
            "FX-ECB-DAILY": lambda: sum(self.fetch_ecb_fx_daily().values()),
        }
        for idx in targets:
            fn = fetchers.get(idx)
            if fn is None:
                report[idx] = {"status": "unsupported_fetcher", "stored": 0}
                continue
            is_cpi = idx in SUPPORTED_CPI_INDICES
            is_fx = idx.startswith("FX-") or idx == "EUR-AAA-CURVE"
            try:
                cnt = fn()
                if is_fx:
                    report[idx] = {"status": "ok" if cnt > 0 else "empty", "stored": cnt}
                elif is_cpi:
                    latest = self.get_latest_cpi(idx)
                    report[idx] = {
                        "status": "ok" if cnt > 0 else "empty",
                        "stored": cnt,
                        "latest_month": latest["ref_month"],
                        "latest_value": latest["value"],
                        "source": latest["source"],
                    }
                else:
                    latest = self.get_latest(idx)
                    report[idx] = {
                        "status": "ok" if cnt > 0 else "empty",
                        "stored": cnt,
                        "latest_date": latest["fixing_date"],
                        "latest_rate_pct": latest["rate_pct"],
                        "source": latest["source"],
                    }
            except Exception as exc:
                if is_cpi:
                    latest = self.get_latest_cpi(idx)
                    report[idx] = {
                        "status": "offline_or_error",
                        "error": str(exc),
                        "fallback_value": latest["value"],
                        "source": latest["source"],
                    }
                else:
                    latest = self.get_latest(idx)
                    report[idx] = {
                        "status": "offline_or_error",
                        "error": str(exc),
                        "fallback_rate_pct": latest["rate_pct"],
                        "source": latest["source"],
                    }
        return report


_DEFAULT_STORE: FixingStore | None = None


def get_default_fixing_store() -> FixingStore:
    global _DEFAULT_STORE
    if _DEFAULT_STORE is None:
        _DEFAULT_STORE = FixingStore(DEFAULT_FIXINGS_DB)
    return _DEFAULT_STORE

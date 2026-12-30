"""Local SQLite market cache, persistent conId catalog, EOD bars & fast bond screener.

Pure standard-library sqlite3 (WAL mode, thread-safe) storing:
  - conid_cache         : Persistent ISIN -> IBKR conId + negative cache (not_found TTL)
  - bond_static_daily   : Daily precomputed static metadata & QuantLib invariants (factor, accrued, WAL)
  - bond_eod_bars       : Daily OHLC + solved EOD YTM (Street & ICMA) + ModDur/DV01/Convexity
  - bond_latest_summary : Denormalized per-ISIN latest prev_close, prev_close_ytm, 52W High/Low
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS conid_cache (
    isin            TEXT PRIMARY KEY,
    ibkr_conid      INTEGER,
    ibkr_desc       TEXT,
    exchange        TEXT,
    status          TEXT NOT NULL DEFAULT 'resolved', -- 'resolved' | 'not_found'
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bond_static_daily (
    isin                TEXT PRIMARY KEY,
    as_of_date          TEXT NOT NULL,
    settle_date         TEXT NOT NULL,
    description         TEXT NOT NULL,
    issuer_id           TEXT NOT NULL,
    sub_type            TEXT,
    currency            TEXT NOT NULL,
    issue_date          TEXT NOT NULL,
    maturity_date       TEXT NOT NULL,
    day_counter         TEXT NOT NULL,
    settlement_days     INTEGER NOT NULL,
    current_coupon_pct  REAL,
    principal_factor    REAL NOT NULL,
    accrued_curr        REAL NOT NULL,
    accrued_orig        REAL NOT NULL,
    accrued_days        INTEGER NOT NULL,
    wal_years           REAL,
    validation_status   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bond_eod_bars (
    isin                TEXT NOT NULL,
    bar_date            TEXT NOT NULL,
    open                REAL,
    high                REAL,
    low                 REAL,
    close               REAL NOT NULL,
    what_to_show        TEXT,
    source              TEXT NOT NULL,
    settle_date         TEXT,
    close_ytm_street    REAL,
    close_ytm_icma      REAL,
    mod_dur             REAL,
    mac_dur             REAL,
    convexity           REAL,
    dv01                REAL,
    g_spread_bps        REAL,
    z_spread_bps        REAL,
    gov_bench_ytm       REAL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (isin, bar_date)
);

CREATE INDEX IF NOT EXISTS idx_eod_bars_isin_date ON bond_eod_bars (isin, bar_date DESC);

CREATE TABLE IF NOT EXISTS bond_latest_summary (
    isin                    TEXT PRIMARY KEY,
    last_bar_date           TEXT,
    prev_close              REAL,
    prev_close_ytm_street   REAL,
    prev_close_ytm_icma     REAL,
    mod_dur                 REAL,
    mac_dur                 REAL,
    convexity               REAL,
    dv01                    REAL,
    high_52w_px             REAL,
    low_52w_px              REAL,
    high_52w_ytm_icma       REAL,
    low_52w_ytm_icma        REAL,
    prev_close_g_spread     REAL,
    prev_close_z_spread     REAL,
    high_52w_g_spread       REAL,
    low_52w_g_spread        REAL,
    spread_zscore_1y        REAL,
    ytm_zscore_1y           REAL,
    spread_per_dur          REAL,
    carry_rolldown_12m      REAL,
    bar_count               INTEGER NOT NULL DEFAULT 0,
    source                  TEXT,
    updated_at              TEXT NOT NULL
);
"""

SORT_COLUMN_MAP: dict[str, str] = {
    "isin": "s.isin",
    "description": "s.description",
    "issuer_id": "s.issuer_id",
    "currency": "s.currency",
    "maturity_date": "s.maturity_date",
    "current_coupon_pct": "s.current_coupon_pct",
    "wal_years": "s.wal_years",
    "principal_factor": "s.principal_factor",
    "prev_close": "l.prev_close",
    "prev_close_ytm_street": "l.prev_close_ytm_street",
    "prev_close_ytm_icma": "l.prev_close_ytm_icma",
    "prev_close_g_spread": "l.prev_close_g_spread",
    "prev_close_z_spread": "l.prev_close_z_spread",
    "spread_zscore_1y": "l.spread_zscore_1y",
    "ytm_zscore_1y": "l.ytm_zscore_1y",
    "spread_per_dur": "l.spread_per_dur",
    "carry_rolldown_12m": "l.carry_rolldown_12m",
    "mod_dur": "l.mod_dur",
    "dv01": "l.dv01",
    "high_52w_px": "l.high_52w_px",
    "low_52w_px": "l.low_52w_px",
    "last_bar_date": "l.last_bar_date",
}


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class MarketCache:
    """Thread-safe SQLite store for bond static cache, conId mappings, EOD bars & screening."""

    def __init__(self, db_path: Path, mappings_yaml: Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            # Migrate existing bond_static_daily table if wal_years had NOT NULL (perpetuals have NULL WAL).
            # bond_static_daily is purely a regenerated daily XML cache; EOD bars & conIds are untouched.
            cols = self._conn.execute("PRAGMA table_info(bond_static_daily)").fetchall()
            for col in cols:
                if col["name"] == "wal_years" and col["notnull"] == 1:
                    self._conn.execute("DROP TABLE bond_static_daily")
                    self._conn.executescript(SCHEMA_SQL)
                    break
            # Idempotent Phase 6.1 migrations for credit spread columns
            for tbl, new_cols in (
                ("bond_eod_bars", ("g_spread_bps", "z_spread_bps", "gov_bench_ytm")),
                (
                    "bond_latest_summary",
                    (
                        "prev_close_g_spread",
                        "prev_close_z_spread",
                        "high_52w_g_spread",
                        "low_52w_g_spread",
                        "spread_zscore_1y",
                        "ytm_zscore_1y",
                        "spread_per_dur",
                        "carry_rolldown_12m",
                    ),
                ),
            ):
                existing_names = {r["name"] for r in self._conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
                for cname in new_cols:
                    if cname not in existing_names:
                        self._conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {cname} REAL")
            self._conn.commit()
        if mappings_yaml is not None:
            self.seed_conids_from_yaml(mappings_yaml)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Persistent conId Catalog (with 24h negative caching)
    # ------------------------------------------------------------------
    def seed_conids_from_yaml(self, yaml_path: Path) -> int:
        if not yaml_path.exists():
            return 0
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
        now = _now_utc_iso()
        inserted = 0
        with self._lock:
            for isin, info in (data.get("bonds") or {}).items():
                if isinstance(info, dict) and info.get("ibkr_conid"):
                    cur = self._conn.execute(
                        """
                        INSERT OR IGNORE INTO conid_cache (isin, ibkr_conid, ibkr_desc, exchange, status, updated_at)
                        VALUES (?, ?, ?, ?, 'resolved', ?)
                        """,
                        (
                            isin.strip().upper(),
                            int(info["ibkr_conid"]),
                            info.get("description"),
                            "SMART",
                            now,
                        ),
                    )
                    inserted += cur.rowcount
            self._conn.commit()
        return inserted

    def get_conid(self, isin: str, negative_ttl_hours: int = 24) -> tuple[str, int | None, str | None]:
        """Return (state, conid, desc) where state is 'resolved', 'not_found', or 'miss'."""
        isin_u = isin.strip().upper()
        with self._lock:
            row = self._conn.execute(
                "SELECT ibkr_conid, ibkr_desc, status, updated_at FROM conid_cache WHERE isin = ?",
                (isin_u,),
            ).fetchone()
        if row is None:
            return ("miss", None, None)
        if row["status"] == "resolved" and row["ibkr_conid"] is not None:
            return ("resolved", int(row["ibkr_conid"]), row["ibkr_desc"])
        if row["status"] == "not_found":
            try:
                ts = datetime.fromisoformat(row["updated_at"])
                if datetime.now(timezone.utc) - ts < timedelta(hours=negative_ttl_hours):
                    return ("not_found", None, None)
            except Exception:
                pass
        return ("miss", None, None)

    def set_conid(
        self,
        isin: str,
        conid: int | None,
        desc: str | None = None,
        exchange: str = "SMART",
        status: str = "resolved",
    ) -> None:
        isin_u = isin.strip().upper()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO conid_cache (isin, ibkr_conid, ibkr_desc, exchange, status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(isin) DO UPDATE SET
                    ibkr_conid = excluded.ibkr_conid,
                    ibkr_desc  = COALESCE(excluded.ibkr_desc, conid_cache.ibkr_desc),
                    exchange   = excluded.exchange,
                    status     = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (isin_u, conid, desc, exchange, status, _now_utc_iso()),
            )
            self._conn.commit()

    def conid_stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM conid_cache GROUP BY status"
            ).fetchall()
        out = {"resolved": 0, "not_found": 0}
        for r in rows:
            out[r["status"]] = int(r["cnt"])
        return out

    # ------------------------------------------------------------------
    # Daily Static Bond Table
    # ------------------------------------------------------------------
    def replace_daily_static(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM bond_static_daily")
            self._conn.executemany(
                """
                INSERT INTO bond_static_daily (
                    isin, as_of_date, settle_date, description, issuer_id, sub_type,
                    currency, issue_date, maturity_date, day_counter, settlement_days,
                    current_coupon_pct, principal_factor, accrued_curr, accrued_orig,
                    accrued_days, wal_years, validation_status
                ) VALUES (
                    :isin, :as_of_date, :settle_date, :description, :issuer_id, :sub_type,
                    :currency, :issue_date, :maturity_date, :day_counter, :settlement_days,
                    :current_coupon_pct, :principal_factor, :accrued_curr, :accrued_orig,
                    :accrued_days, :wal_years, :validation_status
                )
                """,
                rows,
            )
            self._conn.commit()

    # ------------------------------------------------------------------
    # EOD Bars & Latest / 52-Week Summary
    # ------------------------------------------------------------------
    def upsert_eod_bars(self, isin: str, bars: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Upsert one or more daily OHLC+YTM bars for an ISIN and refresh its latest/52W summary."""
        if not bars:
            return self.get_latest_summary(isin)
        isin_u = isin.strip().upper()
        now = _now_utc_iso()
        payload = [
            {
                "isin": isin_u,
                "bar_date": str(b["bar_date"])[:10],
                "open": b.get("open"),
                "high": b.get("high"),
                "low": b.get("low"),
                "close": float(b["close"]),
                "what_to_show": b.get("what_to_show"),
                "source": b.get("source", "ibkr_tws"),
                "settle_date": b.get("settle_date"),
                "close_ytm_street": b.get("close_ytm_street"),
                "close_ytm_icma": b.get("close_ytm_icma"),
                "mod_dur": b.get("mod_dur"),
                "mac_dur": b.get("mac_dur"),
                "convexity": b.get("convexity"),
                "dv01": b.get("dv01"),
                "g_spread_bps": b.get("g_spread_bps"),
                "z_spread_bps": b.get("z_spread_bps"),
                "gov_bench_ytm": b.get("gov_bench_ytm"),
                "updated_at": now,
            }
            for b in bars
            if b.get("close") is not None
        ]
        if not payload:
            return self.get_latest_summary(isin_u)

        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO bond_eod_bars (
                    isin, bar_date, open, high, low, close, what_to_show, source,
                    settle_date, close_ytm_street, close_ytm_icma, mod_dur, mac_dur,
                    convexity, dv01, g_spread_bps, z_spread_bps, gov_bench_ytm, updated_at
                ) VALUES (
                    :isin, :bar_date, :open, :high, :low, :close, :what_to_show, :source,
                    :settle_date, :close_ytm_street, :close_ytm_icma, :mod_dur, :mac_dur,
                    :convexity, :dv01, :g_spread_bps, :z_spread_bps, :gov_bench_ytm, :updated_at
                )
                ON CONFLICT(isin, bar_date) DO UPDATE SET
                    open             = COALESCE(excluded.open, bond_eod_bars.open),
                    high             = COALESCE(excluded.high, bond_eod_bars.high),
                    low              = COALESCE(excluded.low, bond_eod_bars.low),
                    close            = excluded.close,
                    what_to_show     = COALESCE(excluded.what_to_show, bond_eod_bars.what_to_show),
                    source           = excluded.source,
                    settle_date      = COALESCE(excluded.settle_date, bond_eod_bars.settle_date),
                    close_ytm_street = COALESCE(excluded.close_ytm_street, bond_eod_bars.close_ytm_street),
                    close_ytm_icma   = COALESCE(excluded.close_ytm_icma, bond_eod_bars.close_ytm_icma),
                    mod_dur          = COALESCE(excluded.mod_dur, bond_eod_bars.mod_dur),
                    mac_dur          = COALESCE(excluded.mac_dur, bond_eod_bars.mac_dur),
                    convexity        = COALESCE(excluded.convexity, bond_eod_bars.convexity),
                    dv01             = COALESCE(excluded.dv01, bond_eod_bars.dv01),
                    g_spread_bps     = COALESCE(excluded.g_spread_bps, bond_eod_bars.g_spread_bps),
                    z_spread_bps     = COALESCE(excluded.z_spread_bps, bond_eod_bars.z_spread_bps),
                    gov_bench_ytm    = COALESCE(excluded.gov_bench_ytm, bond_eod_bars.gov_bench_ytm),
                    updated_at       = excluded.updated_at
                """,
                payload,
            )
            summary = self._recompute_latest_summary_locked(isin_u, now)
            self._conn.commit()
        return summary

    def _recompute_latest_summary_locked(self, isin_u: str, now: str) -> dict[str, Any] | None:
        latest = self._conn.execute(
            """
            SELECT bar_date, close, close_ytm_street, close_ytm_icma,
                   mod_dur, mac_dur, convexity, dv01,
                   g_spread_bps, z_spread_bps, source
            FROM bond_eod_bars
            WHERE isin = ?
            ORDER BY bar_date DESC
            LIMIT 1
            """,
            (isin_u,),
        ).fetchone()
        if latest is None:
            return None

        cutoff_52w = (date.today() - timedelta(days=366)).isoformat()
        agg = self._conn.execute(
            """
            SELECT
                MAX(COALESCE(high, close)) AS high_52w_px,
                MIN(COALESCE(low, close))  AS low_52w_px,
                MAX(close_ytm_icma)        AS high_52w_ytm_icma,
                MIN(close_ytm_icma)        AS low_52w_ytm_icma,
                MAX(g_spread_bps)          AS high_52w_g_spread,
                MIN(g_spread_bps)          AS low_52w_g_spread,
                COUNT(*)                   AS bar_count
            FROM bond_eod_bars
            WHERE isin = ? AND bar_date >= ?
            """,
            (isin_u, cutoff_52w),
        ).fetchone()

        # Compute 1Y sample Spread Z-Score (requires >= 20 observations & sigma > 0.1 bps)
        spread_zscore_1y: float | None = None
        if latest["g_spread_bps"] is not None:
            s_rows = self._conn.execute(
                """
                SELECT g_spread_bps FROM bond_eod_bars
                WHERE isin = ? AND bar_date >= ? AND g_spread_bps IS NOT NULL
                """,
                (isin_u, cutoff_52w),
            ).fetchall()
            vals = [float(r["g_spread_bps"]) for r in s_rows]
            if len(vals) >= 20:
                mean_s = sum(vals) / len(vals)
                var_s = sum((v - mean_s) ** 2 for v in vals) / (len(vals) - 1)
                std_s = var_s ** 0.5
                if std_s > 0.1:
                    spread_zscore_1y = round((float(latest["g_spread_bps"]) - mean_s) / std_s, 2)

        # Compute 1Y sample YTM Z-Score (requires >= 20 observations & sigma > 0.001% i.e. 0.1 bps)
        ytm_zscore_1y: float | None = None
        if latest["close_ytm_icma"] is not None:
            y_rows = self._conn.execute(
                """
                SELECT close_ytm_icma FROM bond_eod_bars
                WHERE isin = ? AND bar_date >= ? AND close_ytm_icma IS NOT NULL
                """,
                (isin_u, cutoff_52w),
            ).fetchall()
            y_vals = [float(r["close_ytm_icma"]) for r in y_rows]
            if len(y_vals) >= 20:
                mean_y = sum(y_vals) / len(y_vals)
                var_y = sum((v - mean_y) ** 2 for v in y_vals) / (len(y_vals) - 1)
                std_y = var_y ** 0.5
                if std_y > 0.001:
                    ytm_zscore_1y = round((float(latest["close_ytm_icma"]) - mean_y) / std_y, 2)

        # Spread per unit of Modified Duration (bps / yr) — Z-Spread primary, G-Spread fallback
        spread_per_dur: float | None = None
        ref_sprd = latest["z_spread_bps"] if latest["z_spread_bps"] is not None else latest["g_spread_bps"]
        if ref_sprd is not None and latest["mod_dur"] is not None and float(latest["mod_dur"]) > 0.1:
            spread_per_dur = round(float(ref_sprd) / float(latest["mod_dur"]), 2)

        # Preserve any already-computed 12M carry + roll-down signal unless explicitly updated
        prev_sig = self._conn.execute(
            "SELECT carry_rolldown_12m FROM bond_latest_summary WHERE isin = ?",
            (isin_u,),
        ).fetchone()
        carry_rolldown_12m = prev_sig["carry_rolldown_12m"] if prev_sig is not None else None

        row = {
            "isin": isin_u,
            "last_bar_date": latest["bar_date"],
            "prev_close": latest["close"],
            "prev_close_ytm_street": latest["close_ytm_street"],
            "prev_close_ytm_icma": latest["close_ytm_icma"],
            "mod_dur": latest["mod_dur"],
            "mac_dur": latest["mac_dur"],
            "convexity": latest["convexity"],
            "dv01": latest["dv01"],
            "high_52w_px": agg["high_52w_px"] if agg else latest["close"],
            "low_52w_px": agg["low_52w_px"] if agg else latest["close"],
            "high_52w_ytm_icma": agg["high_52w_ytm_icma"] if agg else latest["close_ytm_icma"],
            "low_52w_ytm_icma": agg["low_52w_ytm_icma"] if agg else latest["close_ytm_icma"],
            "prev_close_g_spread": latest["g_spread_bps"],
            "prev_close_z_spread": latest["z_spread_bps"],
            "high_52w_g_spread": agg["high_52w_g_spread"] if agg else latest["g_spread_bps"],
            "low_52w_g_spread": agg["low_52w_g_spread"] if agg else latest["g_spread_bps"],
            "spread_zscore_1y": spread_zscore_1y,
            "ytm_zscore_1y": ytm_zscore_1y,
            "spread_per_dur": spread_per_dur,
            "carry_rolldown_12m": carry_rolldown_12m,
            "bar_count": int(agg["bar_count"]) if agg else 1,
            "source": latest["source"],
            "updated_at": now,
        }
        self._conn.execute(
            """
            INSERT INTO bond_latest_summary (
                isin, last_bar_date, prev_close, prev_close_ytm_street, prev_close_ytm_icma,
                mod_dur, mac_dur, convexity, dv01,
                high_52w_px, low_52w_px, high_52w_ytm_icma, low_52w_ytm_icma,
                prev_close_g_spread, prev_close_z_spread, high_52w_g_spread, low_52w_g_spread,
                spread_zscore_1y, ytm_zscore_1y, spread_per_dur, carry_rolldown_12m,
                bar_count, source, updated_at
            ) VALUES (
                :isin, :last_bar_date, :prev_close, :prev_close_ytm_street, :prev_close_ytm_icma,
                :mod_dur, :mac_dur, :convexity, :dv01,
                :high_52w_px, :low_52w_px, :high_52w_ytm_icma, :low_52w_ytm_icma,
                :prev_close_g_spread, :prev_close_z_spread, :high_52w_g_spread, :low_52w_g_spread,
                :spread_zscore_1y, :ytm_zscore_1y, :spread_per_dur, :carry_rolldown_12m,
                :bar_count, :source, :updated_at
            )
            ON CONFLICT(isin) DO UPDATE SET
                last_bar_date         = excluded.last_bar_date,
                prev_close            = excluded.prev_close,
                prev_close_ytm_street = excluded.prev_close_ytm_street,
                prev_close_ytm_icma   = excluded.prev_close_ytm_icma,
                mod_dur               = excluded.mod_dur,
                mac_dur               = excluded.mac_dur,
                convexity             = excluded.convexity,
                dv01                  = excluded.dv01,
                high_52w_px           = excluded.high_52w_px,
                low_52w_px            = excluded.low_52w_px,
                high_52w_ytm_icma     = excluded.high_52w_ytm_icma,
                low_52w_ytm_icma      = excluded.low_52w_ytm_icma,
                prev_close_g_spread   = excluded.prev_close_g_spread,
                prev_close_z_spread   = excluded.prev_close_z_spread,
                high_52w_g_spread     = excluded.high_52w_g_spread,
                low_52w_g_spread      = excluded.low_52w_g_spread,
                spread_zscore_1y      = excluded.spread_zscore_1y,
                ytm_zscore_1y         = excluded.ytm_zscore_1y,
                spread_per_dur        = excluded.spread_per_dur,
                carry_rolldown_12m    = COALESCE(excluded.carry_rolldown_12m, bond_latest_summary.carry_rolldown_12m),
                bar_count             = excluded.bar_count,
                source                = excluded.source,
                updated_at            = excluded.updated_at
            """,
            row,
        )
        return row

    def get_latest_summary(self, isin: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM bond_latest_summary WHERE isin = ?",
                (isin.strip().upper(),),
            ).fetchone()
        return dict(row) if row is not None else None

    def get_all_latest_summaries(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM bond_latest_summary").fetchall()
        return {r["isin"]: dict(r) for r in rows}

    def get_history(self, isin: str, days: int = 365) -> list[dict[str, Any]]:
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT bar_date, open, high, low, close, what_to_show, source,
                       settle_date, close_ytm_street, close_ytm_icma,
                       mod_dur, mac_dur, convexity, dv01,
                       g_spread_bps, z_spread_bps, gov_bench_ytm
                FROM bond_eod_bars
                WHERE isin = ? AND bar_date >= ?
                ORDER BY bar_date ASC
                """,
                (isin.strip().upper(), cutoff),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_history_snapshot(
        self,
        isins: list[str],
        target_date: str,
        tolerance_days: int = 14,
    ) -> dict[str, dict[str, Any]]:
        """For each ISIN, return the closest cached daily bar to target_date within ±tolerance_days.

        Prefers the most recent bar on or before target_date; falls back to the earliest bar
        after target_date within tolerance_days if no earlier bar exists. Also returns each
        ISIN's cached date bounds (min_bar_date, max_bar_date, bar_count).
        """
        clean_isins = [s.strip().upper() for s in isins if s and s.strip()]
        if not clean_isins:
            return {}
        try:
            tgt = date.fromisoformat(str(target_date)[:10])
        except ValueError as exc:
            raise ValueError(f"Invalid target_date '{target_date}' (expected YYYY-MM-DD).") from exc

        tol = max(0, min(int(tolerance_days), 90))
        lo_iso = (tgt - timedelta(days=tol)).isoformat()
        hi_iso = (tgt + timedelta(days=tol)).isoformat()
        tgt_iso = tgt.isoformat()
        placeholders = ",".join("?" for _ in clean_isins)

        with self._lock:
            bounds_rows = self._conn.execute(
                f"""
                SELECT isin, MIN(bar_date) AS min_bar_date, MAX(bar_date) AS max_bar_date, COUNT(*) AS bar_count
                FROM bond_eod_bars
                WHERE isin IN ({placeholders})
                GROUP BY isin
                """,
                clean_isins,
            ).fetchall()
            cand_rows = self._conn.execute(
                f"""
                SELECT isin, bar_date, open, high, low, close, what_to_show, source,
                       settle_date, close_ytm_street, close_ytm_icma,
                       mod_dur, mac_dur, convexity, dv01,
                       g_spread_bps, z_spread_bps, gov_bench_ytm
                FROM bond_eod_bars
                WHERE isin IN ({placeholders}) AND bar_date >= ? AND bar_date <= ?
                ORDER BY isin ASC, bar_date ASC
                """,
                [*clean_isins, lo_iso, hi_iso],
            ).fetchall()

        bounds = {r["isin"]: dict(r) for r in bounds_rows}
        by_isin: dict[str, list[dict[str, Any]]] = {}
        for r in cand_rows:
            by_isin.setdefault(r["isin"], []).append(dict(r))

        out: dict[str, dict[str, Any]] = {}
        for isin_u in clean_isins:
            binfo = bounds.get(isin_u) or {"min_bar_date": None, "max_bar_date": None, "bar_count": 0}
            cands = by_isin.get(isin_u) or []
            chosen: dict[str, Any] | None = None
            before = [c for c in cands if c["bar_date"] <= tgt_iso]
            if before:
                chosen = before[-1]
            elif cands:
                chosen = cands[0]
            out[isin_u] = {
                "bar": chosen,
                "min_bar_date": binfo["min_bar_date"],
                "max_bar_date": binfo["max_bar_date"],
                "bar_count": int(binfo["bar_count"] or 0),
            }
        return out

    def eod_stats(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS priced_bonds,
                    SUM(CASE WHEN bar_count >= 20 THEN 1 ELSE 0 END) AS history_bonds,
                    MAX(last_bar_date) AS latest_bar_date
                FROM bond_latest_summary
                """
            ).fetchone()
            total_bars = self._conn.execute("SELECT COUNT(*) FROM bond_eod_bars").fetchone()[0]
        return {
            "priced_bonds": int(row["priced_bonds"] or 0),
            "history_bonds": int(row["history_bonds"] or 0),
            "latest_bar_date": row["latest_bar_date"],
            "total_eod_bars": int(total_bars or 0),
        }

    # ------------------------------------------------------------------
    # Sub-Millisecond Universe Screener
    # ------------------------------------------------------------------
    def list_bars_missing_spreads(self, isins: list[str] | None = None, force: bool = False) -> list[dict[str, Any]]:
        """Return cached EOD bars needing credit-spread calculation (0 IBKR requests)."""
        where = ["close IS NOT NULL"]
        params: list[Any] = []
        if not force:
            where.append("(g_spread_bps IS NULL OR z_spread_bps IS NULL)")
        if isins:
            clean = [i.strip().upper() for i in isins if i and i.strip()]
            if clean:
                where.append(f"isin IN ({','.join('?' for _ in clean)})")
                params.extend(clean)
        sql = f"""
            SELECT isin, bar_date, close, settle_date, close_ytm_street
            FROM bond_eod_bars
            WHERE {' AND '.join(where)}
            ORDER BY isin ASC, bar_date ASC
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def update_bar_spreads_bulk(self, updates: list[dict[str, Any]]) -> dict[str, int]:
        """Bulk-update g_spread_bps/z_spread_bps/gov_bench_ytm on cached bars and refresh summaries."""
        if not updates:
            return {"updated_bars": 0, "updated_isins": 0}
        now = _now_utc_iso()
        touched_isins: set[str] = set()
        payload = []
        for u in updates:
            isin_u = str(u["isin"]).strip().upper()
            touched_isins.add(isin_u)
            payload.append(
                {
                    "isin": isin_u,
                    "bar_date": str(u["bar_date"])[:10],
                    "g_spread_bps": u.get("g_spread_bps"),
                    "z_spread_bps": u.get("z_spread_bps"),
                    "gov_bench_ytm": u.get("gov_bench_ytm"),
                    "updated_at": now,
                }
            )
        with self._lock:
            self._conn.executemany(
                """
                UPDATE bond_eod_bars
                SET g_spread_bps  = :g_spread_bps,
                    z_spread_bps  = :z_spread_bps,
                    gov_bench_ytm = :gov_bench_ytm,
                    updated_at    = :updated_at
                WHERE isin = :isin AND bar_date = :bar_date
                """,
                payload,
            )
            for isin_u in sorted(touched_isins):
                self._recompute_latest_summary_locked(isin_u, now)
            self._conn.commit()
        return {"updated_bars": len(payload), "updated_isins": len(touched_isins)}

    def list_summaries_missing_signals(self, force: bool = False) -> list[dict[str, Any]]:
        """Return latest summaries needing Phase 6.5 signal computation (carry_rolldown_12m / ytm_zscore_1y / spread_per_dur)."""
        where = ["prev_close IS NOT NULL"]
        if not force:
            where.append("(carry_rolldown_12m IS NULL OR (bar_count >= 20 AND ytm_zscore_1y IS NULL) OR (prev_close_g_spread IS NOT NULL AND spread_per_dur IS NULL))")
        sql = f"""
            SELECT isin, last_bar_date, prev_close, prev_close_ytm_street, mod_dur,
                   prev_close_g_spread, prev_close_z_spread, bar_count
            FROM bond_latest_summary
            WHERE {' AND '.join(where)}
            ORDER BY isin ASC
        """
        with self._lock:
            rows = self._conn.execute(sql).fetchall()
        return [dict(r) for r in rows]

    def update_summary_signals_bulk(self, carry_by_isin: dict[str, float | None], recompute_isins: list[str] | None = None) -> int:
        """Persist 12M carry+rolldown signals and recompute ytm_zscore_1y / spread_per_dur summaries."""
        now = _now_utc_iso()
        touched = set(k.strip().upper() for k in carry_by_isin.keys())
        if recompute_isins:
            touched.update(i.strip().upper() for i in recompute_isins if i)
        if not touched:
            return 0
        with self._lock:
            for isin_u in sorted(touched):
                self._recompute_latest_summary_locked(isin_u, now)
                if isin_u in carry_by_isin:
                    self._conn.execute(
                        "UPDATE bond_latest_summary SET carry_rolldown_12m = ?, updated_at = ? WHERE isin = ?",
                        (carry_by_isin[isin_u], now, isin_u),
                    )
            self._conn.commit()
        return len(touched)

    def screen_bonds(
        self,
        *,
        min_ytm: float | None = None,
        max_ytm: float | None = None,
        ytm_basis: str = "icma",
        min_g_spread: float | None = None,
        max_g_spread: float | None = None,
        min_z_spread: float | None = None,
        max_z_spread: float | None = None,
        min_spread_zscore: float | None = None,
        max_spread_zscore: float | None = None,
        min_ytm_zscore: float | None = None,
        max_ytm_zscore: float | None = None,
        min_spread_per_dur: float | None = None,
        max_spread_per_dur: float | None = None,
        min_carry_rolldown: float | None = None,
        max_carry_rolldown: float | None = None,
        min_mod_dur: float | None = None,
        max_mod_dur: float | None = None,
        min_wal: float | None = None,
        max_wal: float | None = None,
        min_coupon: float | None = None,
        max_coupon: float | None = None,
        min_price: float | None = None,
        max_price: float | None = None,
        currencies: list[str] | None = None,
        sub_types: list[str] | None = None,
        query: str | None = None,
        active_only: bool = True,
        only_with_price: bool = False,
        sort_by: str = "prev_close_ytm_icma",
        sort_dir: str = "desc",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []

        if active_only:
            where.append("s.principal_factor > 0")
        if only_with_price or any(
            v is not None
            for v in (
                min_ytm, max_ytm, min_g_spread, max_g_spread, min_z_spread, max_z_spread,
                min_spread_zscore, max_spread_zscore, min_ytm_zscore, max_ytm_zscore,
                min_spread_per_dur, max_spread_per_dur, min_carry_rolldown, max_carry_rolldown,
                min_mod_dur, max_mod_dur, min_price, max_price,
            )
        ):
            where.append("l.prev_close IS NOT NULL")

        ytm_col = "l.prev_close_ytm_street" if ytm_basis == "street" else "l.prev_close_ytm_icma"
        if min_ytm is not None:
            where.append(f"{ytm_col} >= ?")
            params.append(min_ytm)
        if max_ytm is not None:
            where.append(f"{ytm_col} <= ?")
            params.append(max_ytm)
        if min_g_spread is not None:
            where.append("l.prev_close_g_spread >= ?")
            params.append(min_g_spread)
        if max_g_spread is not None:
            where.append("l.prev_close_g_spread <= ?")
            params.append(max_g_spread)
        if min_z_spread is not None:
            where.append("l.prev_close_z_spread >= ?")
            params.append(min_z_spread)
        if max_z_spread is not None:
            where.append("l.prev_close_z_spread <= ?")
            params.append(max_z_spread)
        if min_spread_zscore is not None:
            where.append("l.spread_zscore_1y >= ?")
            params.append(min_spread_zscore)
        if max_spread_zscore is not None:
            where.append("l.spread_zscore_1y <= ?")
            params.append(max_spread_zscore)
        if min_ytm_zscore is not None:
            where.append("l.ytm_zscore_1y >= ?")
            params.append(min_ytm_zscore)
        if max_ytm_zscore is not None:
            where.append("l.ytm_zscore_1y <= ?")
            params.append(max_ytm_zscore)
        if min_spread_per_dur is not None:
            where.append("l.spread_per_dur >= ?")
            params.append(min_spread_per_dur)
        if max_spread_per_dur is not None:
            where.append("l.spread_per_dur <= ?")
            params.append(max_spread_per_dur)
        if min_carry_rolldown is not None:
            where.append("l.carry_rolldown_12m >= ?")
            params.append(min_carry_rolldown)
        if max_carry_rolldown is not None:
            where.append("l.carry_rolldown_12m <= ?")
            params.append(max_carry_rolldown)
        if min_mod_dur is not None:
            where.append("l.mod_dur >= ?")
            params.append(min_mod_dur)
        if max_mod_dur is not None:
            where.append("l.mod_dur <= ?")
            params.append(max_mod_dur)
        if min_wal is not None:
            where.append("s.wal_years >= ?")
            params.append(min_wal)
        if max_wal is not None:
            where.append("s.wal_years <= ?")
            params.append(max_wal)
        if min_coupon is not None:
            where.append("s.current_coupon_pct >= ?")
            params.append(min_coupon)
        if max_coupon is not None:
            where.append("s.current_coupon_pct <= ?")
            params.append(max_coupon)
        if min_price is not None:
            where.append("l.prev_close >= ?")
            params.append(min_price)
        if max_price is not None:
            where.append("l.prev_close <= ?")
            params.append(max_price)
        if currencies:
            ccys = [c.strip().upper() for c in currencies if c.strip()]
            if ccys:
                where.append(f"s.currency IN ({','.join('?' for _ in ccys)})")
                params.extend(ccys)
        if sub_types:
            sts = [t.strip().upper() for t in sub_types if t.strip()]
            if sts:
                where.append(f"UPPER(COALESCE(s.sub_type, '')) IN ({','.join('?' for _ in sts)})")
                params.extend(sts)
        if query and query.strip():
            like = f"%{query.strip().upper()}%"
            where.append("(UPPER(s.isin) LIKE ? OR UPPER(s.description) LIKE ? OR UPPER(s.issuer_id) LIKE ?)")
            params.extend([like, like, like])

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        order_col = SORT_COLUMN_MAP.get(sort_by, "l.prev_close_ytm_icma")
        order_dir = "ASC" if sort_dir.lower() == "asc" else "DESC"
        safe_limit = max(1, min(int(limit), 2000))

        sql = f"""
            SELECT
                s.isin, s.description, s.issuer_id, s.sub_type, s.currency,
                s.issue_date, s.maturity_date, s.settle_date, s.day_counter,
                s.current_coupon_pct, s.principal_factor, s.accrued_curr,
                s.accrued_orig, s.accrued_days, s.wal_years,
                l.last_bar_date, l.prev_close, l.prev_close_ytm_street,
                l.prev_close_ytm_icma, l.mod_dur, l.mac_dur, l.convexity, l.dv01,
                l.high_52w_px, l.low_52w_px, l.high_52w_ytm_icma, l.low_52w_ytm_icma,
                l.prev_close_g_spread, l.prev_close_z_spread,
                l.high_52w_g_spread, l.low_52w_g_spread, l.spread_zscore_1y,
                l.ytm_zscore_1y, l.spread_per_dur, l.carry_rolldown_12m,
                l.bar_count, l.source AS price_source
            FROM bond_static_daily s
            LEFT JOIN bond_latest_summary l ON l.isin = s.isin
            {where_sql}
            ORDER BY ({order_col} IS NULL) ASC, {order_col} {order_dir}, s.isin ASC
            LIMIT ?
        """
        params.append(safe_limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def purge_eod_for_isins(self, isins: list[str]) -> int:
        """Delete EOD bars and latest summaries for pruned ISINs (e.g. matured auto-synced T-Bills)."""
        clean = sorted({i.strip().upper() for i in isins if i and i.strip()})
        if not clean:
            return 0
        placeholders = ",".join("?" for _ in clean)
        with self._lock:
            cur1 = self._conn.execute(f"DELETE FROM bond_eod_bars WHERE isin IN ({placeholders})", clean)
            self._conn.execute(f"DELETE FROM bond_latest_summary WHERE isin IN ({placeholders})", clean)
            self._conn.commit()
            return int(cur1.rowcount or 0)

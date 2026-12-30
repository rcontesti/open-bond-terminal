"""External Dealer EOD Price CSV Importer.

Parses external EOD bond quote CSV/TSV files (`isin, date, close[, open, high, low, source]`)
so illiquid dealer-run quotes can be solved through QuantLib and persisted in the local
SQLite EOD history store.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime
from typing import Any

ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")


def parse_flexible_date(raw: str) -> date:
    """Parse YYYY-MM-DD, DD/MM/YYYY, YYYY/MM/DD, DD-MM-YYYY, or YYYYMMDD dates cleanly."""
    s = raw.strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d", "%d-%m-%Y", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized date format '{raw}'. Use YYYY-MM-DD or DD/MM/YYYY.")


def parse_eod_csv(
    csv_text: str,
    default_isin: str | None = None,
    default_source: str = "dealer_csv",
) -> list[dict[str, Any]]:
    """Parse external EOD quote CSV/TSV (`isin, date, close[, open, high, low, source]`).

    Accepts flexible headers (`date`/`bar_date`, `close`/`price`/`mid`/`bid`/`clean`, `isin`)
    or headerless rows (3+ cols `isin, date, close`, or 2 cols `date, close` with `default_isin`).
    """
    lines = [ln.strip() for ln in csv_text.strip().splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        raise ValueError("CSV input is empty.")

    sample = lines[0]
    delim = "\t" if "\t" in sample else (";" if ";" in sample else ",")
    raw_rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    if not raw_rows:
        raise ValueError("No rows parsed from CSV.")

    first = [c.strip().lower() for c in raw_rows[0]]
    has_header = any(tok in first for tok in ("isin", "date", "bar_date", "close", "price", "mid", "bid"))

    parsed_rows: list[dict[str, Any]] = []
    if has_header:
        col_idx = {name: i for i, name in enumerate(first)}
        i_isin = col_idx.get("isin")
        i_date = col_idx.get("bar_date") if "bar_date" in col_idx else col_idx.get("date")
        i_close = next((col_idx[k] for k in ("close", "price", "mid", "bid", "clean") if k in col_idx), None)
        i_open = col_idx.get("open")
        i_high = col_idx.get("high")
        i_low = col_idx.get("low")
        i_src = col_idx.get("source")
        if i_date is None or i_close is None:
            raise ValueError("CSV header must include 'date' (or 'bar_date') and 'close' (or 'price'/'mid'/'bid').")
        data_rows = raw_rows[1:]
    else:
        if default_isin and len(raw_rows[0]) == 2:
            i_isin, i_date, i_close = None, 0, 1
            i_open = i_high = i_low = i_src = None
        else:
            i_isin, i_date, i_close = 0, 1, 2
            i_open = 3 if len(raw_rows[0]) > 3 else None
            i_high = 4 if len(raw_rows[0]) > 4 else None
            i_low = 5 if len(raw_rows[0]) > 5 else None
            i_src = None
        data_rows = raw_rows

    def _opt_float(parts: list[str], idx: int | None) -> float | None:
        if idx is None or idx >= len(parts) or not parts[idx].strip():
            return None
        return float(parts[idx].strip())

    for row_num, parts in enumerate(data_rows, start=2 if has_header else 1):
        parts = [p.strip() for p in parts]
        if not parts or all(not p for p in parts):
            continue
        isin_val = (
            parts[i_isin].upper()
            if (i_isin is not None and i_isin < len(parts) and parts[i_isin])
            else (default_isin or "").strip().upper()
        )
        if not ISIN_RE.match(isin_val):
            raise ValueError(f"Row {row_num}: invalid or missing 12-character ISIN '{isin_val}'.")
        if i_date is None or i_date >= len(parts):
            raise ValueError(f"Row {row_num}: missing date.")
        d_iso = parse_flexible_date(parts[i_date]).isoformat()
        if i_close is None or i_close >= len(parts) or not parts[i_close]:
            raise ValueError(f"Row {row_num}: missing close/price.")
        close_px = float(parts[i_close])
        if close_px <= 0:
            raise ValueError(f"Row {row_num}: price must be positive (got {close_px}).")
        src_val = parts[i_src] if (i_src is not None and i_src < len(parts) and parts[i_src]) else default_source
        parsed_rows.append(
            {
                "isin": isin_val,
                "bar_date": d_iso,
                "close": close_px,
                "open": _opt_float(parts, i_open),
                "high": _opt_float(parts, i_high),
                "low": _opt_float(parts, i_low),
                "source": src_val,
            }
        )

    if not parsed_rows:
        raise ValueError("No valid EOD quote rows found in CSV.")
    return parsed_rows

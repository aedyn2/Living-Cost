"""
Wages transformer — parses ONS dataset EWE (Average Weekly Earnings).

EWE is published as a multi-sheet Excel workbook (.xlsx). The sheet of
interest is "1. AWE Total Pay" (or similarly-named) which has the same
header structure as mm23: a metadata block at the top, then a CDID row,
then time-series data rows.

Strategy mirrors cpi.py:
  1. Open the workbook, find the right sheet.
  2. Read it without headers — pandas-as-grid mode.
  3. Locate the "CDID" row.
  4. Match SERIES_OF_INTEREST → column index.
  5. Iterate data rows, parse periods, emit one record per (date, series).

Notes on robustness:
  - ONS sometimes prefixes sheets with "1. ", sometimes drops the prefix.
    We do a fuzzy match (case-insensitive substring) instead of an exact
    sheet-name match.
  - openpyxl reads numeric cells as numbers and date cells as datetimes;
    EWE keeps periods as strings (e.g. "2024 JAN"), so we treat them as
    strings throughout.
"""

from __future__ import annotations

import io

import pandas as pd

from .base import TransformError, TransformResult, parse_ons_period, register

# CDIDs we surface. EWE has both nominal (current prices) and real
# (constant prices, deflated by CPI) series. Both are useful — the
# difference IS the inflation story.
SERIES_OF_INTEREST: dict[str, str] = {
    "KAB9": "AWE Total Pay (nominal, GB, sa)",
    "KAI7": "AWE Total Pay (real, GB, sa)",
    "K54V": "AWE Regular Pay (nominal, GB, sa)",
    "K54U": "AWE Regular Pay (real, GB, sa)",
}

# Sheet name fragments to try, in order of preference. First match wins.
SHEET_NAME_HINTS: tuple[str, ...] = (
    "awe total pay",
    "total pay",
    "1. awe",
    "data",
)


@register("wages")
def transform_wages(raw_bytes: bytes) -> TransformResult:
    try:
        workbook = pd.ExcelFile(io.BytesIO(raw_bytes), engine="openpyxl")
    except Exception as exc:
        raise TransformError(f"Failed to open EWE xlsx: {exc}") from exc

    sheet_name = _pick_sheet(workbook.sheet_names)
    if sheet_name is None:
        raise TransformError(
            f"Could not find a recognisable EWE data sheet. "
            f"Available sheets: {workbook.sheet_names}. "
            "ONS may have renamed the sheets — extend SHEET_NAME_HINTS."
        )

    # Read without header so we can locate the CDID row ourselves.
    df_raw = workbook.parse(sheet_name=sheet_name, header=None)
    rows = df_raw.values.tolist()

    cdid_row_idx = _find_row(rows, marker="CDID")
    if cdid_row_idx is None:
        raise TransformError(
            f"Sheet '{sheet_name}' has no CDID row — file format may have changed."
        )

    cdids = [_to_str(cell) for cell in rows[cdid_row_idx]]

    column_index_by_cdid: dict[str, int] = {}
    warnings: list[str] = []
    for cdid, friendly_name in SERIES_OF_INTEREST.items():
        try:
            col = cdids.index(cdid)
        except ValueError:
            warnings.append(f"Series '{cdid}' ({friendly_name}) not found in EWE — skipped.")
            continue
        column_index_by_cdid[cdid] = col

    if not column_index_by_cdid:
        raise TransformError(
            "None of the SERIES_OF_INTEREST CDIDs were found in EWE. "
            "Either the file is corrupt or ONS has restructured the workbook."
        )

    records: list[dict] = []
    for row in rows[cdid_row_idx + 1:]:
        if not row:
            continue
        period_raw = _to_str(row[0])
        if not period_raw:
            continue

        date, period_type = parse_ons_period(period_raw)
        if date is None or period_type != "monthly":
            continue

        for cdid, col_idx in column_index_by_cdid.items():
            if col_idx >= len(row):
                continue
            cell = row[col_idx]
            value = _to_float(cell)
            if value is None:
                continue
            records.append({
                "date": date.date(),
                "series_id": cdid,
                "series_name": SERIES_OF_INTEREST[cdid],
                "value": value,
                "period_type": period_type,
            })

    if not records:
        raise TransformError(
            "Parsed EWE successfully but found zero monthly data points."
        )

    df = pd.DataFrame.from_records(records)
    df = df.sort_values(["series_id", "date"]).reset_index(drop=True)

    return TransformResult(
        dataset_id="wages",
        dataframe=df,
        row_count=len(df),
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _pick_sheet(available: list[str]) -> str | None:
    """Pick the first sheet whose lowercased name contains any hint."""
    lowered = [(name, name.lower()) for name in available]
    for hint in SHEET_NAME_HINTS:
        for original, lower in lowered:
            if hint in lower:
                return original
    return None


def _find_row(rows: list[list], marker: str) -> int | None:
    """Find the first row whose first cell, stringified, equals `marker`."""
    for i, row in enumerate(rows):
        if not row:
            continue
        first = _to_str(row[0])
        if first == marker:
            return i
    return None


def _to_str(cell) -> str:
    """Stringify a pandas/openpyxl cell, treating NaN as empty."""
    if cell is None:
        return ""
    if isinstance(cell, float) and pd.isna(cell):
        return ""
    return str(cell).strip()


def _to_float(cell) -> float | None:
    """Best-effort numeric coercion. Returns None for blanks and footnote markers."""
    if cell is None:
        return None
    if isinstance(cell, int | float):
        if isinstance(cell, float) and pd.isna(cell):
            return None
        return float(cell)
    text = str(cell).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None

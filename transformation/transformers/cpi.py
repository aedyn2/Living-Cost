"""
CPI transformer — parses a combined mm23-style CSV assembled by the ingest Lambda.

ONS stopped providing mm23.csv as a bulk flat-file download in 2026. The ingest
Lambda now fetches each headline series individually from the ONS time series
generator endpoint and stitches them into a single multi-column CSV with the
same row structure as mm23. This transformer handles that format.

Real-world structure (each column is an ONS series):

    "Title","CPI INDEX 00: ALL ITEMS 2015=100","CPIH ALL ITEMS INDEX 2015=100",...
    "CDID","D7BT","L55O",...
    "PreUnit","","",...
    "Unit","Index, base year = 100","Index, base year = 100",...
    "Release date","22-04-2026","22-04-2026",...
    "Next release","20 May 2026","20 May 2026",...
    "Important notes","",...
    "1989","5.2","...",...
    "1989 JAN","5.0","...",...
    ...

Strategy:
  1. Parse the CSV as a list of rows (no header).
  2. Find the row whose first cell is "CDID" — its remaining cells are the
     ONS series IDs (stable identifiers that don't change between releases).
  3. Find the row whose first cell is "Title" — those are the human-readable
     names (which DO occasionally change, hence we trust CDIDs).
  4. From there, every row whose first cell is a recognisable ONS period label
     (e.g. "1989 JAN") is a data row.
  5. Filter to monthly rows only and to the SERIES_OF_INTEREST whitelist.
  6. Output tidy long-format: (date, series_id, series_name, value).
"""

from __future__ import annotations

import csv
import io

import pandas as pd

from .base import TransformError, TransformResult, parse_ons_period, register

# CDIDs (ONS stable series identifiers) we surface on the dashboard.
# CDIDs are documented on each dataset page on ons.gov.uk; they don't change.
SERIES_OF_INTEREST: dict[str, str] = {
    "D7BT": "CPI All Items Index (2015=100)",
    "L55O": "CPIH All Items Index (2015=100)",
    "CHAW": "RPI All Items Index (Jan 1987=100)",
    "D7G7": "CPI All Items 12-month rate",
    "L55P": "CPIH All Items 12-month rate",
    "CZBH": "RPI All Items 12-month rate",
}


@register("cpi")
def transform_cpi(raw_bytes: bytes) -> TransformResult:
    text = _decode(raw_bytes)
    rows = list(csv.reader(io.StringIO(text)))

    cdid_row_idx = _find_row(rows, marker="CDID")
    title_row_idx = _find_row(rows, marker="Title")

    if cdid_row_idx is None or title_row_idx is None:
        raise TransformError(
            "mm23 is missing CDID or Title header rows — file format may have changed."
        )

    cdids = rows[cdid_row_idx]
    titles = rows[title_row_idx]

    # Map each CDID we want → its column index in the data rows.
    # We accept the file's column order being unstable across releases.
    column_index_by_cdid: dict[str, int] = {}
    warnings: list[str] = []

    for cdid, friendly_name in SERIES_OF_INTEREST.items():
        try:
            col = cdids.index(cdid)
        except ValueError:
            warnings.append(f"Series '{cdid}' ({friendly_name}) not found in mm23 — skipped.")
            continue
        column_index_by_cdid[cdid] = col

    if not column_index_by_cdid:
        raise TransformError(
            "None of the SERIES_OF_INTEREST CDIDs were found in mm23. "
            "Either the file is corrupt or ONS has retired all of these series."
        )

    # Parse data rows (everything after the header block).
    records: list[dict] = []
    data_start = max(cdid_row_idx, title_row_idx) + 1

    for row in rows[data_start:]:
        if not row or not row[0]:
            continue

        date, period_type = parse_ons_period(row[0])
        if date is None or period_type != "monthly":
            continue  # skip annual + quarterly aggregates

        for cdid, col_idx in column_index_by_cdid.items():
            if col_idx >= len(row):
                continue
            raw_value = row[col_idx].strip()
            if not raw_value:
                continue  # ONS leaves cells blank for not-yet-published months

            try:
                value = float(raw_value)
            except ValueError:
                # Some cells contain footnote markers like "..". Skip silently —
                # logging every one would drown CloudWatch.
                continue

            records.append({
                "date": date.date(),
                "series_id": cdid,
                "series_name": SERIES_OF_INTEREST[cdid],
                "value": value,
                "period_type": period_type,
                # Title from the file as-is, useful for verifying our friendly_name
                # still matches what ONS publishes.
                "ons_title": titles[col_idx] if col_idx < len(titles) else "",
            })

    if not records:
        raise TransformError(
            "Parsed mm23 successfully but found zero monthly data points. "
            "The file may be a stub or contain only annual data."
        )

    df = pd.DataFrame.from_records(records)
    df = df.sort_values(["series_id", "date"]).reset_index(drop=True)

    return TransformResult(
        dataset_id="cpi",
        dataframe=df,
        row_count=len(df),
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _decode(raw: bytes) -> str:
    """The combined CSV is UTF-8 (sometimes with a BOM). Tolerate both."""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def _find_row(rows: list[list[str]], marker: str) -> int | None:
    """Return the index of the first row whose first cell equals `marker`."""
    for i, row in enumerate(rows):
        if row and row[0].strip() == marker:
            return i
    return None

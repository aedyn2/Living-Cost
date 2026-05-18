"""
Housing transformer — parses the UK House Price Index (HPI) XLSX.

As of 2026, the ONS HPI is published as a multi-sheet XLSX workbook scraped
from the landing page. The relevant sheets are:

    Sheet '1'  — Index values,          countries and regions
    Sheet '2'  — Average price (£),     countries and regions
    Sheet '3'  — Annual % change,       countries and regions
    Sheet '7'  — Monthly % change (SA), countries and regions

All data sheets share the same wide layout:
    Row 1: Title (ignored)
    Row 2: Description (ignored)
    Row 3: Column headers — "Time period", "United Kingdom", "England", ...
            (ONS appends note markers like "[note 3]" which we strip)
    Row 4+: Data rows — "Jan 2011", 59.1, 57.6, ...

Strategy:
  1. Read the four metric sheets, skipping the two header rows.
  2. Strip note markers from column names.
  3. Filter to nation/region-level columns (drop local-authority detail).
  4. Melt each sheet from wide to long format.
  5. Merge all four metrics on (time_period, region_name).
  6. Parse dates from "Jan 2011" format; drop quarterly rows (Northern Ireland).
  7. Output tidy: (date, region_name, average_price, index,
     monthly_change_pct, annual_change_pct).
"""

from __future__ import annotations

import io
import re
from functools import reduce

import pandas as pd

from .base import TransformError, TransformResult, register

# Sheets that carry the metrics we surface on the dashboard.
# Keys are sheet names in the XLSX; values are the output column names.
SHEET_METRICS: dict[str, str] = {
    "1": "index",
    "2": "average_price",
    "3": "annual_change_pct",
    "7": "monthly_change_pct",
}

# Nation- and region-level names we keep (after stripping note markers).
# Local-authority rows are excluded — too granular for the dashboard.
REGIONS_OF_INTEREST: set[str] = {
    "United Kingdom",
    "England",
    "Wales",
    "Scotland",
    "Northern Ireland",
    "London",
    "South East",
    "South West",
    "East of England",
    "East Midlands",
    "West Midlands",
    "Yorkshire and The Humber",
    "North East",
    "North West",
}

_NOTE_RE = re.compile(r"\s*\[note \d+\]", re.IGNORECASE)


def _strip_notes(text: str) -> str:
    """Remove ONS note markers like '[note 3]' from a string."""
    return _NOTE_RE.sub("", text).strip()


@register("hpi")
def transform_housing(raw_bytes: bytes) -> TransformResult:
    try:
        all_sheets: dict[str, pd.DataFrame] = pd.read_excel(
            io.BytesIO(raw_bytes),
            sheet_name=list(SHEET_METRICS.keys()),
            header=None,
            engine="openpyxl",
        )
    except Exception as exc:
        raise TransformError(f"Failed to parse HPI XLSX: {exc}") from exc

    # Each sheet: row 0-1 = title/description, row 2 = headers, row 3+ = data.
    series_dfs: list[pd.DataFrame] = []
    warnings: list[str] = []

    for sheet_name, metric in SHEET_METRICS.items():
        raw_df = all_sheets.get(sheet_name)
        if raw_df is None or raw_df.shape[0] < 4:
            warnings.append(f"Sheet '{sheet_name}' ({metric}) is missing or too short — skipped.")
            continue

        # Row 2 (0-based) holds column headers.
        headers = [
            _strip_notes(str(h)) if h is not None else ""
            for h in raw_df.iloc[2].tolist()
        ]

        data_df = raw_df.iloc[3:].copy()
        data_df.columns = headers

        time_col = headers[0]  # "Time period"
        region_cols = [c for c in headers[1:] if c in REGIONS_OF_INTEREST]

        if not region_cols:
            warnings.append(f"Sheet '{sheet_name}': no recognised region columns found.")
            continue

        df_long = (
            data_df[[time_col, *region_cols]]
            .melt(id_vars=[time_col], var_name="region_name", value_name=metric)
            .rename(columns={time_col: "date_str"})
        )
        series_dfs.append(df_long)

    if not series_dfs:
        raise TransformError(
            "No usable data extracted from any HPI sheet. "
            "ONS may have restructured the workbook."
        )

    # Merge all metrics on (date_str, region_name).
    merged = reduce(
        lambda a, b: pd.merge(a, b, on=["date_str", "region_name"], how="outer"),
        series_dfs,
    )

    # Parse "Jan 2011" → date. Quarterly rows ("Q1 2011") will coerce to NaT.
    merged["date"] = pd.to_datetime(merged["date_str"], format="%b %Y", errors="coerce")
    bad = merged["date"].isna().sum()
    if bad:
        warnings.append(f"Dropped {bad} rows with unparseable dates (e.g. quarterly Northern Ireland rows).")
        merged = merged.dropna(subset=["date"])

    # Ensure all metric columns exist (some sheets may have been skipped).
    for col in ("average_price", "index", "monthly_change_pct", "annual_change_pct"):
        if col not in merged.columns:
            merged[col] = None
        else:
            merged[col] = pd.to_numeric(merged[col], errors="coerce")

    # Drop rows where every metric is NaN.
    metric_cols = ["average_price", "index", "monthly_change_pct", "annual_change_pct"]
    merged = merged.dropna(subset=metric_cols, how="all")

    if merged.empty:
        raise TransformError("HPI: no rows remain after parsing and filtering.")

    merged["date"] = merged["date"].dt.date

    df = (
        merged[["date", "region_name", "average_price", "index",
                "monthly_change_pct", "annual_change_pct"]]
        .sort_values(["region_name", "date"])
        .reset_index(drop=True)
    )

    return TransformResult(
        dataset_id="hpi",
        dataframe=df,
        row_count=len(df),
        warnings=warnings,
    )

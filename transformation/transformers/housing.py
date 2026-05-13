"""
Housing transformer — parses the UK House Price Index (HPI) dataset.

As of 2026, ONS publishes the HPI as an XLSX file discovered by scraping the
landing page (ukhousepriceindexmonthlypricestatistics). The file has one row
per (region, month) and is already in tidy-ish form, so the transformer mostly
does column selection, type coercion, and filtering.

Real-world example (truncated):

    Date,RegionName,AreaCode,AveragePrice,Index,IndexSA,1m%Change,12m%Change,...
    01/01/1995,United Kingdom,K02000001,53203,29.999,...,...,...
    01/02/1995,United Kingdom,K02000001,53096,29.939,...,...,...
    ...

Strategy:
  1. Read the XLSX with pandas (openpyxl engine).
  2. Validate that essential columns are present (via the alias table).
  3. Filter to a curated set of regions — the file contains hundreds of local
     authorities; we keep only nation- and region-level aggregates so the
     processed data fits comfortably in Supabase free tier (500 MB).
  4. Coerce types (Date → date, numeric columns → float).
  5. Output tidy: (date, region_name, area_code, average_price, index,
     monthly_change_pct, annual_change_pct).
"""

from __future__ import annotations

import io

import pandas as pd

from .base import TransformError, TransformResult, register

# Nation- and region-level aggregates we surface on the dashboard.
# These match the `RegionName` values UK HPI uses (case-sensitive).
# Local authority detail is excluded — interesting for analysts, too granular
# for a portfolio dashboard and would balloon the row count by ~400×.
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


# Column name variants we tolerate — ONS occasionally renames columns
# between releases, and the XLSX version may differ from the old CSV headers.
COLUMN_ALIASES: dict[str, list[str]] = {
    "date": ["Date", "date"],
    "region_name": ["RegionName", "Region Name", "Region_Name"],
    "area_code": ["AreaCode", "Area Code", "Area_Code"],
    "average_price": ["AveragePrice", "Average Price", "Average_Price"],
    "index": ["Index", "index"],
    "monthly_change_pct": ["1m%Change", "Monthly Change%", "MonthlyChange", "Monthly_Change"],
    "annual_change_pct": ["12m%Change", "Annual Change%", "AnnualChange", "Annual_Change"],
}


@register("hpi")
def transform_housing(raw_bytes: bytes) -> TransformResult:
    try:
        df = pd.read_excel(
            io.BytesIO(raw_bytes),
            sheet_name=0,
            engine="openpyxl",
        )
    except Exception as exc:
        raise TransformError(f"Failed to parse HPI XLSX: {exc}") from exc

    if df.empty:
        raise TransformError("HPI file parsed but contains zero rows.")

    # Resolve column names through the alias table — gives us robustness
    # against ONS renaming columns between releases.
    resolved, missing = _resolve_columns(df.columns, COLUMN_ALIASES)
    if missing:
        raise TransformError(
            f"HPI file is missing required columns: {missing}. "
            "Either ONS renamed them (extend COLUMN_ALIASES) or the file format changed."
        )

    df = df.rename(columns={resolved[k]: k for k in resolved})

    # Filter to regions of interest BEFORE type coercion — saves a lot of work
    # since local-authority rows are 95% of the file.
    before = len(df)
    df = df[df["region_name"].isin(REGIONS_OF_INTEREST)].copy()
    warnings: list[str] = []

    if df.empty:
        raise TransformError(
            f"After filtering to {len(REGIONS_OF_INTEREST)} regions of interest, "
            f"zero rows remain (started with {before:,}). "
            "ONS may have changed how regions are labelled."
        )

    # Coerce types. errors='coerce' turns un-parseable values into NaT/NaN so
    # we can drop them rather than crashing on a single malformed cell.
    df["date"] = pd.to_datetime(df["date"], dayfirst=True, errors="coerce")
    bad_dates = df["date"].isna().sum()
    if bad_dates:
        warnings.append(f"Dropped {bad_dates} rows with unparseable dates.")
        df = df.dropna(subset=["date"])

    for numeric_col in ("average_price", "index", "monthly_change_pct", "annual_change_pct"):
        df[numeric_col] = pd.to_numeric(df[numeric_col], errors="coerce")

    # Project to the columns we'll persist (in display order).
    df = df[[
        "date", "region_name", "area_code",
        "average_price", "index",
        "monthly_change_pct", "annual_change_pct",
    ]]

    df["date"] = df["date"].dt.date
    df = df.sort_values(["region_name", "date"]).reset_index(drop=True)

    return TransformResult(
        dataset_id="hpi",
        dataframe=df,
        row_count=len(df),
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _resolve_columns(
    available: pd.Index, aliases: dict[str, list[str]]
) -> tuple[dict[str, str], list[str]]:
    """
    For each logical column name, find the first alias that exists in `available`.
    Returns (resolved, missing) where:
        resolved = {logical_name: actual_column_name}
        missing  = list of logical_names with no matching alias
    """
    resolved: dict[str, str] = {}
    missing: list[str] = []
    available_set = set(available)

    for logical_name, candidates in aliases.items():
        for candidate in candidates:
            if candidate in available_set:
                resolved[logical_name] = candidate
                break
        else:
            missing.append(logical_name)

    return resolved, missing

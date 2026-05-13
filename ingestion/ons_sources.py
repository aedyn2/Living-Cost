"""
Registry of ONS (Office for National Statistics) datasets ingested by this pipeline.

ONS occasionally restructures download URLs and changes column names without notice.
Each dataset entry carries:
  - a stable internal `id` used as the S3 prefix
  - the current download `url`, OR a `landing_page_url` for datasets where
    ONS uses dated sub-paths (the ingest Lambda scrapes the landing page to
    find the current download link when `landing_page_url` is set)
  - `sentinel_columns`: a sample of column names we expect in the file — if these
    are missing after download we emit a warning instead of silently storing corrupt data
  - `min_rows`: sanity-check floor; fewer rows than this suggests a partial download

To add a new source: append a new ONSDataset to SOURCES and add a transformer in
transformation/transformers/.

URL maintenance log:
  2026-05: CPI mm23.csv moved to consumerpriceinflationdetailedreferencetables.xlsx (XLSX).
           EWE dataset merged into AWE; path changed from ewe/ to averageweeklyearnings/.
           HPI moved to ukhousepriceindexmonthlypricestatistics with dated sub-paths —
           now uses landing_page_url scraping for a stable pointer.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ONSDataset:
    id: str                                  # stable key used in S3 paths and DB tables
    name: str                                # human-readable label
    file_format: str                         # "csv" or "xlsx"
    description: str
    # Direct download URL — use this when ONS provides a stable /current/ path.
    url: str = ""
    # Landing page URL — set this instead of `url` when ONS uses dated sub-paths.
    # The ingest Lambda will scrape this page and pick the first .xlsx or .csv link.
    landing_page_url: str = ""
    # Columns that must exist for the file to be considered valid.
    sentinel_columns: list[str] = field(default_factory=list)
    # Fewer rows than this → log a warning (partial download or stub file)
    min_rows: int = 50


# ---------------------------------------------------------------------------
# Dataset registry
# ---------------------------------------------------------------------------

SOURCES: list[ONSDataset] = [
    ONSDataset(
        id="cpi",
        name="Consumer Price Inflation",
        url=(
            "https://www.ons.gov.uk/file?uri="
            "/economy/inflationandpriceindices/datasets"
            "/consumerpriceinflation/current"
            "/consumerpriceinflationdetailedreferencetables.xlsx"
        ),
        file_format="xlsx",
        description=(
            "Monthly CPI, CPIH, and RPI indices and component series. "
            "ONS headline inflation dataset."
        ),
        sentinel_columns=["Title", "CDID"],
        min_rows=100,
    ),
    ONSDataset(
        id="hpi",
        name="UK House Price Index",
        # ONS now uses dated sub-paths for this dataset (e.g. /22april2026/).
        # We scrape the landing page each run to get the latest file link.
        landing_page_url=(
            "https://www.ons.gov.uk/economy/inflationandpriceindices"
            "/datasets/ukhousepriceindexmonthlypricestatistics"
        ),
        file_format="xlsx",
        description=(
            "Monthly average UK house prices by region, property type, "
            "and buyer type (first-time / former owner-occupier)."
        ),
        sentinel_columns=["Date", "Region Name", "Average Price"],
        min_rows=500,
    ),
    ONSDataset(
        id="wages",
        name="Average Weekly Earnings (AWE)",
        url=(
            "https://www.ons.gov.uk/file?uri="
            "/employmentandlabourmarket/peopleinwork"
            "/earningsandworkinghours/datasets"
            "/averageweeklyearnings/current/emp.xlsx"
        ),
        file_format="xlsx",
        description=(
            "Monthly average weekly earnings (nominal and real) by sector. "
            "Key series: total pay, regular pay, private/public sector split. "
            "Previously the EWE dataset; merged into AWE in 2025."
        ),
        sentinel_columns=["CDID"],
        min_rows=50,
    ),
    ONSDataset(
        id="energy",
        name="Domestic Energy Prices",
        url=(
            "https://www.ons.gov.uk/file?uri="
            "/economy/environmentalaccounts/datasets"
            "/ukenvironmentalaccounts"
            "/current/ukenvironmentalaccounts.xlsx"
        ),
        file_format="xlsx",
        description=(
            "Quarterly domestic energy price indices (gas, electricity). "
            "Used to track household energy cost trends."
        ),
        sentinel_columns=[],
        min_rows=20,
    ),
]

# Convenience lookup by id
SOURCES_BY_ID: dict[str, ONSDataset] = {s.id: s for s in SOURCES}

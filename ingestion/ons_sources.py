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
    # ONS series IDs to download individually and merge into one mm23-style CSV.
    # Set this (with series_base_url) when ONS no longer provides a bulk flat file.
    # The ingest Lambda fetches one CSV per CDID and stitches them side-by-side.
    series_ids: list[str] = field(default_factory=list)
    # URL template for individual series downloads — use {cdid} as placeholder.
    series_base_url: str = ""


# ---------------------------------------------------------------------------
# Dataset registry
# ---------------------------------------------------------------------------

SOURCES: list[ONSDataset] = [
    ONSDataset(
        id="cpi",
        name="Consumer Price Inflation",
        # ONS no longer provides mm23.csv as a bulk flat-file download.
        # The only remaining download is consumerpriceinflationdetailedreferencetables.xlsx,
        # which is a human-readable formatted workbook — not machine-parseable as mm23.
        # Instead we fetch each headline series individually from the ONS time series
        # generator endpoint and combine them into one mm23-style CSV at ingest time.
        series_ids=["D7BT", "L55O", "CHAW", "D7G7", "L55P", "CZBH"],
        series_base_url=(
            "https://www.ons.gov.uk/generator?format=csv"
            "&uri=/economy/inflationandpriceindices/timeseries/{cdid}/mm23"
        ),
        file_format="csv",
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
    # energy dataset removed 2026-05 — ONS restructured the UK Environmental
    # Accounts URL and the old path now 404s. No transformer exists for this
    # dataset yet. Re-add once the correct URL is confirmed and a transformer
    # is written. Tracked in: https://github.com/your-repo/issues (TODO)
]

# Convenience lookup by id
SOURCES_BY_ID: dict[str, ONSDataset] = {s.id: s for s in SOURCES}

"""
Registry of ONS (Office for National Statistics) datasets ingested by this pipeline.

ONS occasionally restructures download URLs and changes column names without notice.
Each dataset entry carries:
  - a stable internal `id` used as the S3 prefix
  - the current download `url`
  - `sentinel_columns`: a sample of column names we expect in the file — if these
    are missing after download we emit a warning instead of silently storing corrupt data
  - `min_rows`: sanity-check floor; fewer rows than this suggests a partial download

To add a new source: append a new ONSDataset to SOURCES and add a transformer in
transformation/transformers/.
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ONSDataset:
    id: str                          # stable key used in S3 paths and DB tables
    name: str                        # human-readable label
    url: str                         # current ONS download URL
    file_format: str                 # "csv" or "xlsx"
    description: str
    # Columns that must exist for the file to be considered valid.
    # Keep this list short — just enough to catch a major format change.
    sentinel_columns: list[str] = field(default_factory=list)
    # Fewer rows than this → log a warning (partial download or stub file)
    min_rows: int = 50


# ---------------------------------------------------------------------------
# Dataset registry
# ---------------------------------------------------------------------------
# ONS URL pattern: https://www.ons.gov.uk/file?uri=/.../.../current/<filename>
# The word "current" always resolves to the latest published release.
# ---------------------------------------------------------------------------

SOURCES: list[ONSDataset] = [
    ONSDataset(
        id="cpi",
        name="Consumer Price Inflation (mm23)",
        url=(
            "https://www.ons.gov.uk/file?uri="
            "/economy/inflationandpriceindices"
            "/datasets/consumerpriceinflation/current/mm23.csv"
        ),
        file_format="csv",
        description=(
            "Monthly CPI, CPIH, and RPI indices and component series. "
            "mm23 is the ONS headline inflation dataset."
        ),
        sentinel_columns=["Title", "CDID"],
        min_rows=100,
    ),
    ONSDataset(
        id="hpi",
        name="UK House Price Index",
        url=(
            "https://www.ons.gov.uk/file?uri="
            "/economy/inflationandpriceindices"
            "/datasets/housepriceindex/current/housepriceindex.csv"
        ),
        file_format="csv",
        description=(
            "Monthly average UK house prices by region, property type, "
            "and buyer type (first-time / former owner-occupier)."
        ),
        sentinel_columns=["Date", "Region_Name", "Average_Price"],
        min_rows=500,
    ),
    ONSDataset(
        id="wages",
        name="Average Weekly Earnings (EWE)",
        url=(
            "https://www.ons.gov.uk/file?uri="
            "/employmentandlabourmarket/peopleinwork"
            "/earningsandworkinghours/datasets"
            "/averageweeklyearningsewe/current/ewe.xlsx"
        ),
        file_format="xlsx",
        description=(
            "Monthly average weekly earnings (nominal and real) by sector. "
            "Key series: total pay, regular pay, private/public sector split."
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
        sentinel_columns=[],  # populated once we've inspected the live file
        min_rows=20,
    ),
]

# Convenience lookup by id
SOURCES_BY_ID: dict[str, ONSDataset] = {s.id: s for s in SOURCES}

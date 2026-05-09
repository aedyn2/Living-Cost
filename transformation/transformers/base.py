"""
Shared types and registry for ONS dataset transformers.

Each transformer is a callable that takes raw bytes (whatever the ingestion
Lambda stored in S3) and returns a TransformResult containing a tidy pandas
DataFrame plus metadata.

Why a registry pattern (rather than a class hierarchy):
  Transformers are stateless — they read bytes and emit a DataFrame. A class
  hierarchy would force boilerplate (`__init__`, instance creation) for no
  benefit. A dict of {dataset_id: callable} is simpler and just as testable.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import pandas as pd


class TransformError(Exception):
    """Raised when a transformer cannot parse the raw file.

    Catching this in the Lambda handler lets us distinguish 'bad data' (skip
    this dataset, alert) from 'bug in our code' (let it propagate to retry).
    """


@dataclass
class TransformResult:
    """Output of a transformer.

    Attributes:
        dataset_id: Stable ID matching ons_sources.SOURCES (e.g. "cpi").
        dataframe: Tidy DataFrame. Schema is per-dataset — see each transformer.
        row_count: Number of rows in dataframe (for log/metric convenience).
        warnings: Non-fatal issues encountered during parsing (e.g. unknown
                  series IDs found in the file). Persisted to the metadata
                  sidecar in S3 so they're queryable later.
    """
    dataset_id: str
    dataframe: pd.DataFrame
    row_count: int
    warnings: list[str] = field(default_factory=list)


# Type alias for transformer callables.
TransformerFn = Callable[[bytes], TransformResult]


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------
# Populated by each transformer module via @register("dataset_id").
# Lookup happens in lambda_transform.py: REGISTRY[dataset_id](raw_bytes).
# ---------------------------------------------------------------------------

REGISTRY: dict[str, TransformerFn] = {}


def register(dataset_id: str) -> Callable[[TransformerFn], TransformerFn]:
    """Decorator that registers a transformer under its dataset_id."""

    def decorator(fn: TransformerFn) -> TransformerFn:
        if dataset_id in REGISTRY:
            raise RuntimeError(f"Transformer for '{dataset_id}' already registered.")
        REGISTRY[dataset_id] = fn
        return fn

    return decorator


# ---------------------------------------------------------------------------
# Helpers used by multiple transformers
# ---------------------------------------------------------------------------

# ONS month abbreviations as they appear in mm23 / EWE period strings.
# Lowercase keys; values are 1-indexed month numbers.
ONS_MONTHS: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def parse_ons_period(period: str) -> tuple[pd.Timestamp | None, str | None]:
    """
    Parse an ONS period label into (date, period_type).

    Returns (None, None) for periods we don't want (annual aggregates).

    Examples:
        "1988"        → (None, None)            # annual — skip
        "1988 Q1"     → (Timestamp("1988-01-01"), "quarterly")
        "1988 JAN"    → (Timestamp("1988-01-01"), "monthly")
        "garbage"     → (None, None)
    """
    if not isinstance(period, str):
        return None, None

    parts = period.strip().split()

    # Annual ("1988") — skip; we want monthly granularity for the dashboard.
    if len(parts) == 1:
        return None, None

    if len(parts) != 2:
        return None, None

    year_str, qualifier = parts
    try:
        year = int(year_str)
    except ValueError:
        return None, None

    qualifier_lower = qualifier.lower()

    # Quarterly ("Q1" .. "Q4")
    if qualifier_lower.startswith("q") and len(qualifier_lower) == 2:
        try:
            quarter = int(qualifier_lower[1])
        except ValueError:
            return None, None
        if quarter not in (1, 2, 3, 4):
            return None, None
        month = (quarter - 1) * 3 + 1
        return pd.Timestamp(year=year, month=month, day=1), "quarterly"

    # Monthly ("JAN" .. "DEC")
    month = ONS_MONTHS.get(qualifier_lower)
    if month is None:
        return None, None
    return pd.Timestamp(year=year, month=month, day=1), "monthly"

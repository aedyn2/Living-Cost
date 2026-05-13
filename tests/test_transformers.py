"""
Tests for the per-dataset transformers.

Each test uses a small synthetic file that mimics ONS structure — we don't
ship real ONS data in the repo (would make the repo bloated and dependent
on a third party for test runs).
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

import pandas as pd
import pytest

# Make the transformation package importable when running from the repo root.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "transformation"))

from transformers import REGISTRY, TransformError  # noqa: E402
from transformers.base import parse_ons_period  # noqa: E402

# ---------------------------------------------------------------------------
# parse_ons_period
# ---------------------------------------------------------------------------

class TestParseOnsPeriod:
    def test_monthly(self):
        date, period_type = parse_ons_period("1988 JAN")
        assert date == pd.Timestamp("1988-01-01")
        assert period_type == "monthly"

    def test_monthly_lowercase(self):
        date, period_type = parse_ons_period("2024 mar")
        assert date == pd.Timestamp("2024-03-01")
        assert period_type == "monthly"

    def test_quarterly(self):
        date, period_type = parse_ons_period("2024 Q3")
        assert date == pd.Timestamp("2024-07-01")
        assert period_type == "quarterly"

    def test_annual_returns_none(self):
        # We deliberately drop annual aggregates.
        assert parse_ons_period("1988") == (None, None)

    def test_garbage_returns_none(self):
        assert parse_ons_period("garbage") == (None, None)
        assert parse_ons_period("") == (None, None)
        assert parse_ons_period(None) == (None, None)  # type: ignore[arg-type]

    def test_unknown_month_returns_none(self):
        assert parse_ons_period("2024 XYZ") == (None, None)

    def test_invalid_quarter_returns_none(self):
        assert parse_ons_period("2024 Q5") == (None, None)


# ---------------------------------------------------------------------------
# CPI transformer
# ---------------------------------------------------------------------------

def _make_mm23_xlsx(*, include_target_cdid: bool = True) -> bytes:
    """Build a minimal mm23-shaped XLSX. D7BT and D7G7 are SERIES_OF_INTEREST."""
    col1 = "D7BT" if include_target_cdid else "ZZZZ"
    col2 = "D7G7" if include_target_cdid else "YYYY"
    data = [
        ["Title", "CPI INDEX 00: ALL ITEMS 2015=100", "CPI ENERGY"],
        ["CDID", col1, col2],
        ["PreUnit", "", ""],
        ["Unit", "Index, base year = 100", "Index"],
        ["Release date", "19-03-2024", "19-03-2024"],
        ["Next release", "17-04-2024", "17-04-2024"],
        ["1988", 106.9, 109.4],
        ["1988 Q1", 105.7, 108.0],
        ["1988 JAN", 105.5, 107.5],
        ["1988 FEB", 105.7, 107.8],
        ["2024 JAN", 132.6, 145.0],
        ["2024 FEB", None, None],   # not-yet-published — should be skipped
        ["2024 MAR", "..", "..."],  # ONS footnote markers — should be skipped
    ]
    df = pd.DataFrame(data)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="Sheet1", header=False, index=False)
    return buf.getvalue()


class TestCPI:
    def test_extracts_monthly_only(self):
        result = REGISTRY["cpi"](_make_mm23_xlsx())
        df = result.dataframe

        # Should include 1988 JAN, 1988 FEB, 2024 JAN — three rows for D7BT.
        # Annual ("1988"), quarterly ("1988 Q1"), and blank cells should NOT appear.
        d7bt = df[df["series_id"] == "D7BT"]
        assert len(d7bt) == 3
        assert set(d7bt["date"]) == {
            pd.Timestamp("1988-01-01").date(),
            pd.Timestamp("1988-02-01").date(),
            pd.Timestamp("2024-01-01").date(),
        }

    def test_filters_to_series_of_interest(self):
        result = REGISTRY["cpi"](_make_mm23_xlsx())
        # Only the SERIES_OF_INTEREST CDIDs we put in the file should appear.
        # D7BT is in the file & whitelist → present.
        # D7G7 is in the file & whitelist → present.
        # All other whitelisted CDIDs should produce a "not found" warning.
        assert "D7BT" in result.dataframe["series_id"].values
        assert any("L55O" in w for w in result.warnings)

    def test_raises_when_no_target_series_present(self):
        with pytest.raises(TransformError, match="None of the SERIES_OF_INTEREST"):
            REGISTRY["cpi"](_make_mm23_xlsx(include_target_cdid=False))

    def test_raises_when_cdid_row_missing(self):
        # An XLSX with only a Title row but no CDID row.
        data = [["Title", "Foo"], ["1988 JAN", 100.0]]
        df = pd.DataFrame(data)
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            df.to_excel(writer, sheet_name="Sheet1", header=False, index=False)
        with pytest.raises(TransformError, match="missing CDID"):
            REGISTRY["cpi"](buf.getvalue())

    def test_raises_on_invalid_file(self):
        # Passing random bytes (not a valid XLSX) should raise TransformError.
        with pytest.raises(TransformError, match="Failed to parse CPI XLSX"):
            REGISTRY["cpi"](b"not an xlsx file")


# ---------------------------------------------------------------------------
# Housing transformer
# ---------------------------------------------------------------------------

def _make_hpi_xlsx(*, use_alias_columns: bool = False) -> bytes:
    """Build a minimal HPI-shaped XLSX with one region of interest + one to filter out."""
    if use_alias_columns:
        header = ["Date", "Region_Name", "Area_Code", "Average_Price", "Index", "MonthlyChange", "AnnualChange"]
    else:
        header = ["Date", "RegionName", "AreaCode", "AveragePrice", "Index", "1m%Change", "12m%Change"]
    rows = [
        header,
        ["01/01/2024", "United Kingdom", "K02000001", 285000, 150.5, 0.5, 3.2],
        ["01/02/2024", "United Kingdom", "K02000001", 286000, 151.0, 0.4, 3.1],
        # A local-authority row that should be filtered out
        ["01/01/2024", "Westminster", "E09000033", 950000, 200.1, 1.2, 5.5],
        # An invalid date — should be dropped with a warning, not crash
        ["garbage", "United Kingdom", "K02000001", 287000, 151.5, 0.5, 3.0],
    ]
    df = pd.DataFrame(rows[1:], columns=rows[0])
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="Sheet1", index=False)
    return buf.getvalue()


def _make_hpi_xlsx_missing_columns() -> bytes:
    """HPI XLSX with only Date and RegionName — missing all required numeric columns."""
    df = pd.DataFrame([["01/01/2024", "UK"]], columns=["Date", "RegionName"])
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="Sheet1", index=False)
    return buf.getvalue()


class TestHousing:
    def test_filters_to_regions_of_interest(self):
        result = REGISTRY["hpi"](_make_hpi_xlsx())
        # Westminster is a local authority → filtered out.
        assert "Westminster" not in result.dataframe["region_name"].values
        # United Kingdom is in REGIONS_OF_INTEREST → kept.
        assert "United Kingdom" in result.dataframe["region_name"].values

    def test_drops_invalid_dates_with_warning(self):
        result = REGISTRY["hpi"](_make_hpi_xlsx())
        assert any("unparseable dates" in w for w in result.warnings)
        # Should have 2 valid UK rows (the garbage-date row was dropped).
        uk = result.dataframe[result.dataframe["region_name"] == "United Kingdom"]
        assert len(uk) == 2

    def test_raises_on_missing_required_columns(self):
        with pytest.raises(TransformError, match="missing required columns"):
            REGISTRY["hpi"](_make_hpi_xlsx_missing_columns())

    def test_tolerates_column_aliases(self):
        # Use underscore-form column names — should resolve via COLUMN_ALIASES.
        # The alias fixture includes the same rows as the default fixture (some of
        # which are filtered or dropped), so we just assert parsing succeeded.
        result = REGISTRY["hpi"](_make_hpi_xlsx(use_alias_columns=True))
        assert result.row_count > 0
        assert "region_name" in result.dataframe.columns


# ---------------------------------------------------------------------------
# Wages transformer
# ---------------------------------------------------------------------------

def _make_ewe_xlsx(*, sheet_name: str = "1. AWE Total Pay") -> bytes:
    """Build a minimal EWE-shaped xlsx in memory."""
    df = pd.DataFrame([
        ["Title", "AWE Total Pay (nominal)", "AWE Total Pay (real)"],
        ["CDID", "KAB9", "KAI7"],
        ["PreUnit", "", ""],
        ["Unit", "£", "£"],
        ["Release date", "19-03-2024", "19-03-2024"],
        ["Next release", "16-04-2024", "16-04-2024"],
        ["2024 JAN", 650.5, 510.2],
        ["2024 FEB", 652.1, 511.0],
        # Annual aggregate — should be skipped
        ["2024", 651.3, 510.6],
    ])

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name=sheet_name, header=False, index=False)
    return buffer.getvalue()


class TestWages:
    def test_extracts_monthly_series(self):
        result = REGISTRY["wages"](_make_ewe_xlsx())
        df = result.dataframe

        # 2 series × 2 monthly rows = 4 records (annual row should be excluded).
        assert len(df) == 4
        assert set(df["series_id"]) == {"KAB9", "KAI7"}
        assert all(df["period_type"] == "monthly")

    def test_finds_sheet_via_fuzzy_match(self):
        # Sheet name without the "1. " prefix should still be picked up.
        result = REGISTRY["wages"](_make_ewe_xlsx(sheet_name="AWE Total Pay"))
        assert result.row_count > 0

    def test_raises_when_no_recognisable_sheet(self):
        df = pd.DataFrame([["nothing", "useful"]])
        buffer = io.BytesIO()
        with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
            df.to_excel(writer, sheet_name="Random", header=False, index=False)
        with pytest.raises(TransformError, match="recognisable EWE data sheet"):
            REGISTRY["wages"](buffer.getvalue())


# ---------------------------------------------------------------------------
# Registry sanity
# ---------------------------------------------------------------------------

def test_all_expected_transformers_registered():
    assert {"cpi", "hpi", "wages"}.issubset(REGISTRY.keys())

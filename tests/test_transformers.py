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

def _make_mm23_csv(*, include_target_cdid: bool = True) -> bytes:
    """Build a minimal mm23-style combined CSV. D7BT and D7G7 are SERIES_OF_INTEREST."""
    col1 = "D7BT" if include_target_cdid else "ZZZZ"
    col2 = "D7G7" if include_target_cdid else "YYYY"
    rows = [
        '"Title","CPI INDEX 00: ALL ITEMS 2015=100","CPI ENERGY"',
        f'"CDID","{col1}","{col2}"',
        '"Source dataset ID","MM23","MM23"',
        '"PreUnit","",""',
        '"Unit","Index, base year = 100","Index"',
        '"Release date","22-04-2026","22-04-2026"',
        '"Next release","20 May 2026","20 May 2026"',
        '"Important notes",""',
        '"1988","106.9","109.4"',
        '"1988 Q1","105.7","108.0"',
        '"1988 JAN","105.5","107.5"',
        '"1988 FEB","105.7","107.8"',
        '"2024 JAN","132.6","145.0"',
        '"2024 FEB","",""',   # not-yet-published — should be skipped
        '"2024 MAR","..","..."',  # ONS footnote markers — should be skipped
    ]
    return ("\n".join(rows)).encode("utf-8")


class TestCPI:
    def test_extracts_monthly_only(self):
        result = REGISTRY["cpi"](_make_mm23_csv())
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
        result = REGISTRY["cpi"](_make_mm23_csv())
        # D7BT and D7G7 are in the file and in the whitelist → both present.
        # All other whitelisted CDIDs (L55O etc.) should produce warnings.
        assert "D7BT" in result.dataframe["series_id"].values
        assert any("L55O" in w for w in result.warnings)

    def test_raises_when_no_target_series_present(self):
        with pytest.raises(TransformError, match="None of the SERIES_OF_INTEREST"):
            REGISTRY["cpi"](_make_mm23_csv(include_target_cdid=False))

    def test_raises_when_cdid_row_missing(self):
        bad = b'"Title","Foo"\n"1988 JAN","100"\n'
        with pytest.raises(TransformError, match="missing CDID"):
            REGISTRY["cpi"](bad)

    def test_handles_utf8_bom(self):
        bom = b"\xef\xbb\xbf"
        result = REGISTRY["cpi"](bom + _make_mm23_csv())
        assert result.row_count > 0


# ---------------------------------------------------------------------------
# Housing transformer
# ---------------------------------------------------------------------------

def _make_hpi_xlsx() -> bytes:
    """
    Build a minimal HPI XLSX matching the 2026 ONS multi-sheet format.
    Sheets: '1'=index, '2'=average_price, '3'=annual_change, '7'=monthly_change.
    Each sheet has 2 header rows, then a header row, then data.
    """
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        for sheet, col_name in [("1", "index"), ("2", "average_price"),
                                 ("3", "annual_change_pct"), ("7", "monthly_change_pct")]:
            data = [
                [f"UK House Price Index – {col_name}", None, None],   # row 1: title
                ["Description row", None, None],                       # row 2: description
                ["Time period", "United Kingdom", "Westminster"],       # row 3: headers
                ["Jan 2024", 100.0, 200.0],
                ["Feb 2024", 100.5, 201.0],
                # Quarterly row — should be dropped (can't parse as monthly date)
                ["Q1 2011", 80.0, 160.0],
            ]
            pd.DataFrame(data).to_excel(writer, sheet_name=sheet, header=False, index=False)
    return buf.getvalue()


class TestHousing:
    def test_filters_to_regions_of_interest(self):
        result = REGISTRY["hpi"](_make_hpi_xlsx())
        # Westminster is a local authority → not in REGIONS_OF_INTEREST → filtered out.
        assert "Westminster" not in result.dataframe["region_name"].values
        # United Kingdom is in REGIONS_OF_INTEREST → kept.
        assert "United Kingdom" in result.dataframe["region_name"].values

    def test_drops_quarterly_rows_with_warning(self):
        result = REGISTRY["hpi"](_make_hpi_xlsx())
        # Q1 2011 can't be parsed as a monthly date → dropped with a warning.
        assert any("unparseable" in w.lower() for w in result.warnings)

    def test_extracts_all_four_metrics(self):
        result = REGISTRY["hpi"](_make_hpi_xlsx())
        df = result.dataframe
        assert "index" in df.columns
        assert "average_price" in df.columns
        assert "annual_change_pct" in df.columns
        assert "monthly_change_pct" in df.columns

    def test_raises_on_no_recognisable_sheets(self):
        # An XLSX with no sheets named '1'-'11' should raise TransformError.
        buf = io.BytesIO()
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            pd.DataFrame([["garbage"]]).to_excel(writer, sheet_name="Sheet1", index=False)
        with pytest.raises(TransformError):
            REGISTRY["hpi"](buf.getvalue())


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

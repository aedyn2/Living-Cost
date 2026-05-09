"""
Tests for the Supabase loader Lambda.

We don't spin up a real Postgres in tests — that would be slow and require
infrastructure. Instead we mock the pg8000 connection and assert that:
  - The right SQL is generated for each dataset.
  - The right rows are passed to executemany.
  - S3 events route to the right table.
  - Empty CSV strings get coerced to None (so they map to SQL NULL).

The integration with a real database is verified manually via the
"Verification" section in loading/README.md.
"""

from __future__ import annotations

import gzip
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "loading"))

from lambda_load import (  # noqa: E402
    _build_upsert_sql,
    _coerce_empty_to_none,
    _parse_csv,
    _quote,
    handler,
    load_one,
    parse_dataset_id,
    parse_event,
)

FAKE_BUCKET = "test-living-cost-raw"
SAMPLE_PROCESSED_KEY = "processed/cpi/2024/03/data.csv.gz"


# ---------------------------------------------------------------------------
# parse_dataset_id
# ---------------------------------------------------------------------------

class TestParseDatasetId:
    def test_extracts_id_from_processed_key(self):
        assert parse_dataset_id("processed/cpi/2024/03/data.csv.gz") == "cpi"
        assert parse_dataset_id("processed/wages/2026/05/data.csv.gz") == "wages"

    def test_returns_none_for_raw_key(self):
        # Raw files should NOT route to the loader.
        assert parse_dataset_id("raw/cpi/2024/03/mm23.csv") is None

    def test_returns_none_for_metadata(self):
        assert parse_dataset_id("processed/cpi/2024/03/data.csv.gz.meta.json") is None


# ---------------------------------------------------------------------------
# parse_event
# ---------------------------------------------------------------------------

class TestParseEvent:
    def test_skips_metadata_sidecars(self):
        event = {
            "Records": [
                {"s3": {"bucket": {"name": "b"}, "object": {"key": "processed/cpi/2024/03/data.csv.gz"}}},
                {"s3": {"bucket": {"name": "b"}, "object": {"key": "processed/cpi/2024/03/data.csv.gz.meta.json"}}},
            ]
        }
        pairs = parse_event(event)
        assert pairs == [("b", "processed/cpi/2024/03/data.csv.gz")]


# ---------------------------------------------------------------------------
# _quote — defensive identifier quoting
# ---------------------------------------------------------------------------

class TestQuote:
    def test_valid_identifiers_are_quoted(self):
        assert _quote("date") == '"date"'
        assert _quote("series_id") == '"series_id"'

    def test_rejects_suspicious_identifiers(self):
        with pytest.raises(ValueError, match="suspicious"):
            _quote("date; DROP TABLE users;--")
        with pytest.raises(ValueError):
            _quote("123_starts_with_digit")
        with pytest.raises(ValueError):
            _quote("has spaces")


# ---------------------------------------------------------------------------
# _build_upsert_sql
# ---------------------------------------------------------------------------

class TestBuildUpsertSql:
    def test_builds_upsert_with_correct_pk_and_set_clause(self):
        sql = _build_upsert_sql(
            "cpi_observations",
            ["date", "series_id", "series_name", "value"],
            ("date", "series_id"),
        )
        assert "INSERT INTO \"cpi_observations\"" in sql
        assert "ON CONFLICT (\"date\", \"series_id\")" in sql
        # Non-PK columns appear in the SET clause; PK columns do not.
        assert '"series_name" = EXCLUDED."series_name"' in sql
        assert '"value" = EXCLUDED."value"' in sql
        assert '"date" = EXCLUDED."date"' not in sql
        assert '"series_id" = EXCLUDED."series_id"' not in sql

    def test_uses_do_nothing_when_all_columns_are_pk(self):
        # Edge case: a table where every column is part of the PK.
        sql = _build_upsert_sql("t", ["a", "b"], ("a", "b"))
        assert "DO NOTHING" in sql
        assert "DO UPDATE" not in sql

    def test_placeholder_count_matches_column_count(self):
        sql = _build_upsert_sql("t", ["a", "b", "c"], ("a",))
        assert sql.count("%s") == 3


# ---------------------------------------------------------------------------
# _coerce_empty_to_none
# ---------------------------------------------------------------------------

def test_empty_strings_become_none():
    rows = [("2024-01-01", "", "100.5"), ("2024-02-01", "abc", "")]
    assert _coerce_empty_to_none(rows) == [
        ("2024-01-01", None, "100.5"),
        ("2024-02-01", "abc", None),
    ]


# ---------------------------------------------------------------------------
# _parse_csv
# ---------------------------------------------------------------------------

def test_parse_csv_returns_header_and_rows():
    csv_text = "a,b,c\n1,2,3\n4,5,6\n"
    header, rows = _parse_csv(csv_text)
    assert header == ["a", "b", "c"]
    assert rows == [("1", "2", "3"), ("4", "5", "6")]


def test_parse_csv_handles_empty_input():
    header, rows = _parse_csv("")
    assert header == []
    assert rows == []


# ---------------------------------------------------------------------------
# load_one — end-to-end with mocked S3 + mocked pg8000 connection
# ---------------------------------------------------------------------------

def _make_processed_gzip(csv_text: str) -> bytes:
    return gzip.compress(csv_text.encode("utf-8"))


@pytest.fixture
def mock_s3_with_processed():
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(
            Bucket=FAKE_BUCKET,
            CreateBucketConfiguration={"LocationConstraint": "eu-west-2"},
        )
        csv_text = (
            "date,series_id,series_name,value,period_type,ons_title\n"
            "2024-01-01,D7BT,CPI All Items,132.6,monthly,CPI INDEX\n"
            "2024-02-01,D7BT,CPI All Items,133.0,monthly,CPI INDEX\n"
            "2024-03-01,D7BT,CPI All Items,,monthly,CPI INDEX\n"  # empty value → NULL
        )
        client.put_object(
            Bucket=FAKE_BUCKET,
            Key=SAMPLE_PROCESSED_KEY,
            Body=_make_processed_gzip(csv_text),
        )
        yield client


def test_load_one_executes_correct_upsert(mock_s3_with_processed):
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value = mock_cursor

    result = load_one(mock_s3_with_processed, mock_conn, FAKE_BUCKET, SAMPLE_PROCESSED_KEY)

    assert result["status"] == "success"
    assert result["dataset_id"] == "cpi"
    assert result["table"] == "cpi_observations"
    assert result["rows"] == 3

    # executemany was called with batched rows.
    mock_cursor.executemany.assert_called()
    args, _ = mock_cursor.executemany.call_args
    sql, rows = args
    assert "cpi_observations" in sql
    assert len(rows) == 3
    # The empty value cell should have been coerced to None.
    assert rows[2][3] is None
    # commit() must run after a successful executemany.
    mock_conn.commit.assert_called_once()


def test_load_one_skips_unknown_dataset(mock_s3_with_processed):
    # Upload a file under a dataset_id that has no table mapping.
    mock_s3_with_processed.put_object(
        Bucket=FAKE_BUCKET,
        Key="processed/unknown/2024/03/data.csv.gz",
        Body=_make_processed_gzip("a,b\n1,2\n"),
    )
    mock_conn = MagicMock()
    result = load_one(
        mock_s3_with_processed, mock_conn, FAKE_BUCKET,
        "processed/unknown/2024/03/data.csv.gz",
    )
    assert result["status"] == "skipped"
    # No DB activity should happen for skipped files.
    mock_conn.cursor.assert_not_called()


def test_load_one_rolls_back_on_db_error(mock_s3_with_processed):
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.executemany.side_effect = Exception("constraint violation")
    mock_conn.cursor.return_value = mock_cursor

    with pytest.raises(Exception, match="constraint violation"):
        load_one(mock_s3_with_processed, mock_conn, FAKE_BUCKET, SAMPLE_PROCESSED_KEY)

    mock_conn.rollback.assert_called_once()
    mock_conn.commit.assert_not_called()


# ---------------------------------------------------------------------------
# handler — full event flow with all collaborators mocked
# ---------------------------------------------------------------------------

def test_handler_processes_event(mock_s3_with_processed):
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value = mock_cursor

    event = {
        "Records": [{
            "s3": {"bucket": {"name": FAKE_BUCKET}, "object": {"key": SAMPLE_PROCESSED_KEY}},
        }],
    }

    with patch("lambda_load.boto3.client", return_value=mock_s3_with_processed), \
         patch("lambda_load._connect", return_value=mock_conn), \
         patch("lambda_load._get_db_url", return_value="postgresql://u:p@h:5432/db"):
        summary = handler(event, MagicMock())

    assert summary["loaded"] == 1
    assert summary["succeeded"] == 1
    mock_conn.close.assert_called_once()

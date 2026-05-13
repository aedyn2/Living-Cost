"""
Tests for the transform Lambda handler — the orchestration layer that wires
S3 events to transformers. The transformers themselves are tested separately
in test_transformers.py.
"""

from __future__ import annotations

import gzip
import io
import json
import sys
from datetime import UTC
from pathlib import Path
from unittest.mock import MagicMock, patch

import boto3
import pandas as pd
import pytest
from moto import mock_aws

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "transformation"))

from lambda_transform import (  # noqa: E402
    handler,
    parse_dataset_id,
    parse_event,
    process_one,
)

FAKE_BUCKET = "test-living-cost-raw"


# ---------------------------------------------------------------------------
# parse_event
# ---------------------------------------------------------------------------

class TestParseEvent:
    def test_extracts_pairs_from_s3_event(self):
        event = {
            "Records": [
                {"s3": {"bucket": {"name": "b1"}, "object": {"key": "raw/cpi/2024/03/mm23.csv"}}},
                {"s3": {"bucket": {"name": "b1"}, "object": {"key": "raw/hpi/2024/03/hpi.csv"}}},
            ]
        }
        assert parse_event(event) == [
            ("b1", "raw/cpi/2024/03/mm23.csv"),
            ("b1", "raw/hpi/2024/03/hpi.csv"),
        ]

    def test_supports_direct_invoke(self):
        event = {"bucket": "b1", "key": "raw/cpi/2024/03/mm23.csv"}
        assert parse_event(event) == [("b1", "raw/cpi/2024/03/mm23.csv")]

    def test_skips_metadata_sidecars(self):
        # We don't want metadata uploads to retrigger transformation —
        # they're not data files.
        event = {
            "Records": [
                {"s3": {"bucket": {"name": "b1"}, "object": {"key": "raw/cpi/2024/03/mm23.csv"}}},
                {"s3": {"bucket": {"name": "b1"}, "object": {"key": "raw/cpi/2024/03/mm23.csv.meta.json"}}},
            ]
        }
        pairs = parse_event(event)
        assert len(pairs) == 1
        assert not pairs[0][1].endswith(".meta.json")

    def test_empty_event(self):
        assert parse_event({}) == []


# ---------------------------------------------------------------------------
# parse_dataset_id
# ---------------------------------------------------------------------------

class TestParseDatasetId:
    def test_extracts_id_from_well_formed_key(self):
        assert parse_dataset_id("raw/cpi/2024/03/mm23.csv") == "cpi"
        assert parse_dataset_id("raw/wages/2024/03/ewe.xlsx") == "wages"

    def test_returns_none_for_malformed_key(self):
        assert parse_dataset_id("processed/cpi/2024/03/data.csv.gz") is None
        assert parse_dataset_id("raw/cpi/mm23.csv") is None  # missing yyyy/mm
        assert parse_dataset_id("garbage") is None


# ---------------------------------------------------------------------------
# process_one — end-to-end with mocked S3
# ---------------------------------------------------------------------------

_CPI_RAW_KEY = "raw/cpi/2024/03/consumerpriceinflationdetailedreferencetables.xlsx"


def _make_mm23_xlsx() -> bytes:
    """Build a minimal mm23-shaped XLSX matching the format cpi.py expects."""
    data = [
        ["Title", "CPI INDEX 00: ALL ITEMS"],
        ["CDID", "D7BT"],
        ["PreUnit", ""],
        ["Unit", "Index"],
        ["Release date", "19-03-2024"],
        ["Next release", "17-04-2024"],
        ["2024 JAN", 132.6],
        ["2024 FEB", 133.0],
    ]
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        pd.DataFrame(data).to_excel(writer, sheet_name="Sheet1", header=False, index=False)
    return buf.getvalue()


@pytest.fixture
def mock_s3_with_raw():
    """S3 bucket pre-loaded with a synthetic raw CPI XLSX file."""
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(
            Bucket=FAKE_BUCKET,
            CreateBucketConfiguration={"LocationConstraint": "eu-west-2"},
        )
        client.put_object(
            Bucket=FAKE_BUCKET,
            Key=_CPI_RAW_KEY,
            Body=_make_mm23_xlsx(),
        )
        yield client


def test_process_one_writes_processed_and_metadata(mock_s3_with_raw):
    from datetime import datetime
    now = datetime(2024, 3, 25, tzinfo=UTC)

    result = process_one(mock_s3_with_raw, FAKE_BUCKET, _CPI_RAW_KEY, now)

    assert result["status"] == "success"
    assert result["dataset_id"] == "cpi"
    assert result["row_count"] > 0

    # Verify processed file exists and is gzipped CSV.
    processed = mock_s3_with_raw.get_object(
        Bucket=FAKE_BUCKET, Key="processed/cpi/2024/03/data.csv.gz",
    )
    assert processed["ContentEncoding"] == "gzip"
    decompressed = gzip.decompress(processed["Body"].read()).decode()
    assert "series_id" in decompressed
    assert "D7BT" in decompressed

    # Metadata sidecar should be valid JSON with the expected fields.
    meta = mock_s3_with_raw.get_object(
        Bucket=FAKE_BUCKET, Key="processed/cpi/2024/03/data.csv.gz.meta.json",
    )
    meta_dict = json.loads(meta["Body"].read())
    assert meta_dict["dataset_id"] == "cpi"
    assert meta_dict["raw_s3_key"] == _CPI_RAW_KEY
    assert meta_dict["row_count"] > 0


def test_process_one_skips_unknown_dataset(mock_s3_with_raw):
    from datetime import datetime
    now = datetime(2024, 3, 25, tzinfo=UTC)
    # 'unknown' has no transformer registered.
    result = process_one(mock_s3_with_raw, FAKE_BUCKET, "raw/unknown/2024/03/x.csv", now)
    assert result["status"] == "skipped"
    assert "No transformer" in result["reason"]


def test_process_one_skips_malformed_key(mock_s3_with_raw):
    from datetime import datetime
    now = datetime(2024, 3, 25, tzinfo=UTC)
    result = process_one(mock_s3_with_raw, FAKE_BUCKET, "raw/cpi/no-yyyy-mm/file.csv", now)
    assert result["status"] == "skipped"


# ---------------------------------------------------------------------------
# handler — the Lambda entry point
# ---------------------------------------------------------------------------

def test_handler_processes_s3_event(mock_s3_with_raw):
    event = {
        "Records": [{
            "s3": {
                "bucket": {"name": FAKE_BUCKET},
                "object": {"key": _CPI_RAW_KEY},
            },
        }],
    }
    with patch("lambda_transform.boto3.client", return_value=mock_s3_with_raw):
        summary = handler(event, MagicMock())

    assert summary["processed"] == 1
    assert summary["succeeded"] == 1
    assert summary["errors"] == 0


def test_handler_handles_empty_event():
    with patch("lambda_transform.boto3.client"):
        summary = handler({}, MagicMock())
    assert summary["processed"] == 0

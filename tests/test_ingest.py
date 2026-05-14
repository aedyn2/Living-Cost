"""
Tests for the ingestion Lambda.

Uses `moto` to mock S3 (no real AWS calls) and `pytest-mock` to stub HTTP.
Run with: pytest tests/test_ingest.py -v
"""

import json
import os
import sys
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

# Make the ingestion package importable when running tests from the repo root
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ingestion"))

from lambda_ingest import (
    _filename_from_url,
    download_dataset,
    handler,
    ingest_dataset,
    s3_key,
    validate_dataset,
)
from ons_sources import SOURCES, ONSDataset

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

FAKE_BUCKET = "test-living-cost-raw"
FAKE_NOW = datetime(2024, 3, 15, 12, 0, 0, tzinfo=UTC)

SAMPLE_CSV = b"Title,CDID\nCPI All Items,D7G7\n" + b"2024 JAN,105.3\n" * 200
SAMPLE_XLSX = b"PK\x03\x04"  # minimal xlsx magic bytes — enough for size checks


@pytest.fixture
def cpi_dataset():
    return ONSDataset(
        id="cpi",
        name="CPI Test",
        url="https://fake-ons.gov.uk/mm23.csv",
        file_format="csv",
        description="Test CPI dataset",
        sentinel_columns=["Title", "CDID"],
        min_rows=100,
    )


@pytest.fixture
def mock_s3():
    """Spin up a moto-mocked S3 environment with our test bucket."""
    with mock_aws():
        client = boto3.client("s3", region_name="eu-west-2")
        client.create_bucket(
            Bucket=FAKE_BUCKET,
            CreateBucketConfiguration={"LocationConstraint": "eu-west-2"},
        )
        yield client


# ---------------------------------------------------------------------------
# s3_key
# ---------------------------------------------------------------------------

def test_s3_key_format():
    key = s3_key("cpi", "mm23.csv", FAKE_NOW)
    assert key == "raw/cpi/2024/03/mm23.csv"


def test_s3_key_zero_pads_month():
    jan = datetime(2024, 1, 5, tzinfo=UTC)
    assert s3_key("wages", "ewe.xlsx", jan) == "raw/wages/2024/01/ewe.xlsx"


# ---------------------------------------------------------------------------
# _filename_from_url
# ---------------------------------------------------------------------------

def test_filename_from_ons_query_param_url():
    """ONS ?uri= form — the real pattern that was producing 'file'."""
    url = (
        "https://www.ons.gov.uk/file?uri="
        "/economy/inflationandpriceindices/datasets/consumerpriceinflation"
        "/current/consumerpriceinflationdetailedreferencetables.xlsx"
    )
    assert _filename_from_url(url, "fallback.xlsx") == "consumerpriceinflationdetailedreferencetables.xlsx"


def test_filename_from_plain_path_url():
    """Fallback to path-based extraction for non-ONS style URLs."""
    url = "https://example.com/data/exports/mydata.csv"
    assert _filename_from_url(url, "fallback.csv") == "mydata.csv"


def test_filename_fallback_when_url_has_no_useful_path():
    """Edge case: URL with no identifiable filename — use fallback."""
    assert _filename_from_url("https://example.com/", "cpi.xlsx") == "cpi.xlsx"


# ---------------------------------------------------------------------------
# validate_dataset
# ---------------------------------------------------------------------------

def test_validate_passes_for_valid_csv(cpi_dataset):
    warnings = validate_dataset(cpi_dataset, SAMPLE_CSV)
    assert warnings == []


def test_validate_warns_on_tiny_file(cpi_dataset):
    warnings = validate_dataset(cpi_dataset, b"tiny")
    assert any("small" in w for w in warnings)


def test_validate_warns_on_missing_sentinel_columns(cpi_dataset):
    bad_content = b"WrongCol1,WrongCol2\n1,2\n" * 200
    warnings = validate_dataset(cpi_dataset, bad_content)
    assert any("sentinel" in w.lower() or "columns" in w.lower() for w in warnings)


def test_validate_skips_sentinel_check_when_no_sentinels():
    ds = ONSDataset(
        id="energy", name="Energy", url="http://x", file_format="xlsx",
        description="test", sentinel_columns=[], min_rows=20,
    )
    # Should not raise even with content that has no recognisable columns
    warnings = validate_dataset(ds, b"garbage" * 100)
    assert isinstance(warnings, list)


# ---------------------------------------------------------------------------
# download_dataset
# ---------------------------------------------------------------------------

def test_download_raises_on_http_error(cpi_dataset):
    mock_response = MagicMock()
    mock_response.raise_for_status.side_effect = __import__("requests").HTTPError("404")
    with patch("lambda_ingest.requests.get", return_value=mock_response), \
         pytest.raises(__import__("requests").HTTPError):
        download_dataset(cpi_dataset, timeout=10)


def test_download_raises_when_ons_returns_html(cpi_dataset):
    mock_response = MagicMock()
    mock_response.raise_for_status.return_value = None
    mock_response.content = b"<html><body>Service unavailable</body></html>"
    mock_response.headers = {"Content-Type": "text/html"}
    with patch("lambda_ingest.requests.get", return_value=mock_response), \
         pytest.raises(ValueError, match="HTML page"):
        download_dataset(cpi_dataset, timeout=10)


def test_download_returns_bytes_and_metadata(cpi_dataset):
    mock_response = MagicMock()
    mock_response.raise_for_status.return_value = None
    mock_response.status_code = 200
    mock_response.content = SAMPLE_CSV
    mock_response.headers = {"Content-Type": "text/csv", "ETag": '"abc123"', "Last-Modified": "Thu, 01 Feb 2024"}
    with patch("lambda_ingest.requests.get", return_value=mock_response):
        content, meta = download_dataset(cpi_dataset, timeout=10)

    assert content == SAMPLE_CSV
    assert meta["content_length_bytes"] == len(SAMPLE_CSV)
    assert meta["etag"] == '"abc123"'


# ---------------------------------------------------------------------------
# ingest_dataset (end-to-end with mocked S3 + HTTP)
# ---------------------------------------------------------------------------

def _make_mock_response(body: bytes, content_type: str = "text/csv"):
    mock_response = MagicMock()
    mock_response.raise_for_status.return_value = None
    mock_response.status_code = 200
    mock_response.content = body
    mock_response.headers = {"Content-Type": content_type, "ETag": None, "Last-Modified": None}
    return mock_response


def test_ingest_dataset_uploads_file_and_metadata(mock_s3, cpi_dataset):
    with patch("lambda_ingest.requests.get", return_value=_make_mock_response(SAMPLE_CSV)):
        result = ingest_dataset(mock_s3, FAKE_BUCKET, cpi_dataset, timeout=10, now=FAKE_NOW)

    assert result["status"] == "success"
    assert result["s3_key"] == "raw/cpi/2024/03/mm23.csv"

    # Verify both the data file and metadata sidecar exist in mock S3
    objects = mock_s3.list_objects_v2(Bucket=FAKE_BUCKET)["Contents"]
    keys = {o["Key"] for o in objects}
    assert "raw/cpi/2024/03/mm23.csv" in keys
    assert "raw/cpi/2024/03/mm23.csv.meta.json" in keys


def test_ingest_dataset_metadata_is_valid_json(mock_s3, cpi_dataset):
    with patch("lambda_ingest.requests.get", return_value=_make_mock_response(SAMPLE_CSV)):
        ingest_dataset(mock_s3, FAKE_BUCKET, cpi_dataset, timeout=10, now=FAKE_NOW)

    meta_obj = mock_s3.get_object(Bucket=FAKE_BUCKET, Key="raw/cpi/2024/03/mm23.csv.meta.json")
    meta = json.loads(meta_obj["Body"].read())

    assert meta["dataset_id"] == "cpi"
    assert "ingested_at" in meta
    assert "http" in meta


def test_ingest_dataset_returns_error_on_http_failure(mock_s3, cpi_dataset):
    import requests as req
    mock_response = MagicMock()
    mock_response.raise_for_status.side_effect = req.HTTPError(response=MagicMock(status_code=503))

    with patch("lambda_ingest.requests.get", return_value=mock_response):
        result = ingest_dataset(mock_s3, FAKE_BUCKET, cpi_dataset, timeout=10, now=FAKE_NOW)

    assert result["status"] == "error"
    assert "error" in result


def test_ingest_dataset_continues_after_error(mock_s3):
    """One failing dataset must not prevent others from being ingested."""
    import requests as req

    good_response = _make_mock_response(SAMPLE_CSV)
    bad_response = MagicMock()
    bad_response.raise_for_status.side_effect = req.HTTPError(response=MagicMock(status_code=404))

    call_count = 0

    def side_effect(url, **kwargs):
        nonlocal call_count
        call_count += 1
        return bad_response if call_count == 1 else good_response

    with patch("lambda_ingest.requests.get", side_effect=side_effect), \
         patch.dict(os.environ, {"RAW_BUCKET": FAKE_BUCKET, "HTTP_TIMEOUT": "10"}), \
         patch("lambda_ingest.boto3.client", return_value=mock_s3), \
         patch("lambda_ingest.datetime") as mock_dt:
        mock_dt.now.return_value = FAKE_NOW
        result = handler({}, MagicMock())

    assert result["total"] == len(SOURCES)
    assert result["failed"] >= 1
    assert result["succeeded"] >= 1


# ---------------------------------------------------------------------------
# SOURCES registry smoke test
# ---------------------------------------------------------------------------

def test_all_sources_have_required_fields():
    for ds in SOURCES:
        assert ds.id, f"Dataset missing id: {ds}"
        # Each dataset must supply exactly one download strategy.
        has_url = ds.url.startswith("https://")
        has_landing = ds.landing_page_url.startswith("https://")
        has_series = bool(ds.series_ids) and ds.series_base_url.startswith("https://")
        assert has_url or has_landing or has_series, (
            f"Dataset '{ds.id}' must have url, landing_page_url, or series_ids+series_base_url"
        )
        assert ds.file_format in ("csv", "xlsx"), f"Unknown format for {ds.id}"
        assert ds.min_rows > 0, f"min_rows must be positive for {ds.id}"


def test_no_duplicate_dataset_ids():
    ids = [ds.id for ds in SOURCES]
    assert len(ids) == len(set(ids)), "Duplicate dataset IDs found in SOURCES"

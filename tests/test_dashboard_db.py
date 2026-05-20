"""
Tests for the dashboard's Supabase REST helpers.

We mock `requests.get` rather than spinning up a fake PostgREST. The bits
worth covering are:
  - Query-string construction (filters, ordering, select).
  - Auth headers (apikey + Authorization both required by Supabase).
  - DataFrame shape and date parsing.
  - "Latest forecast only" filter on the forecasts table.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "dashboard"))

import db  # noqa: E402
from db import (  # noqa: E402
    DataFetchError,
    _build_params,
    _config,
    fetch_cpi,
    fetch_latest_forecast,
)


@pytest.fixture(autouse=True)
def _set_env(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_ANON_KEY", "test-anon-key")
    # Streamlit's cache survives across tests in the same process — clearing
    # it keeps each test independent.
    fetch_cpi.clear()
    fetch_latest_forecast.clear()
    yield


# ---------------------------------------------------------------------------
# _config
# ---------------------------------------------------------------------------

class TestConfig:
    def test_returns_url_and_key(self):
        url, key = _config()
        assert url == "https://test.supabase.co"
        assert key == "test-anon-key"

    def test_strips_trailing_slash(self, monkeypatch):
        monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co/")
        url, _ = _config()
        assert url == "https://test.supabase.co"

    def test_raises_when_missing(self, monkeypatch):
        monkeypatch.delenv("SUPABASE_URL", raising=False)
        with pytest.raises(DataFetchError, match="not configured"):
            _config()


# ---------------------------------------------------------------------------
# _build_params
# ---------------------------------------------------------------------------

class TestBuildParams:
    def test_includes_select(self):
        params = _build_params(select="date,value")
        assert params == {"select": "date,value"}

    def test_includes_order_and_filters(self):
        params = _build_params(
            select="date,value",
            order="date.asc",
            filters={"series_id": "eq.D7BT"},
        )
        assert params["order"] == "date.asc"
        assert params["series_id"] == "eq.D7BT"

    def test_serialises_limit_as_string(self):
        # PostgREST treats query-string values as strings; passing an int upsets
        # some HTTP clients on the way out.
        params = _build_params(select="*", limit=10)
        assert params["limit"] == "10"


# ---------------------------------------------------------------------------
# fetch_cpi
# ---------------------------------------------------------------------------

def _mock_response(payload):
    response = MagicMock()
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


def test_fetch_cpi_passes_filter_and_auth_headers():
    payload = [
        {"date": "2024-01-01", "series_id": "D7BT", "series_name": "CPI All Items",
         "value": 132.6, "period_type": "monthly", "ons_title": "CPI INDEX"},
        {"date": "2024-02-01", "series_id": "D7BT", "series_name": "CPI All Items",
         "value": 133.0, "period_type": "monthly", "ons_title": "CPI INDEX"},
    ]
    with patch.object(db.requests, "get", return_value=_mock_response(payload)) as mock_get:
        df = fetch_cpi(series_id="D7BT")

    assert mock_get.call_count == 1
    _, kwargs = mock_get.call_args
    # PostgREST requires both apikey and Authorization headers.
    assert kwargs["headers"]["apikey"] == "test-anon-key"
    assert kwargs["headers"]["Authorization"] == "Bearer test-anon-key"
    # The filter was forwarded.
    assert kwargs["params"]["series_id"] == "eq.D7BT"
    # And the URL hits the right table.
    args, _ = mock_get.call_args
    assert args[0].endswith("/rest/v1/cpi_observations")

    # DataFrame shape / typing.
    assert len(df) == 2
    assert pd.api.types.is_datetime64_any_dtype(df["date"])
    assert df["value"].iloc[0] == 132.6


def test_fetch_cpi_returns_empty_frame_with_columns_when_no_rows():
    with patch.object(db.requests, "get", return_value=_mock_response([])):
        df = fetch_cpi()
    assert df.empty
    # Critical for the chart code — empty results must still expose the
    # expected columns so callers don't KeyError.
    assert "date" in df.columns
    assert "value" in df.columns


# ---------------------------------------------------------------------------
# fetch_latest_forecast — keeps only the most recent forecast_date
# ---------------------------------------------------------------------------

def test_fetch_latest_forecast_keeps_only_most_recent_run():
    payload = [
        # Older run — should be filtered out.
        {"dataset_id": "cpi", "series_id": "D7BT", "forecast_date": "2026-04-26",
         "target_date": "2026-05-01", "value": 1.0, "lower_bound": 0.5, "upper_bound": 1.5,
         "model_name": "arima_v1"},
        # Newest run — should be kept.
        {"dataset_id": "cpi", "series_id": "D7BT", "forecast_date": "2026-05-26",
         "target_date": "2026-06-01", "value": 2.0, "lower_bound": 1.5, "upper_bound": 2.5,
         "model_name": "arima_v1"},
        {"dataset_id": "cpi", "series_id": "D7BT", "forecast_date": "2026-05-26",
         "target_date": "2026-07-01", "value": 2.1, "lower_bound": 1.6, "upper_bound": 2.6,
         "model_name": "arima_v1"},
    ]
    with patch.object(db.requests, "get", return_value=_mock_response(payload)):
        df = fetch_latest_forecast("cpi", "D7BT")

    assert len(df) == 2
    assert df["forecast_date"].nunique() == 1
    assert df["target_date"].is_monotonic_increasing


def test_fetch_latest_forecast_handles_no_runs():
    with patch.object(db.requests, "get", return_value=_mock_response([])):
        df = fetch_latest_forecast("cpi", "D7BT")
    assert df.empty

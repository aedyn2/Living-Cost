"""
Tests for the ARIMA forecaster and the forecast Lambda handler.

We don't hit Supabase or AWS in tests — pg8000 connections and SSM are mocked.
The ARIMA fit itself runs for real on synthetic data; that's the part of the
code most likely to silently break across statsmodels versions, and a
deterministic synthetic series keeps the run fast (~1s).
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "forecasting"))

import lambda_forecast  # noqa: E402
from lambda_forecast import (  # noqa: E402
    fetch_history,
    forecast_one,
    handler,
    write_forecast,
)
from models.arima_model import (  # noqa: E402
    ForecastResult,
    fit_best_arima,
    forecast_series,
)

# ---------------------------------------------------------------------------
# Synthetic series fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def trending_series() -> pd.Series:
    """A clearly trending monthly series, 72 points — long enough for ARIMA."""
    rng = np.random.default_rng(seed=42)
    idx = pd.date_range("2018-01-01", periods=72, freq="MS")
    y = np.cumsum(rng.normal(0.5, 0.3, size=72)) + 100.0
    return pd.Series(y, index=idx)


@pytest.fixture
def short_series() -> pd.Series:
    """Too short to fit ARIMA (under the 24-obs floor)."""
    idx = pd.date_range("2024-01-01", periods=12, freq="MS")
    return pd.Series(range(12), index=idx, dtype="float64")


# ---------------------------------------------------------------------------
# fit_best_arima
# ---------------------------------------------------------------------------

class TestFitBestArima:
    def test_returns_fit_and_order_for_long_enough_series(self, trending_series):
        fit, order = fit_best_arima(trending_series)
        assert fit is not None
        assert isinstance(order, tuple)
        assert len(order) == 3
        # All chosen orders must be within the configured grid.
        p, d, q = order
        assert 0 <= p <= 2 and 0 <= d <= 1 and 0 <= q <= 2
        # Degenerate (0,0,0) is explicitly skipped.
        assert order != (0, 0, 0)

    def test_rejects_short_series(self, short_series):
        with pytest.raises(ValueError, match="at least 24 observations"):
            fit_best_arima(short_series)


# ---------------------------------------------------------------------------
# forecast_series
# ---------------------------------------------------------------------------

class TestForecastSeries:
    def test_returns_forecast_result_with_expected_shape(self, trending_series):
        result = forecast_series(trending_series, horizon_months=6)
        assert isinstance(result, ForecastResult)
        assert len(result.forecast) == 6
        assert list(result.forecast.columns) == ["date", "value", "lower_bound", "upper_bound"]
        # Bounds must bracket the point estimate.
        for _, row in result.forecast.iterrows():
            assert row["lower_bound"] <= row["value"] <= row["upper_bound"]

    def test_validates_horizon(self, trending_series):
        with pytest.raises(ValueError, match="horizon_months"):
            forecast_series(trending_series, horizon_months=0)

    def test_validates_confidence_level(self, trending_series):
        with pytest.raises(ValueError, match="confidence_level"):
            forecast_series(trending_series, horizon_months=3, confidence_level=1.5)


# ---------------------------------------------------------------------------
# fetch_history
# ---------------------------------------------------------------------------

def test_fetch_history_builds_typed_series():
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.fetchall.return_value = [
        (date(2024, 1, 1), "100.5"),
        (date(2024, 2, 1), "101.2"),
        (date(2024, 3, 1), "102.0"),
    ]
    mock_conn.cursor.return_value = mock_cursor

    series = fetch_history(mock_conn, "cpi_observations", "D7BT")

    assert len(series) == 3
    assert list(series.values) == [100.5, 101.2, 102.0]
    # The SQL must be parameterised — never interpolate the series_id.
    args, _ = mock_cursor.execute.call_args
    sql, params = args
    assert "%s" in sql
    assert params == ("D7BT",)


def test_fetch_history_returns_empty_for_unknown_series():
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.fetchall.return_value = []
    mock_conn.cursor.return_value = mock_cursor

    series = fetch_history(mock_conn, "cpi_observations", "NOPE")
    assert series.empty


# ---------------------------------------------------------------------------
# write_forecast
# ---------------------------------------------------------------------------

def test_write_forecast_upserts_and_commits():
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_conn.cursor.return_value = mock_cursor

    df = pd.DataFrame({
        "date": [date(2026, 6, 1), date(2026, 7, 1)],
        "value": [110.0, 111.0],
        "lower_bound": [108.0, 108.5],
        "upper_bound": [112.0, 113.5],
    })

    rows = write_forecast(
        mock_conn,
        dataset_id="cpi",
        series_id="D7BT",
        forecast_date=date(2026, 5, 8),
        forecast_df=df,
    )

    assert rows == 2
    mock_cursor.executemany.assert_called_once()
    args, _ = mock_cursor.executemany.call_args
    sql, payload = args
    assert "INSERT INTO \"forecasts\"" in sql
    assert "ON CONFLICT" in sql
    assert len(payload) == 2
    assert payload[0][0] == "cpi" and payload[0][1] == "D7BT"
    mock_conn.commit.assert_called_once()


def test_write_forecast_rolls_back_on_error():
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.executemany.side_effect = Exception("PK violation")
    mock_conn.cursor.return_value = mock_cursor

    df = pd.DataFrame({
        "date": [date(2026, 6, 1)],
        "value": [110.0], "lower_bound": [108.0], "upper_bound": [112.0],
    })

    with pytest.raises(Exception, match="PK violation"):
        write_forecast(
            mock_conn,
            dataset_id="cpi", series_id="D7BT",
            forecast_date=date(2026, 5, 8), forecast_df=df,
        )

    mock_conn.rollback.assert_called_once()
    mock_conn.commit.assert_not_called()


# ---------------------------------------------------------------------------
# forecast_one — orchestration
# ---------------------------------------------------------------------------

def test_forecast_one_skips_when_history_too_short():
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    # Only 5 observations — well under the 24-obs floor.
    mock_cursor.fetchall.return_value = [
        (date(2024, m, 1), str(100 + m)) for m in range(1, 6)
    ]
    mock_conn.cursor.return_value = mock_cursor

    result = forecast_one(
        mock_conn,
        dataset_id="cpi", series_id="D7BT",
        table="cpi_observations", horizon=6,
    )

    assert result["status"] == "skipped"
    assert "24" in result["reason"]


def test_forecast_one_writes_when_history_sufficient(trending_series):
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    mock_cursor.fetchall.return_value = [
        (idx.date(), str(val)) for idx, val in trending_series.items()
    ]
    mock_conn.cursor.return_value = mock_cursor

    result = forecast_one(
        mock_conn,
        dataset_id="cpi", series_id="D7BT",
        table="cpi_observations", horizon=3,
    )

    assert result["status"] == "success"
    assert result["rows"] == 3
    assert isinstance(result["order"], tuple)
    # executemany is called once for the write_forecast upsert.
    mock_cursor.executemany.assert_called_once()


# ---------------------------------------------------------------------------
# handler — full event flow with all collaborators mocked
# ---------------------------------------------------------------------------

def test_handler_runs_each_configured_series(trending_series):
    mock_conn = MagicMock()
    mock_cursor = MagicMock()
    # Same long history for every series — keeps the test deterministic.
    mock_cursor.fetchall.return_value = [
        (idx.date(), str(val)) for idx, val in trending_series.items()
    ]
    mock_conn.cursor.return_value = mock_cursor

    with patch.object(lambda_forecast, "_connect", return_value=mock_conn), \
         patch.object(lambda_forecast, "_get_db_url", return_value="postgresql://u:p@h:5432/db"):
        summary = handler({"horizon_months": 2}, MagicMock())

    expected = len(lambda_forecast.SERIES_TO_FORECAST)
    assert summary["forecasts_attempted"] == expected
    assert summary["succeeded"] == expected
    assert summary["horizon_months"] == 2
    mock_conn.close.assert_called_once()


def test_handler_records_per_series_errors_without_aborting():
    mock_conn = MagicMock()

    # First call (fetch_history for series #1) raises; subsequent calls succeed
    # with too-little data so they're cleanly skipped. Goal: prove one bad
    # series doesn't take out the whole run.
    failing_cursor = MagicMock()
    failing_cursor.fetchall.side_effect = Exception("connection reset")
    skipping_cursor = MagicMock()
    skipping_cursor.fetchall.return_value = []  # empty → skip path

    cursors = [failing_cursor] + [skipping_cursor] * 10
    mock_conn.cursor.side_effect = cursors

    with patch.object(lambda_forecast, "_connect", return_value=mock_conn), \
         patch.object(lambda_forecast, "_get_db_url", return_value="postgresql://u:p@h:5432/db"):
        summary = handler({}, MagicMock())

    assert summary["errored"] >= 1
    assert summary["forecasts_attempted"] == len(lambda_forecast.SERIES_TO_FORECAST)
    mock_conn.close.assert_called_once()

"""
Lambda: Monthly forecaster.

Triggered on a schedule (EventBridge cron, day after the loader has run).
For each configured (dataset, series) pair:
  1. Read the historical observations from Supabase.
  2. Fit an ARIMA model (AIC grid search — see models/arima_model.py).
  3. Produce an N-month forecast with confidence bounds.
  4. UPSERT each step of the forecast into the `forecasts` table.

Why a schedule rather than chaining off the loader's S3 events:
  The loader writes one row per CSV upload — chaining would refit the model
  every time any dataset uploads, even unrelated ones. A daily cron is simpler,
  cheaper, and aligns naturally with the monthly ONS publication cycle.

Why we re-import the loader's connection helpers:
  The DB plumbing (SSM lookup, pg8000 connect, identifier quoting, upsert SQL
  builder) is identical between the two Lambdas. Each Lambda zip is built
  independently though, so the import is local — `loading/lambda_load.py` is
  copied into this build by build_lambda.py if we ever bundle them together.
  For now the helpers are duplicated to keep the zips minimal and decoupled.
"""

from __future__ import annotations

import json
import logging
import os
import re
import ssl
import urllib.parse
from datetime import UTC, datetime
from typing import Any

import boto3
import pandas as pd
import pg8000.dbapi
from models.arima_model import forecast_series

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _log(level: str, msg: str, **kwargs: Any) -> None:
    record = {"level": level, "message": msg, "timestamp": datetime.now(UTC).isoformat(), **kwargs}
    getattr(logger, level)(json.dumps(record, default=str))


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Which series to forecast, mapped to their source table.
#
# Kept small on purpose — each fit costs a few seconds and we'd rather have
# a hand-picked set of headline indicators than a noisy spray. Add an entry
# to extend coverage; the schema accepts arbitrary (dataset_id, series_id).
SERIES_TO_FORECAST: list[dict[str, str]] = [
    {"dataset_id": "cpi",   "series_id": "D7BT", "table": "cpi_observations"},    # CPIH 12-mo rate
    {"dataset_id": "cpi",   "series_id": "D7G7", "table": "cpi_observations"},    # CPI 12-mo rate
    {"dataset_id": "wages", "series_id": "KAB9", "table": "wages_observations"},  # AWE total pay
]

DB_URL_PARAM = os.environ.get("DB_URL_PARAM", "/living-cost/supabase/db-url")
HORIZON_MONTHS = int(os.environ.get("HORIZON_MONTHS", "6"))
MODEL_NAME = "arima_aic_gridsearch_v1"


# ---------------------------------------------------------------------------
# DB connection (mirror of loader's helpers)
# ---------------------------------------------------------------------------

_DB_URL: str | None = None


def _get_db_url() -> str:
    """Read the Supabase URL from SSM, cached for the lifetime of the container."""
    global _DB_URL
    if _DB_URL is None:
        ssm = boto3.client("ssm")
        response = ssm.get_parameter(Name=DB_URL_PARAM, WithDecryption=True)
        _DB_URL = response["Parameter"]["Value"]
    return _DB_URL


def _connect(db_url: str):
    parsed = urllib.parse.urlparse(db_url)
    if parsed.scheme not in ("postgresql", "postgres"):
        raise ValueError(f"Expected postgresql:// URL, got scheme '{parsed.scheme}'")
    # Supabase's transaction-mode pooler presents a self-signed certificate;
    # require encryption but skip chain verification (same as lambda_load.py).
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    return pg8000.dbapi.connect(
        host=parsed.hostname,
        port=parsed.port or 5432,
        user=urllib.parse.unquote(parsed.username or ""),
        password=urllib.parse.unquote(parsed.password or ""),
        database=parsed.path.lstrip("/") or "postgres",
        ssl_context=ssl_ctx,
    )


def _quote(identifier: str) -> str:
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", identifier):
        raise ValueError(f"Refusing to quote suspicious identifier: {identifier!r}")
    return f'"{identifier}"'


# ---------------------------------------------------------------------------
# Read historical observations
# ---------------------------------------------------------------------------

def fetch_history(conn, table: str, series_id: str) -> pd.Series:
    """
    Pull the full history for one series, ordered by date.

    Returns a pandas Series indexed by month-start dates with float values.
    Empty Series if the table has nothing for this series_id — the caller
    decides whether that's a skip or an error.
    """
    sql = (
        f"SELECT date, value FROM {_quote(table)} "
        f"WHERE series_id = %s ORDER BY date ASC"
    )
    cursor = conn.cursor()
    try:
        cursor.execute(sql, (series_id,))
        rows = cursor.fetchall()
    finally:
        cursor.close()

    if not rows:
        return pd.Series(dtype="float64")

    dates = pd.to_datetime([r[0] for r in rows])
    values = [float(r[1]) for r in rows]
    series = pd.Series(values, index=dates).sort_index()
    # Statsmodels prefers an explicit frequency for forecast horizons; ONS
    # publishes month-start dates, so MS (Month Start) is the right tag.
    series.index = pd.DatetimeIndex(series.index, freq="MS") if len(series) > 1 else series.index
    return series


# ---------------------------------------------------------------------------
# Write forecasts
# ---------------------------------------------------------------------------

FORECAST_UPSERT_SQL = (
    'INSERT INTO "forecasts" '
    '("dataset_id", "series_id", "forecast_date", "target_date", '
    ' "value", "lower_bound", "upper_bound", "model_name") '
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
    'ON CONFLICT ("dataset_id", "series_id", "forecast_date", "target_date") '
    'DO UPDATE SET "value" = EXCLUDED."value", '
    '"lower_bound" = EXCLUDED."lower_bound", '
    '"upper_bound" = EXCLUDED."upper_bound", '
    '"model_name"  = EXCLUDED."model_name"'
)


def write_forecast(
    conn,
    *,
    dataset_id: str,
    series_id: str,
    forecast_date,
    forecast_df: pd.DataFrame,
) -> int:
    """Upsert each row of the forecast DataFrame into the `forecasts` table."""
    rows = [
        (
            dataset_id,
            series_id,
            forecast_date,
            row["date"],
            float(row["value"]),
            float(row["lower_bound"]) if pd.notna(row["lower_bound"]) else None,
            float(row["upper_bound"]) if pd.notna(row["upper_bound"]) else None,
            MODEL_NAME,
        )
        for _, row in forecast_df.iterrows()
    ]

    cursor = conn.cursor()
    try:
        cursor.executemany(FORECAST_UPSERT_SQL, rows)
        conn.commit()
        return len(rows)
    except Exception:
        conn.rollback()
        raise
    finally:
        cursor.close()


# ---------------------------------------------------------------------------
# Per-series orchestration
# ---------------------------------------------------------------------------

def forecast_one(conn, *, dataset_id: str, series_id: str, table: str, horizon: int) -> dict:
    """Fit + forecast + write for one series. Returns a result dict."""
    result: dict[str, Any] = {
        "dataset_id": dataset_id,
        "series_id": series_id,
        "status": "unknown",
    }

    history = fetch_history(conn, table, series_id)
    if len(history) < 24:
        msg = f"Only {len(history)} observations for {dataset_id}/{series_id}; need >= 24."
        _log("warning", msg, dataset_id=dataset_id, series_id=series_id)
        return {**result, "status": "skipped", "reason": msg, "rows": 0}

    fc = forecast_series(history, horizon_months=horizon)
    forecast_date = datetime.now(UTC).date()

    rows = write_forecast(
        conn,
        dataset_id=dataset_id,
        series_id=series_id,
        forecast_date=forecast_date,
        forecast_df=fc.forecast,
    )

    _log(
        "info",
        "Wrote forecast",
        dataset_id=dataset_id, series_id=series_id,
        order=fc.order, aic=fc.aic, horizon=horizon, rows=rows,
    )
    return {
        **result,
        "status": "success",
        "order": fc.order,
        "aic": fc.aic,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# Lambda handler
# ---------------------------------------------------------------------------

def handler(event: dict, context: Any) -> dict:
    """
    EventBridge schedule entry point. The event payload is unused — the set of
    series to forecast is configured in code (SERIES_TO_FORECAST). Direct
    invocation can override the horizon via {"horizon_months": N}.
    """
    horizon = int(event.get("horizon_months", HORIZON_MONTHS)) if isinstance(event, dict) else HORIZON_MONTHS

    conn = _connect(_get_db_url())
    results: list[dict] = []
    try:
        for spec in SERIES_TO_FORECAST:
            try:
                results.append(forecast_one(
                    conn,
                    dataset_id=spec["dataset_id"],
                    series_id=spec["series_id"],
                    table=spec["table"],
                    horizon=horizon,
                ))
            except Exception as exc:  # noqa: BLE001
                # One bad series shouldn't take out the whole run — record
                # and keep going. The schedule will retry tomorrow anyway.
                _log(
                    "error",
                    f"Forecast failed for {spec['dataset_id']}/{spec['series_id']}: {exc}",
                    dataset_id=spec["dataset_id"], series_id=spec["series_id"],
                )
                results.append({
                    "dataset_id": spec["dataset_id"],
                    "series_id": spec["series_id"],
                    "status": "error",
                    "error": str(exc),
                })
    finally:
        conn.close()

    summary = {
        "forecasts_attempted": len(results),
        "succeeded": sum(1 for r in results if r["status"] == "success"),
        "skipped":   sum(1 for r in results if r["status"] == "skipped"),
        "errored":   sum(1 for r in results if r["status"] == "error"),
        "horizon_months": horizon,
        "results": results,
    }
    _log("info", "Forecast run complete", **{k: v for k, v in summary.items() if k != "results"})
    return summary
